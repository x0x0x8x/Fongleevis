# -*- coding: utf-8 -*-
"""独立验收检察官（inspector）与编排器闭环单元测试。

运行方式（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.session.test_inspector -v
"""
import io
import os
import shutil
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app.agent.api.session import goal_orchestrator as goal_mod
from app.agent.api.session import inspector as insp
from app.agent.api.session.goal_orchestrator import GoalDrivenExecutor


def _pass_verdict(summary="通过"):
    return {
        "pass": True, "summary": summary, "error": None, "claim_check": "",
        "items": [], "hard_items": [], "soft_items": [],
        "fail_items": [], "unverified_items": [],
    }


def _hard_fail_verdict(item_id="I1", issue="文件页数不足", summary="页数不达标"):
    return {
        "pass": False, "summary": summary, "error": None, "claim_check": "",
        "items": [{"id": item_id, "target": "页数", "hardness": "hard",
                   "verdict": "fail", "evidence": "读到 5 页", "issue": issue}],
        "hard_items": [], "soft_items": [],
        "fail_items": [{"id": item_id, "target": "页数", "hardness": "hard",
                        "verdict": "fail", "evidence": "读到 5 页",
                        "issue": issue, "fix_hint": "补充页面"}],
        "unverified_items": [],
    }


def _mk_executor(name: str) -> GoalDrivenExecutor:
    ex = GoalDrivenExecutor(session_id=name, stream=False)
    ex.stream = False
    ex.logger = mock.Mock()
    ex._ai_recall_for_node = mock.Mock(return_value=[])
    return ex


class IndicatorAndVerdictTest(unittest.TestCase):
    def test_normalize_and_format_indicators(self):
        inds = insp.normalize_indicators([
            {"id": "I1", "text": "共 12 页", "hardness": "hard"},
            {"id": "I2", "text": "语意通顺", "hardness": "soft"},
        ])
        self.assertEqual([x["hardness"] for x in inds], ["hard", "soft"])
        text = insp.format_indicators(inds)
        self.assertIn("[硬性] 共 12 页", text)
        self.assertIn("[软性] 语意通顺", text)
        # 兼容字符串和布尔 hard
        self.assertEqual(len(insp.normalize_indicators("条件A\n条件B")), 2)
        self.assertEqual(insp.normalize_indicators({"text": "x", "hard": True})[0]["hardness"], "hard")

    def test_soft_fail_never_blocks_and_hard_fail_blocks(self):
        # soft fail 不阻塞
        v = insp.parse_verdict({
            "pass": False, "summary": "s",
            "items": [
                {"id": "I1", "hardness": "soft", "verdict": "fail", "evidence": "主观不喜欢", "issue": "不够美"},
                {"id": "I2", "hardness": "hard", "verdict": "pass", "evidence": "亲自看到 12 页"},
            ],
        }, expected=[
            {"id": "I1", "text": "美观", "hardness": "soft"},
            {"id": "I2", "text": "12页", "hardness": "hard"},
        ])
        self.assertTrue(v["pass"])
        self.assertEqual(v["fail_items"], [])

        # hard fail 阻塞，即便 raw_pass=True 也压掉
        v2 = insp.parse_verdict({
            "pass": True, "summary": "s",
            "items": [
                {"id": "I1", "hardness": "hard", "verdict": "fail", "evidence": "只有 5 页", "issue": "不足12页"},
            ],
        }, expected=[{"id": "I1", "text": "12页", "hardness": "hard"}])
        self.assertFalse(v2["pass"])

    def test_upstream_hardness_authoritative_and_extra_items_dropped(self):
        v = insp.parse_verdict({
            "pass": True, "summary": "s",
            "items": [
                # 试图把上游 hard 降级成 soft 并判 fail/na 放水或绕过
                {"id": "I1", "hardness": "soft", "verdict": "na", "evidence": "懒得查"},
                # 试图额外新增一条超纲 hard fail
                {"id": "X9", "hardness": "hard", "verdict": "fail", "evidence": "超纲", "issue": "额外要求"},
            ],
        }, expected=[{"id": "I1", "text": "12页", "hardness": "hard"}])
        self.assertEqual(len(v["items"]), 1)
        self.assertEqual(v["items"][0]["id"], "I1")
        self.assertEqual(v["items"][0]["hardness"], "hard")
        # hard 的 na 被归为 unverifiable（放行但带未验证回执）
        self.assertEqual(v["items"][0]["verdict"], "unverifiable")
        self.assertTrue(v["pass"])
        self.assertEqual(len(v["unverified_items"]), 1)

        # 反向：上游是 hard，检查器写 soft pass，也按 hard 处理
        v_up = insp.parse_verdict({
            "pass": True, "summary": "s",
            "items": [{"id": "I1", "hardness": "soft", "verdict": "pass", "evidence": "ok"}],
        }, expected=[{"id": "I1", "text": "12页", "hardness": "hard"}])
        self.assertEqual(v_up["hard_items"][0]["hardness"], "hard")

    def test_missing_coverage_and_issueless_fail_become_unverifiable(self):
        v = insp.parse_verdict({
            "pass": True, "summary": "s",
            "items": [{"id": "I1", "hardness": "hard", "verdict": "fail", "evidence": "有点怪"}],
        }, expected=[
            {"id": "I1", "text": "甲", "hardness": "hard"},
            {"id": "I2", "text": "乙", "hardness": "hard"},
        ])
        # I1 无具体 issue → 不能因空话驳回；I2 未覆盖 → 补 unverifiable
        self.assertTrue(v["pass"])
        self.assertEqual(len(v["unverified_items"]), 2)
        out = insp.append_unverified_notice("最终交付文本", v)
        self.assertIn("未独立核验提示", out)
        self.assertIn("请自行确认", out)
        # 幂等，不重复追加
        self.assertEqual(insp.append_unverified_notice(out, v), out)


class ReadOnlyToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="insp_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inspect_files_read_list_hash(self):
        p = Path(self.tmp) / "a.txt"
        p.write_text("第一行\n第二行\n第三行\n", encoding="utf-8")
        out = insp._tool_inspect_files({
            "operation": "read_lines", "path": str(p), "start_line": 2, "end_line": 3,
        }, self.tmp)
        self.assertIn("2|第二行", out)
        self.assertIn("3|第三行", out)
        info = insp._tool_inspect_files({"operation": "info", "path": str(p)}, self.tmp)
        self.assertIn("sha256", info)
        lst = insp._tool_inspect_files({"operation": "list", "path": self.tmp}, self.tmp)
        self.assertIn("a.txt", lst)
        # 工具层不存在任何写操作枚举
        ops = insp.INSPECT_FILES_SCHEMA["function"]["parameters"]["properties"]["operation"]["enum"]
        for forbidden in ("write", "delete", "mkdir", "move", "copy", "edit"):
            self.assertNotIn(forbidden, ops)

    def test_doc_probe_pptx_and_xlsx(self):
        from pptx import Presentation
        prs = Presentation()
        for idx in range(3):
            slide = prs.slides.add_slide(prs.slide_layouts[1])
            slide.shapes.title.text = f"第{idx + 1}页标题"
        pptx_path = Path(self.tmp) / "demo.pptx"
        prs.save(str(pptx_path))
        out = insp._tool_doc_probe({"path": str(pptx_path)}, self.tmp)
        self.assertIn("幻灯片页数：3", out)
        self.assertIn("第2页标题", out)

        # 手工构造最小 xlsx 验证单元格值读取
        xlsx_path = Path(self.tmp) / "demo.xlsx"
        with zipfile.ZipFile(xlsx_path, "w") as zf:
            zf.writestr(
                "xl/sharedStrings.xml",
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<si><t>指标</t></si><si><t>达标</t></si></sst>',
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
                '<c r="C1"><v>42</v></c></row></sheetData></worksheet>',
            )
        xout = insp._tool_doc_probe({"path": str(xlsx_path)}, self.tmp)
        self.assertIn("指标", xout)
        self.assertIn("达标", xout)
        self.assertIn("42", xout)

    def test_view_media_without_capability_returns_unverifiable_hint(self):
        txt, block = insp._load_image_block("x.png", self.tmp, False)
        self.assertIsNone(block)
        self.assertIn("unverifiable", txt)


class RunInspectionLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="insp_loop_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_isolated_context_read_then_submit(self):
        f = Path(self.tmp) / "report.txt"
        f.write_text("结论：一切正常，数值=42", encoding="utf-8")
        calls = []

        def call_llm(messages, tools):
            # 上下文里绝不能出现生产者的历史或记忆召回
            self.assertEqual(messages[0]["role"], "system")
            self.assertNotIn("生产者私有推理", str(messages))
            calls.append(list(messages))
            if len(calls) == 1:
                names = {(t.get("function") or {}).get("name") for t in tools}
                self.assertIn("inspect_files", names)
                self.assertIn("inspect_submit", names)
                self.assertNotIn("shell", names)
                self.assertNotIn("fileio", names)
                return "inspect_files", {"operation": "read", "path": str(f)}, None
            return "inspect_submit", {
                "pass": True, "summary": "核对通过",
                "items": [{"id": "I1", "hardness": "hard", "verdict": "pass",
                           "evidence": "亲读 report.txt 看到数值=42"}],
            }, None

        verdict = insp.run_inspection(
            call_llm=call_llm, stage="executor", task="生成报告",
            indicators=[{"id": "I1", "text": "报告含数值42", "hardness": "hard"}],
            claim="我生成了报告", workdir=self.tmp, max_tool_calls=5,
        )
        self.assertTrue(verdict["pass"])
        self.assertIsNone(verdict["error"])
        # 第二次请求中携带了只读工具返回的真实文件内容
        self.assertIn("数值=42", str(calls[1]))

    def test_disallowed_tool_and_tool_budget_terminate_safely(self):
        # 1. 模型试图调用 shell 写文件：被拒绝且有限次后停止，绝不执行 shell
        seq = [
            ("shell", {"command": "echo hack > hacked.txt"}, None),
            ("shell", {"command": "echo hack > hacked.txt"}, None),
        ]
        it = iter(seq)
        v = insp.run_inspection(
            call_llm=lambda m, t: next(it), stage="executor", task="t",
            indicators=[{"id": "I1", "text": "h", "hardness": "hard"}],
            claim="c", workdir=self.tmp, max_llm_retries=2,
        )
        self.assertIn("error", v)
        self.assertFalse((Path(self.tmp) / "hacked.txt").exists())
        # 错误放行也会附未核验提示
        self.assertIn("未经独立核验", insp.append_unverified_notice("交付", v))

        # 2. 模型无限调用只读工具不提交：在预算上限后有限轮次内返回，不死循环
        n = {"i": 0}

        def greedy(m, t):
            n["i"] += 1
            return "inspect_files", {"operation": "list", "path": self.tmp}, None

        v2 = insp.run_inspection(
            call_llm=greedy, stage="executor", task="t",
            indicators=[{"id": "I1", "text": "h", "hardness": "hard"}],
            claim="c", workdir=self.tmp, max_tool_calls=2,
        )
        self.assertIsNotNone(v2["error"])
        self.assertLessEqual(n["i"], 12)

    def test_multimodal_view_media_appends_image_block(self):
        # 构造 1x1 PNG（合法文件头即可测试加载与消息挂载逻辑）
        png_bytes = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
        )
        img = Path(self.tmp) / "p.png"
        img.write_bytes(png_bytes)
        seen = []

        def call_llm(messages, tools):
            seen.append(list(messages))
            if len(seen) == 1:
                names = {(t.get("function") or {}).get("name") for t in tools}
                self.assertIn("view_media", names)
                return "view_media", {"path": str(img)}, None
            return "inspect_submit", {
                "pass": True, "summary": "ok",
                "items": [{"id": "I1", "hardness": "hard", "verdict": "pass", "evidence": "看图"}],
            }, None

        v = insp.run_inspection(
            call_llm=call_llm, stage="worker", task="t",
            indicators=[{"id": "I1", "text": "图片正常", "hardness": "hard"}],
            claim="c", workdir=self.tmp, media_capable=True,
        )
        self.assertTrue(v["pass"])
        has_img = any(
            isinstance(m.get("content"), list)
            and any(part.get("type") == "image_url" for part in m["content"])
            for m in seen[1]
        )
        self.assertTrue(has_img)


class OrchestratorIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="insp_orch_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_executor_rejected_stays_in_node_until_pass_and_no_text_path_regex(self):
        ex = _mk_executor("test_insp_exec_stay")
        calls = []
        submit_calls = {"n": 0}

        def fake_request(**kwargs):
            calls.append(kwargs)
            n = len(calls)
            if n == 1:
                return "execution_submit", {"result": "已完成，交付 `E:\\temp\\a.pptx`（16:9）"}, None
            if n == 2:
                # 被驳回后的第二次决策：上下文里必须带检察官反馈
                return "execution_submit", {"result": "已按缺口补齐，交付 `E:\\temp\\a.pptx`"}, None
            return "execution_error_submit", {"reason": "不应走到这里"}, None

        ex._request_first_tool_call = fake_request
        ex._inspect_submission = mock.Mock(
            side_effect=[_hard_fail_verdict(issue="缺第2章"), _pass_verdict("补齐通过")]
        )
        with mock.patch.object(ex, "_ai_recall_for_node", return_value=[]), \
                mock.patch.object(ex, "_extract_refs_from_text",
                                  side_effect=AssertionError("禁止从提交散文反解路径")), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"), \
                mock.patch.object(goal_mod, "get_multimodal_capabilities", return_value={"image": False}):
            success, item = ex._executor_loop(
                cur_task="写报告", indicators=[{"id": "I1", "text": "含第2章", "hardness": "hard"}],
                depth=1, func_tools=[], full_history=[], memory_space=None,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertIn("已按缺口补齐", item["content"])
        # 没有因第一次驳回返回上层（返回的是第2次通过的文本）
        self.assertEqual(ex._inspect_submission.call_count, 2)
        second_msgs = str(calls[1]["messages"])
        self.assertIn("独立验收未通过", second_msgs)
        self.assertIn("缺第2章", second_msgs)

    def test_executor_same_hard_failure_twice_escalates_instead_of_looping(self):
        ex = _mk_executor("test_insp_exec_escalate")
        ex._request_first_tool_call = lambda **kw: (
            "execution_submit", {"result": "我还是老样子"}, None
        )
        ex._inspect_submission = mock.Mock(return_value=_hard_fail_verdict(issue="始终缺第2章"))
        with mock.patch.object(ex, "_ai_recall_for_node", return_value=[]), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = ex._executor_loop(
                cur_task="写报告", indicators=[{"id": "I1", "text": "含第2章", "hardness": "hard"}],
                depth=1, func_tools=[], full_history=[], memory_space=None,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        self.assertIn("升级处理", item["content"])
        self.assertEqual(ex._inspect_submission.call_count, 2)

    def test_master_finalize_passes_unverified_notice_and_keeps_own_text(self):
        ex = _mk_executor("test_insp_master_unv")
        ex._original_user_msg = "做个报告"
        ex._request_first_tool_call = lambda **kw: (
            "work_submit", {"finalResp": "报告已完成，共 5 章"}, None
        )
        unv_verdict = {
            "pass": True, "summary": "部分未验证", "error": None, "items": [],
            "hard_items": [], "soft_items": [], "fail_items": [],
            "unverified_items": [{"id": "I2", "target": "外部平台已发布",
                                  "issue": "无平台凭据无法回读，请用户自行确认平台是否已发布"}],
        }
        ex._inspect_submission = mock.Mock(return_value=unv_verdict)
        success, item = ex._master_finalize_and_inspect(
            task="做个报告", indicators=[{"id": "I2", "text": "外部平台已发布", "hardness": "hard"}],
            deliverable_text="已发布到平台", user_msg="做个报告", depth=0,
            stop_signal={}, stream_callback=lambda *a, **k: False,
        )
        self.assertTrue(success)
        self.assertTrue(item["content"].startswith("报告已完成，共 5 章"))
        self.assertIn("未独立核验提示", item["content"])
        self.assertIn("请用户自行确认平台是否已发布", item["content"])

    def test_master_finalize_returns_failure_after_repeated_rejection(self):
        ex = _mk_executor("test_insp_master_fail")
        ex._request_first_tool_call = lambda **kw: (
            "work_submit", {"finalResp": "还是声称完成了"}, None
        )
        ex._inspect_submission = mock.Mock(return_value=_hard_fail_verdict(issue="产物不存在"))
        with mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = ex._master_finalize_and_inspect(
                task="做个报告", indicators=[{"id": "I1", "text": "产物存在", "hardness": "hard"}],
                deliverable_text="完成了", user_msg="做个报告", depth=0,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        self.assertIn("产物不存在", item["content"])

    def test_indicator_schemas_and_old_verify_removed(self):
        for name in ("plan_task", "replan_task", "start_executor", "start_executor_simple"):
            props = goal_mod.TOOL_SCHEMAS[name]["function"]["parameters"]["properties"]
            ind = props["indicators"]
            self.assertEqual(ind["type"], "array")
            self.assertEqual(ind["items"]["required"], ["id", "text", "hardness"])
            self.assertEqual(
                set(ind["items"]["properties"]["hardness"]["enum"]), {"hard", "soft"}
            )
        self.assertNotIn("work_verify_submit", goal_mod.TOOL_SCHEMAS)
        self.assertNotIn("worker_verify", goal_mod.PROMPTS_SYSTEM)
        self.assertNotIn("top_level_verify", goal_mod.PROMPTS_SYSTEM)
        # 旧台账裁决文案已清除
        src_prompts = str(goal_mod.PROMPTS_USER) + str(goal_mod.PROMPTS_SYSTEM)
        self.assertNotIn("本轮新增或更新=否", src_prompts)
        self.assertNotIn("本轮产出物核验台账", src_prompts)


class ManagedDocInspectionTest(unittest.TestCase):
    """T1 回归：write_document 托管在 docstore 的文档（未落盘）应能被检查方按 doc_id 回读。"""

    DOC_ID = "4b0e2dcee2a04e7691542062695961e4"
    TEXT = (
        "# 英语高级教学课件页面大纲\n主题：Advanced English: Precision, Nuance & Persuasion\n"
        + "\n".join(f"P{i} 页面标题与要点" for i in range(1, 15))
    )

    def _fake_store(self):
        store = mock.Mock()
        store.get_meta.side_effect = lambda did, sid: (
            {"name": "English_Advanced_PPT_Outline.md", "state": "active"}
            if did == self.DOC_ID else None
        )
        store.get_text.side_effect = lambda did, sid: (
            self.TEXT if did == self.DOC_ID else None
        )
        return store

    def test_executor_inspection_reads_managed_doc_without_disk_file(self):
        ex = _mk_executor("test_insp_managed_doc")
        ex._turn_output_docs = [
            {"doc_id": self.DOC_ID, "name": "English_Advanced_PPT_Outline.md"}
        ]
        seen_messages = []

        def fake_llm(messages, tools):
            seen_messages.append([dict(m) for m in messages])
            names = {(t.get("function") or {}).get("name") for t in tools}
            self.assertIn("read_managed_doc", names)
            self.assertIn("inspect_files", names)
            if len(seen_messages) == 1:
                user_txt = str(messages[1].get("content"))
                self.assertIn(self.DOC_ID, user_txt)
                self.assertIn("English_Advanced_PPT_Outline.md", user_txt)
                return goal_mod.MANAGED_DOC_READ_TOOL_NAME, {"doc_id": self.DOC_ID}, None
            # 第二轮：检查方必须已经在上下文里读到托管文档全文（而不是只在磁盘找文件名）
            self.assertIn("Precision, Nuance & Persuasion", str(messages))
            self.assertIn("P14 页面标题与要点", str(messages))
            return "inspect_submit", {
                "pass": True, "summary": "按 doc_id 回读托管大纲核对通过",
                "items": [{"id": "I1", "hardness": "hard", "verdict": "pass",
                           "evidence": "read_managed_doc 回读全文含主题与 P1-P14"}],
            }, None

        ex._request_first_tool_call = mock.Mock(
            side_effect=lambda **kw: fake_llm(kw["messages"], kw["tools"])
        )
        with mock.patch("app.agent.api.docstore.get_docstore_for_db",
                        return_value=self._fake_store()), \
                mock.patch.object(goal_mod, "get_multimodal_capabilities",
                                  return_value={"image": False}):
            verdict = ex._inspect_submission(
                stage="executor", task="形成页面大纲",
                indicators=[{"id": "I1", "text": "含主题与14页大纲", "hardness": "hard"}],
                claim=f"已完成，文档在文档模块托管 doc_id={self.DOC_ID}",
            )
        self.assertTrue(verdict["pass"])
        self.assertEqual(ex._request_first_tool_call.call_count, 2)

    def test_managed_doc_reader_scope_and_format_guard(self):
        ex = _mk_executor("test_insp_managed_guard")
        ex._turn_output_docs = [{"doc_id": self.DOC_ID, "name": "outline.md"}]
        schemas, exec_fn, ctx = ex._managed_doc_inspect_support()
        self.assertEqual(len(schemas), 1)
        self.assertIsNotNone(exec_fn)
        self.assertIn(self.DOC_ID, ctx)
        # 非 32 位 hex 拒绝
        bad = exec_fn(goal_mod.MANAGED_DOC_READ_TOOL_NAME, {"doc_id": "../etc/passwd"})
        self.assertIn("格式非法", bad)
        # 不在本轮白名单内的合法 hex 拒绝跨范围读取
        other = exec_fn(goal_mod.MANAGED_DOC_READ_TOOL_NAME, {"doc_id": "0" * 32})
        self.assertIn("不在本轮托管文档清单内", other)

    def test_no_managed_docs_adds_zero_overhead(self):
        ex = _mk_executor("test_insp_managed_empty")
        ex._turn_output_docs = []
        schemas, exec_fn, ctx = ex._managed_doc_inspect_support()
        self.assertEqual(schemas, [])
        self.assertIsNone(exec_fn)
        self.assertEqual(ctx, "")


class ParallelInspectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="insp_par_")
        self.f1 = Path(self.tmp) / "a.txt"
        self.f2 = Path(self.tmp) / "b.txt"
        self.f1.write_text("alpha=111", encoding="utf-8")
        self.f2.write_text("beta=222", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _submit_args(self):
        return {
            "pass": True, "summary": "两项均核对通过",
            "items": [
                {"id": "I1", "hardness": "hard", "verdict": "pass", "evidence": "a.txt 含 alpha=111"},
                {"id": "I2", "hardness": "hard", "verdict": "pass", "evidence": "b.txt 含 beta=222"},
            ],
        }

    def test_parallel_reads_in_one_turn_and_protocol_order(self):
        seen = []

        def call_llm_multi(messages, tools):
            seen.append(list(messages))
            if len(seen) == 1:
                self.assertIn("最多 3 个工具", messages[0]["content"])
                self.assertIn("不要复述指标原文", messages[0]["content"])
                return [
                    {"id": "tc_a", "name": "inspect_files",
                     "arguments": {"operation": "read", "path": str(self.f1)}},
                    {"id": "tc_b", "name": "inspect_files",
                     "arguments": {"operation": "read", "path": str(self.f2)}},
                ], None
            return [{"id": "tc_s", "name": "inspect_submit",
                     "arguments": self._submit_args()}], None

        v = insp.run_inspection(
            call_llm=lambda m, t: (_ for _ in ()).throw(AssertionError("不应走单调用回调")),
            call_llm_multi=call_llm_multi, max_parallel_calls=3,
            stage="executor", task="核对两文件",
            indicators=[{"id": "I1", "text": "a", "hardness": "hard"},
                        {"id": "I2", "text": "b", "hardness": "hard"}],
            claim="ok", workdir=self.tmp, max_tool_calls=6,
        )
        self.assertTrue(v["pass"])
        self.assertIsNone(v["error"])
        self.assertEqual(len(seen), 2)
        # 第二轮上下文：一条 assistant 携带两个 tool_calls，紧跟两条对应的 tool 响应（顺序对齐）
        msgs = seen[1]
        assistant_idx = next(i for i, m in enumerate(msgs) if m.get("tool_calls"))
        self.assertEqual(len(msgs[assistant_idx]["tool_calls"]), 2)
        self.assertEqual(msgs[assistant_idx + 1]["role"], "tool")
        self.assertEqual(msgs[assistant_idx + 1]["tool_call_id"], "tc_a")
        self.assertEqual(msgs[assistant_idx + 2]["role"], "tool")
        self.assertEqual(msgs[assistant_idx + 2]["tool_call_id"], "tc_b")
        self.assertIn("alpha=111", msgs[assistant_idx + 1]["content"])
        self.assertIn("beta=222", msgs[assistant_idx + 2]["content"])
        # 上游 target 自动回填，无需模型输出
        self.assertEqual(v["items"][0]["target"], "a")

    def test_mixed_submit_deferred_and_parallel_budget_enforced(self):
        seen = []

        def mixed_multi(messages, tools):
            seen.append(list(messages))
            if len(seen) == 1:
                return [
                    {"id": "m1", "name": "inspect_files",
                     "arguments": {"operation": "read", "path": str(self.f1)}},
                    {"id": "s1", "name": "inspect_submit",
                     "arguments": self._submit_args()},
                ], None
            return [{"id": "s2", "name": "inspect_submit",
                     "arguments": self._submit_args()}], None

        v = insp.run_inspection(
            call_llm=lambda m, t: (None, None, "unused"),
            call_llm_multi=mixed_multi, max_parallel_calls=4,
            stage="executor", task="t", indicators=[{"id": "I1", "text": "a", "hardness": "hard"}],
            claim="c", workdir=self.tmp, max_tool_calls=5,
        )
        self.assertTrue(v["pass"])
        self.assertEqual(len(seen), 2)  # 第一轮混发的 submit 没有提前返回裁决
        self.assertIn("单独", str(seen[1]))

        # 并行预算：max_tool_calls=2，一次发 5 个只读调用只执行前 2 个，其余给未执行回执
        exec_calls = []

        def greedy_multi(messages, tools):
            exec_calls.append(len(messages))
            return [
                {"id": f"g{i}", "name": "inspect_files",
                 "arguments": {"operation": "read", "path": str(self.f1)}}
                for i in range(5)
            ], None

        v2 = insp.run_inspection(
            call_llm=lambda m, t: (None, None, "unused"),
            call_llm_multi=greedy_multi, max_parallel_calls=4,
            stage="executor", task="t", indicators=[{"id": "I1", "text": "a", "hardness": "hard"}],
            claim="c", workdir=self.tmp, max_tool_calls=2,
        )
        self.assertIsNotNone(v2["error"])  # 超预算两轮内终止，不死循环
        self.assertLessEqual(len(exec_calls), 4)

    def test_parallel_budget_actually_skips_excess_tool_calls(self):
        rounds = []

        def multi(messages, tools):
            rounds.append(list(messages))
            if len(rounds) == 1:
                return [
                    {"id": f"b{i}", "name": "inspect_files",
                     "arguments": {"operation": "read", "path": str(self.f1)}}
                    for i in range(5)
                ], None
            return [{"id": "fin", "name": "inspect_submit",
                     "arguments": self._submit_args()}], None

        v = insp.run_inspection(
            call_llm=lambda m, t: (None, None, "unused"),
            call_llm_multi=multi, max_parallel_calls=4,
            stage="executor", task="t", indicators=[{"id": "I1", "text": "a", "hardness": "hard"}],
            claim="c", workdir=self.tmp, max_tool_calls=2,
        )
        self.assertTrue(v["pass"])  # 第 2 轮正常提交
        tool_msgs = [m for m in rounds[1] if m.get("role") == "tool"]
        # max_parallel=4，前 4 个参与执行，预算 2 个执行、2 个超预算未执行，第 5 个超单轮并行上限
        self.assertEqual(len(tool_msgs), 5)
        self.assertIn("alpha=111", tool_msgs[0]["content"])
        self.assertIn("alpha=111", tool_msgs[1]["content"])
        self.assertIn("已达上限", tool_msgs[2]["content"])
        self.assertIn("已达上限", tool_msgs[3]["content"])
        self.assertIn("上限", tool_msgs[4]["content"])

    def test_recursive_root_guard_and_limit_50(self):
        root = Path(self.tmp).anchor
        out = insp._tool_inspect_files(
            {"operation": "list", "path": root, "recursive": True}, self.tmp
        )
        self.assertIn("拒绝在盘符/文件系统根目录", out)

        sub = Path(self.tmp) / "many"
        sub.mkdir()
        for i in range(60):
            (sub / f"f{i:03d}.txt").write_text("x", encoding="utf-8")
        lst = insp._tool_inspect_files(
            {"operation": "list", "path": str(sub), "recursive": True}, self.tmp
        )
        self.assertIn("（50+", lst)
        self.assertIn("未列全", lst)

    def test_submit_schema_has_no_target_field(self):
        props = insp.INSPECT_SUBMIT_SCHEMA["function"]["parameters"]["properties"]["items"]["items"]["properties"]
        self.assertNotIn("target", props)
        # 模型偶发仍传 target 时也不报错，上游原文优先回填规则不变
        v = insp.parse_verdict(
            {"pass": True, "summary": "s", "items": [
                {"id": "I1", "hardness": "hard", "verdict": "pass", "evidence": "核到"}
            ]},
            expected=[{"id": "I1", "text": "上游原文指标", "hardness": "hard"}],
        )
        self.assertEqual(v["items"][0]["target"], "上游原文指标")


class ToolHistoryDoubleWriteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tc_dw_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_executor_history_keeps_args_only_in_tool_calls_and_digest_has_path(self):
        ex = _mk_executor("test_no_double_write")
        secret_arg = "UNIQUE_SCRIPT_PATH_987654321.py"
        calls = []

        def fake_request(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return "fileio", {"operation": "batch_read", "file_paths": [secret_arg]}, None
            return "execution_submit", {"result": "已完成"}, None

        ex._request_first_tool_call = fake_request
        ex._verify_tool_call_safety = mock.Mock(return_value=True)
        ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        captured_digest = {}

        real_digest = ex._digest_actions

        def wrap_digest(items):
            d = real_digest(items)
            captured_digest["text"] = d
            return d

        ex._digest_actions = wrap_digest
        fake_skill_resp = {"success": True, "data": "ok content", "error_message": None}
        with mock.patch.object(goal_mod.skill_manager, "execute", return_value=fake_skill_resp), \
                mock.patch.object(ex, "_ai_write"), \
                mock.patch.object(ex, "_ai_recall_for_node", return_value=[]), \
                mock.patch.object(goal_mod, "get_multimodal_capabilities", return_value={"image": False}):
            ok, item = ex._executor_loop(
                cur_task="读文件", indicators=[{"id": "I1", "text": "读到内容", "hardness": "hard"}],
                depth=1, func_tools=[{"type": "function", "function": {"name": "fileio", "parameters": {}}}],
                full_history=[], memory_space=None, stop_signal={},
                stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(ok, item.get("content"))
        second_msgs = calls[1]["messages"]
        asst = [m for m in second_msgs if m.get("role") == "assistant" and m.get("tool_calls")]
        self.assertTrue(asst)
        m = asst[-1]
        self.assertNotIn(secret_arg, m.get("content") or "")
        self.assertNotIn(secret_arg, m.get("summary") or "") if "summary" in m else None
        args_str = m["tool_calls"][0]["function"]["arguments"]
        self.assertIn(secret_arg, args_str)
        # 配对完整
        tool_msgs = [x for x in second_msgs if x.get("role") == "tool"]
        self.assertTrue(any(x.get("tool_call_id") == m["tool_calls"][0]["id"] for x in tool_msgs))
        # action_digest 从 tool_calls 提取定位路径线索
        self.assertIn(secret_arg, captured_digest["text"])

    def test_request_first_tool_call_return_all_preserves_ids_and_skips_queue(self):
        ex = _mk_executor("test_return_all_ids")
        ex._pending_tool_calls = []
        chunk = {
            "type": "tool_calls",
            "data": [
                {"id": "call_real_1", "type": "function",
                 "function": {"name": "inspect_files", "arguments": '{"operation":"info","path":"E:/a"}'}},
                {"id": "call_real_2", "type": "function",
                 "function": {"name": "inspect_files", "arguments": '{"operation":"info","path":"E:/b"}'}},
            ],
        }
        with mock.patch.object(ex, "_llm_request", return_value=iter([chunk])):
            res, args, err = ex._request_first_tool_call(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "inspect_files"}}],
                stream=False, stop_signal={}, stream_callback=lambda *a, **k: False,
                return_all=True,
            )
            self.assertIsNone(err)
            self.assertIsNone(args)
            self.assertEqual([c["id"] for c in res], ["call_real_1", "call_real_2"])
            self.assertEqual(res[1]["arguments"]["path"], "E:/b")
            self.assertEqual(ex._pending_tool_calls, [])


class FreshnessGuidanceDelegationTest(unittest.TestCase):
    """防旧产物充数完全由执行器提示词约束 + 独立检察官凭时间基准与回读证据裁决，无本地正则硬拦截。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tc_fresh_")
        self.old_file = os.path.join(self.tmp, "deliverable.pptx")
        with open(self.old_file, "wb") as f:
            f.write(b"old-bytes")
        past = time.time() - 3600
        os.utime(self.old_file, (past, past))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_executor_does_not_locally_block_old_file_and_delegates_to_inspector(self):
        ex = _mk_executor("test_freshness_delegation")
        t0 = time.time()
        calls = []

        def fake_request(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return "execution_submit", {"result": f"已生成并校验：{self.old_file}"}, None
            os.utime(self.old_file, None)
            return "execution_submit", {"result": f"已按文案实际重写并覆盖：{self.old_file}"}, None

        ex._request_first_tool_call = fake_request
        ex._inspect_submission = mock.Mock(
            side_effect=[
                _hard_fail_verdict(issue="交付物修改时间早于本轮开始且内容与输入不一致"),
                _pass_verdict("已更新且一致"),
            ]
        )
        with mock.patch.object(ex, "_ai_recall_for_node", return_value=[]), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            ok, item = ex._executor_loop(
                cur_task="基于本轮文案生成教学文件",
                indicators=[{"id": "I1", "text": "本轮生成且内容对应输入文案", "hardness": "hard"}],
                depth=1, func_tools=[], full_history=[], memory_space=None,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(ok, item.get("content"))
        # 旧文件提交未被本地拦截，直接送独立检察官裁决；被驳回后执行器收到反馈并实际重写再送检
        self.assertEqual(ex._inspect_submission.call_count, 2)
        ts = ex._inspect_submission.call_args.kwargs.get("task_start_ts")
        self.assertIsNotNone(ts)
        self.assertAlmostEqual(ts, t0, delta=30)
        first_msgs_text = str(calls[0]["messages"])
        self.assertIn("本轮任务开始时间:", first_msgs_text)
        second_msgs_text = str(calls[1]["messages"])
        self.assertIn("独立验收未通过", second_msgs_text)
        self.assertIn("交付物修改时间早于本轮开始", second_msgs_text)

    def test_inspect_submission_passes_general_time_baseline_to_inspector(self):
        ex = _mk_executor("test_freshness_extra_context")
        ex.__dict__.pop("_inspect_submission", None)
        captured = {}

        def fake_run_inspection(**kwargs):
            captured.update(kwargs)
            return _pass_verdict("ok")

        start_ts = time.time() - 60
        with mock.patch.object(goal_mod, "run_inspection", side_effect=fake_run_inspection), \
                mock.patch.object(goal_mod, "get_multimodal_capabilities", return_value={"image": False}):
            ex._inspect_submission(
                stage="executor", task="基于本轮文案生成成果",
                indicators=[{"id": "I1", "text": "本轮产出", "hardness": "hard"}],
                claim="已完成", user_msg="", action_digest="", depth=1, stop_signal={},
                task_start_ts=start_ts,
            )
        extra = captured.get("extra_context") or ""
        self.assertIn("【本节点任务时间基准】", extra)
        self.assertIn("代码/配置/数据/接口", extra)
        self.assertIn("非明确复用或只读检查", extra)


class FlowToolDirectorySchemaTest(unittest.TestCase):
    def test_flow_schemas_use_config_dirs_without_mutating_global(self):
        import copy as _copy
        orig_rm = _copy.deepcopy(goal_mod.TOOL_SCHEMAS["request_media"])
        orig_wd = _copy.deepcopy(goal_mod.TOOL_SCHEMAS["write_document"])
        schemas = goal_mod._build_flow_tool_schemas(["request_media", "write_document"])
        self.assertEqual(len(schemas), 2)
        ws, ro = goal_mod._workspace_dirs_for_prompt()
        rm_desc = schemas[0]["function"]["description"]
        rm_src = rm_desc and schemas[0]["function"]["parameters"]["properties"]["source"]["description"]
        self.assertIn(ws, rm_desc)
        self.assertIn(ws, rm_src)
        self.assertNotIn("（具体路径见系统提示）", rm_desc)
        wd_desc = schemas[1]["function"]["description"]
        dest_d = schemas[1]["function"]["parameters"]["properties"]["dest_path"]["description"]
        self.assertIn(ws, dest_d)
        self.assertNotIn("允许目录内绝对路径", wd_desc)
        self.assertNotIn("D:\\output", wd_desc + rm_desc + dest_d)
        # 全局 TOOL_SCHEMAS 不被污染
        self.assertEqual(goal_mod.TOOL_SCHEMAS["request_media"], orig_rm)
        self.assertEqual(goal_mod.TOOL_SCHEMAS["write_document"], orig_wd)


if __name__ == "__main__":
    unittest.main()
