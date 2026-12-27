"""
请求日志类、消息提取、持久化日志相关
【模块文件名：_logger.py】
控制台输出轻量化，磁盘jsonl保留完整信息
支持 log_level="none" 彻底关闭日志，最低运行开销
"""
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional
import re
import os

from ._config import GATEWAY_CONFIG, log
try:
    from ...agent_config import resolve_platform_path
except Exception:  # pragma: no cover - 独立运行时不依赖 agent_config
    resolve_platform_path = None

def extract_message_content(message: Dict[str, Any], max_len: int = 300) -> str:
    if max_len == 0:
        max_len = 99999
    content = message.get("content", "")

    tool_calls = message.get("tool_calls", [])
    if tool_calls:
        tools = []
        for tc in tool_calls:
            func = tc.get("function", {})
            name = func.get("name", "unknown")
            args = func.get("arguments", "{}")
            try:
                args_dict = json.loads(args)
                if "path" in args_dict:
                    path = args_dict["path"]
                    filename = path.split("/")[-1] if "/" in path else path
                    tools.append(f"{name}({filename})")
                elif "command" in args_dict:
                    cmd = args_dict["command"][:40]
                    tools.append(f"{name}({cmd}...)")
                else:
                    tools.append(name)
            except Exception:
                tools.append(name)
        return f"🔧 {', '.join(tools)}"

    if content is None or content == "" or content == "None":
        return "(无文本)"

    if isinstance(content, str):
        if len(content) > max_len:
            return content[:max_len] + "..."
        return content

    if isinstance(content, list):
        result_parts = []
        for item in content:
            if not isinstance(item, dict):
                result_parts.append(f"[未知类型: {item}]")
                continue
            item_type = item.get("type", "unknown")
            if item_type == "text":
                text = item.get("text", "")
                if text:
                    if "```json" in text:
                        match = re.search(r'```\s*\n\n(?:\[[^\]]+\]\s*)?(.+?)$', text, re.DOTALL)
                        if match:
                            actual_msg = match.group(1).strip()
                            if actual_msg:
                                text = actual_msg
                        else:
                            match = re.search(r']\s*(.+?)$', text)
                            if match:
                                actual_msg = match.group(1).strip()
                                if actual_msg:
                                    text = actual_msg
                    if len(text) > max_len:
                        text = text[:max_len] + "..."
                    result_parts.append(text)
            elif item_type == "image_url":
                result_parts.append("[📷 图片]")
            elif item_type == "file":
                filename = item.get("file_name", item.get("name", "未知文件"))
                result_parts.append(f"[📎 文件: {filename}]")
            elif item_type == "tool_result":
                result_content = item.get("content", "")[:100]
                result_parts.append(f"[🔧 工具结果: {result_content}...]")
            else:
                result_parts.append(f"[{item_type}]")
        if result_parts:
            return " ".join(result_parts)
        else:
            return f"[多模态内容 {len(content)}项]"

    return str(content)[:max_len]


def extract_delta_text(delta: Dict[str, Any]) -> str:
    if not delta:
        return ""
    content = delta.get("content", "")
    if content:
        return content
    reasoning_content = delta.get("reasoning_content", "")
    if reasoning_content:
        return reasoning_content
    reasoning = delta.get("reasoning", "")
    if reasoning:
        return reasoning
    return ""


_SANITIZE_URL_MAX_LEN = 200


def _sanitize_media_url(url: str) -> str:
    if url.startswith("data:"):
        head = url.split(",", 1)[0]
        return f"{head},<omitted {len(url)} chars>"
    if len(url) > _SANITIZE_URL_MAX_LEN:
        return url[:_SANITIZE_URL_MAX_LEN] + f"...<truncated total {len(url)} chars>"
    return url


