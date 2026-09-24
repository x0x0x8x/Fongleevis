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
    【读取返回格式 —— 极重要】
    所有读取操作（batch_read / batch_read_lines）返回的每一行都以 "行号|内容" 的形式给出，
    行号从 1 开始，且是文件中的真实行号。示例：
        47|<el-form-item label="最大 Token">
        48|  <el-input-number v-model="configData.agent.defaults.max_tokens" :min="1" :step="100" />
        49|</el-form-item>
    即：读取结果里，每一行文本的开头都有一段 "数字+竖线" 前缀，那就是该行在文件中的真实行号。

    【写回时的注意事项 —— 极重要】
    - batch_replace_lines / batch_insert_lines 的 new_content / content 参数中，
      **不要**把 "行号|" 前缀也写进去，只写真正的代码内容。
    - batch_delete_lines 只需给 start/end 行号，无需任何内容。
    - 工具侧会自动剥离误带的行号前缀，但仍请保持内容干净，避免误伤代码里本就存在的 "数字|" 结构。

    文件相关操作请优先选用。
    支持的操作：

    【批量读取】
    - batch_read: file_paths (数组) → ["path1", "path2"]
      读取每个文件的完整内容，返回 {path: "1|...\n2|...\n..."} 映射。
      注意：参数过长时可能触发解析错误，建议配合 batch_read_lines 使用行范围读取。
    - batch_read_lines: read_lines_files (数组) → [{"file_path": 路径, "start": 行号, "end": 行号}]
      推荐使用：参数更扁平，支持精确行范围，不易触发 JSON 截断。
      返回 {path: "47|...\n48|...\n49|..."}，行号即文件真实行号。

    【批量写入】
    - batch_write: files (对象) → {"path": "内容"}
    - batch_append: append_files (对象) → {"path": "追加内容"}

    【批量行操作】
    - batch_replace_lines: replace_lines_files (数组) →
      [{"file_path": 路径, "start": 行号, "end": 行号, "new_content": 新内容}]
      new_content 不要带 "行号|" 前缀。
    - batch_delete_lines: delete_lines_files (数组) →
      [{"file_path": 路径, "start": 行号, "end": 行号}]
    - batch_insert_lines: insert_lines_files (数组) →
      [{"file_path": 路径, "before_line": 行号, "content": 内容}]
      示例: [{"file_path": "C:/a.py", "before_line": 10, "content": "new line\\n"}]
      多位置: [{"file_path": "C:/a.py", "before_line": 10, "content": "A\\n"}, {"file_path": "C:/a.py", "before_line": 20, "content": "B\\n"}]
      content 不要带 "行号|" 前缀。

    【文件信息】
    - batch_get_file_info: file_paths (数组)
    - batch_exists: file_paths (数组)
    - batch_get_file_hash: hash_files (对象) → {"path": "md5"}

    【快照】
    - batch_create_snapshot: file_paths (数组)

    【目录操作】
    - list: file_path (字符串), recursive (布尔), pattern (字符串)
    - exists: file_path (字符串)
    - mkdir: file_path (字符串)

    【重要】所有 *_files 参数都是数组，即使只有 1 项也要用 [] 包裹！
    错误: {"insert_lines_files": {"before_line": 39, "content": "..."}}
    正确: {"insert_lines_files": [{"before_line": 39, "content": "..."}]}
    所有路径必须用绝对路径，行号从 1 开始。

    【超时处理】每个操作都有超时保护（30-300秒不等）。如果操作超时，会返回错误码 -4，
    并附带针对性的操作建议。建议：
    - 大文件操作：使用分段读取或分批处理
    - 批量操作：减少单次数量，分批执行
    - 搜索操作：缩小搜索范围，优化搜索模式
    """

    def __init__(self):
        self.fileio = None
        self.base_dir = None
        self.encoding = "utf-8"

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

    def _flatten_read_lines(self, data) -> dict:
        """
        把 batch_read_lines 的返回结构压成 {path: "行号|内容\\n行号|内容"}。
        兼容两种可能的底层结构：
          {path: {"lines": [{"line_number": n, "content": c}, ...]}}
          {"results": {path: {...}}}
        """
        if not isinstance(data, dict):
            return data
        results = data.get("results", data)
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
        return out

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

    def _handle_error(self, err_code: int, err_msg: str, operation: str) -> SkillResult:
        """统一处理错误，特别处理超时"""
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
            encoding = kwargs.get("encoding", self.encoding)
            create_parents = kwargs.get("create_parents", True)

            # ==================== 核心读写 ====================
            if operation == "read":
                if not file_path:
                    return self._error("未指定文件路径 (file_path)")

                with_line_numbers = kwargs.get("with_line_numbers", True)
                start_line = kwargs.get("start_line", 1)

                data, err_code, err_msg = self.fileio.read(
                    file_path,
                    encoding=encoding,
                    with_line_numbers=with_line_numbers,
                    start_line=start_line
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "read")
                # 若底层未加行号，则在上层补齐
                if isinstance(data, str):
                    data = self._add_line_numbers(data, start_line)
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

                data, err_code, err_msg = self.fileio.read_lines(
                    file_path,
                    start_line=start_line,
                    end_line=end_line,
                    encoding=encoding
                )
                if err_code < 0:
                    return self._handle_error(err_code, err_msg, "read_lines")
                # 若是纯文本，则补行号；若是结构化，则展平为带前缀文本
                if isinstance(data, str):
                    data = self._add_line_numbers(data, start_line)
                elif isinstance(data, dict) and "lines" in data:
                    data = self._flatten_read_lines({file_path: data})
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
                # 给每个文件的内容加 "行号|" 前缀
                if isinstance(data, dict):
                    data = {p: self._add_line_numbers(c, 1) for p, c in data.items()}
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
                # 压缩为 {path: "行号|内容\n行号|内容"}
                data = self._flatten_read_lines(data)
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
                "description": (
                    f"文件IO工具。**所有读取操作返回的内容均带 '行号|内容' 前缀**，"
                    f"行号即文件真实行号（从 1 开始），可直接用于 batch_replace_lines / "
                    f"batch_delete_lines / batch_insert_lines 的定位。写回时 new_content / content "
                    f"不要带该前缀（工具侧也会自动剥离）。\n"
                    f"所有批量操作均支持多文件同时处理，效率更高。{self.operations_desc}"
                    f"强烈建议：读取大文件或指定行范围时优先使用 batch_read_lines（参数更扁平，"
                    f"不易触发解析错误），而非 batch_read。batch_read 适用于读取完整的小文件内容。\n\n"
                    f"【超时说明】每个操作都有超时保护，超时后返回错误码 -4 并附带建议。"
                    f"如遇超时，请根据建议调整操作方式。"
                ),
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
                            "description": "文件路径列表，用于 batch_read, batch_exists, batch_get_file_info, batch_create_snapshot。"
                                           "batch_read 读取每个文件的完整内容，返回 {路径: '行号|内容\\n行号|内容'} 映射。"
                                           "如需读取指定行范围，请使用 batch_read_lines（支持 start/end 参数，更稳定）。"
                                           "注意：file_paths 数组元素过多或携带大量上下文时建议分批调用，避免参数过长。"
                        },
                        "read_lines_files": {
                            "type": "array",
                            "description": "批量读取行范围: [{\"file_path\": 路径, \"start\": 行号(从1开始), \"end\": 行号(从1开始)}]。"
                                           "返回 {路径: '行号|内容\\n行号|内容'}。"
                        },
                        "files": {
                            "type": "object",
                            "description": "批量写入: {路径: 内容}。内容不要带 '行号|' 前缀。"
                        },
                        "append_files": {
                            "type": "object",
                            "description": "批量追加: {路径: 内容}。内容不要带 '行号|' 前缀。"
                        },
                        "replace_lines_files": {
                            "type": "array",
                            "description": "批量替换行: [{\"file_path\": 路径, \"start\": 行号(从1开始), \"end\": 行号(从1开始), \"new_content\": 内容}] "
                                           "同一文件可多次出现。new_content 不要带 '行号|' 前缀。"
                        },
                        "insert_lines_files": {
                            "type": "array",
                            "description": "批量插入行: [{\"file_path\": 路径, \"before_line\": 行号(从1开始), \"content\": 内容}] "
                                           "插入到该行之前，同一文件可多次出现。content 不要带 '行号|' 前缀。"
                        },
                        "delete_lines_files": {
                            "type": "array",
                            "description": "批量删除行: [{\"file_path\": 路径, \"start\": 行号(从1开始), \"end\": 行号(从1开始)}] 同一文件可多次出现"
                        },
                        "hash_files": {
                            "type": "object",
                            "description": "批量计算哈希: {路径: 算法}"
                        },
                        "file_path": {
                            "type": "string",
                            "description": "文件或目录路径 (list/exists/mkdir 使用)"
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "是否递归",
                            "default": False
                        },
                        "pattern": {
                            "type": "string",
                            "description": "文件匹配模式 (list 使用)",
                            "default": "*"
                        },
                        "with_line_numbers": {
                            "type": "boolean",
                            "description": "读取时是否包含行号（默认 true；所有读取操作的返回均已带 '行号|内容' 前缀）",
                            "default": True
                        },
                        "encoding": {
                            "type": "string",
                            "description": "文件编码",
                            "default": "utf-8"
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
        return self.operations_desc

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