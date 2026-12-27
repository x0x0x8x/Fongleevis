# -*- coding: utf-8 -*-
"""docstore / docpipe 与记忆系统集成测试（隔离临时目录，不触碰生产库）"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from docstore import docpipe, store
from docstore.store import DocStore, get_docstore_for_db
from app.agent.api.memory_manager_src import memory_viz
from app.agent.api.memory_manager_src.ai_memory import AIMemoryEngine, close_all_engines
from app.agent.api.session import document_content


def _png_bytes() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (120, 80, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _make_docx_with_ole(path: Path) -> None:
    from docx import Document
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    doc = Document()
    doc.add_paragraph("正文内容足够长用于测试解析与问题上报")
    part = Part(PackURI("/word/embeddings/oleObject1.bin"), "application/vnd.openxmlformats-officedocument.oleObject", b"OLE-DATA")
    doc.part.relate_to(part, RT.OLE_OBJECT)
    doc.save(path)


class DocpipePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="docstore_pipe_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_whitelist_tiers(self):
        self.assertEqual(docpipe.classify_extension(".pdf"), "A")
        self.assertEqual(docpipe.classify_extension(".xlsx"), "A")
        self.assertEqual(docpipe.classify_extension(".py"), "B")
        self.assertEqual(docpipe.classify_extension(".bin"), "C")

    def test_c_fallback_text_with_info_issue(self):
        p = self.tmp / "mystery.bin"
        p.write_bytes(b"just some readable text\nsecond line")
        udoc = docpipe.load_document(p)
        issues = docpipe.doc_issues(udoc)
        self.assertIn("unsupported_ext_text_fallback", [i["code"] for i in issues])
        self.assertFalse(udoc["has_risk"])
        self.assertIn("just some readable text", docpipe.render_blocks(udoc["blocks"]))
        with self.assertRaises(docpipe.UnsupportedFormatError):
            docpipe.load_document(p, allow_text_fallback=False)

    def test_issues_derive_has_risk_and_manifest(self):
        p = self.tmp / "broken.csv"
        p.write_text("a,b\n1,2,3,4\n", encoding="utf-8")
        udoc = docpipe.load_document(p)
        issues = docpipe.doc_issues(udoc)
        self.assertTrue(any(i["code"] == "ragged_csv" and i["severity"] == "warning" for i in issues))
        self.assertTrue(udoc["has_risk"])
        man = docpipe.manifest(udoc)
        self.assertEqual(man["risk"]["issues"], issues)
        self.assertTrue(man["risk"]["has_risk"])

    def test_ooxml_embedded_object_reported(self):
        p = self.tmp / "ole.docx"
        _make_docx_with_ole(p)
        udoc = docpipe.load_document(p)
        codes = [i["code"] for i in docpipe.doc_issues(udoc)]
        self.assertIn("ooxml_embedded_object", codes)
        self.assertTrue(udoc["has_risk"])
        self.assertEqual(len(udoc["raw_meta"]["attachments"]), 1)

    def test_export_name_sanitized(self):
        self.assertNotIn("/", docpipe.sanitize_export_name("../../evil:name?.txt"))
        self.assertEqual(docpipe.sanitize_export_name("CON"), "asset")
        self.assertEqual(docpipe.sanitize_export_name("  报告..  "), "报告")

    def test_edit_block_persistence(self):
        p = self.tmp / "note.txt"
        p.write_text("原文", encoding="utf-8")
        udoc = docpipe.load_document(p)
        self.assertTrue(docpipe.DocumentEditor.edit_block(udoc, "root", "新文", persist=True))
        self.assertEqual(p.read_text(encoding="utf-8"), "新文")

        p2 = self.tmp / "ole2.docx"
        _make_docx_with_ole(p2)
        udoc2 = docpipe.load_document(p2)
        self.assertTrue(docpipe.DocumentEditor.edit_block(udoc2, "p-1", "改写", persist=True))
        overlay = docpipe.DocumentEditor.edits_path(p2)
        self.assertEqual(json.loads(overlay.read_text(encoding="utf-8"))["p-1"], "改写")
        reloaded = docpipe.load_document(p2)
        self.assertEqual(reloaded["blocks"][0]["content"], "改写")


class DocStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="docstore_data_")
        self.s = DocStore(self.root)
        self.p = self.s.STATE_EXACT

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_put_get_roundtrip_and_space_isolation(self):
        raw = _png_bytes()
        doc_id = self.s.put(raw, {"name": "图.png", "mime": "image/png"}, space_id="s1")
        self.assertRegex(doc_id, r"^[0-9a-f]{32}$")
        self.assertEqual(self.s.get_raw(doc_id, "s1"), raw)
        self.assertIsNone(self.s.get_raw(doc_id, "s2"))
        self.assertIsNone(self.s.get_meta(doc_id, "s2"))
        self.assertIsNone(self.s.get_text(doc_id, "s2"))
        meta = self.s.get_meta(doc_id, "s1")
        self.assertEqual(meta["size_bytes"], len(raw))
        self.assertEqual(meta["state"], "exact")
        self.assertEqual(self.s.usage("s1")["count"], 1)

    def test_structured_parse_and_manifest(self):
        from docx import Document
        buf = io.BytesIO()
        d = Document()
        d.add_paragraph("第一章内容")
        d.save(buf)
        raw = buf.getvalue()
        doc_id = self.s.put(raw, {"name": "报告.docx"}, space_id="s1")
        self.assertEqual(self.s.get_raw(doc_id, "s1"), raw)
        self.assertIn("第一章内容", self.s.get_text(doc_id, "s1"))
        man = self.s.get_manifest(doc_id, "s1")
        self.assertEqual(man["file_type"], ".docx")
        blocks = self.s.read_blocks(doc_id, "s1", block_type="text")
        self.assertEqual(len(blocks), 1)
        self.assertIsInstance(man["risk"]["issues"], list)

    def test_compress_and_discard(self):
        text = "这是一段用于压缩测试的较长正文。" * 30
        doc_id = self.s.put(text.encode("utf-8"), {"name": "a.txt"}, space_id="s1")
        self.assertIsNotNone(self.s.get_raw(doc_id, "s1"))
        fuzzy = "模糊摘要"
        self.assertTrue(self.s.compress(doc_id, "s1", fuzzy))
        self.assertIsNone(self.s.get_raw(doc_id, "s1"))
        self.assertEqual(self.s.get_text(doc_id, "s1"), fuzzy)
        self.assertEqual(self.s.get_meta(doc_id, "s1")["state"], "compressed")
        self.assertTrue(self.s.discard(doc_id, "s1"))
        self.assertIsNone(self.s.get_meta(doc_id, "s1"))

    def test_purge_by_ids(self):
        ids = [self.s.put(f"内容{i}".encode("utf-8"), {"name": f"f{i}.txt"}, space_id="s1") for i in range(3)]
        self.assertEqual(self.s.purge_by_ids(ids[:2], "s1"), 2)
        self.assertIsNotNone(self.s.get_meta(ids[2], "s1"))
        self.assertEqual(self.s.purge_space("s1"), 1)


class MemoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="docstore_mem_")
        self.db_path = os.path.join(self.tmp, "ai_memory.db")
        # 扁平 docstore.store 与包路径 app.agent.api.docstore.store 是两个模块实例，需同时隔离到临时根目录，
        # 避免 config.json 的 agent.memory.docstore_dir 把引擎写入导向共享目录而测试读取自身空目录。
        from app.agent.api.docstore import store as api_store
        self._store_mods = (store, api_store)
        self._old_roots = [m._DEFAULT_ROOT for m in self._store_mods]
        self._old_insts = [m._INSTANCES for m in self._store_mods]
        tmp_root = os.path.join(self.tmp, "docstore_data")
        for m in self._store_mods:
            m._DEFAULT_ROOT = tmp_root
            m._INSTANCES = {}
        self.engine = AIMemoryEngine("sp_doc", db_path=self.db_path, encoder_prefer="hash", degrade_warning=False)
        self.docstore = get_docstore_for_db(self.db_path)

    def tearDown(self):
        close_all_engines(self.db_path)
        for m, r, inst in zip(self._store_mods, self._old_roots, self._old_insts):
            m._DEFAULT_ROOT = r
            m._INSTANCES = inst
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_attachment_handle_only_and_readback(self):
        raw = "附件正文：这是一份测试文档的内容".encode("utf-8")
        ids = self.engine.add_attachments(None, [{
            "kind": "text", "name": "说明.txt", "mime": "text/plain", "data": raw,
        }])
        self.assertEqual(len(ids), 1)
        with sqlite3.connect(self.db_path) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(ai_attachment)")}
            row = conn.execute("SELECT doc_id FROM ai_attachment WHERE attachment_id=?", (ids[0],)).fetchone()
        self.assertNotIn("content", cols)
        self.assertNotIn("text_content", cols)
        self.assertIn("doc_id", cols)
        doc_id = row[0]
        self.assertRegex(doc_id, r"^[0-9a-f]{32}$")
        self.assertEqual(self.docstore.get_raw(doc_id, "sp_doc"), raw)
        item = memory_viz.get_attachment(ids[0], db_path=self.db_path)
        self.assertEqual(item["doc_id"], doc_id)
        self.assertEqual(item["content"], raw)
        self.assertIn("附件正文", item["text_content"])
        refs = self.engine.get_attachment_refs(ids)
        self.assertTrue(refs[0]["has_content"])
        self.assertTrue(refs[0]["has_text"])

    def test_capacity_compress_and_discard_invoke_docstore(self):
        big = ("正文内容重复以触发容量淘汰" * 80).encode("utf-8")
        id1 = self.engine.add_attachments(None, [{
            "kind": "text", "name": "大文件.txt", "mime": "text/plain", "data": big,
        }])[0]
        id2 = self.engine.add_attachments(None, [{
            "kind": "text", "name": "另一份.txt", "mime": "text/plain", "data": big,
        }])[0]
        with sqlite3.connect(self.db_path) as conn:
            docs = [r[0] for r in conn.execute("SELECT doc_id FROM ai_attachment ORDER BY attachment_id")]
        # L1 极小 -> 压缩最旧；L2 更小 -> 直接丢弃最旧
        r = self.engine.enforce_attachment_capacity(level1_bytes=100, level2_bytes=50, text_max_chars=80)
        self.assertGreaterEqual(r["compressed"] + r["discarded"], 1)
        self.assertIsNone(self.docstore.get_raw(docs[0], "sp_doc"))

    def test_delete_events_purges_docstore(self):
        eid, _, _ = self.engine.write("测试事件", [], task_id=1)
        ids = self.engine.add_attachments(eid, [{
            "kind": "text", "name": "待删.txt", "mime": "text/plain", "data": b"delete me",
        }])
        doc_id = memory_viz.get_attachment(ids[0], db_path=self.db_path)["doc_id"]
        self.assertIsNotNone(self.docstore.get_raw(doc_id, "sp_doc"))
        self.engine.delete_events([eid])
        self.assertIsNone(self.docstore.get_meta(doc_id, "sp_doc"))

    def test_attach_existing_doc_id_and_lifecycle(self):
        # 模拟 write_document(create) 产出的正式文档随执行总结挂为事件附件
        did = self.docstore.write_text("产出.md", "# 产出\n正文内容", "sp_doc")
        eid, _, _ = self.engine.write("执行总结：产出文档", [], task_id=1)
        ids = self.engine.add_attachments(eid, [{"doc_id": did, "kind": "text", "name": "产出.md"}])
        self.assertEqual(len(ids), 1)
        refs = self.engine.get_attachment_refs(ids)
        self.assertEqual(refs[0]["doc_id"], did)
        self.assertEqual(refs[0]["name"], "产出.md")
        self.assertTrue(refs[0]["has_content"])
        self.assertTrue(refs[0]["has_text"])
        item = memory_viz.get_attachment(ids[0], db_path=self.db_path)
        self.assertIn("正文内容", item["text_content"])
        # 事件删除级联清理 docstore 容器
        self.engine.delete_events([eid])
        self.assertIsNone(self.docstore.get_meta(did, "sp_doc"))

    def test_legacy_attachment_migration(self):
        # 造一个旧结构库（ai_attachment 带 content/text_content，无 doc_id）
        tmp2 = tempfile.mkdtemp(prefix="docstore_legacy_")
        db = os.path.join(tmp2, "ai_memory.db")
        try:
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE ai_event (event_id INTEGER PRIMARY KEY AUTOINCREMENT, space_id TEXT, timestamp REAL, raw_content TEXT, task_id INTEGER);
                CREATE TABLE ai_memory (memory_id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER, space_id TEXT, timestamp REAL, memory_content TEXT, memory_type INTEGER, token_count INTEGER, size INTEGER, embedding BLOB);
                CREATE TABLE ai_attachment (
                    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    space_id TEXT NOT NULL, event_id INTEGER, kind TEXT DEFAULT 'file',
                    name TEXT DEFAULT '', mime TEXT DEFAULT '', created_at REAL NOT NULL,
                    size_bytes INTEGER DEFAULT 0, raw_size_bytes INTEGER DEFAULT 0,
                    compressed INTEGER DEFAULT 0, content BLOB, text_content TEXT, source_url TEXT
                );
                INSERT INTO ai_attachment (space_id, kind, name, mime, created_at, size_bytes, raw_size_bytes, content, text_content)
                VALUES ('sp_legacy', 'text', '旧库.txt', 'text/plain', 1.0, 12, 12, X'68656C6C6F', '旧正文');
            """)
            conn.commit()
            conn.close()
            old_store = get_docstore_for_db(db)
            eng = AIMemoryEngine("sp_legacy", db_path=db, encoder_prefer="hash", degrade_warning=False)
            with sqlite3.connect(db) as c:
                cols = {r[1] for r in c.execute("PRAGMA table_info(ai_attachment)")}
                doc_id = c.execute("SELECT doc_id FROM ai_attachment").fetchone()[0]
            self.assertNotIn("content", cols)
            self.assertNotIn("text_content", cols)
            self.assertEqual(old_store.get_raw(doc_id, "sp_legacy"), b"hello")
            close_all_engines(db)
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)