def sanitize_for_log(value: Any) -> Any:
    """
    日志脱敏：返回新结构（不改动原对象），把多模态内联 base64 替换为占位说明，
    避免 data URL / input_audio.data / b64_json 撑爆控制台与 jsonl 日志。
    纯文本消息内容保持原样，不影响原有日志可读性。
    """
    if isinstance(value, list):
        return [sanitize_for_log(item) for item in value]
    if not isinstance(value, dict):
        return value
    utype = value.get("type")
    out: Dict[str, Any] = {}
    for key, item in value.items():
        if utype in ("image_url", "video_url", "audio_url") and key == utype and isinstance(item, dict):
            item_copy = dict(item)
            if isinstance(item_copy.get("url"), str):
                item_copy["url"] = _sanitize_media_url(item_copy["url"])
            out[key] = item_copy
        elif utype == "input_audio" and key == "input_audio" and isinstance(item, dict):
            item_copy = dict(item)
            if isinstance(item_copy.get("data"), str):
                item_copy["data"] = f"<omitted {len(item_copy['data'])} chars base64>"
            out[key] = item_copy
        elif key == "b64_json" and isinstance(item, str) and len(item) > 120:
            out[key] = f"<omitted {len(item)} chars base64>"
        else:
            out[key] = sanitize_for_log(item)
    return out


def get_default_log_path() -> Path:
    """
    获取默认日志路径
    基于当前文件所在位置，在当前文件所在目录下创建 logs 文件夹
    """
    # 获取当前文件所在目录
    current_file = Path(__file__).resolve()
    current_dir = current_file.parent

    # 直接在当前文件所在目录下创建 logs
    return current_dir / "logs"


def get_log_path_from_config() -> Path:
    """
    从配置获取日志路径
    优先级：
    1. ai_router.logging.persist_path（配置中的路径）
    2. 默认路径（基于当前文件位置计算）
    """
    # 从配置中获取 logging 配置
    logging_config = GATEWAY_CONFIG.get("logging", {})
    log_path_config = logging_config.get("persist_path", "")
    if resolve_platform_path is not None:
        # 非 Windows 忽略配置里的 Windows 盘符路径，回退到默认日志目录
        log_path_config = resolve_platform_path(log_path_config, fallback="") or ""

    if log_path_config:
        # 如果是绝对路径
        if os.path.isabs(log_path_config):
            path = Path(log_path_config)
            try:
                path.mkdir(parents=True, exist_ok=True)
                return path
            except Exception as e:
                log(f"[WARNING] 无法创建配置的日志目录 {log_path_config}: {e}", "WARNING")
                return get_default_log_path()
        else:
            # 相对路径：相对于项目根目录
            default_path = get_default_log_path()
            project_root = default_path.parent
            path = project_root / log_path_config
            try:
                path.mkdir(parents=True, exist_ok=True)
                return path
            except Exception as e:
                log(f"[WARNING] 无法创建配置的相对日志目录 {log_path_config}: {e}", "WARNING")
                return default_path

    # 配置为空，使用默认路径
    return get_default_log_path()


