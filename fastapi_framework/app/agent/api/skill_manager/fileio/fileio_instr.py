import os
import re
import json
from typing import List, Dict, Optional, Any
from .common import BaseSkill, SkillResult
from .fileio import FileIO


# 行号与内容的分隔符（"行号|内容"）
LINE_NUM_SEP = "|"
# 行首 "数字|" 前缀，用于写回时剥离
_LINE_PREFIX_RE = re.compile(r"^\d+\|", re.MULTILINE)


class FileIOSkill(BaseSkill):
    name = "fileio"
    operations_desc = """
文件IO工具（优先用于文件读写/行编辑/列目录）。所有路径用绝对路径，行号从 1 开始。
【返回格式】读取类（batch_read / batch_read_lines）每行返回 "行号|内容"（如 47|code），行号为真实行号。写回参数（new_content/content/files 的值）不要带 "行号|" 前缀（工具也会自动剥离）。
【编码规则】默认不传 encoding，工具按 UTF-8→UTF-8 BOM→GB18030 自动识别并沿用写回；仅当正文明显乱码时才传 encoding（如 gbk/gb18030/utf-8）重读。__encoding_notice__ 只是初判提示，正文可读就直接用，勿换编码。
- 返回 unparseable=true / skip_file=true：该单文件不可解析，跳过它继续其余任务（不换编码重试、不绕过、不停下问用户）；仅当它无法绕开时在最终答复说明。
- 错误码 -9（编码无法确定/needs_user_input=true）：所有候选编码均无法解码，立即停止当前任务、不换编码重试或绕过，直接向用户询问真实编码。
- 批量读取部分失败见 __read_errors__；全部失败判失败，不要把空结果当文件内容分析。
【支持操作与参数形状】
- batch_read: file_paths=["path1",...] 读全文（大文件/长参数易截断，优先用 batch_read_lines）
- batch_read_lines: read_lines_files=[{"file_path":路径,"start":行号,"end":行号}] 推荐用于指定行范围
- batch_write: files={"路径":"内容"}；batch_append: append_files={"路径":"追加内容"}
- batch_replace_lines: replace_lines_files=[{"file_path":路径,"start":起行,"end":止行,"new_content":新内容}]（同一文件可出现多次）
- batch_delete_lines: delete_lines_files=[{"file_path":路径,"start":起行,"end":止行}]
- batch_insert_lines: insert_lines_files=[{"file_path":路径,"before_line":行号,"content":内容}]（插到该行之前，同文件可多位置）
- batch_get_file_info / batch_exists / batch_create_snapshot: file_paths=[...]
- batch_get_file_hash: hash_files={"路径":"md5"}
- list: file_path, pattern(默认"*",支持逗号分隔如"*.c,*.h"), include_hidden：自适应字符预算树形摘要（每行相对完整路径可直接下钻，含大小/子项数；隐藏项标 [hidden]）。full=true 才是全量；full=false 或带"【非全量结果】"/notice 表示未列全，不可断言文件不存在，请按 hint 下钻更具体的 file_path 或缩小 pattern，禁止用 shell 递归列目录。旧参数 recursive 不控制深度。
- exists / mkdir: file_path
【硬规则】所有 *_files 参数都是数组，1 项也必须写成 [{"before_line":39,"content":"..."}] 形式；超时返回 -4（附建议），按建议缩小范围/分批处理，勿原样重试。
"""

    def __init__(self):
        self.fileio = None
        self.base_dir = None
        self.encoding = "utf-8"
        # 编码切换计数：记录每个文件被显式指定编码的历史（会话内累计）。
        # 同一文件切换编码超过阈值仍读不通 → 返回单文件不可解析定性提示，指导跳过该文件继续任务。
        self._encoding_switch_history: Dict[str, List[str]] = {}

    def init(self, **kwargs) -> None:
        """初始化文件IO Skill"""
        self.base_dir = kwargs.get("base_dir", os.getcwd())
        self.encoding = kwargs.get("encoding", "utf-8")

        # 转为绝对路径
        self.base_dir = os.path.abspath(self.base_dir)

        self.fileio = FileIO(
            base_dir=self.base_dir,
            encoding=self.encoding
        )

        print(f"[FileIOSkill] 初始化完成, base_dir={self.base_dir}, encoding={self.encoding}")

    # ============================================================
    # 返回值类型适配（SkillResult.data: Optional[str]）
    # ============================================================
    def _serialize_data(self, data: Any) -> Optional[str]:
        """
        把任意形态的 data 适配为 SkillResult 要求的 str|None：
        - None   → None
        - str    → 原样
        - 其他   → json.dumps 成字符串
        """
        if data is None:
            return None
        if isinstance(data, str):
            return data
        try:
            return json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(data)

    # ============================================================
    # 行号相关工具
    # ============================================================
    def _add_line_numbers(self, text: str, start_line: int = 1) -> str:
        """给每行加 '行号|' 前缀，start_line 指定第一行的真实行号"""
        if text is None or text == "":
            return text
        lines = text.split("\n")
        return "\n".join(f"{start_line + i}{LINE_NUM_SEP}{line}" for i, line in enumerate(lines))

    def _encoding_notice(self, paths) -> Optional[str]:
        """从底层识别缓存生成「编码自动识别」提示；调用方无需传 encoding。"""
        if not self.fileio or not hasattr(self.fileio, "_detected_encodings"):
            return None
        cache = self.fileio._detected_encodings
        notes = []
        for path in paths:
            entry = cache.get(path)
            if entry is None:
                try:
                    entry = cache.get(self.fileio._resolve_path(path))
                except Exception:
                    entry = None
            if not entry:
                continue
            if entry.get("ambiguous"):
                cands = "/".join(entry.get("candidates") or [entry["encoding"]])
                reason = entry.get("reason") or "编码存疑"
                notes.append(
                    f"{path}: 编码存疑，已按常用顺序初判为 {entry['encoding']}"
                    f"（候选 {cands}；{reason}）。"
                    f"若正文可读（非乱码）请直接使用，无需任何操作；"
                    f"若显示为乱码，可传 encoding 参数指定其他编码重试。"
                )
            elif entry.get("fallback_from"):
                notes.append(
                    f"{path}: 自动识别为 {entry['encoding']}"
                    f"（默认 {entry['fallback_from']} 解码失败）"
                )
        if not notes:
            return None
        return "编码自动识别提示:\n" + "\n".join(notes)

    def _format_read_errors(self, failed, errors) -> str:
        """把批量读取的 failed/errors 拼成可直接反馈给模型的诊断文本。"""
        details = []
        for idx, err in enumerate(errors or []):
            path = failed[idx] if idx < len(failed) else "未知文件"
            details.append(f"{path}: {err}")
        if not details:
            details = [str(p) for p in (failed or [])]
        return "读取失败（请勿把空结果当作文件内容继续分析）:\n" + "\n".join(details)

    @staticmethod
    def _abstain_from_batch(data) -> Optional[str]:
        """从批量读取结果中识别编码弃权软信号，返回可直接反馈模型的文本。

        底层 batch_read_lines/batch_read_files 会把单文件的 -9 错误原文写入
        errors 列表；此处把它提升为整体停止信号，避免只当作普通读取失败。
        """
        if not isinstance(data, dict):
            return None
        errors = data.get("errors") or []
        if not isinstance(errors, list):
            return None
        for err in errors:
            text = str(err)
            if "编码无法确定" in text and "已弃权" in text:
                return text
        return None

    def _flatten_read_lines(self, data) -> dict:
        """
        把 batch_read_lines 的返回结构压成 {path: "行号|内容\\n行号|内容"}。
        兼容两种可能的底层结构：
          {path: {"lines": [{"line_number": n, "content": c}, ...]}}
          {"results": {path: {...}}, "failed": [...], "errors": [...]}

        底层 failed/errors 必须原样透出，不能只取 results 后静默变成 {}。
        """
        if not isinstance(data, dict):
            return data
        results = data.get("results", data) if isinstance(data.get("results"), dict) else data
        if not isinstance(results, dict):
            return data

        out = {}
        for path, item in results.items():
            if isinstance(item, dict) and "lines" in item and isinstance(item["lines"], list):
                out[path] = "\n".join(
                    f"{ln.get('line_number')}{LINE_NUM_SEP}{ln.get('content', '')}"
                    for ln in item["lines"]
                )
            elif isinstance(item, str):
                out[path] = item
            else:
                out[path] = item

        failed = data.get("failed") or []
        errors = data.get("errors") or []
        if failed or errors:
            out["__read_errors__"] = self._format_read_errors(failed, errors)
        notice = self._encoding_notice(results.keys())
        if notice:
            out["__encoding_notice__"] = notice
        return out

    def _unwrap_batch_read(self, data):
        """
        解开 batch_read_files 的包装结构 {results, success, failed, errors, total}，
        返回 ({path: "行号|内容"}, 是否全部失败)。
        """
        if not isinstance(data, dict):
            return data, False
        results = data.get("results")
        if not isinstance(results, dict):
            results = data
        out = {p: self._add_line_numbers(c, 1) if isinstance(c, str) else c
               for p, c in results.items()}
        failed = data.get("failed") or []
        errors = data.get("errors") or []
        if failed or errors:
            out["__read_errors__"] = self._format_read_errors(failed, errors)
        notice = self._encoding_notice(results.keys())
        if notice:
            out["__encoding_notice__"] = notice
        return out, bool(failed or errors) and not bool(results)

    def _strip_line_prefix(self, text: str) -> str:
        """剥离行首 '数字|' 前缀（防止 LLM 把读取时的行号前缀写回文件）"""
        if not isinstance(text, str):
            return text
        return _LINE_PREFIX_RE.sub("", text)

    def _strip_prefixes_in_kwargs(self, kwargs: dict) -> dict:
        """对写回类参数统一剥离行号前缀"""
        # replace_lines_files[*].new_content
        if "replace_lines_files" in kwargs and isinstance(kwargs["replace_lines_files"], list):
            for item in kwargs["replace_lines_files"]:
                if isinstance(item, dict) and "new_content" in item:
                    item["new_content"] = self._strip_line_prefix(item["new_content"])

        # insert_lines_files[*].content
        if "insert_lines_files" in kwargs and isinstance(kwargs["insert_lines_files"], list):
            for item in kwargs["insert_lines_files"]:
                if isinstance(item, dict) and "content" in item:
                    item["content"] = self._strip_line_prefix(item["content"])

        # batch_write / batch_append 的 files 映射
        if "files" in kwargs and isinstance(kwargs["files"], dict):
            kwargs["files"] = {p: self._strip_line_prefix(c) for p, c in kwargs["files"].items()}
        if "append_files" in kwargs and isinstance(kwargs["append_files"], dict):
            kwargs["append_files"] = {p: self._strip_line_prefix(c) for p, c in kwargs["append_files"].items()}

        # 单文件 write/append 的 content
        if "content" in kwargs:
            kwargs["content"] = self._strip_line_prefix(kwargs["content"])

        return kwargs

    # ============================================================
    # 路径解析
    # ============================================================
    def _resolve_abs_path(self, file_path: str) -> str:
        """将相对路径转为绝对路径"""
        if not file_path:
            return file_path
        if os.path.isabs(file_path):
            return os.path.normpath(file_path)
        return os.path.normpath(os.path.join(self.base_dir, file_path))

    def _resolve_paths(self, kwargs: dict) -> dict:
        """解析所有路径参数为绝对路径"""
        result = kwargs.copy()

        # 单个路径参数
        path_keys = ["file_path", "dest_path", "file2", "directory"]
        for key in path_keys:
            if key in result and result[key]:
                result[key] = self._resolve_abs_path(result[key])

        # batch_read 的文件列表
        if "file_paths" in result and result["file_paths"]:
            if isinstance(result["file_paths"], list):
                result["file_paths"] = [self._resolve_abs_path(p) for p in result["file_paths"]]

        # batch_write 的文件映射
        if "files" in result and result["files"]:
            if isinstance(result["files"], dict):
                new_files = {}
                for path, content in result["files"].items():
                    new_files[self._resolve_abs_path(path)] = content
                result["files"] = new_files
            else:
                raise ValueError("files 必须是 dict: {路径: 内容}")

        # batch_append 的文件映射
        if "append_files" in result and result["append_files"]:
            if isinstance(result["append_files"], dict):
                new_files = {}
                for path, content in result["append_files"].items():
                    new_files[self._resolve_abs_path(path)] = content
                result["append_files"] = new_files
            else:
                raise ValueError("append_files 必须是 dict: {路径: 内容}")

        # batch_copy 的映射
        if "copy_pairs" in result and result["copy_pairs"]:
            if isinstance(result["copy_pairs"], dict):
                new_pairs = {}
                for src, dst in result["copy_pairs"].items():
                    new_pairs[self._resolve_abs_path(src)] = self._resolve_abs_path(dst)
                result["copy_pairs"] = new_pairs
            else:
                raise ValueError("copy_pairs 必须是 dict: {源路径: 目标路径}")

        # batch_move 的映射
        if "move_pairs" in result and result["move_pairs"]:
            if isinstance(result["move_pairs"], dict):
                new_pairs = {}
                for src, dst in result["move_pairs"].items():
                    new_pairs[self._resolve_abs_path(src)] = self._resolve_abs_path(dst)
                result["move_pairs"] = new_pairs
            else:
                raise ValueError("move_pairs 必须是 dict: {源路径: 目标路径}")

        # batch_get_file_hash 的文件映射
        if "hash_files" in result and result["hash_files"]:
            if isinstance(result["hash_files"], dict):
                new_files = {}
                for path, algorithm in result["hash_files"].items():
                    new_files[self._resolve_abs_path(path)] = algorithm
                result["hash_files"] = new_files

        # ========== 数组格式（全部必填） ==========
        if "read_lines_files" in result:
            if not isinstance(result["read_lines_files"], list):
                raise ValueError("read_lines_files 必须是数组: [{\"file_path\": 路径, \"start\": 行号, \"end\": 行号}]")
            new_list = []
            for item in result["read_lines_files"]:
                if isinstance(item, dict) and "file_path" in item:
                    new_item = item.copy()
                    new_item["file_path"] = self._resolve_abs_path(item["file_path"])
                    new_list.append(new_item)
                else:
                    raise ValueError(f"read_lines_files 每一项必须是 dict: {item}")
            result["read_lines_files"] = new_list

        if "replace_lines_files" in result:
            if not isinstance(result["replace_lines_files"], list):
                raise ValueError(
                    "replace_lines_files 必须是数组: [{\"file_path\": 路径, \"start\": 行号, \"end\": 行号, \"new_content\": 内容}]")
            new_list = []
            for item in result["replace_lines_files"]:
                if isinstance(item, dict) and "file_path" in item:
                    new_item = item.copy()
                    new_item["file_path"] = self._resolve_abs_path(item["file_path"])
                    new_list.append(new_item)
                else:
                    raise ValueError(f"replace_lines_files 每一项必须是 dict: {item}")
            result["replace_lines_files"] = new_list

        if "insert_lines_files" in result:
            if not isinstance(result["insert_lines_files"], list):
                raise ValueError(
                    "insert_lines_files 必须是数组: [{\"file_path\": 路径, \"before_line\": 行号, \"content\": 内容}]")
            new_list = []
            for item in result["insert_lines_files"]:
                if isinstance(item, dict) and "file_path" in item:
                    new_item = item.copy()
                    new_item["file_path"] = self._resolve_abs_path(item["file_path"])
                    new_list.append(new_item)
                else:
                    raise ValueError(f"insert_lines_files 每一项必须是 dict: {item}")
            result["insert_lines_files"] = new_list

        if "delete_lines_files" in result:
            if not isinstance(result["delete_lines_files"], list):
                raise ValueError(
                    "delete_lines_files 必须是数组: [{\"file_path\": 路径, \"start\": 行号, \"end\": 行号}]")
            new_list = []
            for item in result["delete_lines_files"]:
                if isinstance(item, dict) and "file_path" in item:
                    new_item = item.copy()
                    new_item["file_path"] = self._resolve_abs_path(item["file_path"])
                    new_list.append(new_item)
                else:
                    raise ValueError(f"delete_lines_files 每一项必须是 dict: {item}")
            result["delete_lines_files"] = new_list

        return result

    def _extract_suggestion(self, err_msg: str) -> str:
        """从错误消息中提取建议"""
        if "建议：" in err_msg:
            parts = err_msg.split("建议：", 1)
            return parts[1] if len(parts) > 1 else ""
        return ""

    def _track_encoding_switch(self, file_path: str, encoding: Optional[str]) -> Optional[str]:
        """记录显式编码切换，超过阈值返回单文件不可解析的定性提示，否则 None。

        只在调用方显式指定了编码（且非工具默认值）时计数；这是 LLM 看到乱码后
        主动切换编码的行为。同一文件累计尝试不同编码超过 ENCODING_SWITCH_LIMIT
        次仍无果，说明该文件无法靠换编码读出：给出单文件不可解析的定性结论，
        指导 LLM 跳过该文件继续任务（不是终止整个任务的停止信号）。
        """
        if not file_path or not encoding:
            return None
        enc = str(encoding).strip().lower()
        if enc in ("auto", "detect", "", self.encoding.lower()):
            return None
        hist = self._encoding_switch_history.setdefault(file_path, [])
        if enc not in hist:
            hist.append(enc)
        if len(hist) > FileIO.ENCODING_SWITCH_LIMIT:
            tried = "/".join(hist)
            return (
                f"单文件不可解析（定性结论）: {file_path}。"
                f"已尝试编码 {tried}（{len(hist)} 种），仍无法获得可读文本。"
                f"请跳过该文件，不要继续换编码重试；继续处理其他文件与任务，"
                f"不要因此终止整个任务或中途询问用户。"
                f"只有当该文件是任务必需项、无法绕开时，才在最终答复中说明它不可解析"
                f"并请用户确认其真实编码。"
            )
        return None

    def _unparseable_file_result(self, file_path: str, verdict: str, operation: str) -> SkillResult:
        """单文件不可解析：返回定性结论并指导跳过，不触发任务级停止。"""
        return {
            "success": False,
            "error_message": verdict,
            "data": self._serialize_data({
                "unparseable": True,
                "skip_file": True,
                "file_path": file_path,
                "operation": operation,
                "message": verdict,
            })
        }

    def _handle_error(self, err_code: int, err_msg: str, operation: str) -> SkillResult:
        """统一处理错误，特别处理超时与编码弃权"""
        # 编码弃权 -9：软信号，要求模型停止并向用户确认编码
        if err_code == -9:
            return {
                "success": False,
                "error_message": err_msg,
                "data": self._serialize_data({
                    "error_code": -9,
                    "needs_user_input": True,
                    "stop_and_ask_user": True,
                    "operation": operation,
                    "message": err_msg,
                })
            }

        # 超时错误码 -4
        if err_code == -4:
            suggestion = self._extract_suggestion(err_msg)
            return {
                "success": False,
                "error_message": err_msg,
                "data": self._serialize_data({
                    "timeout": True,
                    "error_code": -4,
                    "suggestion": suggestion,
                    "operation": operation
                })
            }

        # 其他错误
        return {
            "success": False,
            "error_message": f"{operation} 失败: {err_msg}",
            "data": None
        }

    def execute(self, **kwargs) -> SkillResult:
        """执行文件IO操作"""
        if self.fileio is None:
            return {
                "success": False,
                "error_message": "FileIO未初始化，请先调用 init()",
                "data": None
            }

        operation = kwargs.get("operation")

        if not operation:
            return {
                "success": False,
                "error_message": "未指定操作类型 (operation)",
                "data": None
            }

        try:
            # 解析所有路径为绝对路径
            kwargs = self._resolve_paths(kwargs)

            # 剥离写回内容里可能残留的 "行号|" 前缀
            kwargs = self._strip_prefixes_in_kwargs(kwargs)

            file_path = kwargs.get("file_path")
            content = kwargs.get("content")
            dest_path = kwargs.get("dest_path")
            # 写回类操作沿用工具默认编码落盘；读取类操作用下面的 read_encoding。
            encoding = kwargs.get("encoding", self.encoding)
            # 读取专用：未显式指定时用 "auto" 哨兵，底层据此走自动识别（前序顺位）；
            # 只有 LLM 在读不懂时显式传入的编码才会触发强制解码。
            read_encoding = kwargs.get("encoding") or "auto"
            create_parents = kwargs.get("create_parents", True)

            # ==================== 核心读写 ====================
            if operation == "read":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                with_line_numbers = kwargs.get("with_line_numbers", True)
                start_line = kwargs.get("start_line", 1)

                # 显式切编码超限：单文件不可解析定性结论，指导跳过而非终止任务
                brake = self._track_encoding_switch(file_path, read_encoding)
                if brake:
                    return self._unparseable_file_result(file_path, brake, "read")

                data, err_code, err_msg = self.fileio.read(
                    file_path,
                    encoding=read_encoding,
                    with_line_numbers=with_line_numbers,
                    start_line=start_line
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "read")
                # 若底层未加行号，则在上层补齐
                if isinstance(data, str):
                    data = self._add_line_numbers(data, start_line)
                notice = self._encoding_notice([file_path])
                if notice:
                    data = {"content": data, "__encoding_notice__": notice} if isinstance(data, str) else data
                    if isinstance(data, dict):
                        data["__encoding_notice__"] = notice
                return self._success(data)

            elif operation == "write":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")
                if content is None:
                    return self._error("写入操作需要指定内容 (content)")

                msg, err_code, err_msg = self.fileio.write(
                    file_path, content,
                    encoding=encoding, create_parents=create_parents
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "write")
                return self._success({"message": msg, "path": file_path})

            elif operation == "append":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")
                if content is None:
                    return self._error("追加操作需要指定内容 (content)")

                msg, err_code, err_msg = self.fileio.append(
                    file_path, content,
                    encoding=encoding, create_parents=create_parents
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "append")
                return self._success({"message": msg, "path": file_path})

            # ==================== 行操作 ====================
            elif operation == "read_lines":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                start_line = kwargs.get("start_line", 1)
                end_line = kwargs.get("end_line")

                brake = self._track_encoding_switch(file_path, read_encoding)
                if brake:
                    return self._unparseable_file_result(file_path, brake, "read_lines")

                data, err_code, err_msg = self.fileio.read_lines(
                    file_path,
                    start_line=start_line,
                    end_line=end_line,
                    encoding=read_encoding
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "read_lines")
                # 若是纯文本，则补行号；若是结构化，则展平为带前缀文本
                if isinstance(data, str):
                    data = self._add_line_numbers(data, start_line)
                elif isinstance(data, dict) and "lines" in data:
                    data = self._flatten_read_lines({file_path: data})
                notice = self._encoding_notice([file_path])
                if notice and isinstance(data, dict):
                    data["__encoding_notice__"] = notice
                return self._success(data)

            elif operation == "replace_lines":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                start_line = kwargs.get("start_line")
                end_line = kwargs.get("end_line")
                new_content = kwargs.get("content")
                insert_mode = kwargs.get("insert_mode", "replace")

                if start_line is None:
                    return self._error("替换操作需要指定起始行 (start_line)")
                if new_content is None:
                    return self._error("替换操作需要指定新内容 (content)")

                msg, err_code, err_msg = self.fileio.replace_lines(
                    file_path, start_line, end_line, new_content,
                    encoding=encoding, insert_mode=insert_mode
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "replace_lines")
                return self._success({"message": msg, "path": file_path})

            elif operation == "insert_lines":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                before_line = kwargs.get("before_line")
                content = kwargs.get("content")

                if before_line is None:
                    return self._error("插入操作需要指定 before_line")
                if content is None:
                    return self._error("插入操作需要指定内容 (content)")

                msg, err_code, err_msg = self.fileio.insert_lines(
                    file_path, before_line, content, encoding=encoding
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "insert_lines")
                return self._success({"message": msg, "path": file_path})

            elif operation == "append_lines":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                content = kwargs.get("content")
                if content is None:
                    return self._error("追加行操作需要指定内容 (content)")

                msg, err_code, err_msg = self.fileio.append_lines(
                    file_path, content, encoding=encoding
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "append_lines")
                return self._success({"message": msg, "path": file_path})

            elif operation == "delete_lines":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                start_line = kwargs.get("start_line")
                end_line = kwargs.get("end_line")

                if start_line is None:
                    return self._error("删除操作需要指定起始行 (start_line)")

                msg, err_code, err_msg = self.fileio.delete_lines(
                    file_path, start_line, end_line, encoding=encoding
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "delete_lines")
                return self._success({"message": msg, "path": file_path})

            # ==================== 搜索功能 ====================
            elif operation == "search":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                pattern = kwargs.get("pattern")
                if not pattern:
                    return self._error("搜索操作需要指定搜索模式 (pattern)")

                regex = kwargs.get("regex", False)
                case_sensitive = kwargs.get("case_sensitive", True)

                data, err_code, err_msg = self.fileio.search_in_file(
                    file_path, pattern,
                    regex=regex,
                    case_sensitive=case_sensitive,
                    encoding=encoding
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "search")
                return self._success(data)

            elif operation == "search_files":
                directory = kwargs.get("directory", file_path)
                if not directory:
                    return self._error("未指定目录路径 (directory)")

                pattern = kwargs.get("pattern")
                if not pattern:
                    return self._error("搜索操作需要指定搜索模式 (pattern)")

                file_pattern = kwargs.get("file_pattern", "*")
                regex = kwargs.get("regex", False)
                case_sensitive = kwargs.get("case_sensitive", True)
                recursive = kwargs.get("recursive", True)

                data, err_code, err_msg = self.fileio.search_in_files(
                    directory, pattern,
                    file_pattern=file_pattern,
                    regex=regex,
                    case_sensitive=case_sensitive,
                    recursive=recursive
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "search_files")
                return self._success(data)

            # ==================== 文件信息 ====================
            elif operation == "file_info":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                data, err_code, err_msg = self.fileio.get_file_info(file_path)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "file_info")
                return self._success(data)

            elif operation == "file_hash":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                algorithm = kwargs.get("algorithm", "md5")
                data, err_code, err_msg = self.fileio.get_file_hash(file_path, algorithm=algorithm)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "file_hash")
                return self._success({"hash": data, "algorithm": algorithm, "path": file_path})

            elif operation == "is_file_changed":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")
                known_hash = kwargs.get("known_hash")
                if not known_hash:
                    return self._error("需要指定 known_hash")

                changed, err_code, err_msg = self.fileio.is_file_changed(file_path, known_hash)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "is_file_changed")
                return self._success({"changed": changed, "path": file_path})

            # ==================== 快照系统 ====================
            elif operation == "snapshot_create":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                data, err_code, err_msg = self.fileio.create_snapshot(file_path)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "snapshot_create")
                return self._success({"snapshot_id": data, "path": file_path})

            elif operation == "snapshot_restore":
                snapshot_id = kwargs.get("snapshot_id")
                if snapshot_id is None:
                    return self._error("恢复快照需要指定 snapshot_id")

                success, err_code, err_msg = self.fileio.restore_snapshot(snapshot_id)
                if err_code < 0 or not success:
                    return self._handle_error(err_code, err_msg, "snapshot_restore")
                return self._success({"message": f"快照 {snapshot_id} 恢复成功"})

            elif operation == "snapshot_list":
                data, err_code, err_msg = self.fileio.list_snapshots(file_path)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "snapshot_list")
                return self._success({"snapshots": data, "count": len(data) if data else 0})

            elif operation == "snapshot_delete":
                snapshot_id = kwargs.get("snapshot_id")
                if snapshot_id is None:
                    return self._error("删除快照需要指定 snapshot_id")

                success, err_code, err_msg = self.fileio.delete_snapshot(snapshot_id)
                if err_code < 0 or not success:
                    return self._handle_error(err_code, err_msg, "snapshot_delete")
                return self._success({"message": f"快照 {snapshot_id} 删除成功"})

            elif operation == "snapshot_cleanup":
                keep_count = kwargs.get("keep_count", 10)
                success, err_code, err_msg = self.fileio.cleanup_old_snapshots(keep_count)
                if err_code < 0 or not success:
                    return self._handle_error(err_code, err_msg, "snapshot_cleanup")
                return self._success({"message": f"清理完成，保留了最近 {keep_count} 个快照"})

            # ==================== Diff 比较 ====================
            elif operation == "diff_files":
                if not file_path:
                    return self._error("未指定第一个文件路径 (file_path)")
                file2 = kwargs.get("file2")
                if not file2:
                    return self._error("比较操作需要指定第二个文件 (file2)")

                context_lines = kwargs.get("context_lines", 3)
                data, err_code, err_msg = self.fileio.diff_files(file_path, file2, context_lines=context_lines)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "diff_files")
                return self._success(data)

            elif operation == "diff_snapshot":
                snapshot_id = kwargs.get("snapshot_id")
                if snapshot_id is None:
                    return self._error("需要指定 snapshot_id")

                data, err_code, err_msg = self.fileio.diff_with_snapshot(snapshot_id, file_path)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "diff_snapshot")
                return self._success(data)

            elif operation == "diff_summary":
                if not file_path:
                    return self._error("未指定第一个文件路径 (file_path)")
                file2 = kwargs.get("file2")
                if not file2:
                    return self._error("需要指定第二个文件 (file2)")

                data, err_code, err_msg = self.fileio.get_diff_summary(file_path, file2)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "diff_summary")
                return self._success({"summary": data})

            # ==================== 批量操作 ====================
            elif operation == "batch_read":
                file_paths = kwargs.get("file_paths")
                if not file_paths:
                    return self._error("批量读取需要指定文件列表 (file_paths)")

                data, err_code, err_msg = self.fileio.batch_read_files(file_paths)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_read")
                abstain = self._abstain_from_batch(data)
                if abstain:
                    return self._handle_error(-9, abstain, "batch_read")
                # batch_read_files 返回 {"results": {...}, "failed": [...], "errors": [...]}，
                # 必须先解开 results 再逐文件加行号，并保留失败诊断。
                data, all_failed = self._unwrap_batch_read(data)
                if all_failed:
                    return self._error(data["__read_errors__"])
                return self._success(data)

            elif operation == "batch_write":
                files = kwargs.get("files")
                if not files:
                    return self._error("批量写入需要指定文件内容 (files)")

                data, err_code, err_msg = self.fileio.batch_write_files(files)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_write")
                return self._success(data)

            elif operation == "batch_append":
                files = kwargs.get("append_files")
                if not files:
                    return self._error("批量追加需要指定文件内容 (append_files)")

                data, err_code, err_msg = self.fileio.batch_append(files, encoding, create_parents)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_append")
                return self._success(data)

            elif operation == "batch_delete":
                file_paths = kwargs.get("file_paths")
                if not file_paths:
                    return self._error("批量删除需要指定文件列表 (file_paths)")

                data, err_code, err_msg = self.fileio.batch_delete(file_paths)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_delete")
                return self._success(data)

            elif operation == "batch_copy":
                pairs = kwargs.get("copy_pairs")
                if not pairs:
                    return self._error("批量复制需要指定源-目标映射 (copy_pairs)")

                data, err_code, err_msg = self.fileio.batch_copy(pairs, create_parents)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_copy")
                return self._success(data)

            elif operation == "batch_move":
                pairs = kwargs.get("move_pairs")
                if not pairs:
                    return self._error("批量移动需要指定源-目标映射 (move_pairs)")

                data, err_code, err_msg = self.fileio.batch_move(pairs, create_parents)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_move")
                return self._success(data)

            elif operation == "batch_read_lines":
                files = kwargs.get("read_lines_files")
                if not files:
                    return self._error("批量读取行需要指定文件配置 (read_lines_files)")

                data, err_code, err_msg = self.fileio.batch_read_lines(files)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_read_lines")
                abstain = self._abstain_from_batch(data)
                if abstain:
                    return self._handle_error(-9, abstain, "batch_read_lines")
                # 压缩为 {path: "行号|内容\n行号|内容"}，失败原因随 __read_errors__ 透出
                data = self._flatten_read_lines(data)
                if isinstance(data, dict) and "__read_errors__" in data and \
                        not any(k != "__read_errors__" for k in data):
                    return self._error(data["__read_errors__"])
                return self._success(data)

            elif operation == "batch_replace_lines":
                files = kwargs.get("replace_lines_files")
                if not files:
                    return self._error("批量替换行需要指定文件配置 (replace_lines_files)")

                data, err_code, err_msg = self.fileio.batch_replace_lines(files)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_replace_lines")
                return self._success(data)

            elif operation == "batch_insert_lines":
                files = kwargs.get("insert_lines_files")
                if not files:
                    return self._error("批量插入行需要指定文件配置 (insert_lines_files)")

                data, err_code, err_msg = self.fileio.batch_insert_lines(files)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_insert_lines")
                return self._success(data)

            elif operation == "batch_delete_lines":
                files = kwargs.get("delete_lines_files")
                if not files:
                    return self._error("批量删除行需要指定文件配置 (delete_lines_files)")

                data, err_code, err_msg = self.fileio.batch_delete_lines(files)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_delete_lines")
                return self._success(data)

            elif operation == "batch_get_file_info":
                file_paths = kwargs.get("file_paths")
                if not file_paths:
                    return self._error("批量获取信息需要指定文件列表 (file_paths)")

                data, err_code, err_msg = self.fileio.batch_get_file_info(file_paths)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_get_file_info")
                return self._success(data)

            elif operation == "batch_get_file_hash":
                files = kwargs.get("hash_files")
                if not files:
                    return self._error("批量计算哈希需要指定文件-算法映射 (hash_files)")

                data, err_code, err_msg = self.fileio.batch_get_file_hash(files)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_get_file_hash")
                return self._success(data)

            elif operation == "batch_exists":
                file_paths = kwargs.get("file_paths")
                if not file_paths:
                    return self._error("批量检查需要指定文件列表 (file_paths)")

                data, err_code, err_msg = self.fileio.batch_exists(file_paths)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_exists")
                return self._success(data)

            elif operation == "batch_create_snapshot":
                file_paths = kwargs.get("file_paths")
                if not file_paths:
                    return self._error("批量创建快照需要指定文件列表 (file_paths)")

                data, err_code, err_msg = self.fileio.batch_create_snapshot(file_paths)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_create_snapshot")
                return self._success(data)

            elif operation == "batch_delete_snapshot":
                snapshot_ids = kwargs.get("snapshot_ids")
                if not snapshot_ids:
                    return self._error("批量删除快照需要指定快照ID列表 (snapshot_ids)")

                data, err_code, err_msg = self.fileio.batch_delete_snapshot(snapshot_ids)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "batch_delete_snapshot")
                return self._success(data)

            # ==================== 基础文件操作 ====================
            elif operation == "delete":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")
                msg, err_code, err_msg = self.fileio.delete(file_path)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "delete")
                return self._success({"message": msg, "path": file_path})

            elif operation == "copy":
                if not file_path:
                    return self._error("未指定源路径 (file_path)")
                if not dest_path:
                    return self._error("复制操作需要指定目标路径 (dest_path)")
                msg, err_code, err_msg = self.fileio.copy(file_path, dest_path, create_parents=create_parents)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "copy")
                return self._success({"message": msg, "source": file_path, "dest": dest_path})

            elif operation == "move":
                if not file_path:
                    return self._error("未指定源路径 (file_path)")
                if not dest_path:
                    return self._error("移动操作需要指定目标路径 (dest_path)")
                msg, err_code, err_msg = self.fileio.move(file_path, dest_path, create_parents=create_parents)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "move")
                return self._success({"message": msg, "source": file_path, "dest": dest_path})

            elif operation == "list":
                if not file_path:
                    return self._error("未指定目录路径 (file_path)")
                recursive = kwargs.get("recursive", False)
                pattern = kwargs.get("pattern", "*")
                include_hidden = kwargs.get("include_hidden", False)
                data, err_code, err_msg = self.fileio.list_dir(
                    file_path, recursive=recursive,
                    pattern=pattern, include_hidden=include_hidden
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "list")
                return self._success(data)

            elif operation == "exists":
                if not file_path:
                    return self._error("未指定路径 (file_path)")
                data, err_code, err_msg = self.fileio.exists(file_path)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "exists")
                return self._success(data)

            elif operation == "mkdir":
                if not file_path:
                    return self._error("未指定目录路径 (file_path)")
                recursive = kwargs.get("recursive", True)
                msg, err_code, err_msg = self.fileio.mkdir(file_path, recursive=recursive)
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "mkdir")
                return self._success({"message": msg, "path": file_path})

            # ==================== 工具方法 ====================
            elif operation == "get_temp_dir":
                temp_dir = self.fileio.get_temp_dir()
                return self._success({"temp_dir": temp_dir})

            elif operation == "cleanup_temp":
                self.fileio.cleanup_temp()
                return self._success({"message": "临时目录已清理"})

            else:
                return self._error(f"不支持的操作类型: {operation}")

        except Exception as e:
            print(f"[FileIOSkill] 执行错误: {e}")
            return {
                "success": False,
                "error_message": f"文件操作异常: {str(e)}",
                "data": None
            }

    def _error(self, message: str) -> SkillResult:
        return {
            "success": False,
            "error_message": message,
            "data": None
        }

    def _success(self, data: Any) -> SkillResult:
        return {
            "success": True,
            "error_message": None,
            "data": self._serialize_data(data)
        }

    def get_tool_description(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": FileIOSkill.name,
                "description": self.operations_desc,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": [
                                "batch_read",
                                "batch_read_lines",
                                "batch_write",
                                "batch_append",
                                "batch_replace_lines",
                                "batch_delete_lines",
                                "batch_insert_lines",
                                "batch_get_file_info",
                                "batch_exists",
                                "batch_get_file_hash",
                                "batch_create_snapshot",
                                "list",
                                "exists",
                                "mkdir",
                            ],
                            "description": "文件操作类型"
                        },
                        "file_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "绝对路径数组（batch_read/batch_exists/batch_get_file_info/batch_create_snapshot 用）；读取行范围请用 batch_read_lines"
                        },
                        "read_lines_files": {
                            "type": "array",
                            "description": "批量读取行范围: [{\"file_path\": 路径, \"start\": 行号, \"end\": 行号}]（1起，含端点）"
                        },
                        "files": {
                            "type": "object",
                            "description": "batch_write 映射 {路径: 内容}（不带行号前缀）"
                        },
                        "append_files": {
                            "type": "object",
                            "description": "batch_append 映射 {路径: 追加内容}（不带行号前缀）"
                        },
                        "replace_lines_files": {
                            "type": "array",
                            "description": "批量替换行: [{\"file_path\":路径,\"start\":起行,\"end\":止行,\"new_content\":新内容}]，同文件可多次出现，不带行号前缀"
                        },
                        "insert_lines_files": {
                            "type": "array",
                            "description": "批量插入行: [{\"file_path\":路径,\"before_line\":行号,\"content\":内容}]，插到该行之前，同文件可多次出现，不带行号前缀"
                        },
                        "delete_lines_files": {
                            "type": "array",
                            "description": "批量删除行: [{\"file_path\":路径,\"start\":起行,\"end\":止行}]，同文件可多次出现"
                        },
                        "hash_files": {
                            "type": "object",
                            "description": "哈希映射 {路径: 算法}，如 {\"C:/a.py\":\"md5\"}"
                        },
                        "file_path": {
                            "type": "string",
                            "description": "文件或目录绝对路径（list/exists/mkdir 使用）"
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "是否递归（list 已改为自适应深度，此参数不控制展开层数）",
                            "default": False
                        },
                        "pattern": {
                            "type": "string",
                            "description": "list 文件名匹配模式，支持逗号分隔如 *.c,*.h",
                            "default": "*"
                        },
                        "with_line_numbers": {
                            "type": "boolean",
                            "description": "读取返回是否带 '行号|' 前缀（默认 true）",
                            "default": True
                        },
                        "encoding": {
                            "type": "string",
                            "description": "编码：默认不传自动识别；仅正文明显乱码时传（gbk/gb18030/utf-8/cp949）重读，写回不传沿用识别编码"
                        },
                        "create_parents": {
                            "type": "boolean",
                            "description": "是否自动创建父目录",
                            "default": True
                        }
                    },
                    "required": ["operation"]
                }
            }
        }

    def get_tool_info(self) -> str:
        # 供 all_tool_info 目录展示（如 Master 规划用，不直接调用工具），保持精简即可
        return (
            "文件读写与目录工具：批量读全文/按行范围读（batch_read_lines 优先）、批量写/追加、"
            "按行替换/插入/删除、list 自适应目录树（查目录找文件优先于 shell 递归）、exists/mkdir/哈希/快照；"
            "所有 *_files 参数均为数组，路径用绝对路径。"
        )

    def drop(self) -> None:
        """清理资源"""
        if self.fileio:
            self.fileio.drop()
            self.fileio = None
        print("[FileIOSkill] 资源已清理")

    def set_base_dir(self, base_dir: str) -> None:
        """设置基础工作目录"""
        self.base_dir = os.path.abspath(base_dir)
        if self.fileio:
            self.fileio.base_dir = self.base_dir
            self.fileio._ensure_base_dir()
        print(f"[FileIOSkill] 基础目录已更新: {self.base_dir}")