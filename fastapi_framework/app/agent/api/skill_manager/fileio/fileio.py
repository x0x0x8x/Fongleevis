import os
import re
import fnmatch
import json
import shutil
import tempfile
import platform
import difflib
import hashlib
import codecs
import io
from pathlib import Path
from datetime import datetime
from typing import Optional, Union, List, Dict, Tuple, Any
import functools
import threading
import time


# ==================== 超时装饰器 ====================

class TimeoutError(Exception):
    """超时异常"""
    pass


# 编码无法确定时的「弃权」异常：宁可显式失败并请用户确认，也绝不猜测编码产生乱码。
# 错误码固定为 -9，供上层工具层/提示词识别为「停止并询问用户」的软信号。
ENCODING_ABSTAIN_CODE = -9


class EncodingAbstainError(UnicodeDecodeError):
    """文本编码无法可靠判定（启发式冲突或全部候选解码失败）。

    继承 UnicodeDecodeError 以兼容既有 except 分支，但携带独立错误码 -9，
    让调用方能与普通「编码错误」(-2) 区分，进而向模型发出停止并询问用户的软信号。
    """

    def __init__(self, message: str, object_bytes: bytes = b""):
        super().__init__("utf-8", object_bytes, 0, len(object_bytes), message)


def timeout_decorator(timeout_seconds: int = 30, operation_type: str = "通用操作"):
    """
    超时装饰器

    Args:
        timeout_seconds: 超时时间（秒）
        operation_type: 操作类型，用于生成针对性的建议
    """
    # 操作类型对应的建议映射
    SUGGESTIONS = {
        # 文件读写类
        "read_file": "建议：1) 使用 read_lines 分段读取 2) 检查文件大小，大文件考虑使用流式处理 3) 增加超时时间",
        "write_file": "建议：1) 分块写入 2) 检查磁盘空间 3) 增加超时时间",
        "append_file": "建议：1) 批量追加减少IO次数 2) 检查磁盘空间 3) 增加超时时间",
        "delete_file": "建议：1) 检查是否有其他进程占用 2) 分批删除 3) 增加超时时间",
        "copy_file": "建议：1) 检查源文件是否可访问 2) 检查目标路径权限 3) 大文件复制建议增加超时时间",
        "move_file": "建议：1) 检查源文件是否可访问 2) 检查目标路径权限 3) 跨磁盘移动建议先复制再删除",

        # 行操作类
        "read_lines": "建议：1) 缩小读取范围 2) 使用流式读取 3) 检查文件大小 4) 增加超时时间",
        "replace_lines": "建议：1) 检查替换范围是否过大 2) 使用临时文件操作 3) 增加超时时间",
        "insert_lines": "建议：1) 检查插入位置和内容大小 2) 使用临时文件操作 3) 增加超时时间",
        "append_lines": "建议：1) 批量追加 2) 检查文件大小 3) 增加超时时间",
        "delete_lines": "建议：1) 检查删除范围是否过大 2) 使用临时文件操作 3) 增加超时时间",

        # 搜索类
        "search_in_file": "建议：1) 使用更精确的搜索模式 2) 使用正则搜索时优化表达式 3) 大文件建议分块搜索 4) 增加超时时间",
        "search_in_files": "建议：1) 限制搜索目录深度 2) 使用更精确的文件匹配模式 3) 减少搜索文件数量 4) 增加超时时间",

        # 文件信息类
        "get_file_info": "建议：1) 检查文件是否可访问 2) 增加超时时间",
        "get_file_hash": "建议：1) 大文件哈希计算耗时较长 2) 考虑使用快速哈希算法 3) 增加超时时间",
        "is_file_changed": "建议：1) 大文件比较耗时 2) 考虑使用修改时间快速判断 3) 增加超时时间",

        # 目录操作类
        "list_dir": "建议：1) 限制递归深度 2) 使用更精确的匹配模式 3) 大目录建议分批遍历 4) 增加超时时间",
        "mkdir": "建议：1) 检查父目录权限 2) 检查路径是否合法 3) 增加超时时间",
        "exists": "建议：1) 检查路径是否合法 2) 增加超时时间",

        # 快照类
        "create_snapshot": "建议：1) 大文件快照耗时较长 2) 检查磁盘空间 3) 增加超时时间",
        "restore_snapshot": "建议：1) 大文件恢复耗时较长 2) 检查目标路径权限 3) 增加超时时间",
        "list_snapshots": "建议：1) 快照数量过多时建议分页 2) 增加超时时间",
        "delete_snapshot": "建议：1) 检查快照是否可删除 2) 增加超时时间",
        "cleanup_old_snapshots": "建议：1) 大量快照清理耗时 2) 考虑分批清理 3) 增加超时时间",

        # 差异比较类
        "diff_files": "建议：1) 大文件比较耗时 2) 考虑使用快速比较算法 3) 增加超时时间",
        "diff_with_snapshot": "建议：1) 大文件比较耗时 2) 考虑使用快速比较算法 3) 增加超时时间",
        "get_diff_summary": "建议：1) 大文件差异统计耗时 2) 考虑简化统计逻辑 3) 增加超时时间",

        # 批量操作类
        "batch_read_files": "建议：1) 减少单次批量数量 2) 分批执行 3) 检查文件大小 4) 增加超时时间",
        "batch_write_files": "建议：1) 减少单次批量数量 2) 分批执行 3) 检查磁盘空间 4) 增加超时时间",
        "batch_append": "建议：1) 减少单次批量数量 2) 分批执行 3) 增加超时时间",
        "batch_delete": "建议：1) 减少单次批量数量 2) 分批执行 3) 检查文件占用 4) 增加超时时间",
        "batch_copy": "建议：1) 减少单次批量数量 2) 分批执行 3) 检查磁盘空间 4) 大文件复制增加超时时间",
        "batch_move": "建议：1) 减少单次批量数量 2) 分批执行 3) 检查目标路径 4) 增加超时时间",
        "batch_read_lines": "建议：1) 减少单次批量数量 2) 缩小读取范围 3) 分批执行 4) 增加超时时间",
        "batch_replace_lines": "建议：1) 减少单次批量数量 2) 分批执行 3) 使用临时文件 4) 增加超时时间",
        "batch_insert_lines": "建议：1) 减少单次批量数量 2) 分批执行 3) 使用临时文件 4) 增加超时时间",
        "batch_delete_lines": "建议：1) 减少单次批量数量 2) 分批执行 3) 使用临时文件 4) 增加超时时间",
        "batch_get_file_info": "建议：1) 减少单次批量数量 2) 分批执行 3) 增加超时时间",
        "batch_get_file_hash": "建议：1) 减少单次批量数量 2) 分批执行 3) 大文件使用快速算法 4) 增加超时时间",
        "batch_exists": "建议：1) 减少单次批量数量 2) 分批执行 3) 增加超时时间",
        "batch_create_snapshot": "建议：1) 减少单次批量数量 2) 分批执行 3) 检查磁盘空间 4) 增加超时时间",
        "batch_delete_snapshot": "建议：1) 减少单次批量数量 2) 分批执行 3) 增加超时时间",
    }

    def decorator(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            result = [None]
            error = [None]

            def target():
                try:
                    result[0] = func(self, *args, **kwargs)
                except Exception as e:
                    error[0] = e

            thread = threading.Thread(target=target)
            thread.daemon = True
            thread.start()
            thread.join(timeout_seconds)

            if thread.is_alive():
                suggestion = SUGGESTIONS.get(operation_type, "建议：1) 检查操作是否合理 2) 增加超时时间 3) 优化操作方式")
                return None, -4, f"命令超时：操作超过{timeout_seconds}秒未完成。{suggestion}"

            if error[0] is not None:
                raise error[0]

            return result[0]

        return wrapper

    return decorator


# ==================== FileIO 类（带超时装饰器） ====================

class FileIO:
    """
    文件IO底层实现类（带超时处理）

    所有公开方法的路径参数都要求传入绝对路径。
    所有行号从 1 开始，区间为闭区间（包含首尾行）。
    """

    def __init__(self, base_dir: Optional[str] = None, encoding: str = "utf-8"):
        self.base_dir = base_dir or os.getcwd()
        self.encoding = encoding
        self.os_type = platform.system()
        self.temp_dir = None
        # 自动识别结果缓存：path -> {signature, lines, encoding, fallback_from}
        # 不新增对外参数；同一文件反复读取时直接复用，写回也沿用同一编码。
        self._detected_encodings: Dict[str, dict] = {}

        # 快照系统
        self.snapshot_dir = os.path.join(self.base_dir, ".fileio_snapshots")
        self.index_file = os.path.join(self.snapshot_dir, "index.json")
        self._init_snapshot_system()
        self._ensure_base_dir()

    # ==================== 初始化 ====================

    def _init_snapshot_system(self):
        try:
            Path(self.snapshot_dir).mkdir(parents=True, exist_ok=True)
            if not os.path.exists(self.index_file):
                with open(self.index_file, "w", encoding="utf-8") as f:
                    json.dump({"snapshots": {}, "next_id": 1}, f, indent=2)
        except Exception as e:
            print(f"[FileIO] 初始化快照系统失败: {e}")

    def _ensure_base_dir(self):
        try:
            if self.base_dir:
                Path(self.base_dir).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"[FileIO] 创建基础目录失败: {e}")

    def _resolve_path(self, file_path: str) -> str:
        if not file_path:
            raise ValueError("文件路径不能为空")
        if not os.path.isabs(file_path):
            raise ValueError(f"路径必须是绝对路径，当前: {file_path}")
        return os.path.normpath(file_path)

    def _ensure_parent_dir(self, file_path: str):
        try:
            parent_dir = os.path.dirname(file_path)
            if parent_dir:
                Path(parent_dir).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"[FileIO] 创建父目录失败: {e}")
            raise

    def _is_hidden_file(self, file_path: str) -> bool:
        try:
            if self.os_type == "Windows":
                try:
                    import ctypes
                    FILE_ATTRIBUTE_HIDDEN = 0x02
                    attrs = ctypes.windll.kernel32.GetFileAttributesW(file_path)
                    return attrs != -1 and (attrs & FILE_ATTRIBUTE_HIDDEN)
                except:
                    return os.path.basename(file_path).startswith('.')
            else:
                return os.path.basename(file_path).startswith('.')
        except Exception:
            return False

    @staticmethod
    def _looks_like_text(text: str) -> bool:
        """拒绝「解码成功但其实读到了二进制」的假阳性结果。"""
        if not text:
            return True
        if "\x00" in text:
            return False
        sample = text[:100000]
        controls = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\t\n\r\f\v")
        return controls <= max(1, int(len(sample) * 0.02))

    @staticmethod
    def _bom_encoding(raw: bytes) -> Optional[str]:
        for bom, enc in (
            (codecs.BOM_UTF32_LE, "utf-32"),
            (codecs.BOM_UTF32_BE, "utf-32"),
            (codecs.BOM_UTF8, "utf-8-sig"),
            (codecs.BOM_UTF16_LE, "utf-16"),
            (codecs.BOM_UTF16_BE, "utf-16"),
        ):
            if raw.startswith(bom):
                return enc
        return None

    # 常用编码前序顺位：按日常使用频率排序，高置信度时直接采用第一个严格解码通过的。
    # 面板外的编码（cp949/big5/shift-jis 等）不作为自动候选，避免 gb18030 把它们
    # 「合法解码」成中文乱码；但 LLM 可通过 encoding 参数显式指定（见 _read_lines_with_fallback）。
    _ENCODING_PANEL = ("utf-8", "utf-8-sig", "gb18030")

    # 同一文件被显式切换编码超过该次数仍读不通，判定为单文件不可解析 → 指导跳过该文件
    # （由 fileio_instr 返回 unparseable/skip_file 定性提示，不终止整个任务）。
    ENCODING_SWITCH_LIMIT = 3

    @staticmethod
    def _normalize_encoding(enc: Optional[str]) -> Optional[str]:
        """把探测器/声明里的编码名归一到受控面板；不在面板内返回 None（视为无共识）。"""
        if not enc:
            return None
        e = str(enc).strip().lower().replace("_", "-")
        if e in ("utf-8", "utf8", "cp65001", "u8"):
            return "utf-8"
        if e in ("utf-8-sig", "utf8-sig"):
            return "utf-8"           # BOM 已在确定性阶段单独处理
        if e == "ascii":
            return "utf-8"           # ASCII 是 UTF-8 子集，按 utf-8 读一定正确
        if e in ("gb18030", "gbk", "gb2312", "cp936", "ms936", "gb-18030"):
            return "gb18030"
        return None

    @staticmethod
    def _snap_to_ascii_boundary(raw: bytes, pos: int, window: int) -> int:
        """把采样起点吸附到最近的 ASCII 字节（< 0x80）。

        所有多字节编码（UTF-8/GB/UTF-16）的续字节都 >= 0x80，因此任何 ASCII 字节
        都是天然的字符边界，从这里切片不会截断多字节字符。没有换行时（整份文件
        一行）同样可用空格、标点、字母等 ASCII 字节作为采样锚点。
        """
        end = min(len(raw), pos + window)
        for i in range(max(0, pos), end):
            if raw[i] < 0x80:
                return i
        return max(0, pos)

    @classmethod
    def _sample_windows(cls, raw: bytes, max_windows: int = 6,
                        width: int = 512) -> List[bytes]:
        """在文件多个散落位置取样，用于交叉验证编码判定。

        优先吸附到换行后的 ASCII 边界；**没有换行时**回退到均匀字节偏移，
        再把每个起点吸附到最近的 ASCII 字节——因此单行文件也能安全采样。
        若整份文件没有任何 ASCII 字节（极端情况），起点保持字节偏移，
        此时若恰好截断多字节字符，严格解码会失败 → 该编码候选被否决 → 弃权，
        不会返回乱码。
        """
        if not raw:
            return []
        if len(raw) <= width:
            return [raw]

        # 1) 收集换行后的位置作为优先锚点
        newline_starts = [
            i + 1 for i, b in enumerate(raw[:200000])
            if b == 0x0A and i + 1 < len(raw)
        ]
        # 2) 没有换行（或过少）时，补均匀字节偏移，保证单行文件也能多点取样
        anchors: List[int] = []
        if len(newline_starts) >= 2:
            step = max(1, len(newline_starts) // max_windows)
            anchors = newline_starts[::step][:max_windows]
        else:
            step = max(1, len(raw) // max_windows)
            anchors = list(range(0, len(raw), step))[:max_windows]
        anchors.append(max(0, len(raw) - width))

        windows: List[bytes] = []
        seen = set()
        for pos in anchors:
            start = cls._snap_to_ascii_boundary(raw, min(pos, max(0, len(raw) - width)), width)
            if start in seen:
                continue
            seen.add(start)
            # 终点同样吸附到 ASCII 边界：固定宽度窗口若在终点切断 UTF-8/DBCS
            # 多字节字符，会让该编码在窗口上严格解码失败，造成假弃权。
            end = min(len(raw), start + width)
            if end < len(raw):
                j = end
                while j < len(raw) and raw[j] >= 0x80:
                    j += 1
                end = j + 1 if j < len(raw) else len(raw)
            chunk = raw[start:end]
            if chunk:
                windows.append(chunk)
        return windows or [raw]

    def _detector_encoding(self, raw: bytes) -> Optional[str]:
        """独立探测器（charset-normalizer，可选依赖）给出第二意见。

        返回探测器报告的原始编码名（如 utf_8 / gb2312 / cp949 / big5 / cp932），
        仅做小写与下划线归一化，**不映射进受控面板**——否则面板外编码（cp949/big5）
        会被归一成 None，与「探测器不可用」混淆，导致唯一候选被直接接受而误判。
        探测器不可用或判定失败时返回 None。
        """
        try:
            from charset_normalizer import from_bytes
        except Exception:
            return None
        probe = raw
        if len(raw) > 131072:
            probe = b"\n".join(self._sample_windows(raw, max_windows=4, width=8192))[:131072]
        try:
            best = from_bytes(probe).best()
        except Exception:
            return None
        if not best:
            return None
        enc = getattr(best, "encoding", None)
        return str(enc).strip().lower().replace("_", "-") if enc else None

    @staticmethod
    def _declared_encoding(raw: bytes) -> Optional[str]:
        """读取文件内的 encoding=/charset= 声明（确定性证据，仍需共识校验）。"""
        head = raw[:4096]
        try:
            text = head.decode("ascii", errors="ignore")
        except Exception:
            return None
        m = re.search(r'(?:encoding|charset)\s*[=:]\s*["\']?([\w-]+)', text, re.I)
        return FileIO._normalize_encoding(m.group(1)) if m else None

    @staticmethod
    def _strict_decodable(raw: bytes, windows: List[bytes], enc: str) -> bool:
        """全文 + 所有采样窗口都必须严格解码成功，任一失败即否决该候选。"""
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            return False
        if not FileIO._looks_like_text(text):
            return False
        for w in windows:
            try:
                wt = w.decode(enc)
            except (UnicodeDecodeError, LookupError):
                return False
            if "\x00" in wt:
                return False
        return True

    @staticmethod
    def _abstain_message(full_path: str, reason: str, detector, declared,
                         survivors: List[str], window_count: int) -> str:
        return (
            f"编码无法确定，已弃权（不猜测、不返回乱码）: {full_path}。"
            f"[原因] {reason}。"
            f"[证据] 采样窗口 {window_count} 个；独立探测器={detector or '不可用'}；"
            f"文件内声明={declared or '无'}；严格解码通过的候选={survivors or '无'}。"
            f"[必须执行] 立即停止当前任务，向用户询问该文件的真实编码"
            f"（如 utf-8 / gbk / gb18030），得到明确答复后再继续；"
            f"不要自行更换编码重试、不要改用其他工具绕过、不要把空结果当文件内容分析。"
        )

    def _read_lines_with_fallback(self, full_path: str,
                                  encoding: Optional[str] = None) -> Tuple[List[str], str]:
        """自动识别编码并读取文本行；调用方无需指定 encoding。

        判决顺序（保守，冲突即弃权）：
          1. BOM 是确定性证据，但正文必须严格解码通过，否则弃权；
          2. 纯 ASCII 直接按 utf-8 读（子集，确定正确）；
          3. 文件内 encoding/charset 声明 + 独立探测器共识 + 严格解码；
          4. 受控面板 utf-8 / gb18030 全文+多点采样严格解码，且探测器指向一致；
          5. 以上冲突或都不成立 → 抛 EncodingAbstainError(-9)，请求用户确认。
        识别结果按文件签名缓存，写回沿用同一编码，不新增对外接口。
        """
        default_encoding = encoding or self.encoding
        # 调用方显式指定 encoding（且非默认占位）时视为「切换编码重试」，强制按它解码，
        # 这是交给 LLM 的存疑自救接口：默认不传，读到乱码才按需指定。
        forced = encoding if encoding and encoding.lower() not in ("auto", "detect") else None
        try:
            stat = os.stat(full_path)
            signature = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except OSError:
            signature = None

        cached = self._detected_encodings.get(full_path)
        if cached is not None and cached.get("signature") == signature:
            return cached["lines"], cached["encoding"]

        with open(full_path, "rb") as f:
            raw = f.read()

        # 显式指定编码：强制按该编码严格解码，不做自动判定。
        # 解码失败返回普通 -2（由上层转成可读错误），让 LLM 知道这次切换无效，可再换或停。
        if forced:
            try:
                forced_enc = codecs.lookup(forced).name
                text = raw.decode(forced_enc)
            except (LookupError, UnicodeDecodeError) as e:
                raise UnicodeDecodeError(
                    "utf-8", raw, 0, min(16, len(raw)),
                    f"按指定编码 {forced} 解码失败: {e}",
                )
            lines = io.StringIO(text.replace("\r\n", "\n").replace("\r", "\n")).readlines()
            self._detected_encodings[full_path] = {
                "signature": signature, "lines": lines, "encoding": forced_enc,
                "fallback_from": None, "forced": True,
            }
            return lines, forced_enc

        windows = self._sample_windows(raw)
        detector = self._detector_encoding(raw)          # 探测器原始编码名（可能面板外）
        detector_norm = self._normalize_encoding(detector)  # 映射进受控面板；面板外为 None
        declared = self._declared_encoding(raw)
        bom_enc = self._bom_encoding(raw)

        accepted: Optional[str] = None
        ambiguous = False
        candidates: List[str] = []
        reason: Optional[str] = None
        if bom_enc:
            # BOM 是确定性线索，但正文解码失败说明声明与内容矛盾，必须弃权
            if self._strict_decodable(raw, windows, bom_enc):
                accepted = bom_enc
            else:
                raise EncodingAbstainError(self._abstain_message(
                    full_path, f"BOM 声明 {bom_enc} 但正文无法严格解码",
                    detector, declared, [], len(windows)), raw[:16])
        elif not any(b >= 0x80 for b in raw):
            accepted = "utf-8"  # 纯 ASCII，UTF-8 子集，确定正确
        elif declared and detector_norm and declared != detector_norm:
            raise EncodingAbstainError(self._abstain_message(
                full_path, f"文件声明编码 {declared} 与探测器判定 {detector}({detector_norm}) 冲突",
                detector, declared, [], len(windows)), raw[:16])
        elif declared and detector_norm and declared == detector_norm and \
                self._strict_decodable(raw, windows, declared):
            accepted = declared
        else:
            # 前序顺位：utf-8 → utf-8-sig → gb18030。survivors 保持面板顺序，
            # 存疑时取第一个能严格解码的作为初判，而不是直接弃权。
            survivors = [e for e in self._ENCODING_PANEL
                         if self._strict_decodable(raw, windows, e)]
            if not survivors:
                # 全部候选严格解码失败：可能是二进制/未知编码，无任何可读文本 → 真正的弃权。
                raise EncodingAbstainError(self._abstain_message(
                    full_path, "所有受控候选编码均严格解码失败（可能是二进制文件）",
                    detector, declared, survivors, len(windows)), raw[:16])

            candidates = list(survivors)
            if detector_norm in self._ENCODING_PANEL:
                if detector_norm in survivors:
                    accepted = detector_norm  # 探测器与严格解码共识，高置信度
                else:
                    accepted = survivors[0]
                    ambiguous = True
                    reason = f"探测器判定 {detector}({detector_norm}) 与前序候选中可解码编码不一致"
            elif detector is not None:
                # 探测器报面板外编码（cp949/big5/shift-jis 等）。GBK 与这些编码双字节区
                # 高度重叠，字符分布无法可靠区分，故不硬判；按前序顺位取初判并标 ambiguous，
                # 由 LLM 读正文语义自行决定是否用 encoding 参数切换重试。
                accepted = survivors[0]
                ambiguous = True
                reason = f"探测器判定编码不在受控面板内（{detector}），已按前序顺位给出初判"
            elif len(survivors) == 1:
                accepted = survivors[0]  # 唯一候选且无冲突证据，采用
            else:
                # 多个候选均可解码、无独立证据区分 → 按前序顺位取第一个作初判并标记。
                accepted = survivors[0]
                ambiguous = True
                reason = "多个候选编码均可解码且缺少独立证据区分，已按前序顺位给出初判"

        # 模拟文本模式的 universal newline，保证后续按行处理行为不变
        text = raw.decode(accepted).replace("\r\n", "\n").replace("\r", "\n")
        lines = io.StringIO(text).readlines()
        # "auto" 是工具层哨兵（表示自动识别），该路径没有「从某默认编码回退」的概念，
        # 不写 fallback_from，避免生成「默认 auto/utf-8 解码失败」这类误导提示。
        is_auto = default_encoding.lower() in ("auto", "detect")
        fb = None if is_auto else (
            default_encoding if accepted.lower() != default_encoding.lower() else None
        )
        self._detected_encodings[full_path] = {
            "signature": signature,
            "lines": lines,
            "encoding": accepted,
            "fallback_from": fb,
            "ambiguous": ambiguous,
            "candidates": candidates,
            "reason": reason,
        }
        return lines, accepted

    # ==================== 核心读写 ====================

    @timeout_decorator(60, "read_file")
    def read(self, file_path: str, encoding: Optional[str] = None,
             with_line_numbers: bool = False, start_line: int = 1) -> Tuple[Union[str, dict, None], int, str]:
        try:
            if not file_path:
                return None, -3, "文件路径不能为空"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return None, -1, f"文件不存在: {full_path}"

            if not os.path.isfile(full_path):
                return None, -1, f"不是文件: {full_path}"

            lines, used_encoding = self._read_lines_with_fallback(full_path, encoding)

            if with_line_numbers:
                return {
                    "total": len(lines),
                    "lines": [
                        {"line_number": start_line + i, "content": line.rstrip('\n')}
                        for i, line in enumerate(lines)
                    ],
                    "encoding": used_encoding,
                }, 0, ""
            return "".join(lines), 0, ""

        except EncodingAbstainError as e:
            return None, ENCODING_ABSTAIN_CODE, str(e)
        except UnicodeDecodeError as e:
            return None, -2, f"编码错误: {str(e)}"
        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 读取失败: {e}")
            return None, -2, f"读取异常: {str(e)}"

    @timeout_decorator(60, "write_file")
    def write(self, file_path: str, content: str,
              encoding: Optional[str] = None, create_parents: bool = True) -> Tuple[str, int, str]:
        try:
            if not file_path:
                return "", -3, "文件路径不能为空"
            if content is None:
                return "", -3, "内容不能为None"

            full_path = self._resolve_path(file_path)
            if create_parents:
                self._ensure_parent_dir(full_path)

            encoding = encoding or self.encoding
            with open(full_path, "w", encoding=encoding) as f:
                f.write(content)

            return f"写入成功: {full_path}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 写入失败: {e}")
            return "", -2, f"写入异常: {str(e)}"

    @timeout_decorator(60, "append_file")
    def append(self, file_path: str, content: str,
               encoding: Optional[str] = None, create_parents: bool = True) -> Tuple[str, int, str]:
        try:
            if not file_path:
                return "", -3, "文件路径不能为空"
            if content is None:
                return "", -3, "内容不能为None"

            full_path = self._resolve_path(file_path)
            if create_parents:
                self._ensure_parent_dir(full_path)

            encoding = encoding or self.encoding
            with open(full_path, "a", encoding=encoding) as f:
                f.write(content)

            return f"追加成功: {full_path}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 追加失败: {e}")
            return "", -2, f"追加异常: {str(e)}"

    @timeout_decorator(120, "delete_file")
    def delete(self, file_path: str) -> Tuple[str, int, str]:
        try:
            if not file_path:
                return "", -3, "文件路径不能为空"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return f"路径不存在: {full_path}", -1, f"路径不存在: {full_path}"

            if os.path.isdir(full_path):
                shutil.rmtree(full_path)
            else:
                os.remove(full_path)
            return f"删除成功: {full_path}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 删除失败: {e}")
            return "", -2, f"删除异常: {str(e)}"

    @timeout_decorator(180, "copy_file")
    def copy(self, source: str, dest: str, create_parents: bool = True) -> Tuple[str, int, str]:
        try:
            if not source or not dest:
                return "", -3, "源路径和目标路径不能为空"

            src_full = self._resolve_path(source)
            dest_full = self._resolve_path(dest)

            if not os.path.exists(src_full):
                return f"源不存在: {src_full}", -1, f"源不存在: {src_full}"

            if create_parents:
                self._ensure_parent_dir(dest_full)

            if os.path.isdir(src_full):
                shutil.copytree(src_full, dest_full, dirs_exist_ok=True)
            else:
                shutil.copy2(src_full, dest_full)

            return f"复制成功: {src_full} -> {dest_full}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 复制失败: {e}")
            return "", -2, f"复制异常: {str(e)}"

    @timeout_decorator(180, "move_file")
    def move(self, source: str, dest: str, create_parents: bool = True) -> Tuple[str, int, str]:
        try:
            if not source or not dest:
                return "", -3, "源路径和目标路径不能为空"

            src_full = self._resolve_path(source)
            dest_full = self._resolve_path(dest)

            if not os.path.exists(src_full):
                return f"源不存在: {src_full}", -1, f"源不存在: {src_full}"

            if create_parents:
                self._ensure_parent_dir(dest_full)

            shutil.move(src_full, dest_full)
            return f"移动成功: {src_full} -> {dest_full}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 移动失败: {e}")
            return "", -2, f"移动异常: {str(e)}"

    # ==================== 行操作 ====================

    @timeout_decorator(60, "read_lines")
    def read_lines(self, file_path: str, start_line: int = 1, end_line: Optional[int] = None,
                   encoding: Optional[str] = None) -> Tuple[Optional[dict], int, str]:
        """
        读取指定行范围的内容

        Args:
            start_line: 从1开始
            end_line: 从1开始，闭区间（包含该行），不填则读到末尾
        """
        try:
            if not file_path:
                return None, -3, "文件路径不能为空"
            if start_line < 1:
                return None, -3, f"起始行号不能小于1: {start_line}"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return None, -1, f"文件不存在: {full_path}"

            if not os.path.isfile(full_path):
                return None, -1, f"不是文件: {full_path}"

            all_lines, used_encoding = self._read_lines_with_fallback(full_path, encoding)

            total = len(all_lines)

            if start_line < 1:
                start_line = 1
            if end_line is None or end_line > total:
                end_line = total
            if start_line > total:
                return {
                    "content": "",
                    "total_lines": total,
                    "start": start_line,
                    "end": end_line,
                    "line_count": 0,
                    "lines": [],
                    "encoding": used_encoding,
                }, 0, ""

            selected = all_lines[start_line - 1:end_line]

            return {
                "content": "".join(selected),
                "total_lines": total,
                "start": start_line,
                "end": end_line,
                "line_count": len(selected),
                "lines": [{"line_number": start_line + i, "content": line.rstrip('\n')}
                          for i, line in enumerate(selected)],
                "encoding": used_encoding,
            }, 0, ""

        except EncodingAbstainError as e:
            return None, ENCODING_ABSTAIN_CODE, str(e)
        except UnicodeDecodeError as e:
            return None, -2, f"编码错误: {str(e)}"
        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 读取行失败: {e}")
            return None, -2, f"读取行异常: {str(e)}"

    @timeout_decorator(120, "replace_lines")
    def replace_lines(self, file_path: str, start_line: int, end_line: Optional[int],
                      new_content: str, encoding: Optional[str] = None,
                      insert_mode: str = "replace") -> Tuple[str, int, str]:
        """
        替换指定行范围的内容

        Args:
            start_line: 从1开始
            end_line: 从1开始，闭区间（包含该行），不填则到末尾
        """
        try:
            if not file_path:
                return "", -3, "文件路径不能为空"
            if start_line < 1:
                return "", -3, f"起始行号不能小于1: {start_line}"
            if new_content is None:
                return "", -3, "新内容不能为None"
            if insert_mode not in ["replace", "insert_before", "insert_after"]:
                return "", -3, f"不支持的模式: {insert_mode}"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return f"文件不存在: {full_path}", -1, f"文件不存在: {full_path}"

            try:
                lines, read_encoding = self._read_lines_with_fallback(full_path, encoding)
            except EncodingAbstainError as e:
                return "", ENCODING_ABSTAIN_CODE, str(e)
            # 写回必须使用读取时实际成功的编码，否则会把 GBK 文件悄悄改成另一种编码
            encoding = read_encoding

            total = len(lines)

            if start_line < 1:
                start_line = 1
            if end_line is None:
                end_line = total
            if end_line > total:
                end_line = total
            if start_line > total + 1:
                return f"起始行超出范围: {start_line} > {total + 1}", -3, f"起始行超出范围: {start_line} > {total + 1}"

            new_lines = new_content.splitlines(keepends=True)
            if not new_lines:
                new_lines = ['']

            if not new_lines[-1].endswith('\n'):
                new_lines[-1] += '\n'

            if insert_mode == "replace":
                lines[start_line - 1:end_line] = new_lines
            elif insert_mode == "insert_before":
                lines[start_line - 1:start_line - 1] = new_lines
            elif insert_mode == "insert_after":
                lines[end_line:end_line] = new_lines

            with open(full_path, "w", encoding=encoding) as f:
                f.writelines(lines)

            return f"{insert_mode} 成功: 行 {start_line}-{end_line}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 替换行失败: {e}")
            return "", -2, f"替换行异常: {str(e)}"

    @timeout_decorator(120, "insert_lines")
    def insert_lines(self, file_path: str, before_line: int, content: str,
                     encoding: Optional[str] = None) -> Tuple[str, int, str]:
        """
        在指定行之前插入内容

        Args:
            before_line: 从1开始，在该行之前插入
                         例如 before_line=5 表示在第5行之前插入
        """
        return self.replace_lines(file_path, before_line, None, content, encoding, "insert_before")

    @timeout_decorator(60, "append_lines")
    def append_lines(self, file_path: str, content: str,
                     encoding: Optional[str] = None) -> Tuple[str, int, str]:
        try:
            if not file_path:
                return "", -3, "文件路径不能为空"
            if content is None:
                return "", -3, "内容不能为None"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return self.write(file_path, content, encoding)

            try:
                lines, read_encoding = self._read_lines_with_fallback(full_path, encoding)
            except EncodingAbstainError as e:
                return "", ENCODING_ABSTAIN_CODE, str(e)
            current_content = "".join(lines)
            # 追加也沿用读取成功的编码，避免改变文件原有编码
            encoding = read_encoding

            final_content = content
            if current_content and not current_content.endswith('\n'):
                final_content = '\n' + content

            msg, err_code, err_msg = self.append(file_path, final_content, encoding)
            if err_code < 0:
                return msg, err_code, err_msg

            return f"追加行成功: {full_path}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except Exception as e:
            print(f"[FileIO] 追加行失败: {e}")
            return "", -2, f"追加行异常: {str(e)}"

    @timeout_decorator(120, "delete_lines")
    def delete_lines(self, file_path: str, start_line: int, end_line: Optional[int] = None,
                     encoding: Optional[str] = None) -> Tuple[str, int, str]:
        return self.replace_lines(file_path, start_line, end_line, "", encoding, "replace")

    # ==================== 搜索功能 ====================

    @timeout_decorator(120, "search_in_file")
    def search_in_file(self, file_path: str, pattern: str, regex: bool = False,
                       case_sensitive: bool = True, encoding: Optional[str] = None) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_path:
                return None, -3, "文件路径不能为空"
            if not pattern:
                return None, -3, "搜索模式不能为空"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return None, -1, f"文件不存在: {full_path}"

            if not os.path.isfile(full_path):
                return None, -1, f"不是文件: {full_path}"

            try:
                lines, _ = self._read_lines_with_fallback(full_path, encoding)
                content = "".join(lines)
            except EncodingAbstainError as e:
                return None, ENCODING_ABSTAIN_CODE, str(e)
            except UnicodeDecodeError as e:
                return None, -2, f"编码错误: {str(e)}"
            except PermissionError as e:
                return None, -2, f"权限不足: {str(e)}"
            except Exception as e:
                return None, -2, f"读取文件异常: {str(e)}"

            if content is None or content == "":
                return {
                    "file": full_path,
                    "pattern": pattern,
                    "matches": [],
                    "total_matches": 0,
                    "matched_lines": 0
                }, 0, ""

            lines = content.splitlines()
            results = []
            total_matches = 0

            if regex:
                import re
                flags = 0 if case_sensitive else re.IGNORECASE
                for i, line in enumerate(lines, 1):
                    try:
                        matches = re.findall(pattern, line, flags)
                        if matches:
                            results.append({
                                "line_number": i,
                                "content": line,
                                "matches": matches
                            })
                            total_matches += len(matches)
                    except re.error as e:
                        return None, -3, f"正则表达式错误: {str(e)}"
            else:
                search_str = pattern if case_sensitive else pattern.lower()
                for i, line in enumerate(lines, 1):
                    line_search = line if case_sensitive else line.lower()
                    if search_str in line_search:
                        matches = []
                        start = 0
                        while True:
                            pos = line_search.find(search_str, start)
                            if pos == -1:
                                break
                            matches.append(line[pos:pos + len(pattern)])
                            start = pos + 1
                        results.append({
                            "line_number": i,
                            "content": line,
                            "matches": matches
                        })
                        total_matches += len(matches)

            return {
                "file": full_path,
                "pattern": pattern,
                "matches": results,
                "total_matches": total_matches,
                "matched_lines": len(results)
            }, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except Exception as e:
            print(f"[FileIO] 搜索失败: {e}")
            return None, -2, f"搜索异常: {str(e)}"

    @timeout_decorator(300, "search_in_files")
    def search_in_files(self, directory: str, pattern: str, file_pattern: str = "*",
                        regex: bool = False, case_sensitive: bool = True,
                        recursive: bool = True) -> Tuple[Optional[dict], int, str]:
        try:
            if not directory:
                return None, -3, "目录路径不能为空"
            if not pattern:
                return None, -3, "搜索模式不能为空"

            full_path = self._resolve_path(directory)
            if not os.path.exists(full_path):
                return None, -1, f"目录不存在: {full_path}"

            if not os.path.isdir(full_path):
                return None, -1, f"不是目录: {full_path}"

            results = {}
            total_files = 0
            matched_files = 0
            total_matches = 0
            errors = []

            path_obj = Path(full_path)
            search_pattern = f"**/{file_pattern}" if recursive else file_pattern

            for file_path in path_obj.glob(search_pattern):
                if file_path.is_file():
                    total_files += 1
                    abs_file_path = str(file_path.absolute())
                    result, err_code, err_msg = self.search_in_file(
                        abs_file_path, pattern, regex, case_sensitive
                    )
                    if err_code < 0:
                        errors.append(f"{file_path}: {err_msg}")
                        continue

                    if result and result["total_matches"] > 0:
                        results[str(file_path)] = result
                        matched_files += 1
                        total_matches += result["total_matches"]

            return {
                "directory": full_path,
                "pattern": pattern,
                "total_files": total_files,
                "matched_files": matched_files,
                "total_matches": total_matches,
                "results": results,
                "errors": errors
            }, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except Exception as e:
            print(f"[FileIO] 批量搜索失败: {e}")
            return None, -2, f"批量搜索异常: {str(e)}"

    # ==================== 文件信息 ====================

    @timeout_decorator(30, "get_file_info")
    def get_file_info(self, file_path: str) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_path:
                return None, -3, "文件路径不能为空"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return None, -1, f"文件不存在: {full_path}"

            stat = os.stat(full_path)

            info = {
                "path": full_path,
                "name": os.path.basename(full_path),
                "dir": os.path.dirname(full_path),
                "exists": True,
                "is_file": os.path.isfile(full_path),
                "is_dir": os.path.isdir(full_path),
                "size": stat.st_size,
                "size_human": self._format_size(stat.st_size),
                "created": datetime.fromtimestamp(stat.st_ctime).isoformat(),
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                "accessed": datetime.fromtimestamp(stat.st_atime).isoformat(),
                "extension": os.path.splitext(full_path)[1] if os.path.isfile(full_path) else "",
                "is_hidden": self._is_hidden_file(full_path),
                "permissions": oct(stat.st_mode)[-3:],
            }

            if info["is_file"]:
                try:
                    lines, _ = self._read_lines_with_fallback(full_path)
                    info["line_count"] = len(lines)
                except EncodingAbstainError as e:
                    info["line_count"] = -1
                    # 软信号：元信息本身可用，但正文编码无法确定，提示停止并询问用户
                    info["__encoding_abstain__"] = str(e)
                except Exception:
                    info["line_count"] = -1

            return info, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 获取信息失败: {e}")
            return None, -2, f"获取信息异常: {str(e)}"

    def _format_size(self, size: int) -> str:
        try:
            for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
                if size < 1024.0:
                    return f"{size:.2f} {unit}"
                size /= 1024.0
            return f"{size:.2f} PB"
        except Exception:
            return f"{size} B"

    @timeout_decorator(120, "get_file_hash")
    def get_file_hash(self, file_path: str, algorithm: str = "md5") -> Tuple[Optional[str], int, str]:
        try:
            if not file_path:
                return None, -3, "文件路径不能为空"
            if not algorithm:
                return None, -3, "算法不能为空"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return None, -1, f"文件不存在: {full_path}"

            if not os.path.isfile(full_path):
                return None, -1, f"不是文件: {full_path}"

            try:
                hash_func = getattr(hashlib, algorithm.lower())()
            except AttributeError:
                return None, -3, f"不支持的算法: {algorithm}"

            with open(full_path, "rb") as f:
                for chunk in iter(lambda: f.read(8192), b''):
                    hash_func.update(chunk)

            return hash_func.hexdigest(), 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 计算哈希失败: {e}")
            return None, -2, f"计算哈希异常: {str(e)}"

    @timeout_decorator(120, "is_file_changed")
    def is_file_changed(self, file_path: str, known_hash: str) -> Tuple[bool, int, str]:
        try:
            if not file_path:
                return False, -3, "文件路径不能为空"
            if not known_hash:
                return False, -3, "已知哈希不能为空"

            current_hash, err_code, err_msg = self.get_file_hash(file_path)
            if err_code < 0:
                return False, err_code, err_msg

            if current_hash is None:
                return False, -2, "获取哈希失败"

            return current_hash != known_hash, 0, ""

        except Exception as e:
            print(f"[FileIO] 检查文件变化失败: {e}")
            return False, -2, f"检查文件变化异常: {str(e)}"

    # ==================== 目录操作 ====================

    # 单次 list 返回的字符预算：服务端据此自适应决定展开几层，调用方无需传 depth。
    TREE_CHAR_BUDGET = 4000

    def _tree_pattern_match(self, name: str, pattern: str) -> bool:
        """文件匹配：支持逗号分隔的多个 glob（如 '*.c,*.h'）。"""
        if not pattern or pattern == "*":
            return True
        return any(fnmatch.fnmatch(name, p.strip()) for p in pattern.split(",") if p.strip())

    def _estimate_subtree(self, path: str, cap: int = 800) -> Tuple[int, int, int, bool]:
        """估算目录完整子树的 (字符数, 文件数, 目录数, 是否触顶截断)。

        仅 scandir 逐层计数，不建树、不缓存；节点数达 cap 即提前返回，
        保证大目录上的估算开销有上界。隐藏项也计入（客观规模信息）。
        """
        chars = files = dirs = visited = 0

        def walk(cur: str, depth: int) -> bool:
            nonlocal chars, files, dirs, visited
            try:
                with os.scandir(cur) as it:
                    items = list(it)
            except OSError:
                return True
            for e in items:
                if visited >= cap:
                    return False
                visited += 1
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    dirs += 1
                    chars += depth * 2 + len(e.name) + 46
                    if not walk(e.path, depth + 1):
                        return False
                else:
                    try:
                        size = e.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    files += 1
                    chars += depth * 2 + len(e.name) + len(str(size)) + 12
            return True

        complete = walk(path, 1)
        return chars, files, dirs, not complete

    @timeout_decorator(120, "list_dir")
    def list_dir(self, directory: str, recursive: bool = False,
                 pattern: str = "*", include_hidden: bool = False) -> Tuple[Optional[dict], int, str]:
        """自适应树形目录摘要。

        调用方只给路径（普通 ls 接口），服务端按 TREE_CHAR_BUDGET 自适应决定展开层数：
        预算内尽量展开，超出即停并在 hint 中提示指定 path 下钻。
        每行以相对根目录的完整路径标识（缩进仅作树形视觉辅助，深层同名项仍可区分，
        可直接作为 file_path 下钻），含文件大小 / 目录直接子项数与子树字符估算；
        隐藏项始终可见（标记 [hidden]），但默认不深入隐藏目录内部（传 include_hidden=true 可深入）。
        recursive 参数为旧接口兼容项，展开深度完全由服务端决定。
        """
        try:
            if not directory:
                return None, -3, "目录路径不能为空"

            full_path = self._resolve_path(directory)
            if not os.path.exists(full_path):
                return None, -1, f"目录不存在: {full_path}"
            if not os.path.isdir(full_path):
                return None, -1, f"不是目录: {full_path}"

            budget = self.TREE_CHAR_BUDGET
            entries: List[str] = []
            used = 0
            max_depth = 0
            truncated = False
            hidden_dirs_skipped = False
            unreadable = 0
            frontier: List[Tuple[str, int]] = [(full_path, 1)]

            # 根目录整体规模（供 hint 判断"全量是否过大"），带 cap 有上界
            est_chars, est_files, est_dirs, est_capped = self._estimate_subtree(full_path)

            def rel_display(p: str) -> str:
                # 相对根目录的完整路径：缩进只是视觉辅助，同名项靠路径区分，
                # 且输出可直接当作 file_path 继续下钻。
                return os.path.relpath(p, full_path).replace("\\", "/")

            while frontier and not truncated:
                cur_path, depth = frontier.pop(0)
                try:
                    with os.scandir(cur_path) as it:
                        items = list(it)
                except OSError as ex:
                    unreadable += 1
                    entries.append("  " * (depth - 1) + f"[{rel_display(cur_path)} 无法读取: {ex}]")
                    continue

                dirs, files = [], []
                for e in items:
                    hidden = e.name.startswith(".") or self._is_hidden_file(e.path)
                    try:
                        is_dir = e.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        dirs.append((e, hidden))
                    elif self._tree_pattern_match(e.name, pattern):
                        files.append((e, hidden))
                dirs.sort(key=lambda t: t[0].name)
                files.sort(key=lambda t: t[0].name)

                blocks: List[Tuple[str, Optional[str], bool]] = []
                for e, hidden in dirs:
                    sc, sf, sd, capped = self._estimate_subtree(e.path)
                    mark = " [hidden]" if hidden else ""
                    approx = f"≥{sc}" if capped else f"~{sc}"
                    cnt = "≥" if capped else ""
                    line = ("  " * (depth - 1) +
                            f"{rel_display(e.path)}/  [{cnt}{sf}文件 {cnt}{sd}子目录 | 子树{approx}字符]" + mark)
                    blocks.append((line, e.path, hidden))
                for e, hidden in files:
                    try:
                        size = e.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    mark = " [hidden]" if hidden else ""
                    line = "  " * (depth - 1) + f"{rel_display(e.path)}  {size}B" + mark
                    blocks.append((line, None, hidden))

                for line, child_path, hidden in blocks:
                    cost = len(line) + 1
                    if used + cost > budget:
                        truncated = True
                        break
                    entries.append(line)
                    used += cost
                    max_depth = max(max_depth, depth)
                    if child_path and (include_hidden or not hidden):
                        frontier.append((child_path, depth + 1))
                    elif child_path and hidden:
                        hidden_dirs_skipped = True

            # 只要结果不是目录全量，就必须在返回内容里显式声明，避免调用方误当完整清单
            reasons: List[str] = []
            if truncated:
                approx = f"≥{est_chars}" if est_capped else f"~{est_chars}"
                cnt = "≥" if est_capped else ""
                reasons.append(
                    f"受单次字符预算 {budget} 限制已截断（全量约{approx}字符，"
                    f"{cnt}{est_files}文件/{cnt}{est_dirs}目录，本次只展开到第 {max_depth} 层）"
                )
            if pattern and pattern != "*":
                reasons.append(f"按 pattern={pattern!r} 过滤，未匹配的文件未列出")
            if hidden_dirs_skipped:
                reasons.append("隐藏目录仅列出条目、未展开内部（传 include_hidden=true 可展开）")
            if unreadable:
                reasons.append(f"{unreadable} 处目录无法读取")

            full = not reasons
            notice = None
            hint = None
            if reasons:
                notice = "【非全量结果】" + "；".join(reasons) + "。"
                # 首行声明，随树内容一起被看到，而不是只藏在结构化字段里
                entries.insert(0, notice)
                used += len(notice) + 1
                hint = ("这是目录的非全量摘要，不可当作完整清单。请用 file_path 指定子目录继续下钻，"
                        "或用 pattern 缩小文件范围（如 '*.c,*.h'）；"
                        "隐藏项标记 [hidden]，需深入隐藏目录请传 include_hidden=true。")

            return {
                "path": str(full_path).replace("\\", "/"),
                "format": "adaptive_tree",
                "budget": budget,
                "used_chars": used,
                "max_depth": max_depth,
                "full": full,
                "truncated": truncated,
                "entries": entries,
                "notice": notice,
                "hint": hint,
            }, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 列表失败: {e}")
            return None, -2, f"列表异常: {str(e)}"

    @timeout_decorator(30, "mkdir")
    def mkdir(self, directory: str, recursive: bool = True, exist_ok: bool = True) -> Tuple[str, int, str]:
        try:
            if not directory:
                return "", -3, "目录路径不能为空"

            full_path = self._resolve_path(directory)
            if recursive:
                Path(full_path).mkdir(parents=True, exist_ok=exist_ok)
            else:
                Path(full_path).mkdir(exist_ok=exist_ok)
            return f"目录创建成功: {full_path}", 0, ""

        except ValueError as e:
            return "", -3, str(e)
        except PermissionError as e:
            return "", -2, f"权限不足: {str(e)}"
        except OSError as e:
            return "", -2, f"操作系统错误: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 创建目录失败: {e}")
            return "", -2, f"创建目录异常: {str(e)}"

    @timeout_decorator(30, "exists")
    def exists(self, file_path: str) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_path:
                return None, -3, "路径不能为空"

            full_path = self._resolve_path(file_path)
            exists = os.path.exists(full_path)

            return {
                "path": full_path,
                "exists": exists,
                "is_file": os.path.isfile(full_path) if exists else False,
                "is_dir": os.path.isdir(full_path) if exists else False,
                "size": os.path.getsize(full_path) if exists and os.path.isfile(full_path) else None,
            }, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 检查失败: {e}")
            return None, -2, f"检查异常: {str(e)}"

    # ==================== 快照系统 ====================

    @timeout_decorator(120, "create_snapshot")
    def create_snapshot(self, file_path: str) -> Tuple[Optional[int], int, str]:
        try:
            if not file_path:
                return None, -3, "文件路径不能为空"

            full_path = self._resolve_path(file_path)
            if not os.path.exists(full_path):
                return None, -1, f"文件不存在: {full_path}"

            if not os.path.isfile(full_path):
                return None, -1, f"不是文件: {full_path}"

            with open(self.index_file, "r", encoding="utf-8") as f:
                index = json.load(f)

            snapshot_id = index["next_id"]
            index["next_id"] += 1

            snapshot_file = os.path.join(self.snapshot_dir, f"snapshot_{snapshot_id}")
            shutil.copy2(full_path, snapshot_file)

            stat_info = os.stat(full_path)
            index["snapshots"][str(snapshot_id)] = {
                "original_path": full_path,
                "snapshot_path": snapshot_file,
                "created_at": datetime.now().isoformat(),
                "file_size": stat_info.st_size,
                "modified_at": datetime.fromtimestamp(stat_info.st_mtime).isoformat()
            }

            with open(self.index_file, "w", encoding="utf-8") as f:
                json.dump(index, f, indent=2, ensure_ascii=False)

            return snapshot_id, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except OSError as e:
            return None, -2, f"操作系统错误: {str(e)}"
        except json.JSONDecodeError as e:
            return None, -2, f"快照索引损坏: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 创建快照失败: {e}")
            return None, -2, f"创建快照异常: {str(e)}"

    @timeout_decorator(120, "restore_snapshot")
    def restore_snapshot(self, snapshot_id: int) -> Tuple[bool, int, str]:
        try:
            if snapshot_id is None:
                return False, -3, "快照ID不能为空"
            if snapshot_id < 1:
                return False, -3, f"无效的快照ID: {snapshot_id}"

            with open(self.index_file, "r", encoding="utf-8") as f:
                index = json.load(f)

            snapshot_key = str(snapshot_id)
            if snapshot_key not in index["snapshots"]:
                return False, -1, f"快照不存在: ID={snapshot_id}"

            snapshot_info = index["snapshots"][snapshot_key]
            snapshot_file = snapshot_info["snapshot_path"]
            original_path = snapshot_info["original_path"]

            if not os.path.exists(snapshot_file):
                return False, -1, f"快照文件不存在: {snapshot_file}"

            shutil.copy2(snapshot_file, original_path)
            return True, 0, ""

        except ValueError as e:
            return False, -3, str(e)
        except PermissionError as e:
            return False, -2, f"权限不足: {str(e)}"
        except OSError as e:
            return False, -2, f"操作系统错误: {str(e)}"
        except json.JSONDecodeError as e:
            return False, -2, f"快照索引损坏: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 恢复快照失败: {e}")
            return False, -2, f"恢复快照异常: {str(e)}"

    @timeout_decorator(60, "list_snapshots")
    def list_snapshots(self, file_path: Optional[str] = None) -> Tuple[Optional[List[dict]], int, str]:
        try:
            with open(self.index_file, "r", encoding="utf-8") as f:
                index = json.load(f)

            snapshots = []
            for sid, info in index["snapshots"].items():
                if file_path:
                    full_path = self._resolve_path(file_path)
                    if info["original_path"] != full_path:
                        continue

                snapshots.append({
                    "id": int(sid),
                    "created_at": info["created_at"],
                    "file_size": info["file_size"],
                    "original_path": info["original_path"],
                    "modified_at": info["modified_at"],
                    "exists": os.path.exists(info["snapshot_path"])
                })

            snapshots.sort(key=lambda x: x["created_at"], reverse=True)
            return snapshots, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except json.JSONDecodeError as e:
            return None, -1, f"快照索引损坏: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 列出快照失败: {e}")
            return None, -2, f"列出快照异常: {str(e)}"

    @timeout_decorator(60, "delete_snapshot")
    def delete_snapshot(self, snapshot_id: int) -> Tuple[bool, int, str]:
        try:
            if snapshot_id is None:
                return False, -3, "快照ID不能为空"
            if snapshot_id < 1:
                return False, -3, f"无效的快照ID: {snapshot_id}"

            with open(self.index_file, "r", encoding="utf-8") as f:
                index = json.load(f)

            snapshot_key = str(snapshot_id)
            if snapshot_key not in index["snapshots"]:
                return False, -1, f"快照不存在: ID={snapshot_id}"

            snapshot_file = index["snapshots"][snapshot_key]["snapshot_path"]
            if os.path.exists(snapshot_file):
                os.remove(snapshot_file)

            del index["snapshots"][snapshot_key]

            with open(self.index_file, "w", encoding="utf-8") as f:
                json.dump(index, f, indent=2, ensure_ascii=False)

            return True, 0, ""

        except ValueError as e:
            return False, -3, str(e)
        except PermissionError as e:
            return False, -2, f"权限不足: {str(e)}"
        except OSError as e:
            return False, -2, f"操作系统错误: {str(e)}"
        except json.JSONDecodeError as e:
            return False, -2, f"快照索引损坏: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 删除快照失败: {e}")
            return False, -2, f"删除快照异常: {str(e)}"

    @timeout_decorator(180, "cleanup_old_snapshots")
    def cleanup_old_snapshots(self, keep_count: int = 10) -> Tuple[bool, int, str]:
        try:
            if keep_count < 0:
                return False, -3, f"保留数量不能为负数: {keep_count}"

            snapshots, err_code, err_msg = self.list_snapshots()
            if err_code < 0:
                return False, err_code, err_msg

            if not snapshots:
                return True, 0, ""

            sorted_snapshots = sorted(snapshots, key=lambda x: x["id"], reverse=True)
            for snapshot in sorted_snapshots[keep_count:]:
                self.delete_snapshot(snapshot["id"])

            return True, 0, ""

        except ValueError as e:
            return False, -3, str(e)
        except Exception as e:
            print(f"[FileIO] 清理失败: {e}")
            return False, -2, f"清理异常: {str(e)}"

    # ==================== 文件差异比较 ====================

    @timeout_decorator(120, "diff_files")
    def diff_files(self, file1: str, file2: str, context_lines: int = 3) -> Tuple[Optional[dict], int, str]:
        try:
            if not file1 or not file2:
                return None, -3, "文件路径不能为空"

            path1 = self._resolve_path(file1)
            path2 = self._resolve_path(file2)

            if not os.path.exists(path1):
                return None, -1, f"文件不存在: {path1}"
            if not os.path.exists(path2):
                return None, -1, f"文件不存在: {path2}"

            if not os.path.isfile(path1):
                return None, -1, f"不是文件: {path1}"
            if not os.path.isfile(path2):
                return None, -1, f"不是文件: {path2}"

            try:
                lines1, _ = self._read_lines_with_fallback(path1)
                content1 = "".join(lines1)
            except EncodingAbstainError as e:
                return None, ENCODING_ABSTAIN_CODE, str(e)
            except Exception as e:
                return None, -2, f"读取文件1失败: {str(e)}"

            try:
                lines2, _ = self._read_lines_with_fallback(path2)
                content2 = "".join(lines2)
            except EncodingAbstainError as e:
                return None, ENCODING_ABSTAIN_CODE, str(e)
            except Exception as e:
                return None, -2, f"读取文件2失败: {str(e)}"

            lines1 = content1.splitlines()
            lines2 = content2.splitlines()

            diff = difflib.unified_diff(
                lines1, lines2,
                fromfile=file1,
                tofile=file2,
                lineterm=''
            )

            diff_lines = list(diff)

            if not diff_lines:
                return {
                    "file1": path1,
                    "file2": path2,
                    "has_diff": False,
                    "diff_lines": [],
                    "added": 0,
                    "deleted": 0,
                    "modified": 0,
                    "changes": []
                }, 0, ""

            added = 0
            deleted = 0
            for line in diff_lines:
                if line.startswith('+') and not line.startswith('+++'):
                    added += 1
                elif line.startswith('-') and not line.startswith('---'):
                    deleted += 1

            modified = min(added, deleted)
            added = max(0, added - modified)
            deleted = max(0, deleted - modified)

            changes = self._parse_diff_chunks(diff_lines)

            return {
                "file1": path1,
                "file2": path2,
                "has_diff": True,
                "diff_lines": diff_lines,
                "added": added,
                "deleted": deleted,
                "modified": modified,
                "changes": changes,
                "total_changes": added + deleted + modified
            }, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except PermissionError as e:
            return None, -2, f"权限不足: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 比较失败: {e}")
            return None, -2, f"比较异常: {str(e)}"

    def _parse_diff_chunks(self, diff_lines: List[str]) -> List[dict]:
        try:
            import re
            chunks = []
            current_chunk = None
            chunk_pattern = r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@'

            for line in diff_lines:
                match = re.match(chunk_pattern, line)
                if match:
                    if current_chunk and current_chunk.get("changes"):
                        chunks.append(current_chunk)

                    start1 = int(match.group(1))
                    count1 = int(match.group(2)) if match.group(2) else 1
                    start2 = int(match.group(3))
                    count2 = int(match.group(4)) if match.group(4) else 1

                    current_chunk = {
                        "range1": f"{start1}-{start1 + count1 - 1}",
                        "range2": f"{start2}-{start2 + count2 - 1}",
                        "changes": []
                    }
                    continue

                if current_chunk is not None:
                    if line.startswith('+') or line.startswith('-') or line.startswith(' '):
                        if line.startswith('---') or line.startswith('+++'):
                            continue
                        current_chunk["changes"].append({
                            "type": line[0] if line else ' ',
                            "content": line[1:] if line else ''
                        })

            if current_chunk and current_chunk.get("changes"):
                chunks.append(current_chunk)

            return chunks
        except Exception as e:
            print(f"[FileIO] 解析diff失败: {e}")
            return []

    @timeout_decorator(120, "diff_with_snapshot")
    def diff_with_snapshot(self, snapshot_id: int, current_file: Optional[str] = None) -> Tuple[
        Optional[dict], int, str]:
        try:
            if snapshot_id is None:
                return None, -3, "快照ID不能为空"
            if snapshot_id < 1:
                return None, -3, f"无效的快照ID: {snapshot_id}"

            with open(self.index_file, "r", encoding="utf-8") as f:
                index = json.load(f)

            snapshot_key = str(snapshot_id)
            if snapshot_key not in index["snapshots"]:
                return None, -1, f"快照不存在: ID={snapshot_id}"

            snapshot_info = index["snapshots"][snapshot_key]
            snapshot_file = snapshot_info["snapshot_path"]
            original_path = snapshot_info["original_path"]

            if not os.path.exists(snapshot_file):
                return None, -1, f"快照文件不存在: {snapshot_file}"

            if current_file:
                current = self._resolve_path(current_file)
            else:
                current = original_path

            if not os.path.exists(current):
                return None, -1, f"当前文件不存在: {current}"

            return self.diff_files(snapshot_file, current)

        except ValueError as e:
            return None, -3, str(e)
        except json.JSONDecodeError as e:
            return None, -2, f"快照索引损坏: {str(e)}"
        except Exception as e:
            print(f"[FileIO] 快照比较失败: {e}")
            return None, -2, f"快照比较异常: {str(e)}"

    @timeout_decorator(120, "get_diff_summary")
    def get_diff_summary(self, file1: str, file2: str) -> Tuple[Optional[str], int, str]:
        try:
            if not file1 or not file2:
                return None, -3, "文件路径不能为空"

            result, err_code, err_msg = self.diff_files(file1, file2)

            if err_code < 0:
                return None, err_code, err_msg

            if result is None:
                return None, -2, "获取差异结果为空"

            if not result.get("has_diff", False):
                return "文件相同", 0, ""

            summary = f"""
差异摘要:
  文件1: {result['file1']}
  文件2: {result['file2']}
  新增: {result['added']} 行
  删除: {result['deleted']} 行
  修改: {result['modified']} 行
  总变更: {result['total_changes']} 行
  变更块: {len(result['changes'])} 个""".strip()

            return summary, 0, ""

        except ValueError as e:
            return None, -3, str(e)
        except Exception as e:
            print(f"[FileIO] 获取差异摘要异常: {e}")
            return None, -2, f"获取差异摘要异常: {str(e)}"

    # ==================== 批量操作 ====================

    @timeout_decorator(180, "batch_read_files")
    def batch_read_files(self, file_paths: List[str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_paths:
                return None, -1, "文件路径列表不能为空"
            if not isinstance(file_paths, list):
                return None, -1, "file_paths 必须是列表"

            results = {}
            success_count = 0
            failed = []
            errors = []

            for file_path in file_paths:
                content, err_code, err_msg = self.read(file_path)
                if err_code == 0 and content is not None:
                    results[file_path] = content
                    success_count += 1
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "results": results,
                "success": success_count,
                "failed": failed,
                "errors": errors,
                "total": len(file_paths)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量读取失败: {e}")
            return None, -2, f"批量读取异常: {str(e)}"

    @timeout_decorator(180, "batch_write_files")
    def batch_write_files(self, files: Dict[str, str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not files:
                return None, -1, "文件内容映射不能为空"
            if not isinstance(files, dict):
                return None, -1, "files 必须是字典"

            success_files = []
            failed = []
            errors = []

            for file_path, content in files.items():
                msg, err_code, err_msg = self.write(file_path, content)
                if err_code == 0:
                    success_files.append(file_path)
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "success_files": success_files,
                "success": len(success_files),
                "failed": failed,
                "errors": errors,
                "total": len(files)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量写入失败: {e}")
            return None, -2, f"批量写入异常: {str(e)}"

    @timeout_decorator(180, "batch_append")
    def batch_append(self, files: Dict[str, str], encoding: Optional[str] = None,
                     create_parents: bool = True) -> Tuple[Optional[dict], int, str]:
        try:
            if not files:
                return None, -1, "文件内容映射不能为空"
            if not isinstance(files, dict):
                return None, -1, "files 必须是字典"

            success_files = []
            failed = []
            errors = []

            for file_path, content in files.items():
                msg, err_code, err_msg = self.append(file_path, content, encoding, create_parents)
                if err_code == 0:
                    success_files.append(file_path)
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "success_files": success_files,
                "success": len(success_files),
                "failed": failed,
                "errors": errors,
                "total": len(files)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量追加失败: {e}")
            return None, -2, f"批量追加异常: {str(e)}"

    @timeout_decorator(180, "batch_delete")
    def batch_delete(self, file_paths: List[str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_paths:
                return None, -1, "文件路径列表不能为空"
            if not isinstance(file_paths, list):
                return None, -1, "file_paths 必须是列表"

            success_files = []
            failed = []
            errors = []

            for file_path in file_paths:
                msg, err_code, err_msg = self.delete(file_path)
                if err_code == 0:
                    success_files.append(file_path)
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "success_files": success_files,
                "success": len(success_files),
                "failed": failed,
                "errors": errors,
                "total": len(file_paths)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量删除失败: {e}")
            return None, -2, f"批量删除异常: {str(e)}"

    @timeout_decorator(300, "batch_copy")
    def batch_copy(self, pairs: Dict[str, str], create_parents: bool = True) -> Tuple[Optional[dict], int, str]:
        try:
            if not pairs:
                return None, -1, "复制映射不能为空"
            if not isinstance(pairs, dict):
                return None, -1, "pairs 必须是字典"

            success_files = []
            failed = []
            errors = []

            for source, dest in pairs.items():
                msg, err_code, err_msg = self.copy(source, dest, create_parents)
                if err_code == 0:
                    success_files.append({"source": source, "dest": dest})
                else:
                    failed.append({"source": source, "dest": dest})
                    errors.append(f"{source} -> {dest}: {err_msg}")

            return {
                "success_files": success_files,
                "success": len(success_files),
                "failed": failed,
                "errors": errors,
                "total": len(pairs)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量复制失败: {e}")
            return None, -2, f"批量复制异常: {str(e)}"

    @timeout_decorator(300, "batch_move")
    def batch_move(self, pairs: Dict[str, str], create_parents: bool = True) -> Tuple[Optional[dict], int, str]:
        try:
            if not pairs:
                return None, -1, "移动映射不能为空"
            if not isinstance(pairs, dict):
                return None, -1, "pairs 必须是字典"

            success_files = []
            failed = []
            errors = []

            for source, dest in pairs.items():
                msg, err_code, err_msg = self.move(source, dest, create_parents)
                if err_code == 0:
                    success_files.append({"source": source, "dest": dest})
                else:
                    failed.append({"source": source, "dest": dest})
                    errors.append(f"{source} -> {dest}: {err_msg}")

            return {
                "success_files": success_files,
                "success": len(success_files),
                "failed": failed,
                "errors": errors,
                "total": len(pairs)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量移动失败: {e}")
            return None, -2, f"批量移动异常: {str(e)}"

    @timeout_decorator(180, "batch_read_lines")
    def batch_read_lines(self, files: List[Dict]) -> Tuple[Optional[dict], int, str]:
        """
        批量读取多个文件的指定行范围

        参数格式: [
            {"file_path": 绝对路径, "start": 行号(从1开始), "end": 行号(从1开始)},
            ...
        ]
        start 和 end 均为必填，闭区间（包含首尾行）
        """
        try:
            if not files:
                return None, -1, "文件配置不能为空"
            if not isinstance(files, list):
                return None, -1, "files 必须是数组"

            results = {}
            failed = []
            errors = []

            for idx, item in enumerate(files):
                if not isinstance(item, dict):
                    failed.append(str(item))
                    errors.append(f"第{idx}项不是 dict: {item}")
                    continue

                file_path = item.get("file_path")
                start_line = item.get("start")
                end_line = item.get("end")

                if not file_path:
                    failed.append(str(item))
                    errors.append(f"第{idx}项缺少 file_path")
                    continue
                if start_line is None:
                    failed.append(file_path)
                    errors.append(f"{file_path}: 缺少 start")
                    continue
                if end_line is None:
                    failed.append(file_path)
                    errors.append(f"{file_path}: 缺少 end")
                    continue

                # 编码由底层自动识别，不依赖调用方逐项指定
                data, err_code, err_msg = self.read_lines(file_path, start_line, end_line)
                if err_code == 0:
                    if file_path not in results:
                        results[file_path] = []
                    results[file_path].append(data)
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            if len(results) == 1:
                only_path = list(results.keys())[0]
                if len(results[only_path]) == 1:
                    return {"results": {only_path: results[only_path][0]}}, 0, ""

            return {
                "results": results,
                "success": len(results),
                "failed": failed,
                "errors": errors,
                "total": len(files)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量读取行失败: {e}")
            return None, -2, f"批量读取行异常: {str(e)}"

    @timeout_decorator(300, "batch_replace_lines")
    def batch_replace_lines(self, files: List[Dict]) -> Tuple[Optional[dict], int, str]:
        """
        批量替换多个文件的指定行范围

        参数格式: [
            {"file_path": 绝对路径, "start": 行号(从1开始), "end": 行号(从1开始), "new_content": 内容, "insert_mode": 可选},
            ...
        ]
        start 和 end 均为必填，闭区间（包含首尾行）
        支持同一文件路径出现多次，按 start 从大到小排序执行（避免行号偏移）
        """
        try:
            if not files:
                return None, -1, "文件配置不能为空"
            if not isinstance(files, list):
                return None, -1, "files 必须是数组"

            # 按文件路径分组，并校验必填字段
            grouped = {}
            for idx, item in enumerate(files):
                if not isinstance(item, dict):
                    continue

                file_path = item.get("file_path")
                start_line = item.get("start")
                end_line = item.get("end")
                new_content = item.get("new_content")

                if not file_path:
                    continue
                if start_line is None:
                    continue
                if end_line is None:
                    continue
                if new_content is None:
                    continue

                if file_path not in grouped:
                    grouped[file_path] = []
                item["_index"] = idx
                grouped[file_path].append(item)

            results = {}
            failed = []
            errors = []

            for file_path, items in grouped.items():
                # 按 start 从大到小排序（先改后面的，避免行号偏移）
                sorted_items = sorted(items, key=lambda x: x.get("start", 0), reverse=True)

                file_results = []
                for item in sorted_items:
                    start_line = item.get("start")
                    end_line = item.get("end")
                    new_content = item.get("new_content")
                    insert_mode = item.get("insert_mode", "replace")
                    encoding = item.get("encoding")

                    msg, err_code, err_msg = self.replace_lines(
                        file_path, start_line, end_line, new_content, encoding, insert_mode
                    )
                    if err_code == 0:
                        file_results.append({
                            "index": item.get("_index", -1),
                            "start": start_line,
                            "end": end_line,
                            "success": True,
                            "message": msg
                        })
                    else:
                        file_results.append({
                            "index": item.get("_index", -1),
                            "start": start_line,
                            "end": end_line,
                            "success": False,
                            "error": err_msg
                        })

                if any(not r.get("success", False) for r in file_results):
                    failed.append(file_path)
                    errors.extend([
                        f"{file_path} 第{r.get('index', -1)}个: {r.get('error', '')}"
                        for r in file_results if not r.get("success", False)
                    ])

                results[file_path] = file_results

            return {
                "results": results,
                "success": len(results) - len(failed),
                "failed": failed,
                "errors": errors,
                "total": len(grouped)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量替换行失败: {e}")
            return None, -2, f"批量替换行异常: {str(e)}"

    @timeout_decorator(300, "batch_insert_lines")
    def batch_insert_lines(self, files: List[Dict]) -> Tuple[Optional[dict], int, str]:
        """
        批量在多个文件的指定行之前插入内容

        参数格式: [
            {"file_path": 绝对路径, "before_line": 行号(从1开始), "content": 内容, "encoding": 可选},
            ...
        ]
        before_line: 在该行之前插入（该行向后挤）
        支持同一文件路径出现多次，按 before_line 从大到小排序执行（避免行号偏移）
        """
        try:
            if not files:
                return None, -1, "文件配置不能为空"
            if not isinstance(files, list):
                return None, -1, "files 必须是数组"

            # 按文件路径分组，并校验必填字段
            grouped = {}
            for idx, item in enumerate(files):
                if not isinstance(item, dict):
                    continue

                file_path = item.get("file_path")
                before_line = item.get("before_line")
                content = item.get("content")

                if not file_path:
                    continue
                if before_line is None:
                    continue
                if content is None:
                    continue

                if file_path not in grouped:
                    grouped[file_path] = []
                item["_index"] = idx
                grouped[file_path].append(item)

            results = {}
            failed = []
            errors = []

            for file_path, items in grouped.items():
                # 按 before_line 从大到小排序（先插后面的，避免行号偏移）
                sorted_items = sorted(items, key=lambda x: x.get("before_line", 0), reverse=True)

                file_results = []
                for item in sorted_items:
                    before_line = item.get("before_line")
                    content = item.get("content")
                    encoding = item.get("encoding")

                    msg, err_code, err_msg = self.insert_lines(file_path, before_line, content, encoding)
                    if err_code == 0:
                        file_results.append({
                            "index": item.get("_index", -1),
                            "before_line": before_line,
                            "success": True,
                            "message": msg
                        })
                    else:
                        file_results.append({
                            "index": item.get("_index", -1),
                            "before_line": before_line,
                            "success": False,
                            "error": err_msg
                        })

                if any(not r.get("success", False) for r in file_results):
                    failed.append(file_path)
                    errors.extend([
                        f"{file_path} 第{r.get('index', -1)}个: {r.get('error', '')}"
                        for r in file_results if not r.get("success", False)
                    ])

                results[file_path] = file_results

            return {
                "results": results,
                "success": len(results) - len(failed),
                "failed": failed,
                "errors": errors,
                "total": len(grouped)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量插入行失败: {e}")
            return None, -2, f"批量插入行异常: {str(e)}"

    @timeout_decorator(300, "batch_delete_lines")
    def batch_delete_lines(self, files: List[Dict]) -> Tuple[Optional[dict], int, str]:
        """
        批量删除多个文件的指定行范围

        参数格式: [
            {"file_path": 绝对路径, "start": 行号(从1开始), "end": 行号(从1开始), "encoding": 可选},
            ...
        ]
        start 和 end 均为必填，闭区间（包含首尾行）
        支持同一文件路径出现多次，按 start 从大到小排序执行（避免行号偏移）
        """
        try:
            if not files:
                return None, -1, "文件配置不能为空"
            if not isinstance(files, list):
                return None, -1, "files 必须是数组"

            # 按文件路径分组，并校验必填字段
            grouped = {}
            for idx, item in enumerate(files):
                if not isinstance(item, dict):
                    continue

                file_path = item.get("file_path")
                start_line = item.get("start")
                end_line = item.get("end")

                if not file_path:
                    continue
                if start_line is None:
                    continue
                if end_line is None:
                    continue

                if file_path not in grouped:
                    grouped[file_path] = []
                item["_index"] = idx
                grouped[file_path].append(item)

            results = {}
            failed = []
            errors = []

            for file_path, items in grouped.items():
                # 按 start 从大到小排序（先删后面的，避免行号偏移）
                sorted_items = sorted(items, key=lambda x: x.get("start", 0), reverse=True)

                file_results = []
                for item in sorted_items:
                    start_line = item.get("start")
                    end_line = item.get("end")
                    encoding = item.get("encoding")

                    msg, err_code, err_msg = self.delete_lines(file_path, start_line, end_line, encoding)
                    if err_code == 0:
                        file_results.append({
                            "index": item.get("_index", -1),
                            "start": start_line,
                            "end": end_line,
                            "success": True,
                            "message": msg
                        })
                    else:
                        file_results.append({
                            "index": item.get("_index", -1),
                            "start": start_line,
                            "end": end_line,
                            "success": False,
                            "error": err_msg
                        })

                if any(not r.get("success", False) for r in file_results):
                    failed.append(file_path)
                    errors.extend([
                        f"{file_path} 第{r.get('index', -1)}个: {r.get('error', '')}"
                        for r in file_results if not r.get("success", False)
                    ])

                results[file_path] = file_results

            return {
                "results": results,
                "success": len(results) - len(failed),
                "failed": failed,
                "errors": errors,
                "total": len(grouped)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量删除行失败: {e}")
            return None, -2, f"批量删除行异常: {str(e)}"

    @timeout_decorator(180, "batch_get_file_info")
    def batch_get_file_info(self, file_paths: List[str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_paths:
                return None, -1, "文件路径列表不能为空"
            if not isinstance(file_paths, list):
                return None, -1, "file_paths 必须是列表"

            results = {}
            failed = []
            errors = []

            for file_path in file_paths:
                data, err_code, err_msg = self.get_file_info(file_path)
                if err_code == 0:
                    results[file_path] = data
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "results": results,
                "success": len(results),
                "failed": failed,
                "errors": errors,
                "total": len(file_paths)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量获取信息失败: {e}")
            return None, -2, f"批量获取信息异常: {str(e)}"

    @timeout_decorator(300, "batch_get_file_hash")
    def batch_get_file_hash(self, files: Dict[str, str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not files:
                return None, -1, "文件配置不能为空"
            if not isinstance(files, dict):
                return None, -1, "files 必须是字典"

            results = {}
            failed = []
            errors = []

            for file_path, algorithm in files.items():
                data, err_code, err_msg = self.get_file_hash(file_path, algorithm)
                if err_code == 0:
                    results[file_path] = {"hash": data, "algorithm": algorithm}
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "results": results,
                "success": len(results),
                "failed": failed,
                "errors": errors,
                "total": len(files)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量计算哈希失败: {e}")
            return None, -2, f"批量计算哈希异常: {str(e)}"

    @timeout_decorator(120, "batch_exists")
    def batch_exists(self, file_paths: List[str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_paths:
                return None, -1, "文件路径列表不能为空"
            if not isinstance(file_paths, list):
                return None, -1, "file_paths 必须是列表"

            results = {}
            failed = []
            errors = []

            for file_path in file_paths:
                data, err_code, err_msg = self.exists(file_path)
                if err_code == 0:
                    results[file_path] = data
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "results": results,
                "success": len(results),
                "failed": failed,
                "errors": errors,
                "total": len(file_paths)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量检查存在性失败: {e}")
            return None, -2, f"批量检查存在性异常: {str(e)}"

    @timeout_decorator(300, "batch_create_snapshot")
    def batch_create_snapshot(self, file_paths: List[str]) -> Tuple[Optional[dict], int, str]:
        try:
            if not file_paths:
                return None, -1, "文件路径列表不能为空"
            if not isinstance(file_paths, list):
                return None, -1, "file_paths 必须是列表"

            results = {}
            failed = []
            errors = []

            for file_path in file_paths:
                snapshot_id, err_code, err_msg = self.create_snapshot(file_path)
                if err_code == 0:
                    results[file_path] = {"snapshot_id": snapshot_id}
                else:
                    failed.append(file_path)
                    errors.append(f"{file_path}: {err_msg}")

            return {
                "results": results,
                "success": len(results),
                "failed": failed,
                "errors": errors,
                "total": len(file_paths)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量创建快照失败: {e}")
            return None, -2, f"批量创建快照异常: {str(e)}"

    @timeout_decorator(180, "batch_delete_snapshot")
    def batch_delete_snapshot(self, snapshot_ids: List[int]) -> Tuple[Optional[dict], int, str]:
        try:
            if not snapshot_ids:
                return None, -1, "快照ID列表不能为空"
            if not isinstance(snapshot_ids, list):
                return None, -1, "snapshot_ids 必须是列表"

            results = {}
            failed = []
            errors = []

            for snapshot_id in snapshot_ids:
                success, err_code, err_msg = self.delete_snapshot(snapshot_id)
                if err_code == 0 and success:
                    results[snapshot_id] = {"success": True}
                else:
                    failed.append(snapshot_id)
                    errors.append(f"ID={snapshot_id}: {err_msg}")

            return {
                "results": results,
                "success": len(results),
                "failed": failed,
                "errors": errors,
                "total": len(snapshot_ids)
            }, 0, ""

        except Exception as e:
            print(f"[FileIO] 批量删除快照失败: {e}")
            return None, -2, f"批量删除快照异常: {str(e)}"

    # ==================== 工具方法 ====================

    def get_temp_dir(self) -> str:
        try:
            if self.temp_dir is None:
                self.temp_dir = tempfile.mkdtemp(prefix="fileio_")
            return self.temp_dir
        except Exception as e:
            print(f"[FileIO] 创建临时目录失败: {e}")
            return tempfile.gettempdir()

    def cleanup_temp(self):
        try:
            if self.temp_dir and os.path.exists(self.temp_dir):
                shutil.rmtree(self.temp_dir)
                self.temp_dir = None
        except Exception as e:
            print(f"[FileIO] 清理临时目录失败: {e}")

    def drop(self):
        try:
            self.cleanup_temp()
        except Exception as e:
            print(f"[FileIO] 释放资源失败: {e}")