class DebugRequestLogger:
    def __init__(self, persist_to_disk: bool, persist_path: Path):
        self._request_counter = 0
        self._lock = threading.Lock()
        self._internal_conversion = False
        self._stream_states: Dict[int, Dict[str, Any]] = {}

        self._persist_to_disk = persist_to_disk
        self._persist_path = persist_path
        self._file_handle = None
        self._current_log_file: Optional[Path] = None
        self._file_lock = threading.Lock()

        # 在初始化时决定是否创建文件句柄
        if self._persist_to_disk:
            self._file_handle = self._setup_persistence()

    def _setup_persistence(self):
        """创建日志目录和文件，返回文件句柄"""
        try:
            # 关键判断：log_level 为 none 时不创建
            log_level = GATEWAY_CONFIG.get("log_level", "full")
            if log_level == "none":
                return None

            # 创建目录
            self._persist_path.mkdir(parents=True, exist_ok=True)

            # 创建日志文件
            date_str = datetime.now().strftime("%Y%m%d")
            session_id = datetime.now().strftime("%H%M%S_%f")[:-3]
            self._current_log_file = self._persist_path / f"debug_log_{date_str}_{session_id}.jsonl"

            # 打开文件句柄（追加模式）
            f = open(self._current_log_file, 'a', encoding='utf-8')

            # 写入会话开始
            f.write(json.dumps({
                "type": "session_start",
                "timestamp": datetime.now().isoformat(),
                "session_id": session_id,
                "log_path": str(self._persist_path)
            }, ensure_ascii=False) + '\n')
            f.flush()

            log(f"[DEBUG] 日志持久化已启用，保存路径: {self._current_log_file}", "INFO")
            return f

        except Exception as e:
            log(f"[WARNING] 无法创建日志目录: {e}", "WARNING")
            self._persist_to_disk = False
            return None

    def _write_to_file(self, data: Dict[str, Any]):
        """写入数据到文件（如果文件句柄存在）"""
        if self._file_handle is None:
            return

        with self._file_lock:
            try:
                self._file_handle.write(json.dumps(data, ensure_ascii=False) + '\n')
                self._file_handle.flush()
            except Exception as e:
                log(f"[WARNING] 写入日志文件失败: {e}", "WARNING")

    def _should_log(self) -> bool:
        """检查是否应该记录日志"""
        log_level = GATEWAY_CONFIG.get("log_level", "full")
        if log_level == "none":
            return False
        return not self._internal_conversion

    def set_internal_conversion(self, is_conversion: bool):
        self._internal_conversion = is_conversion

    @staticmethod
    def _now() -> float:
        return time.time()

    @staticmethod
    def _timestamp() -> str:
        return datetime.now().strftime("%H:%M:%S")

    def log_request(self, request_body: Dict[str, Any]) -> Optional[int]:
        if not self._should_log():
            return None

        with self._lock:
            self._request_counter += 1
            req_id = self._request_counter

        log_level = GATEWAY_CONFIG.get("log_level", "full")
        timestamp = self._timestamp()
        model = request_body.get("model", "unknown")
        messages = request_body.get("messages", [])
        stream = request_body.get("stream", False)
        thinking_enabled = request_body.get("thinking_enabled")
        tools = request_body.get("tools")

        self._stream_states[req_id] = {
            "start_time": self._now(),
            "first_chunk_time": None,
            "chunk_count": 0,
            "raw_bytes": 0,
            "done_received": False,
            "user_output_started": False,
            "finish_reason": None,
            "accumulated_content": "",
            "accumulated_tool_calls": [],
        }

        persist_data: Dict[str, Any] = {
            "type": "request",
            "req_id": req_id,
            "timestamp": datetime.now().isoformat(),
            "model": model,
            "stream": stream,
            "thinking_enabled": thinking_enabled,
            "messages": sanitize_for_log(messages),
            "tools": tools,
        }

        thinking_str = f" think:{thinking_enabled}" if thinking_enabled is not None else ""
        user_preview = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user_preview = extract_message_content(msg, 120)
                break

        tools_str = ""
        if tools:
            tool_names = [t.get("function", {}).get("name", "unknown") for t in tools]
            tools_str = f" tools:[{', '.join(tool_names)}]"

        if log_level == "compact":
            print(f"[{timestamp}] ▶ #{req_id} {model} stream={stream}{thinking_str}{tools_str} | Q:{user_preview}")
        else:
            print(f"[{timestamp}] ▶ #{req_id} model={model} stream={stream}{thinking_str}{tools_str}")
            if user_preview:
                print(f"  Query: {user_preview}")

        persist_data["user_message_preview"] = user_preview
        self._write_to_file(persist_data)
        return req_id

    def log_stream_open(self, req_id: int):
        if not self._should_log():
            return
        timestamp = self._timestamp()
        print(f"[{timestamp}] ⇄ STREAM OPEN #{req_id}")
        persist_data: Dict[str, Any] = {
            "type": "stream_open",
            "req_id": req_id,
            "timestamp": datetime.now().isoformat()
        }
        self._write_to_file(persist_data)

    def log_first_token(self, req_id: int):
        if not self._should_log():
            return
        state = self._stream_states.get(req_id)
        if not state or state["first_chunk_time"] is not None:
            return
        now = self._now()
        state["first_chunk_time"] = now
        ttfb = now - state["start_time"]
        timestamp = self._timestamp()
        print(f"[{timestamp}] ⇄ #{req_id} FIRST TOKEN ttfb={ttfb:.2f}s")
        persist_data: Dict[str, Any] = {
            "type": "first_token",
            "req_id": req_id,
            "ttfb": ttfb,
            "timestamp": datetime.now().isoformat()
        }
        self._write_to_file(persist_data)

    def log_user_stream_commit(self, req_id: int):
        if not self._should_log():
            return
        state = self._stream_states.get(req_id)
        if not state or state["user_output_started"]:
            return
        state["user_output_started"] = True
        timestamp = self._timestamp()
        print(f"[{timestamp}] ⇄ #{req_id} USER OUTPUT START")
        persist_data: Dict[str, Any] = {
            "type": "user_commit",
            "req_id": req_id,
            "timestamp": datetime.now().isoformat()
        }
        self._write_to_file(persist_data)

    def log_raw_stream_line(self, req_id: int, line: str):
        if not self._should_log():
            return
        log_level = GATEWAY_CONFIG.get("log_level", "full")
        state = self._stream_states.get(req_id)
        if state:
            state["raw_bytes"] += len(line.encode("utf-8"))
        if log_level != "full":
            return
        print(f"  [RAW] {line[:200]}")

    def log_stream_chunk(self, req_id: int, chunk_num: int, chunk_data: Dict[str, Any]):
        if not self._should_log():
            return
        try:
            state = self._stream_states.get(req_id)
            if state:
                delta = chunk_data.get("choices", [{}])[0].get("delta", {})
                content = delta.get("content", "")
                if content:
                    state["accumulated_content"] += content

                tool_calls_delta = delta.get("tool_calls", [])
                if tool_calls_delta:
                    for tc in tool_calls_delta:
                        idx = tc.get("index", 0)
                        while len(state["accumulated_tool_calls"]) <= idx:
                            state["accumulated_tool_calls"].append({
                                "id": "",
                                "function": {"name": "", "arguments": ""}
                            })
                        existing = state["accumulated_tool_calls"][idx]
                        if tc.get("id"):
                            existing["id"] = tc["id"]
                        func = tc.get("function", {})
                        if func.get("name"):
                            existing["function"]["name"] = func["name"]
                        if func.get("arguments"):
                            existing["function"]["arguments"] += func["arguments"]

            log_level = GATEWAY_CONFIG.get("log_level", "full")
            if log_level == "full":
                choices = chunk_data.get("choices", [])
                finish = choices[0].get("finish_reason") if choices else None
                if finish:
                    print(f"  [CHUNK #{chunk_num}] finish={finish}")

            if GATEWAY_CONFIG.get("persist_chunks", False):
                persist_data: Dict[str, Any] = {
                    "type": "chunk",
                    "req_id": req_id,
                    "chunk_num": chunk_num,
                    "data": chunk_data,
                    "timestamp": datetime.now().isoformat()
                }
                self._write_to_file(persist_data)
        except Exception as e:
            log(f"[LOGGER ERROR] log_stream_chunk: {e}", "ERROR")

    def log_stream_complete(self, req_id: int, chunk_count: int, total_content: str = "",
                            tool_calls: Optional[List[Dict[str, Any]]] = None,
                            finish_reason: Optional[str] = None, duration: Optional[float] = None,
                            done_received: bool = False):
        if not self._should_log():
            return
        try:
            log_level = GATEWAY_CONFIG.get("log_level", "full")
            duration_str = f"{duration:.2f}s" if duration else "?"

            state = self._stream_states.get(req_id)
            if state:
                final_content = total_content or state.get("accumulated_content", "")
                final_tool_calls = tool_calls or state.get("accumulated_tool_calls", [])
            else:
                final_content = total_content
                final_tool_calls = tool_calls or []

            tool_count = len(final_tool_calls) if final_tool_calls else 0

            content_preview = final_content[:150] + ("..." if len(final_content) > 150 else "")
            print(
                f"[{self._timestamp()}] ✔ STREAM END #{req_id} chunks={chunk_count} reason={finish_reason} dur={duration_str} tools={tool_count}")
            if log_level == "full":
                if content_preview:
                    print(f"  Preview: {content_preview}")
                if final_tool_calls:
                    tool_summary = []
                    for tc in final_tool_calls:
                        name = tc.get("function", {}).get("name", "unknown")
                        tool_summary.append(name)
                    print(f"  Tools: {', '.join(tool_summary)}")

            persist_data: Dict[str, Any] = {
                "type": "stream_complete",
                "req_id": req_id,
                "chunk_count": chunk_count,
                "finish_reason": finish_reason,
                "duration": duration,
                "done_received": done_received,
                "total_content_length": len(final_content),
                "tool_calls_count": tool_count,
                "full_content": final_content,
                "full_tool_calls": final_tool_calls,
                "timestamp": datetime.now().isoformat()
            }
            self._write_to_file(persist_data)
            self._stream_states.pop(req_id, None)
        except Exception as e:
            log(f"[LOGGER ERROR] log_stream_complete: {e}", "ERROR")

    def log_stream_abort(self, req_id: int, error: Exception):
        if not self._should_log():
            return
        state = self._stream_states.get(req_id)
        if not state:
            return
        duration = self._now() - state["start_time"]
        ts = self._timestamp()
        print(f"[{ts}] ✖ STREAM ABORT #{req_id} err={type(error).__name__} dur={duration:.2f}s")
        persist_data: Dict[str, Any] = {
            "type": "stream_abort",
            "req_id": req_id,
            "error_type": type(error).__name__,
            "error_detail": str(error),
            "duration": duration,
            "chunks": state['chunk_count'],
            "timestamp": datetime.now().isoformat()
        }
        self._write_to_file(persist_data)
        self._stream_states.pop(req_id, None)

    def log_response(self, req_id: int, response_data: Any, error: Optional[Exception] = None,
                     duration: Optional[float] = None):
        if not self._should_log():
            return
        timestamp = self._timestamp()
        duration_str = f"{duration:.2f}s" if duration else "?"
        persist_data: Dict[str, Any] = {
            "type": "response",
            "req_id": req_id,
            "timestamp": datetime.now().isoformat(),
            "duration": duration
        }
        if error:
            print(f"[{timestamp}] ◀ #{req_id} ❌ {type(error).__name__}: {str(error)[:120]} | dur={duration_str}")
            persist_data["error"] = {
                "type": type(error).__name__,
                "message": str(error)
            }
            self._write_to_file(persist_data)
            return

        if not isinstance(response_data, dict):
            return

        persist_data["response"] = sanitize_for_log(response_data)

        choices = response_data.get("choices", [])
        if choices:
            message = choices[0].get("message", {})
            finish_reason = choices[0].get("finish_reason", "unknown")
            content = message.get("content", "")
            tool_calls = message.get("tool_calls", [])
            usage = response_data.get("usage", {})
            total_tok = usage.get("total_tokens", 0)

            preview = ""
            if content:
                preview = content[:100].replace("\n", " ")
            elif tool_calls:
                tool_names = [tc.get("function", {}).get("name", "?") for tc in tool_calls]
                preview = f"tools:{','.join(tool_names)}"

            print(f"[{timestamp}] ◀ #{req_id} finish={finish_reason} tok={total_tok} dur={duration_str} | {preview}")

            persist_data["finish_reason"] = finish_reason
            persist_data["usage"] = usage

        self._write_to_file(persist_data)

    def close(self):
        """关闭文件句柄"""
        if self._file_handle:
            try:
                self._file_handle.write(json.dumps({
                    "type": "session_end",
                    "timestamp": datetime.now().isoformat(),
                    "total_requests": self._request_counter
                }, ensure_ascii=False) + '\n')
                self._file_handle.flush()
                self._file_handle.close()
            except Exception as e:
                log(f"[WARNING] 关闭日志文件失败: {e}", "WARNING")
            finally:
                self._file_handle = None
                self._current_log_file = None
                log(f"[DEBUG] 日志文件已关闭", "INFO")


