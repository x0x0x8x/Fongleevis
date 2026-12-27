# -*- coding: utf-8 -*-
"""独立文档持久化管理模块（docstore）

职责边界：
- 接管原 ai_attachment 中的原件字节与解析派生数据；记忆库仅保留句柄 doc_id 与元信息。
- 原件存于不透明 doc_id 的序列化容器（ZIP <doc_id>.docpkg，非 pickle）：
    meta.json              原件元信息 + space_id + sha256 + 状态
    raw                    原始字节（exact 状态）
    derived/manifest.json  结构化索引与 issues
    derived/blocks.json    结构化块（文本/表格/标题/图片占位）
    derived/text.txt       全文提取文本
    derived/fuzzy.txt      一级压缩后的模糊文本（compressed 状态）
    assets/*               图片与内嵌附件字节
- 不自建容量阈值、不自行淘汰：L1 压缩 / L2 丢弃由记忆系统 enforce_attachment_capacity 决策，
  本模块只提供 compress / discard / purge_by_ids 执行接口。
- 所有访问经 space_id 校验，doc_id 为 32 位十六进制 UUID，不暴露任何磁盘路径。
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from . import docpipe
except ImportError:  # 扁平导入（测试脚本把 docstore 目录加入 sys.path）
    import docpipe  # type: ignore

_DOC_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_TMP_ID_RE = re.compile(r"^tmp_[0-9a-f]{32}$")
_SAFE_ENTRY_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_DEFAULT_ROOT: Optional[str] = None
_INSTANCES: Dict[str, "DocStore"] = {}
_INSTANCES_LOCK = threading.Lock()


def default_docstore_root() -> str:
    """默认根目录：与 ai_memory.db 同级的 docstore_data（兼容 E/D/WSL 部署）。"""
    global _DEFAULT_ROOT
    if _DEFAULT_ROOT:
        return _DEFAULT_ROOT
    configured = ""
    try:
        from ..agent_config import get_config, resolve_platform_path
        configured = str(get_config("agent.memory.docstore_dir", "") or "")
        if configured:
            configured = resolve_platform_path(configured)
    except Exception:
        pass
    if configured:
        _DEFAULT_ROOT = os.path.abspath(configured)
        return _DEFAULT_ROOT
    try:
        from ..memory_manager_src import ai_memory
        db_dir = os.path.dirname(os.path.abspath(ai_memory.DEFAULT_AI_DB_PATH))
    except Exception:
        db_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _DEFAULT_ROOT = os.path.join(db_dir, "docstore_data")
    return _DEFAULT_ROOT


def get_docstore(root: Optional[str] = None) -> "DocStore":
    """按根目录取 DocStore 单例（测试可传独立临时目录）。"""
    path = os.path.abspath(root or default_docstore_root())
    with _INSTANCES_LOCK:
        store = _INSTANCES.get(path)
        if store is None:
            store = DocStore(path)
            _INSTANCES[path] = store
        return store


def get_docstore_for_db(db_path: Optional[str] = None) -> "DocStore":
    """按记忆库路径定位同级 docstore_data（与 E/D/WSL 多部署路径一致）。"""
    global _DEFAULT_ROOT
    if _DEFAULT_ROOT:
        return get_docstore()
    try:
        from ..agent_config import get_config
        configured = str(get_config("agent.memory.docstore_dir", "") or "")
    except Exception:
        configured = ""
    if configured:
        return get_docstore()
    base = os.path.dirname(os.path.abspath(db_path or default_docstore_root()))
    root = os.path.join(base, "docstore_data")
    return get_docstore(root)




class DocStore:
    """基于 ZIP 容器的文档原件与派生数据管理。"""

    STATE_EXACT = "exact"
    STATE_COMPRESSED = "compressed"

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 路径与容器读写
    # ------------------------------------------------------------------
    def _space_dir(self, space_id: str) -> Path:
        sid = str(space_id or "").strip()
        if not sid:
            raise ValueError("space_id 不能为空")
        digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:24]
        return Path(self.root) / digest

    def _container_path(self, doc_id: str, space_id: str, create: bool = False) -> Path:
        did = str(doc_id or "").strip().lower()
        if not _DOC_ID_RE.match(did):
            raise ValueError("doc_id 格式无效")
        d = self._space_dir(space_id)
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d / f"{did}.docpkg"

    @staticmethod
    def _read_entries(path: Path) -> Optional[Dict[str, bytes]]:
        """安全读取 ZIP 容器全部条目；非法条目名/损坏直接返回 None。"""
        if not path.is_file():
            return None
        try:
            with zipfile.ZipFile(path, "r") as zf:
                out: Dict[str, bytes] = {}
                for info in zf.infolist():
                    name = info.filename
                    if name.endswith("/"):
                        continue
                    if not _SAFE_ENTRY_RE.match(name) or ".." in name.split("/"):
                        return None
                    out[name] = zf.read(name)
                return out
        except (zipfile.BadZipFile, OSError, RuntimeError):
            return None

    @staticmethod
    def _write_container(path: Path, entries: Dict[str, bytes]) -> None:
        """原子写 ZIP 容器，避免并发/崩溃产生半截文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".docpkg_", suffix=".tmp", dir=str(path.parent))
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for name in sorted(entries):
                    if not _SAFE_ENTRY_RE.match(name) or ".." in name.split("/"):
                        raise ValueError(f"unsafe container entry: {name}")
                    zf.writestr(name, entries[name])
            os.replace(tmp, path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _load(self, doc_id: str, space_id: str) -> Optional[Tuple[Path, Dict[str, bytes], Dict[str, Any]]]:
        path = self._container_path(doc_id, space_id)
        entries = self._read_entries(path)
        if entries is None or "meta.json" not in entries:
            return None
        try:
            meta = json.loads(entries["meta.json"].decode("utf-8"))
        except Exception:
            return None
        if str(meta.get("space_id") or "") != str(space_id):
            return None
        return path, entries, meta

    @staticmethod
    def _json_bytes(obj: Any) -> bytes:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def _pack_entries(raw: bytes, info: Dict[str, Any], udoc: Dict[str, Any],
                      assets: List[Any]) -> Dict[str, bytes]:
        entries: Dict[str, bytes] = {
            "meta.json": DocStore._json_bytes(info),
            "raw": raw,
            "derived/blocks.json": DocStore._json_bytes(udoc["blocks"]),
            "derived/manifest.json": DocStore._json_bytes(docpipe.manifest(udoc)),
            "derived/text.txt": docpipe.render_blocks(udoc["blocks"]).encode("utf-8"),
        }
        for rel, _part, data in assets:
            if not rel.startswith("assets/") or not _SAFE_ENTRY_RE.match(rel):
                continue
            entries[rel] = data
        return entries

    # ------------------------------------------------------------------
    # 写入与读取
    # ------------------------------------------------------------------
    def put(
        self,
        raw: bytes,
        meta: Dict[str, Any],
        space_id: Optional[str] = None,
    ) -> str:
        """写入原件与派生数据，返回不透明 doc_id。

        meta 必填 name；可选 mime / ext / source / extra。
        """
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            raise ValueError("raw 必须是非空字节串")
        raw = bytes(raw)
        if len(raw) > docpipe.MAX_DOC_BYTES:
            raise ValueError(f"文档超过大小上限（{docpipe.MAX_DOC_BYTES} 字节）")
        meta = dict(meta or {})
        sid = str(space_id or meta.get("space_id") or "").strip()
        if not sid:
            raise ValueError("space_id 不能为空")
        name = docpipe.sanitize_export_name(str(meta.get("name") or ""), "document")
        ext = Path(name).suffix.lower()
        mime = str(meta.get("mime") or "").strip()
        udoc, assets = docpipe.load_document_bytes(raw, name)

        doc_id = uuid.uuid4().hex
        now = time.time()
        info = {
            "doc_id": doc_id,
            "space_id": sid,
            "name": name,
            "mime": mime,
            "ext": ext,
            "whitelist_tier": docpipe.classify_extension(ext),
            "size_bytes": len(raw),
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "created_at": now,
            "state": self.STATE_EXACT,
            "source": str(meta.get("source") or ""),
        }
        if meta.get("extra"):
            info["extra"] = meta["extra"]

        entries = self._pack_entries(raw, info, udoc, assets)
        path = self._container_path(doc_id, sid, create=True)
        with self._lock:
            self._write_container(path, entries)
        return doc_id

    def get_meta(self, doc_id: str, space_id: str) -> Optional[Dict[str, Any]]:
        loaded = self._load(doc_id, space_id)
        return loaded[2] if loaded else None

    def get_raw(self, doc_id: str, space_id: str) -> Optional[bytes]:
        """获取原件字节；一级压缩后原件已被模糊版替换则返回 None。"""
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return None
        return loaded[1].get("raw")

    def get_text(
        self,
        doc_id: str,
        space_id: str,
        max_chars: Optional[int] = None,
    ) -> Optional[str]:
        """获取提取文本（exact=全文；compressed=模糊文本）。"""
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return None
        _, entries, meta = loaded
        key = "derived/fuzzy.txt" if meta.get("state") == self.STATE_COMPRESSED else "derived/text.txt"
        blob = entries.get(key)
        if blob is None:
            return None
        text = blob.decode("utf-8", errors="replace")
        if max_chars is not None and max_chars >= 0 and len(text) > max_chars:
            return text[:max_chars]
        return text

    def get_manifest(self, doc_id: str, space_id: str) -> Optional[Dict[str, Any]]:
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return None
        blob = loaded[1].get("derived/manifest.json")
        if blob is None:
            return None
        try:
            return json.loads(blob.decode("utf-8"))
        except Exception:
            return None

    def read_blocks(
        self,
        doc_id: str,
        space_id: str,
        block_ids: Optional[List[str]] = None,
        page: Optional[int] = None,
        block_type: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """按条件读取结构化块；exact 状态可用，compressed 状态块已被释放返回 None。"""
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return None
        _, entries, meta = loaded
        blob = entries.get("derived/blocks.json")
        if blob is None:
            return None
        try:
            blocks = json.loads(blob.decode("utf-8"))
        except Exception:
            return None
        wanted = set(block_ids) if block_ids else None
        return [
            b for b in blocks
            if (wanted is None or b.get("block_id") in wanted)
            and (page is None or b.get("page") == page)
            and (block_type is None or b.get("block_type") == block_type)
        ]

    def export_assets(self, doc_id: str, space_id: str, outdir: str | Path) -> List[Path]:
        """把容器内图片/内嵌附件导出到 outdir，返回写出路径。"""
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return []
        _, entries, _ = loaded
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        written: List[Path] = []
        for name, data in entries.items():
            if not name.startswith("assets/"):
                continue
            safe = docpipe.sanitize_export_name(name.split("/", 1)[1], "asset")
            dst = out / safe
            dst.write_bytes(data)
            written.append(dst)
        return written

    # ------------------------------------------------------------------
    # 写 / 编辑 / 导出（原件与派生保持一致；不透明 doc_id 不变）
    # ------------------------------------------------------------------
    _RAW_REWRITE_EXTS = frozenset({".csv", ".json", ".yaml", ".yml"}) | docpipe.PLAIN_TEXT_EXTENSIONS

    def write_text(
        self,
        name: str,
        text: str,
        space_id: str,
        mime: Optional[str] = None,
        source: str = "llm",
        encoding: str = "utf-8",
    ) -> str:
        """新建文本/结构化文本文档并解析派生，返回不透明 doc_id。"""
        if not isinstance(text, str) or not text:
            raise ValueError("text 必须是非空字符串")
        try:
            raw = text.encode(encoding or "utf-8")
        except (LookupError, UnicodeEncodeError) as e:
            raise ValueError(f"文本编码失败: {e}") from e
        return self.put(
            raw,
            {"name": name, "mime": mime or "text/plain", "source": source},
            space_id=space_id,
        )

    def edit_document(
        self,
        doc_id: str,
        space_id: str,
        edits: Optional[Dict[str, str]] = None,
        full_text: Optional[str] = None,
        expected_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按 block_id 或全量文本编辑文档；保持 doc_id 与记忆生命周期不变。

        - 文本/CSV/JSON/YAML 类：重建原件字节并重新解析派生（mode="raw_rewrite"），
          编码沿用原件识别结果；
        - PDF/DOCX/XLSX/PPTX 等二进制结构化文档：原件字节不破坏，写入容器内
          derived/edits.json 覆盖层并同步 blocks/text（mode="overlay"）。
        """
        if (edits is None) == (full_text is None):
            return {"ok": False, "error": "edits 与 full_text 必须且只能提供其一"}
        if edits is not None and not isinstance(edits, dict):
            return {"ok": False, "error": "edits 必须是 {block_id: new_content} 字典"}
        if full_text is not None and not isinstance(full_text, str):
            return {"ok": False, "error": "full_text 必须是字符串"}
        if not isinstance(space_id, str) or not space_id.strip():
            return {"ok": False, "error": "space_id 不能为空"}

        with self._lock:
            loaded = self._load(doc_id, space_id)
            if loaded is None:
                return {"ok": False, "error": "doc_id 不存在或 space_id 不匹配"}
            path, entries, meta = loaded
            if meta.get("state") == self.STATE_COMPRESSED:
                return {"ok": False, "error": "文档已一级压缩，原件与块已释放，不可编辑"}
            if expected_sha256 and meta.get("raw_sha256") != expected_sha256:
                return {"ok": False, "error": "原件校验和不匹配（已被其他操作修改）"}
            raw = entries.get("raw")
            if raw is None:
                return {"ok": False, "error": "容器缺少原件字节"}
            try:
                blocks = json.loads(entries["derived/blocks.json"].decode("utf-8"))
                if not isinstance(blocks, list):
                    raise ValueError("blocks not a list")
            except Exception:
                return {"ok": False, "error": "派生块损坏，无法编辑"}

            new_blocks = json.loads(json.dumps(blocks, ensure_ascii=False))
            by_id = {b.get("block_id"): b for b in new_blocks}
            if edits is not None:
                unknown = [str(k) for k in edits if k not in by_id]
                if unknown:
                    return {"ok": False, "error": f"未知 block_id: {unknown[:5]}"}
                for bid, val in edits.items():
                    by_id[bid]["content"] = str(val)
            else:
                if len(new_blocks) != 1:
                    return {"ok": False, "error": "多块结构化文档请用 edits 指定 block_id"}
                new_blocks[0]["content"] = full_text

            name = str(meta.get("name") or "document")
            ext = Path(name).suffix.lower()
            new_entries = dict(entries)
            new_meta = dict(meta)

            if ext in self._RAW_REWRITE_EXTS:
                if full_text is not None:
                    body = full_text
                elif len(new_blocks) == 1:
                    body = new_blocks[0]["content"]
                else:
                    return {"ok": False, "error": "文本类原件仅支持单块编辑或 full_text 全量替换"}
                _old_text, enc = docpipe.decode_bytes(raw)
                # decode_bytes 的 utf-8-sig 只表示"能解码带 BOM 的 UTF-8"；
                # 写回时按原件是否真的带 BOM 决定，避免给无 BOM 文件平白加 BOM。
                if enc == "utf-8-replace":
                    enc = "utf-8"
                elif enc == "utf-8-sig" and not raw.startswith(b"\xef\xbb\xbf"):
                    enc = "utf-8"
                new_raw = body.encode(enc)
                if len(new_raw) > docpipe.MAX_DOC_BYTES:
                    return {"ok": False, "error": f"编辑后超过大小上限（{docpipe.MAX_DOC_BYTES} 字节）"}
                udoc, assets = docpipe.load_document_bytes(new_raw, name)
                new_entries = {
                    "meta.json": b"",
                    "raw": new_raw,
                    "derived/blocks.json": self._json_bytes(udoc["blocks"]),
                    "derived/manifest.json": self._json_bytes(docpipe.manifest(udoc)),
                    "derived/text.txt": docpipe.render_blocks(udoc["blocks"]).encode("utf-8"),
                }
                for rel, _part, data in assets:
                    if not rel.startswith("assets/") or not _SAFE_ENTRY_RE.match(rel):
                        continue
                    new_entries[rel] = data
                new_meta["size_bytes"] = len(new_raw)
                new_meta["raw_sha256"] = hashlib.sha256(new_raw).hexdigest()
                new_meta["updated_at"] = time.time()
                new_meta["whitelist_tier"] = docpipe.classify_extension(ext)
                mode = "raw_rewrite"
                final_blocks = udoc["blocks"]
            else:
                # 二进制结构化文档：覆盖层不破坏原件，派生文本/块同步生效
                overlay: Dict[str, str] = {}
                if "derived/edits.json" in entries:
                    try:
                        old = json.loads(entries["derived/edits.json"].decode("utf-8"))
                        if isinstance(old, dict):
                            overlay = {str(k): str(v) for k, v in old.items()}
                    except Exception:
                        pass
                if edits is not None:
                    overlay.update({str(k): str(v) for k, v in edits.items()})
                elif len(blocks) == 1:
                    overlay[str(blocks[0]["block_id"])] = full_text
                new_entries["derived/edits.json"] = self._json_bytes(overlay)
                new_entries["derived/blocks.json"] = self._json_bytes(new_blocks)
                new_entries["derived/text.txt"] = docpipe.render_blocks(new_blocks).encode("utf-8")
                new_meta["updated_at"] = time.time()
                mode = "overlay"
                final_blocks = new_blocks

            new_entries["meta.json"] = self._json_bytes(new_meta)
            self._write_container(path, new_entries)
            return {
                "ok": True,
                "doc_id": doc_id,
                "mode": mode,
                "size_bytes": int(new_meta.get("size_bytes") or 0),
                "raw_sha256": new_meta.get("raw_sha256"),
                "block_count": len(final_blocks),
                "note": (
                    "原件已重写并重建派生"
                    if mode == "raw_rewrite"
                    else "二进制原件未改写，改动以容器内覆盖层生效（get_text/read_blocks 可见，get_raw 仍为原件）"
                ),
            }

    def export_raw(self, doc_id: str, space_id: str, dest_path: str | Path) -> Optional[str]:
        """把原件导出到指定文件路径（访问范围由调用方校验）；不存在返回 None。"""
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return None
        raw = loaded[1].get("raw")
        if raw is None:
            return None
        dst = Path(dest_path).expanduser()
        if not dst.is_absolute():
            raise ValueError("export_raw 目标必须是绝对路径")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        return str(dst)

    # ------------------------------------------------------------------
    # 容量执行接口（决策归记忆系统）
    # ------------------------------------------------------------------
    def compress(self, doc_id: str, space_id: str, fuzzy_text: str) -> bool:
        """一级压缩执行：释放原件/资产/块，仅保留模糊文本与元信息。"""
        with self._lock:
            loaded = self._load(doc_id, space_id)
            if loaded is None:
                return False
            path, entries, meta = loaded
            if meta.get("state") == self.STATE_COMPRESSED:
                return False
            text = str(fuzzy_text or "").strip()
            if not text:
                return False
            kept = {k: v for k, v in entries.items() if k == "meta.json"}
            kept["derived/fuzzy.txt"] = text.encode("utf-8")
            meta["state"] = self.STATE_COMPRESSED
            meta["compressed"] = 1
            meta["size_bytes"] = len(text.encode("utf-8"))
            meta["fuzzy_chars"] = len(text)
            kept["meta.json"] = self._json_bytes(meta)
            self._write_container(path, kept)
            return True

    def replace_with_fuzzy(
        self,
        doc_id: str,
        space_id: str,
        fuzzy_bytes: bytes,
        mime: Optional[str] = None,
        fuzzy_text: Optional[str] = None,
    ) -> bool:
        """一级压缩：用模糊字节（如降分辨率 JPEG）替换容器原件，释放资产与块。"""
        with self._lock:
            loaded = self._load(doc_id, space_id)
            if loaded is None:
                return False
            path, entries, meta = loaded
            if meta.get("state") == self.STATE_COMPRESSED:
                return False
            kept = {"meta.json": entries["meta.json"]}
            if fuzzy_bytes:
                kept["derived/fuzzy.bin"] = bytes(fuzzy_bytes)
            if fuzzy_text:
                kept["derived/fuzzy.txt"] = str(fuzzy_text).encode("utf-8")
            meta["state"] = self.STATE_COMPRESSED
            meta["compressed"] = 1
            meta["size_bytes"] = len(fuzzy_bytes or b"")
            if mime:
                meta["fuzzy_mime"] = mime
            kept["meta.json"] = self._json_bytes(meta)
            self._write_container(path, kept)
            return True

    def get_fuzzy(self, doc_id: str, space_id: str) -> Optional[bytes]:
        """一级压缩后的模糊字节（压缩图片）。"""
        loaded = self._load(doc_id, space_id)
        if loaded is None:
            return None
        return loaded[1].get("derived/fuzzy.bin")

    def discard(self, doc_id: str, space_id: str) -> bool:
        """丢弃单个文档容器。"""
        with self._lock:
            path = self._container_path(doc_id, space_id)
            if not path.is_file():
                return False
            path.unlink()
            return True

    def purge_by_ids(self, doc_ids: List[Any], space_id: Optional[str] = None) -> int:
        """按 doc_id 批量清理容器；space_id 给定时做空间校验。"""
        removed = 0
        cleaned_dirs: set[Path] = set()
        with self._lock:
            for raw_id in doc_ids or []:
                did = str(raw_id or "").strip().lower()
                if not _DOC_ID_RE.match(did):
                    continue
                try:
                    if space_id is not None:
                        path = self._container_path(did, space_id)
                    else:
                        matches = list(Path(self.root).glob("*/" + did + ".docpkg"))
                        if not matches:
                            continue
                        path = matches[0]
                    if path.is_file():
                        path.unlink()
                        removed += 1
                        cleaned_dirs.add(path.parent)
                except (ValueError, OSError):
                    continue
            for d in cleaned_dirs:
                try:
                    if not any(d.iterdir()):
                        d.rmdir()
                except OSError:
                    pass
        return removed

    def usage(self, space_id: str) -> Dict[str, int]:
        """统计指定 space 下容器数量与元数据 size_bytes 之和。"""
        d = self._space_dir(space_id)
        count = 0
        total = 0
        if d.is_dir():
            for path in d.glob("*.docpkg"):
                loaded = self._load(path.stem, space_id)
                if loaded is None:
                    continue
                count += 1
                total += int(loaded[2].get("size_bytes") or 0)
        return {"count": count, "bytes": total}

    def purge_space(self, space_id: str) -> int:
        """整空间清理（记忆库清空/替换时调用）。"""
        d = self._space_dir(space_id)
        if not d.is_dir():
            return 0
        with self._lock:
            files = list(d.glob("*.docpkg"))
            for p in files:
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
        return len(files)

    # ------------------------------------------------------------------
    # 临时文件区（不进 ai_attachment / 不写记忆；TTL + 轮末自动清理）
    # ------------------------------------------------------------------
    DEFAULT_TEMP_TTL = 1800

    @staticmethod
    def _temp_ttl(ttl_seconds: Optional[int] = None) -> int:
        if ttl_seconds is not None:
            try:
                return max(1, int(ttl_seconds))
            except (TypeError, ValueError):
                pass
        try:
            from ..agent_config import get_config
            v = int(get_config("agent.docstore.temp_ttl_seconds") or 0)
            if v > 0:
                return v
        except Exception:
            pass
        return DocStore.DEFAULT_TEMP_TTL

    def _tmp_dir(self, space_id: str) -> Path:
        return self._space_dir(space_id) / "_tmp"

    def _tmp_path(self, tmp_id: str, space_id: str) -> Path:
        tid = str(tmp_id or "").strip().lower()
        if not _TMP_ID_RE.match(tid):
            raise ValueError("tmp_id 格式无效")
        return self._tmp_dir(space_id) / f"{tid}.docpkg"

    def put_temp(
        self,
        name: str,
        data: Any,
        space_id: str,
        mime: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        encoding: str = "utf-8",
    ) -> str:
        """写入临时文件（文本或字节），返回 tmp_<hex>。

        - 存放于本空间 `_tmp/` 子目录，**不写 ai_attachment、不参与记忆容量统计**；
        - 到期由 sweep_temp 清理；编排器每轮结束也会清理本轮创建的临时文件。
        """
        sid = str(space_id or "").strip()
        if not sid:
            raise ValueError("space_id 不能为空")
        if isinstance(data, str):
            raw = data.encode(encoding or "utf-8")
            text_mode = True
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
            text_mode = False
        else:
            raise ValueError("data 必须是 str 或 bytes")
        if not raw:
            raise ValueError("临时文件内容为空")
        if len(raw) > docpipe.MAX_DOC_BYTES:
            raise ValueError(f"临时文件超过大小上限（{docpipe.MAX_DOC_BYTES} 字节）")
        safe_name = docpipe.sanitize_export_name(str(name or ""), "temp.txt")
        if not Path(safe_name).suffix:
            safe_name += ".txt" if text_mode else ".bin"
        m = str(mime or "").strip() or (
            mimetypes.guess_type(safe_name)[0]
            or ("text/plain" if text_mode else "application/octet-stream")
        )
        udoc, assets = docpipe.load_document_bytes(raw, safe_name)
        tmp_id = "tmp_" + uuid.uuid4().hex
        now = time.time()
        ttl = self._temp_ttl(ttl_seconds)
        info: Dict[str, Any] = {
            "tmp_id": tmp_id,
            "space_id": sid,
            "name": safe_name,
            "mime": m,
            "ext": Path(safe_name).suffix.lower(),
            "size_bytes": len(raw),
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "created_at": now,
            "expires_at": now + ttl,
            "temp": True,
        }
        entries = self._pack_entries(raw, info, udoc, assets)
        path = self._tmp_path(tmp_id, sid)
        with self._lock:
            self._write_container(path, entries)
            # 顺带清理该空间到期临时文件，避免异常退出累积
            self._sweep_temp_dir(self._tmp_dir(sid), now)
        return tmp_id

    @staticmethod
    def _read_tmp_meta(path: Path) -> Optional[Dict[str, Any]]:
        try:
            with zipfile.ZipFile(path) as zf:
                return json.loads(zf.read("meta.json").decode("utf-8"))
        except Exception:
            return None

    def _load_temp(
        self, tmp_id: str, space_id: str, now: Optional[float] = None
    ) -> Optional[Tuple[Path, Dict[str, bytes], Dict[str, Any]]]:
        try:
            path = self._tmp_path(tmp_id, space_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        entries = self._read_entries(path)
        if entries is None or "meta.json" not in entries:
            return None
        try:
            meta = json.loads(entries["meta.json"].decode("utf-8"))
        except Exception:
            return None
        if str(meta.get("space_id") or "") != str(space_id) or not meta.get("temp"):
            return None
        ts = time.time() if now is None else float(now)
        if float(meta.get("expires_at") or 0) <= ts:
            try:
                path.unlink()
            except OSError:
                pass
            return None
        return path, entries, meta

    def get_temp(self, tmp_id: str, space_id: str) -> Optional[Dict[str, Any]]:
        """读取临时文件元信息与内容；不存在/过期(已删)/空间不符返回 None。"""
        loaded = self._load_temp(tmp_id, space_id)
        if loaded is None:
            return None
        _, entries, meta = loaded
        out = dict(meta)
        out["raw"] = entries.get("raw")
        blob = entries.get("derived/text.txt")
        out["text"] = blob.decode("utf-8", errors="replace") if blob is not None else None
        return out

    def export_temp(self, tmp_id: str, space_id: str, dest_path: str | Path) -> Optional[str]:
        """把临时文件原件导出到目标绝对路径（范围由调用方校验）；不存在/过期返回 None。"""
        loaded = self._load_temp(tmp_id, space_id)
        if loaded is None:
            return None
        raw = loaded[1].get("raw")
        if raw is None:
            return None
        dst = Path(dest_path).expanduser()
        if not dst.is_absolute():
            raise ValueError("export_temp 目标必须是绝对路径")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        return str(dst)

    def discard_temp(self, tmp_id: str, space_id: str) -> bool:
        """删除单个临时文件容器。"""
        with self._lock:
            try:
                path = self._tmp_path(tmp_id, space_id)
            except ValueError:
                return False
            if not path.is_file():
                return False
            try:
                path.unlink()
            except OSError:
                return False
            try:
                if not any(path.parent.iterdir()):
                    path.parent.rmdir()
            except OSError:
                pass
            return True

    def discard_temps(self, tmp_ids: List[Any], space_id: str) -> int:
        """批量删除临时文件（用于编排轮次结束清理）。"""
        removed = 0
        for tid in tmp_ids or []:
            try:
                if self.discard_temp(str(tid), space_id):
                    removed += 1
            except Exception:
                continue
        return removed

    def promote_temp(self, tmp_id: str, space_id: str, source: str = "llm") -> Optional[str]:
        """把临时文件提升为正式文档（长期托管，受记忆容量/生命周期管理），返回新 doc_id。"""
        info = self.get_temp(tmp_id, space_id)
        if not info or not info.get("raw"):
            return None
        doc_id = self.put(
            info["raw"],
            {
                "name": info.get("name") or "document",
                "mime": info.get("mime") or "",
                "source": source,
            },
            space_id=space_id,
        )
        self.discard_temp(tmp_id, space_id)
        return doc_id

    def _sweep_temp_dir(self, d: Path, ts: float) -> int:
        removed = 0
        if not d.is_dir():
            return 0
        for path in list(d.glob("*.docpkg")):
            meta = self._read_tmp_meta(path)
            expired = meta is None or float(meta.get("expires_at") or 0) <= ts
            if not expired:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
        return removed

    def sweep_temp(self, space_id: Optional[str] = None, now: Optional[float] = None) -> int:
        """清理过期临时文件（space_id 为空则扫描全部空间）；返回删除数量。"""
        ts = time.time() if now is None else float(now)
        base = Path(self.root)
        with self._lock:
            if space_id is not None:
                try:
                    dirs = [self._tmp_dir(str(space_id))]
                except ValueError:
                    return 0
            else:
                dirs = [p for p in base.glob("*/_tmp") if p.is_dir()]
            removed = 0
            for d in dirs:
                removed += self._sweep_temp_dir(d, ts)
        return removed
