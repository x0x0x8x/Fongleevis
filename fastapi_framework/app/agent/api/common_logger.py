"""
通用日志模块
提供统一的日志接口，支持任意模块独立实例化
完全由调用方控制路径、文件名、持久化等行为
"""
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, Union
import os


class CommonLogger:
    """
    通用日志器
    完全由调用方控制配置，不自动读取全局配置

    使用示例:
        # 基础用法
        logger = CommonLogger("executor", session_id="session_123")
        logger.info("开始执行任务")

        # 自定义路径和文件名
        logger = CommonLogger(
            module_name="executor",
            session_id="session_123",
            log_dir="./my_logs",
            filename_prefix="executor",
            persist=True
        )

        # 只输出控制台，不写文件
        logger = CommonLogger("executor", persist=False)
    """

    def __init__(
            self,
            module_name: str,
            session_id: Optional[str] = None,
            log_dir: Optional[Union[str, Path]] = None,
            filename_prefix: Optional[str] = None,
            persist: bool = True,
            log_level: str = "full",
            auto_create_dir: bool = True
    ):
        self.module_name = module_name
        self.session_id = session_id or "default"
        self.persist = persist
        self.log_level = log_level
        self.auto_create_dir = auto_create_dir
        self._lock = threading.Lock()

        if log_dir is None:
            current_file = Path(__file__).resolve()
            current_dir = current_file.parent
            self.log_dir = current_dir / "logs"
        else:
            self.log_dir = Path(log_dir)

        self.filename_prefix = filename_prefix or module_name

        self._file_handle = None
        self._current_log_file: Optional[Path] = None
        self._is_initialized = False

        if self.persist:
            self._init_persistence()

        self._log_initialization_config()

    def _log_initialization_config(self):
        config_info = (
            f"=== CommonLogger 初始化配置 ===\n"
            f"模块名称: {self.module_name}\n"
            f"会话ID: {self.session_id}\n"
            f"日志目录: {self.log_dir}\n"
            f"文件名前缀: {self.filename_prefix}\n"
            f"持久化: {self.persist}\n"
            f"日志级别: {self.log_level}\n"
            f"自动创建目录: {self.auto_create_dir}\n"
            f"日志文件: {self._current_log_file if self.persist else '未持久化'}\n"
            f"================================\n"
        )

        if self.log_level == "full":
            self._write_log("INFO", config_info)
        elif self.log_level == "compact":
            compact_info = (
                f"[INIT] module={self.module_name}, "
                f"session={self.session_id}, "
                f"persist={self.persist}, "
                f"log_level={self.log_level}, "
                f"log_dir={self.log_dir if self.persist else 'N/A'}"
            )
            self._write_log("INFO", compact_info)

    def _write_log(self, level: str, message: str):
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_line = f"[{timestamp}] [{level}] [{self.module_name}] {message}\n"
        print(log_line, end="")
        if self.persist and self._file_handle:
            try:
                self._file_handle.write(log_line)
                self._file_handle.flush()
            except Exception as e:
                print(f"[ERROR] 写入初始化日志失败: {e}")

    def _init_persistence(self):
        if self._is_initialized:
            return
        try:
            if self.log_level == "none":
                return

            if self.auto_create_dir:
                self.log_dir.mkdir(parents=True, exist_ok=True)

            date_str = datetime.now().strftime("%Y%m%d")
            time_str = datetime.now().strftime("%H%M%S_%f")[:-3]
            filename = f"{self.filename_prefix}_{date_str}_{time_str}.jsonl"
            self._current_log_file = self.log_dir / filename

            self._file_handle = open(self._current_log_file, 'a', encoding='utf-8')

            self._write_to_file({
                "lvl": "I",
                "msg": "session_start",
                "log_dir": str(self.log_dir),
                "mod": self.module_name,
                "sid": self.session_id,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

            self._is_initialized = True

        except Exception as e:
            print(f"[{self.module_name}] 无法创建日志文件: {e}")
            self.persist = False
            self._file_handle = None

    def _write_to_file(self, data: Dict[str, Any]):
        if not self.persist or self._file_handle is None:
            return
        with self._lock:
            try:
                # 手动构造 JSON，msg 字段不转义
                parts = []
                for k, v in data.items():
                    if k == "msg" and isinstance(v, str):
                        # msg 字段：直接插入原始值（不转义）
                        # 但需要把内部的双引号转义，否则 JSON 会坏
                        # 反斜杠保留原样
                        escaped = v.replace('"', '\\"')
                        parts.append(f'"{k}":"{escaped}"')
                    else:
                        parts.append(f'"{k}":{json.dumps(v, ensure_ascii=False)}')
                line = "{" + ",".join(parts) + "}\n"
                self._file_handle.write(line)
                self._file_handle.flush()
            except Exception as e:
                print(f"[{self.module_name}] 写入日志文件失败: {e}")

    def _should_log(self) -> bool:
        return self.log_level != "none"

    def _should_persist(self) -> bool:
        return self.persist and self._file_handle is not None

    def _format_message(self, msg: str, level: str) -> str:
        timestamp = datetime.now().strftime("%H:%M:%S")
        level_icon = {
            "INFO": "ℹ️",
            "DEBUG": "🔍",
            "WARNING": "⚠️",
            "ERROR": "❌"
        }.get(level, "")
        return f"[{timestamp}] {level_icon} [{self.module_name}] {msg}"

    # =========================================================
    # 基础日志方法
    # =========================================================

    def info(self, msg: str, persist: bool = True):
        if not self._should_log():
            return
        print(self._format_message(msg, "INFO"))
        if persist and self._should_persist():
            self._write_to_file({
                "lvl": "I",
                "msg": msg,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def debug(self, msg: str, persist: bool = True):
        if not self._should_log() or self.log_level != "full":
            return
        print(self._format_message(msg, "DEBUG"))
        if persist and self._should_persist():
            self._write_to_file({
                "lvl": "D",
                "msg": msg,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def warning(self, msg: str, persist: bool = True):
        if not self._should_log():
            return
        print(self._format_message(msg, "WARNING"))
        if persist and self._should_persist():
            self._write_to_file({
                "lvl": "W",
                "msg": msg,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def error(self, msg: str, persist: bool = True):
        if not self._should_log():
            return
        print(self._format_message(msg, "ERROR"))
        if persist and self._should_persist():
            self._write_to_file({
                "lvl": "E",
                "msg": msg,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def raw(self, msg: str, persist: bool = True):
        """
        无 meta 信息的原始日志
        控制台：直接打印 msg，不加任何前缀
        文件：直接写入 msg（不包 JSON）
        """
        if not self._should_log():
            return
        print(msg, end="", flush=True)
        if persist and self._should_persist():
            with self._lock:
                try:
                    self._file_handle.write(msg)
                    self._file_handle.flush()
                except Exception as e:
                    print(f"[ERROR] 写入原始日志失败: {e}")

    # =========================================================
    # 专用日志方法
    # =========================================================

    def thinking(self, msg: str, progress: Optional[float] = None):
        if not self._should_log():
            return
        timestamp = datetime.now().strftime("%H:%M:%S")
        progress_str = f" {progress * 100:.1f}%" if progress is not None else ""
        print(f"[{timestamp}] [{self.module_name}] [THINK]{progress_str} {msg}")
        if self._should_persist():
            self._write_to_file({
                "lvl": "T",
                "msg": msg,
                "pct": progress,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def tool_call(
            self,
            tool_name: str,
            args: Dict[str, Any],
            result: Optional[str] = None,
            error: Optional[str] = None,
            duration: Optional[float] = None
    ):
        if not self._should_log():
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        status = "✅" if result is not None else "❌" if error is not None else "⏳"
        duration_str = f" {duration:.2f}s" if duration else ""

        print(f"[{timestamp}] [{self.module_name}] [TOOL] {status} {tool_name}{duration_str}")
        if self.log_level == "full":
            args_str = json.dumps(args, ensure_ascii=False)
            if len(args_str) > 200:
                args_str = args_str[:200] + "..."
            print(f"  Args: {args_str}")
            if result:
                result_str = str(result)[:200]
                print(f"  Result: {result_str}")
            if error:
                print(f"  Error: {error}")

        if self._should_persist():
            self._write_to_file({
                "lvl": "T",
                "msg": tool_name,
                "args": args,
                "result": result,
                "err": error,
                "dur": duration,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def llm_request(
            self,
            model: str,
            messages_count: int,
            tools_count: int = 0,
            token_count: Optional[int] = None,
            duration: Optional[float] = None,
            tool_calls: Optional[List[str]] = None
    ):
        if not self._should_log():
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        duration_str = f" {duration:.2f}s" if duration else ""
        token_str = f" tokens={token_count}" if token_count else ""
        tools_str = f" tools={tools_count}" if tools_count else ""

        print(
            f"[{timestamp}] [{self.module_name}] [LLM] {model}{duration_str}{token_str}{tools_str} messages={messages_count}")

        if self.log_level == "full" and tool_calls:
            print(f"  Tool Calls: {', '.join(tool_calls)}")

        if self._should_persist():
            self._write_to_file({
                "lvl": "L",
                "msg": model,
                "msg_cnt": messages_count,
                "tool_cnt": tools_count,
                "tok_cnt": token_count,
                "dur": duration,
                "tool_calls": tool_calls,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def task_plan(self, main_task: str, task_plan: List[Dict], indicators: List[Dict]):
        if not self._should_log():
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{timestamp}] [{self.module_name}] [PLAN] 主任务: {main_task[:100]}")
        print(f"  子任务数: {len(task_plan)}")
        if self.log_level == "full":
            for idx, task in enumerate(task_plan[:5], 1):
                desc = task.get('description', task.get('id', '无描述'))
                print(f"    {idx}. {desc[:80]}")
            if len(task_plan) > 5:
                print(f"    ... 还有 {len(task_plan) - 5} 个任务")
        print(f"  指标数: {len(indicators)}")

        if self._should_persist():
            self._write_to_file({
                "lvl": "P",
                "msg": main_task,
                "plan": task_plan,
                "indicators": indicators,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def task_result(
            self,
            task: str,
            success: bool,
            summary: str,
            is_deliverable: bool = False,
            duration: Optional[float] = None
    ):
        if not self._should_log():
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        status = "✅" if success else "❌"
        duration_str = f" {duration:.2f}s" if duration else ""
        deliverable_str = " [交付]" if is_deliverable else ""

        print(f"[{timestamp}] [{self.module_name}] [TASK] {status}{deliverable_str} {task[:80]}{duration_str}")
        if summary and self.log_level == "full":
            summary_str = summary[:200]
            print(f"  Summary: {summary_str}")

        if self._should_persist():
            self._write_to_file({
                "lvl": "R",
                "msg": task,
                "ok": success,
                "summary": summary,
                "deliverable": is_deliverable,
                "dur": duration,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def stage(self, stage_name: str, detail: Optional[str] = None):
        if not self._should_log():
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        detail_str = f": {detail}" if detail else ""
        print(f"[{timestamp}] [{self.module_name}] [STAGE] === {stage_name} ==={detail_str}")

        if self._should_persist():
            self._write_to_file({
                "lvl": "S",
                "msg": stage_name,
                "detail": detail,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def separator(self, char: str = "=", length: int = 60):
        if not self._should_log():
            return
        timestamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{timestamp}] [{self.module_name}] {char * length}")

    def custom(self, event_type: str, data: Dict[str, Any]):
        if not self._should_log():
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{timestamp}] [{self.module_name}] [{event_type}] {data}")

        if self._should_persist():
            self._write_to_file({
                "lvl": "C",
                "msg": event_type,
                "data": data,
                "mod": self.module_name,
                "ts": datetime.now().isoformat(timespec='seconds')
            })

    def close(self):
        if self._file_handle:
            try:
                self._write_to_file({
                    "lvl": "I",
                    "msg": "session_end",
                    "mod": self.module_name,
                    "sid": self.session_id,
                    "ts": datetime.now().isoformat(timespec='seconds')
                })
                self._file_handle.flush()
                self._file_handle.close()
            except Exception as e:
                print(f"[{self.module_name}] 关闭日志文件失败: {e}")
            finally:
                self._file_handle = None
                self._current_log_file = None
                self._is_initialized = False


def create_logger(
        module_name: str,
        session_id: Optional[str] = None,
        log_dir: Optional[Union[str, Path]] = None,
        filename_prefix: Optional[str] = None,
        persist: bool = True,
        log_level: str = "full",
        auto_create_dir: bool = True
) -> CommonLogger:
    return CommonLogger(
        module_name=module_name,
        session_id=session_id,
        log_dir=log_dir,
        filename_prefix=filename_prefix,
        persist=persist,
        log_level=log_level,
        auto_create_dir=auto_create_dir
    )