class DocumentContentAdapterTests(unittest.TestCase):
    def test_parse_structured_and_fallback(self):
        import base64
        data_url = "data:text/plain;base64," + base64.b64encode("你好，测试".encode("utf-8")).decode("ascii")
        doc = document_content.parse_document_file("a.txt", data_url)
        self.assertEqual(doc.kind, "text")
        self.assertIn("你好", doc.text)

        bin_url = "data:application/octet-stream;base64," + base64.b64encode(b"fallback text").decode("ascii")
        doc2 = document_content.parse_document_file("weird.xyz", bin_url)
        self.assertTrue(any(i["code"] == "unsupported_ext_text_fallback" for i in doc2.issues))
        self.assertIn("fallback text", doc2.text)
        self.assertIn("[解析提示", document_content.attach_documents_to_prompt("问题", [doc2]))


class DocStoreWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="docstore_write_"))
        self.store = DocStore(str(self.tmp))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_write_text_and_raw_rewrite(self):
        did = self.store.write_text("note.md", "# 标题\n初稿\n", "sp")
        self.assertRegex(did, r"^[0-9a-f]{32}$")
        self.assertEqual(self.store.get_text(did, "sp"), "# 标题\n初稿\n")
        blocks = self.store.read_blocks(did, "sp")
        self.assertEqual(len(blocks), 1)
        res = self.store.edit_document(
            did, "sp", edits={blocks[0]["block_id"]: "# 标题\n定稿\n"}
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "raw_rewrite")
        self.assertEqual(self.store.get_raw(did, "sp"), "# 标题\n定稿\n".encode("utf-8"))
        self.assertEqual(self.store.get_text(did, "sp"), "# 标题\n定稿\n")
        # sha256 并发保护与 space 隔离
        self.assertFalse(self.store.edit_document(
            did, "sp", full_text="x", expected_sha256="0" * 64
        )["ok"])
        self.assertIsNone(self.store.get_meta(did, "other"))
        self.assertFalse(self.store.edit_document(did, "sp")["ok"])

    def test_binary_overlay_and_export(self):
        import fitz
        pdf = self.tmp / "s.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "ORIGINAL PDF TEXT")
        doc.save(str(pdf))
        doc.close()
        did = self.store.put(pdf.read_bytes(), {"name": "s.pdf"}, space_id="sp")
        blocks = [b for b in (self.store.read_blocks(did, "sp") or []) if b["block_type"] == "text"]
        self.assertTrue(blocks)
        res = self.store.edit_document(did, "sp", edits={blocks[0]["block_id"]: "EDITED PDF TEXT"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "overlay")
        self.assertEqual(self.store.get_raw(did, "sp"), pdf.read_bytes())
        self.assertIn("EDITED PDF TEXT", self.store.get_text(did, "sp"))
        out = self.store.export_raw(did, "sp", self.tmp / "out" / "s.pdf")
        self.assertEqual(Path(out).read_bytes(), pdf.read_bytes())


class OrchestratorWritePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_write_"))
        self.old_root = store._DEFAULT_ROOT
        self.old_instances = dict(store._INSTANCES)
        store._DEFAULT_ROOT = str(self.tmp)
        store._INSTANCES = {}
        # 编排器走 app.agent.api.docstore.store，与扁平导入的 docstore.store 是两个模块实例
        from app.agent.api.docstore import store as api_store
        self.api_store = api_store
        self.api_old_root = api_store._DEFAULT_ROOT
        self.api_old_instances = dict(api_store._INSTANCES)
        api_store._DEFAULT_ROOT = str(self.tmp)
        api_store._INSTANCES = {}
        from app.agent.api.session.goal_orchestrator import GoalDrivenExecutor
        self.ex = GoalDrivenExecutor(session_id="write-test", allow_any_local_media=True)

    def tearDown(self):
        try:
            self.ex.logger.close()
        except Exception:
            pass
        store._DEFAULT_ROOT = self.old_root
        store._INSTANCES = self.old_instances
        self.api_store._DEFAULT_ROOT = self.api_old_root
        self.api_store._INSTANCES = self.api_old_instances
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_create_inspect_edit_export_then_request_media(self):
        ok, msg = self.ex._handle_write_document({
            "action": "create", "name": "report.md", "content": "# 报告\n初稿"
        })
        self.assertTrue(ok, msg)
        doc_id = __import__("re").search(r"doc_id=([0-9a-f]{32})", msg).group(1)
        ok, info = self.ex._handle_write_document({"action": "inspect", "doc_id": doc_id})
        self.assertTrue(ok, info)
        bid = json.loads(info)["blocks"][0]["block_id"]
        ok, msg = self.ex._handle_write_document({
            "action": "edit", "doc_id": doc_id, "edits": {bid: "# 报告\n定稿"}
        })
        self.assertTrue(ok, msg)
        dest = self.tmp / "report.md"
        ok, msg = self.ex._handle_write_document({
            "action": "export", "doc_id": doc_id, "dest_path": str(dest)
        })
        self.assertTrue(ok, msg)
        self.assertEqual(dest.read_text(encoding="utf-8"), "# 报告\n定稿")
        ok, msg = self.ex._handle_request_media({"source": str(dest)})
        self.assertTrue(ok, msg)
        self.assertIn("定稿", json.dumps(self.ex._build_turn_user_message("任务"), ensure_ascii=False))

    def test_source_dedup_and_parallel_calls(self):
        p = self.tmp / "d.csv"
        p.write_text("a,b\n1,2\n", encoding="utf-8")
        ok, _ = self.ex._handle_request_media({"source": str(p)})
        self.assertTrue(ok)
        cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            ok, msg = self.ex._handle_request_media({"source": "d.csv"})
        finally:
            os.chdir(cwd)
        self.assertTrue(ok)
        self.assertIn("无需重复索要", msg)
        fake_calls = [
            {"function": {"name": "request_media", "arguments": json.dumps({"source": str(p)})}},
            {"function": {"name": "write_document", "arguments": json.dumps(
                {"action": "create", "name": "b.txt", "content": "B"})}},
        ]
        self.ex._llm_request = lambda **kw: iter([{"type": "tool_calls", "data": fake_calls}])
        msgs = [{"role": "user", "content": "t"}]
        name, args, err = self.ex._request_first_tool_call(
            msgs, False, [{"function": {"name": "x"}}], {}, lambda *a, **k: None, queue_extra=True
        )
        self.assertIsNone(err)
        self.assertEqual(name, "request_media")
        self.assertEqual(len(self.ex._pending_tool_calls), 1)
        self.assertEqual(self.ex._pending_tool_calls[0][0], "write_document")
        name, args, err = self.ex._request_first_tool_call(
            msgs, False, [{"function": {"name": "x"}}], {}, lambda *a, **k: None, queue_extra=False
        )
        self.assertIsNotNone(err)
        self.assertIn("仅允许单个", err)

    def test_tool_registration(self):
        from app.agent.api.session import goal_orchestrator as go
        self.assertIn("write_document", go.EXECUTOR_TOOLS)
        self.assertIn("write_document", go.TOOL_SCHEMAS)
        self.assertIn("write_document", go.TOOL_SCHEMAS["write_document"]["function"]["name"])
        args = self.ex._normalize_tool_args(
            "write_document", {"action": "create", "name": "a.txt", "content": "x"}
        )
        self.assertEqual(args["action"], "create")
        self.assertEqual(args["name"], "a.txt")

    def test_create_records_output_doc_and_consumes_once(self):
        ok, msg = self.ex._handle_write_document({
            "action": "create", "name": "deliver.md", "content": "# 交付\n正文内容"
        })
        self.assertTrue(ok, msg)
        doc_id = __import__("re").search(r"doc_id=([0-9a-f]{32})", msg).group(1)
        note, atts = self.ex._consume_turn_output_docs()
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["doc_id"], doc_id)
        self.assertEqual(atts[0]["kind"], "text")
        self.assertIn("交付", atts[0].get("text", ""))
        self.assertIn(doc_id, note)
        # 同一批只消费一次，不会重复挂到后续事件
        note2, atts2 = self.ex._consume_turn_output_docs()
        self.assertEqual(note2, "")
        self.assertEqual(atts2, [])

    def test_temp_to_request_media_to_promote(self):
        ok, msg = self.ex._handle_write_document({
            "action": "temp", "name": "mid.txt", "content": "TEMP-MID-CONTENT"
        })
        self.assertTrue(ok, msg)
        tmp_id = __import__("re").search(r"tmp_id=(tmp_[0-9a-f]{32})", msg).group(1)
        ok, msg = self.ex._handle_request_media({"source": f"tmp://{tmp_id}"})
        self.assertTrue(ok, msg)
        self.assertIn("TEMP-MID-CONTENT", json.dumps(
            self.ex._build_turn_user_message("任务"), ensure_ascii=False
        ))
        # promote -> 正式文档，临时容器删除，并进入本轮输出文档
        store = self.api_store.get_docstore_for_db()
        ok, msg = self.ex._handle_write_document({"action": "promote", "tmp_id": tmp_id})
        self.assertTrue(ok, msg)
        doc_id = __import__("re").search(r"doc_id=([0-9a-f]{32})", msg).group(1)
        self.assertIsNone(store.get_temp(tmp_id, "write-test"))
        self.assertIsNotNone(store.get_meta(doc_id, "write-test"))
        # 未 promote 的临时文件随轮末清理；正式文档不受影响
        ok, msg = self.ex._handle_write_document({
            "action": "temp", "name": "gone.txt", "content": "GONE"
        })
        self.assertTrue(ok, msg)
        tid2 = __import__("re").search(r"tmp_id=(tmp_[0-9a-f]{32})", msg).group(1)
        self.assertIsNotNone(store.get_temp(tid2, "write-test"))
        self.ex._cleanup_turn_temp()
        self.assertIsNone(store.get_temp(tid2, "write-test"))
        self.assertIsNotNone(store.get_meta(doc_id, "write-test"))
        self.assertTrue(self.ex._turn_output_docs)

        # export 临时文件（另建一个）并显式 discard
        ok, msg = self.ex._handle_write_document({
            "action": "temp", "name": "exp.txt", "content": "EXPORT-TMP"
        })
        tid3 = __import__("re").search(r"tmp_id=(tmp_[0-9a-f]{32})", msg).group(1)
        dest = self.tmp / "exp.txt"
        ok, msg = self.ex._handle_write_document({
            "action": "export", "tmp_id": tid3, "dest_path": str(dest)
        })
        self.assertTrue(ok, msg)
        self.assertEqual(dest.read_text(encoding="utf-8"), "EXPORT-TMP")
        ok, msg = self.ex._handle_write_document({"action": "discard_temp", "tmp_id": tid3})
        self.assertTrue(ok, msg)
        self.assertIsNone(store.get_temp(tid3, "write-test"))
        # 过期/未知临时文件读取给出明确提示
        ok, msg = self.ex._handle_request_media({"source": "tmp://tmp_" + "0" * 32})
        self.assertFalse(ok)
        self.assertIn("不存在或已过期", msg)


class TempAreaTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="docstore_tmp_")
        self.s = DocStore(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_temp_isolated_from_formal_storage(self):
        tmp_id = self.s.put_temp("草稿.csv", "a,b\n1,2\n", "s1", ttl_seconds=60)
        self.assertRegex(tmp_id, r"^tmp_[0-9a-f]{32}$")
        info = self.s.get_temp(tmp_id, "s1")
        self.assertIsNotNone(info)
        self.assertEqual(info["raw"], b"a,b\n1,2\n")
        self.assertIn("1", info["text"])
        # 空间隔离
        self.assertIsNone(self.s.get_temp(tmp_id, "s2"))
        # 不计入正式容量统计
        self.assertEqual(self.s.usage("s1")["count"], 0)
        # 导出临时文件
        dest = Path(self.root) / "out" / "草稿.csv"
        out = self.s.export_temp(tmp_id, "s1", dest)
        self.assertEqual(Path(out).read_bytes(), b"a,b\n1,2\n")
        # promote 后成为正式文档，临时容器消失
        doc_id = self.s.promote_temp(tmp_id, "s1")
        self.assertIsNotNone(doc_id)
        self.assertIsNone(self.s.get_temp(tmp_id, "s1"))
        self.assertEqual(self.s.get_meta(doc_id, "s1")["name"], "草稿.csv")
        self.assertEqual(self.s.usage("s1")["count"], 1)

    def test_temp_expiry_sweep_and_discard(self):
        import time as _t
        t1 = self.s.put_temp("a.txt", "A", "s1", ttl_seconds=1)
        t2 = self.s.put_temp("b.txt", "B", "s1", ttl_seconds=3600)
        self.assertEqual(self.s.sweep_temp(space_id="s1", now=_t.time() + 5), 1)
        self.assertIsNone(self.s.get_temp(t1, "s1"))
        self.assertIsNotNone(self.s.get_temp(t2, "s1"))
        self.assertEqual(self.s.discard_temps([t2, "tmp_" + "0" * 32], "s1"), 1)
        self.assertIsNone(self.s.get_temp(t2, "s1"))
        # 过期读取即删（容器不再残留）
        t3 = self.s.put_temp("c.txt", "C", "s2", ttl_seconds=1)
        loaded = self.s._load_temp(t3, "s2", now=_t.time() + 5)
        self.assertIsNone(loaded)
        self.assertEqual(self.s.sweep_temp(space_id="s2"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