# =========================================================
# 创建日志器实例（直接使用 ai_router.logging 配置）
# =========================================================

# 从配置获取 logging 配置
LOGGING_CONFIG = GATEWAY_CONFIG.get("logging", {})
PERSIST_LOG = LOGGING_CONFIG.get("persist_to_disk", True)
LOG_PATH = get_log_path_from_config()

# 创建日志器
request_logger:DebugRequestLogger = DebugRequestLogger(persist_to_disk=PERSIST_LOG, persist_path=LOG_PATH)


def log_request_to_file(
    url: str,
    headers: Dict[str, Any],
    body: Dict[str, Any],
    log_file: str = "request_history.log"
) -> None:
    """兼容旧接口的日志函数"""
    log_level = GATEWAY_CONFIG.get("log_level", "full")
    if log_level == "none":
        return

    # 使用配置的日志目录
    base_dir = LOG_PATH
    log_path = base_dir / log_file

    # 确保目录存在
    log_path.parent.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
    safe_body = sanitize_for_log(body)
    with open(log_path, 'a', encoding='utf-8') as f:
        f.write(f"\n{'=' * 60}\n")
        f.write(f"Timestamp: {timestamp}\n")
        f.write(f"URL: {url}\n")
        f.write(f"Headers:\n{json.dumps(headers, indent=2, ensure_ascii=False)}\n")
        f.write(f"Body:\n{json.dumps(safe_body, indent=2, ensure_ascii=False)}\n")
        f.write(f"{'=' * 60}\n")