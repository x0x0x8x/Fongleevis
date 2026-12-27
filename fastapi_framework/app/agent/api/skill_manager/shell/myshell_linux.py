# -*- coding: utf-8 -*-
"""Linux shell 执行层（与 Windows 版 myshell.py 接口/语义对齐）。

- 每条命令写入临时 bash 脚本并在独立子进程中执行（/bin/bash --noprofile --norc），
  cwd 由 EXIT trap 标记回写保持；每条调用状态由 PtyShell 实例保存。
- stdin 保持打开：识别到疑似交互提示（[疑似等待输入]）或静默停顿（[疑似未终结]）时
  进程挂起但不终止，后续调用可用 input / close_stdin / signal / 继续等待 / 新命令续接；
  另有持续输出快照：持续有新输出但本轮运行达到 3×停顿窗口仍未结束时也提前返回画面快照（窗口为 0 则关闭）。
  其余成对命令仍同步返回，不做异步/轮询。
- 超时仅作兜底：渐进终止（先 SIGTERM 宽限，再 SIGKILL 进程组）并返回已产生输出；
  按约定合法命令不应触发超时（超时视为当前写法不可用）。
- 运行中逐块增量解码并节流回调给界面；捕获缓冲有硬上限（保留头+尾状态标记）；
  超时按最近输出归类（无输出/持续输出不止/疑似等待输入/长时间运行中/已有输出）。
- 支持隔离终端（isolated=True）：独立临时 cwd + 最小环境变量，不共享主会话状态。
- 输出超长截断保留头尾；非零退出码末尾标注 [exit code: N]。
"""

import collections
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from typing import List, Optional, Tuple

from ...agent_config import get_config

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
DEFAULT_MAX_OUTPUT_CHARS = 60000
STREAM_FLUSH_INTERVAL = 0.12
STREAM_FLUSH_MAX_CHARS = 8192
MAX_STREAM_CALLBACK_CHARS = 200_000
CAPTURE_MIN_BYTES = 4_000_000
CAPTURE_HEAD_BYTES = 256_000

ERR_OK = 0
ERR_INVALID = -1
ERR_TIMEOUT = -2
ERR_WAIT_INPUT = 1

# 提前返回（进程挂起、不杀）的两类触发（与 Windows 版一致）：
INPUT_ACTIVE_IDLE = 0.12
INPUT_PROMPT_IDLE = 0.45
INPUT_GENERIC_IDLE = 0.9
DEFAULT_STALL_SECONDS = 10.0
CONTINUOUS_SNAPSHOT_FACTOR = 3.0  # 持续有新输出时：本轮运行达到 3×窗口仍未结束也返回画面快照（窗口为 0 则关闭）
STALL_BACKOFF_MAX = 60.0
INPUT_MAX_PENDING_AGE = 1800
# 渐进终止：先 SIGTERM 请求结束，等待该秒数仍未退出再 SIGKILL
TERM_GRACE_SECONDS = 1.0

# 挂起进程控制信号别名（外部可用 signal 参数向挂起进程发控制信号）
_SIGNAL_ALIASES = {
    "INT": "INT", "SIGINT": "INT", "CTRL_C": "INT", "CTRL-C": "INT", "CTRL+C": "INT", "2": "INT",
    "TERM": "TERM", "SIGTERM": "TERM", "15": "TERM",
    "KILL": "KILL", "SIGKILL": "KILL", "9": "KILL",
    "HUP": "HUP", "SIGHUP": "HUP", "1": "HUP",
    "QUIT": "QUIT", "SIGQUIT": "QUIT", "3": "QUIT",
    "TSTP": "TSTP", "SIGTSTP": "TSTP", "CTRL_Z": "TSTP", "CTRL-Z": "TSTP", "CTRL+Z": "TSTP", "20": "TSTP",
    "CONT": "CONT", "SIGCONT": "CONT", "18": "CONT",
}
# 隔离终端保留的最小环境变量（不继承主会话/宿主业务变量）
_ISO_ENV_KEYS = {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL", "TMPDIR",
}
_ISO_SIGNAL_MAP = {
    "INT": signal.SIGINT,
    "TERM": signal.SIGTERM,
    "KILL": signal.SIGKILL,
    "HUP": signal.SIGHUP,
    "QUIT": signal.SIGQUIT,
    "TSTP": signal.SIGTSTP,
    "CONT": signal.SIGCONT,
}

MARK_PREFIX = "__MYAGENT__"

# 超时原因粗分类（与 Windows 版同一套口径）
_PROMPT_RE = re.compile(
    r"(?im)(?:^|[>\s])(?:>>>\s*$|\.\.\.\s*$|password\s*[:：]|passphrase\s*[:：]|pin\s*[:：]"
    r"|(?:user\s*name|login)\s*[:：]|enter\s+[^\n]{0,40}[:：]|press\s+any\s+key|按任意键"
    r"|more\?\s*$|--\s*more\s*--|"
    r"(?:continue|proceed)\?\s*\[?y/?n\]?|are\s+you\s+sure[^\n]*\?|confirm[^\n]*\?|"
    r"\[y/n\]\s*$|\(y/n\)\s*$|请输入[^\n]{0,30}[:：]\s*$|请确认|"
    r"in\s*\[\d*\]:\s*$|\b(?:mysql|sql|diskpart)\s*>\s*$)"
)
_PROMPT_CORE_RE = re.compile(
    r"(?im)(?:>>>\s*$|\.\.\.\s*$|password\s*[:：]|passphrase\s*[:：]|pin\s*[:：]"
    r"|\b(?:user\s*name|login)\s*[:：]|\benter\s+[^\n]{0,40}[:：]|\bpress\s+any\s+key|按任意键"
    r"|more\?\s*$|--\s*more\s*--|"
    r"(?:continue|proceed)\?\s*\[?y/?n\]?|are\s+you\s+sure[^\n]*\?|confirm[^\n]*\?|"
    r"\[y/n\]\s*$|\(y/n\)\s*$|请输入[^\n]{0,30}[:：]\s*$|请确认|"
    r"\bin\s*\[\d*\]:\s*$|\b(?:mysql|sql|diskpart)\s*>\s*$)"
)
_PROGRESS_RE = re.compile(
    r"(?i)(downloading|collecting\s|installing\s|building\s|extracting|resolving|"
    r"cloning|compiling|downloaded|installed\s|下载|安装中|构建中|解压|编译中|"
    r"\b\d{1,3}(?:\.\d+)?%\s*|\[=+|\bprogress\b)"
)

__ADMIN_ON__ = False
__DEBUG_ON__ = False


def printm(msg):
    if __DEBUG_ON__:
        print(msg)


def _cfg_int(path: str, default: int, lo: int, hi: int) -> int:
    try:
        val = get_config(path)
    except Exception:
        val = None
    if val is None or isinstance(val, (bool, dict, list, str)):
        return default
    try:
        ival = int(val)
    except Exception:
        return default
    return max(lo, min(hi, ival))


def _decode_output(raw: Optional[bytes]) -> str:
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _truncate_output(text: str, max_chars: int) -> str:
    if not text or not max_chars or len(text) <= max_chars:
        return text
    total = len(text)
    head = max(1, int(max_chars * 0.6))
    tail = max(1, max_chars - head - 120)
    note = f"\n...[输出过长已截断：原 {total} 字符，仅保留前 {head} 与后 {tail} 字符]...\n"
    return text[:head] + note + text[-tail:]


def _split_utf8_chunk(data: bytes) -> Tuple[Optional[str], bytes]:
    """把新到的字节尽量按 UTF-8 解码，末尾不完整的多字节序列留给下一块。

    text=None 表示这段不是合法 UTF-8（调用方回退 gb18030 整段解）。仅用于实时预览。
    """
    n = len(data)
    for cut in range(0, 4):
        end = n - cut
        if end <= 0:
            return "", data
        try:
            return data[:end].decode("utf-8"), data[end:]
        except UnicodeDecodeError as e:
            if e.end == end and (end - e.start) <= 3:
                continue
            return None, b""
    return None, b""


def _utf8_safe_head(b: bytes) -> bytes:
    for cut in range(0, 4):
        if len(b) - cut <= 0:
            break
        try:
            b[: len(b) - cut].decode("utf-8")
            return b[: len(b) - cut]
        except UnicodeDecodeError:
            continue
    return b


def _utf8_safe_tail(b: bytes) -> bytes:
    for skip in range(0, 4):
        if skip >= len(b):
            break
        try:
            b[skip:].decode("utf-8")
            return b[skip:]
        except UnicodeDecodeError:
            continue
    return b


def _cfg_float(path: str, default: float, lo: float, hi: float) -> float:
    try:
        val = get_config(path)
    except Exception:
        val = None
    if val is None or isinstance(val, (bool, dict, list, str)):
        return default
    try:
        fval = float(val)
    except Exception:
        return default
    return max(lo, min(hi, fval))


def _parse_signal_name(raw):
    """把外部 signal 参数规范化为标准名；返回 (名称或 None, 错误说明)。"""
    if raw is None:
        return None, ""
    if isinstance(raw, bool):
        return None, "signal 不能是布尔值"
    s0 = str(raw).strip().upper()
    if not s0:
        return None, ""
    s = s0[3:] if s0.startswith("SIG") else s0
    name = _SIGNAL_ALIASES.get(s)
    if not name:
        return None, (
            f"不支持的 signal: {raw!r}；可用 INT(中断/Ctrl+C)、TERM(请求结束)、KILL(强制结束)、"
            "HUP/QUIT/TSTP(暂停)/CONT(恢复)"
        )
    return name, ""


def _pg_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _kill_proc_group(proc: subprocess.Popen, grace: float = TERM_GRACE_SECONDS) -> None:
    """渐进终止进程组：先 SIGTERM 并宽限等待，仍未退出再 SIGKILL（再 proc.kill 兜底）。"""
    try:
        if proc is None or proc.poll() is not None:
            return
    except Exception:
        return
    pgid = None
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        pgid = None
    if grace > 0 and pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        end = time.monotonic() + grace
        while time.monotonic() < end:
            try:
                if proc.poll() is not None and not _pg_alive(pgid):
                    return
            except Exception:
                break
            time.sleep(0.05)
    # 强制阶段
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        elif proc.poll() is None:
            proc.kill()
    except Exception:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
    end = time.monotonic() + 0.5
    while time.monotonic() < end:
        try:
            if proc.poll() is not None:
                break
        except Exception:
            break
        time.sleep(0.05)


def _send_posix_signal(proc: subprocess.Popen, name: str) -> "Tuple[bool, str]":
    """向挂起的进程组发送 POSIX 信号；返回 (是否已发送, 说明)。"""
    try:
        if proc is None or proc.poll() is not None:
            return False, "进程已结束，信号未发送"
    except Exception:
        return False, "进程状态未知，信号未发送"
    sig = _ISO_SIGNAL_MAP.get(name)
    if sig is None:
        return False, f"不支持信号 {name}"
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, sig)
        return True, f"已向进程组发送 SIG{name}"
    except ProcessLookupError:
        return False, "进程已结束，信号未发送"
    except Exception:
        try:
            proc.send_signal(sig)
            return True, f"已向进程发送 SIG{name}"
        except Exception as e:
            return False, f"发送信号失败: {e}"


def _detect_input_prompt(tail_text: str):
    """判断输出尾部是否停在交互提示上。返回 (强度, 提示文本) 或 None。"""
    if not tail_text:
        return None
    last_nl = tail_text.rfind("\n")
    last_line = tail_text[last_nl + 1:]
    stripped = last_line.strip("\r ").strip()
    if not stripped:
        return None
    if _PROMPT_CORE_RE.search(stripped):
        return ("strong", stripped[:200])
    if last_line.endswith(("\n", "\r")):
        return None
    if 0 < len(stripped) <= 120 and stripped.endswith(
        (":", "：", "?", "？", ">", ">>>", "...", "…")
    ):
        return ("generic", stripped[:200])
    return None


class _WaitInput(Exception):
    """内部信号：命令停在交互提示或静默停顿，需要挂起进程并向调用方提前返回快照。"""

    def __init__(self, text, prompt, sess, meta, reason="prompt"):
        super().__init__(prompt or "")
        self.text = text or ""
        self.prompt = prompt or ""
        self.sess = sess
        self.meta = meta or {}
        self.reason = reason


class _ProcSession:
    """Linux 子进程多轮托管（与 Windows 版 _ProcSession 同语义）。"""

    def __init__(self, proc: subprocess.Popen, allow_wait: bool = True, stall_after: float = 0.0):
        self.proc = proc
        self.allow_wait = allow_wait
        self.stall_after = float(stall_after or 0.0)
        self.q: "queue.Queue" = queue.Queue()
        self._EOF = object()
        self.stdin_closed = False
        self.pv_leftover = b""
        self.tail_buf = bytearray()
        self.last_active_timeout = False
        self.last_elapsed = 0.0
        self.last_idle = 0.0
        self._cleaned = False
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def _read_loop(self):
        try:
            fd = self.proc.stdout.fileno()
            while True:
                try:
                    b = os.read(fd, 8192)
                except (OSError, ValueError):
                    break
                if not b:
                    break
                self.q.put(b)
        except Exception:
            pass
        finally:
            self.q.put(self._EOF)

    def write_stdin(self, data: bytes) -> bool:
        if self.stdin_closed or self.proc.stdin is None:
            return False
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
            return True
        except Exception:
            self.stdin_closed = True
            return False

    def close_stdin(self) -> None:
        if self.stdin_closed:
            return
        self.stdin_closed = True
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except Exception:
            pass

    def send_signal(self, name: str) -> "Tuple[bool, str]":
        return _send_posix_signal(self.proc, name)

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self.close_stdin()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            try:
                if self.proc.poll() is None:
                    self.proc.kill()
            except Exception:
                pass
        try:
            self.reader.join(timeout=2)
        except Exception:
            pass
        try:
            if self.proc.stdout is not None:
                self.proc.stdout.close()
        except Exception:
            pass

    def run_turn(self, timeout, on_output=None, max_chars=60000, stall_after=None,
                 snapshot_after=None):
        q = self.q
        _EOF = self._EOF
        _NONE = object()
        start = time.monotonic()
        deadline = start + timeout
        stall_after_eff = self.stall_after if stall_after is None else float(stall_after or 0.0)
        if snapshot_after is not None:
            snap_after_eff = max(0.0, float(snapshot_after or 0.0))
        else:
            snap_after_eff = (
                stall_after_eff * CONTINUOUS_SNAPSHOT_FACTOR if stall_after_eff > 0 else 0.0
            )

        cap_bytes = max(CAPTURE_MIN_BYTES, min(32_000_000, max_chars * 2 + 1_000_000))
        head_limit = min(CAPTURE_HEAD_BYTES, cap_bytes // 4)
        tail_limit = cap_bytes - head_limit
        head = bytearray()
        tail_deq = collections.deque()
        tail_size = 0
        dropped = False

        def _capture(data):
            nonlocal tail_size, dropped
            if len(head) < head_limit:
                take = min(head_limit - len(head), len(data))
                head.extend(data[:take])
                data = data[take:]
            if not data:
                return
            tail_deq.append(data)
            tail_size += len(data)
            while tail_size > tail_limit:
                dropped = True
                excess = tail_size - tail_limit
                first = tail_deq[0]
                if len(first) <= excess:
                    tail_deq.popleft()
                    tail_size -= len(first)
                else:
                    tail_deq[0] = first[excess:]
                    tail_size -= excess

        def _captured_bytes():
            tail_bytes = b"".join(tail_deq)
            if not dropped:
                return bytes(head) + tail_bytes
            return (
                _utf8_safe_head(bytes(head))
                + b"\n...[output omitted: too long]...\n"
                + _utf8_safe_tail(tail_bytes)
            )

        pv_leftover = self.pv_leftover
        pending = []
        pending_len = 0
        last_flush = start
        callback_chars = 0
        preview_done = False

        def _flush_preview(force=False):
            nonlocal pending_len, last_flush, callback_chars, preview_done
            if on_output is None or preview_done or not pending:
                return
            now = time.monotonic()
            if (not force and now - last_flush < STREAM_FLUSH_INTERVAL
                    and pending_len < STREAM_FLUSH_MAX_CHARS):
                return
            text = "".join(pending)
            pending.clear()
            pending_len = 0
            last_flush = now
            notice = "\n...[输出过多，实时预览已省略后续内容；完整结果以命令返回为准]...\n"
            room = MAX_STREAM_CALLBACK_CHARS - callback_chars
            if room <= 0:
                preview_done = True
                piece = notice
            elif len(text) > room:
                preview_done = True
                piece = text[:room] + notice
            else:
                piece = text
                callback_chars += len(text)
            try:
                on_output(piece)
            except Exception:
                pass

        def _preview_feed(chunk):
            nonlocal pv_leftover, pending_len
            if on_output is None or preview_done:
                return
            data = pv_leftover + chunk
            text, pv_leftover = _split_utf8_chunk(data)
            if text is None:
                text = data.decode("gb18030", errors="replace")
                pv_leftover = b""
            if text:
                pending.append(text)
                pending_len += len(text)

        last_data = start
        last_chunks = 0
        timed_out = False
        saw_eof = False
        got_data = False
        status = "done"
        prompt = ""

        try:
            while True:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    timed_out = True
                    status = "timeout"
                    self.last_active_timeout = (now - last_data) <= 1.0 and last_chunks >= 3
                    break
                try:
                    chunk = q.get(timeout=min(0.05, remaining))
                except queue.Empty:
                    chunk = _NONE
                if chunk is _EOF:
                    saw_eof = True
                elif chunk is not _NONE:
                    _capture(chunk)
                    _preview_feed(chunk)
                    self.tail_buf.extend(chunk)
                    if len(self.tail_buf) > 4096:
                        del self.tail_buf[:-2048]
                    last_data = time.monotonic()
                    last_chunks += 1
                    got_data = True
                _flush_preview()
                if saw_eof:
                    break
                if self.allow_wait:
                    idle = time.monotonic() - last_data
                    if got_data and not self.stdin_closed and idle >= INPUT_ACTIVE_IDLE:
                        det = _detect_input_prompt(_decode_output(bytes(self.tail_buf)))
                        if det is not None and (det[0] == "strong" or idle >= INPUT_GENERIC_IDLE):
                            prompt = det[1]
                            status = "wait"
                            break
                    if stall_after_eff > 0 and idle >= stall_after_eff:
                        status = "stall"
                        break
                    if snap_after_eff > 0 and (time.monotonic() - start) >= snap_after_eff:
                        status = "running"
                        break

            if timed_out:
                _kill_proc_group(self.proc)
                drain_deadline = time.monotonic() + 10
                while time.monotonic() < drain_deadline:
                    try:
                        chunk = q.get(timeout=0.1)
                    except queue.Empty:
                        if self.proc.poll() is not None:
                            break
                        continue
                    if chunk is _EOF:
                        break
                    _capture(chunk)
                    _preview_feed(chunk)
        finally:
            self.pv_leftover = pv_leftover

        final_text = _decode_output(_captured_bytes())
        now_end = time.monotonic()
        self.last_elapsed = now_end - start
        self.last_idle = now_end - last_data
        if on_output is not None and not preview_done:
            if pv_leftover:
                rest = pv_leftover.decode("utf-8", errors="replace")
                pv_leftover = b""
                pending.append(rest)
                pending_len += len(rest)
            _flush_preview(force=True)
            self.pv_leftover = pv_leftover

        rc = None
        if status in ("done", "timeout"):
            try:
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    if self.proc.poll() is None:
                        self.proc.kill()
                except Exception:
                    pass
            rc = self.proc.returncode
        return final_text, rc, status, prompt


class _BashPending:
    """挂起的 Linux bash 子进程（等待输入/静默快照），等待下一次调用继续/放弃。"""

    def __init__(self, shell, sess, meta, prompt, wait_rounds=0):
        self.shell = shell
        self.sess = sess
        self.meta = meta or {}
        self.prompt = prompt or ""
        self.created = time.time()
        self.stall_base = float(sess.stall_after or 0.0)
        self.wait_rounds = wait_rounds
        self.state_kind = "prompt"
        self.last_elapsed = 0.0
        self.last_idle = 0.0

    def _eff_stall(self, timeout, stall_override=None):
        if stall_override is not None:
            self.stall_base = float(stall_override or 0.0)
        if self.stall_base <= 0:
            return 0.0
        eff = self.stall_base * (2 ** min(self.wait_rounds, 3))
        return min(eff, STALL_BACKOFF_MAX, max(timeout, 0.001))

    def resume(self, timeout, on_output, input_text, close_stdin, stall_override=None,
               signal_name=None):
        had_action = input_text is not None or bool(close_stdin) or signal_name is not None
        if had_action:
            self.wait_rounds = 0
        eff = self._eff_stall(timeout, stall_override)
        sig_note = ""
        if signal_name:
            ok, msg = self.sess.send_signal(signal_name)
            sig_note = (
                f"[已向挂起进程发送信号 {signal_name}] {msg}"
                if ok
                else f"[信号 {signal_name} 未生效] {msg}"
            )
        if input_text is not None:
            self.sess.write_stdin(self.shell._encode_input(input_text))
        if close_stdin:
            self.sess.close_stdin()

        def _pre(payload: str) -> str:
            return f"{sig_note}\n{payload}" if sig_note else payload

        text, rc, status, prompt = self.sess.run_turn(
            timeout, on_output, self.shell.max_output_chars, stall_after=eff
        )
        if status == "wait":
            self.prompt = prompt
            self.state_kind = "prompt"
            self.created = time.time()
            return _pre(self.shell._format_wait(text, prompt)), ERR_WAIT_INPUT
        if status in ("stall", "running"):
            if not had_action:
                self.wait_rounds += 1
            self.state_kind = status
            self.last_elapsed = float(self.sess.last_elapsed or 0.0)
            self.last_idle = float(self.sess.last_idle or 0.0)
            self.created = time.time()
            fmt = (
                self.shell._format_running
                if status == "running"
                else self.shell._format_stall
            )
            return (
                _pre(fmt(text, self.sess.last_elapsed, self.sess.last_idle)),
                ERR_WAIT_INPUT,
            )
        self.shell._pending = None
        if status == "timeout":
            self.shell._last_output_active = self.sess.last_active_timeout
            self.sess.cleanup()
            self.shell._cleanup_meta(self.meta)
            out, err = self.shell._finalize(text, rc, True, timeout)
            return _pre(out), err
        self.sess.cleanup()
        out, err = self.shell._finish_bash(self.meta, text, rc, False, timeout)
        return _pre(out), err

    def abandon(self, expired: bool = False):
        try:
            if self.sess.proc.poll() is None:
                _kill_proc_group(self.sess.proc)
            self.sess.cleanup()
        except Exception:
            pass
        self.shell._cleanup_meta(self.meta)
        return self.shell._format_lost_state(
            self.state_kind,
            self.prompt,
            self.created,
            self.last_elapsed,
            self.last_idle,
            expired=expired,
            chain=False,
        )


class PtyShell:
    """Linux 命令执行器（保留类名以兼容既有调用方）。"""

    def __init__(
        self,
        base_cmd: Optional[str] = None,
        timeout: Optional[float] = None,
        isolated: bool = False,
        isolated_root: Optional[str] = None,
    ):
        self._lock = threading.RLock()
        self._dropped = False
        # 隔离终端（供局部执行节点/半沙箱使用）：独立 cwd + 干净环境，不共享主会话状态；
        # 目前只是“状态隔离的独立终端”，真正的文件/网络限制由后续沙箱节点在 spawn 处包装。
        self.isolated = bool(isolated)
        self._owned_root: Optional[str] = None
        self._iso_root: Optional[str] = None
        if self.isolated:
            if isolated_root:
                root = os.path.abspath(str(isolated_root))
                os.makedirs(root, exist_ok=True)
            else:
                root = tempfile.mkdtemp(prefix="myagent_isolated_")
                self._owned_root = root
            self._iso_root = root
            self.cwd = root
        else:
            self.cwd: str = os.getcwd()
        self.default_timeout = (
            self._clamp_timeout(timeout)
            if timeout is not None
            else _cfg_int("agent.shell.timeout", DEFAULT_TIMEOUT, 1, MAX_TIMEOUT)
        )
        self.max_output_chars = _cfg_int(
            "agent.shell.max_output_chars", DEFAULT_MAX_OUTPUT_CHARS, 1000, 10_000_000
        )
        self._last_output_active = False
        self.stall_seconds = _cfg_float(
            "agent.shell.stall_seconds", DEFAULT_STALL_SECONDS, 0.0, float(MAX_TIMEOUT)
        )
        self._active_stall = float(self.stall_seconds)
        self._pending = None
        if base_cmd:
            try:
                self.send(str(base_cmd))
            except Exception as e:
                printm(f"[PtyShell] base_cmd 执行失败: {e}")

    def __del__(self):
        try:
            self.drop()
        except Exception:
            pass

    def drop(self) -> None:
        with self._lock:
            self._dropped = True
            self._kill_pending_locked()
            root, self._owned_root = self._owned_root, None
            if root:
                try:
                    shutil.rmtree(root, ignore_errors=True)
                except Exception:
                    pass

    def _revive_if_dropped_locked(self) -> None:
        """内部自愈：曾被 drop 的会话再次被使用时透明恢复可用状态（不暴露 restart 给 LLM）。"""
        if not self._dropped:
            return
        self._dropped = False
        self._kill_pending_locked()
        if self.isolated:
            root = self._iso_root
            if not root or not os.path.isdir(root):
                root = tempfile.mkdtemp(prefix="myagent_isolated_")
                self._iso_root = root
                self._owned_root = root
            self.cwd = root
        else:
            self.cwd = os.getcwd()

    def reset(self) -> None:
        with self._lock:
            self._kill_pending_locked()
            self.cwd = self._iso_root if self.isolated and self._iso_root else os.getcwd()

    def _kill_pending_locked(self) -> None:
        p = self._pending
        self._pending = None
        if p is not None:
            try:
                p.abandon()
            except Exception:
                pass

    @staticmethod
    def _clamp_timeout(timeout) -> float:
        try:
            val = float(timeout)
        except Exception:
            return float(DEFAULT_TIMEOUT)
        if val <= 0:
            return float(DEFAULT_TIMEOUT)
        return float(min(val, MAX_TIMEOUT))

    def _resolve_timeout(self, timeout: Optional[float]) -> float:
        if timeout is None:
            return float(self.default_timeout)
        try:
            val = float(timeout)
        except Exception:
            return float(self.default_timeout)
        if val <= 0:
            return float(self.default_timeout)
        return float(min(val, MAX_TIMEOUT))

    def send(
        self,
        cmd=None,
        timeout: Optional[float] = None,
        on_output=None,
        input_text=None,
        close_stdin: bool = False,
        stall_seconds=None,
        signal_name=None,
    ) -> Tuple[str, int]:
        """执行命令或继续/控制挂起的进程，返回 (output_text, err_code)；语义同 Windows 版。"""
        text = ""
        if cmd is not None:
            text = str(cmd).replace("\r\n", "\n").replace("\r", "\n").strip()
        sig_name, sig_err = _parse_signal_name(signal_name)
        has_input_action = (
            input_text is not None or bool(close_stdin) or bool(sig_name)
        )

        if text and __ADMIN_ON__:
            if "/kill" in text:
                self.reset()
                return "shell state reset", ERR_OK
            if "/debug_on" in text:
                global __DEBUG_ON__
                __DEBUG_ON__ = True
                return "debug turn on", ERR_OK
            if "/debug_off" in text:
                __DEBUG_ON__ = False
                return "debug turn off", ERR_OK

        with self._lock:
            self._revive_if_dropped_locked()
            tmo = self._resolve_timeout(timeout)
            self._last_output_active = False
            # 内部自愈：原工作目录已被删除/移走时透明回到可用目录，避免会话不可用
            if not self.cwd or not os.path.isdir(self.cwd):
                if self.isolated and self._iso_root and os.path.isdir(self._iso_root):
                    self.cwd = self._iso_root
                else:
                    cur = os.path.abspath(self.cwd or "")
                    while cur and not os.path.isdir(cur):
                        parent = os.path.dirname(cur)
                        if parent == cur:
                            cur = ""
                            break
                        cur = parent
                    self.cwd = cur or os.getcwd()
            expired_note = ""
            p = self._pending
            if p is not None and time.time() - p.created > INPUT_MAX_PENDING_AGE:
                try:
                    expired_note = p.abandon(expired=True)
                except Exception:
                    expired_note = ""
                self._pending = None
            if not text:
                if self._pending is None:
                    if has_input_action:
                        msg = (
                            "[当前没有挂起的进程] input / close_stdin / signal 只在收到 "
                            "[疑似等待输入] 或 [疑似未终结] 这类提前返回后使用"
                            "（此时命令进程保留在内部等待续步）。请传 command 执行新命令。"
                        )
                        if sig_err:
                            msg = f"{sig_err}\n{msg}"
                        if expired_note:
                            msg = f"{expired_note}\n{msg}"
                        return msg, ERR_INVALID
                    if sig_err:
                        return sig_err, ERR_INVALID
                    if expired_note:
                        return expired_note, ERR_INVALID
                    return "", ERR_INVALID
                if sig_err:
                    return sig_err, ERR_INVALID
                override = None if stall_seconds is None else self._resolve_stall(stall_seconds)
                return self._pending.resume(
                    tmo,
                    on_output,
                    input_text,
                    close_stdin,
                    stall_override=override,
                    signal_name=sig_name,
                )
            note = expired_note
            if self._pending is not None:
                abandoned = self._pending.abandon()
                note = f"{note}\n{abandoned}" if note else abandoned
                self._pending = None
            self._active_stall = self._resolve_stall(stall_seconds)
            started = time.perf_counter()
            try:
                out, err = self._execute(text, tmo, on_output)
            except _WaitInput as w:
                rounds = 1 if w.reason in ("stall", "running") else 0
                np = _BashPending(self, w.sess, w.meta, w.prompt, wait_rounds=rounds)
                np.state_kind = w.reason if w.reason in ("stall", "running") else "prompt"
                np.last_elapsed = float(getattr(w.sess, "last_elapsed", 0.0) or 0.0)
                np.last_idle = float(getattr(w.sess, "last_idle", 0.0) or 0.0)
                self._pending = np
                if w.reason in ("stall", "running"):
                    fmt = (
                        self._format_running if w.reason == "running" else self._format_stall
                    )
                    out = fmt(w.text, w.sess.last_elapsed, w.sess.last_idle)
                else:
                    out = self._format_wait(w.text, w.prompt)
                err = ERR_WAIT_INPUT
            if note:
                out = f"{note}\n{out}" if out else note
            printm(
                f"[PtyShell.send] 耗时 {time.perf_counter() - started:.3f}s "
                f"err={err} cwd={self.cwd} out_len={len(out)}"
            )
            return out, err

    @staticmethod
    def _encode_input(input_text) -> bytes:
        s = str(input_text)
        if not s.endswith(("\n", "\r")):
            s += "\n"
        return s.encode("utf-8", errors="replace")

    def _resolve_stall(self, raw) -> float:
        if raw is None:
            return float(self.stall_seconds)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return float(self.stall_seconds)
        if val <= 0:
            return 0.0
        return min(val, float(MAX_TIMEOUT))

    def _format_lost_state(
        self,
        state_kind: str,
        prompt: str,
        created: float,
        elapsed: float,
        idle: float,
        expired: bool = False,
        chain: bool = False,
    ) -> str:
        """挂起状态丢失/被新命令终止/过期时的衔接说明（外部可能未收到上一次提前返回）。"""
        p = (prompt or "").strip()[:80]
        try:
            age = max(0.0, time.time() - float(created))
        except Exception:
            age = 0.0
        if state_kind == "stall":
            what = (
                f"疑似长时间无新输出（上次提前返回时已连续 {float(idle):.0f} 秒无新输出，"
                f"当时已运行 {float(elapsed):.1f} 秒）"
            )
        elif state_kind == "running":
            what = (
                f"疑似长时间未结束（持续有新输出，上次提前返回时已运行 {float(elapsed):.1f} 秒）"
            )
        else:
            what = f"疑似等待输入（疑似提示符：{p}）" if p else "疑似等待输入"
        if expired:
            mins = max(1, int(INPUT_MAX_PENDING_AGE // 60))
            return (
                f"[上一状态提示] shell 内部此前保留着一个未终结挂起状态：{what}；"
                f"已超过保留时限（{mins} 分钟）被清理，不能继续。"
                "若仍需处理该命令，请重新执行对应命令。"
            )
        chain_tail = "；原为分段命令，剩余分段不再执行" if chain else ""
        return (
            "[上一状态提示] 本次命令是在 shell 内部仍保留着上一命令未终结挂起状态时接收的"
            f"（若此前没有收到或已丢失上一次的提前返回，请知悉上一命令并未正常结束）：{what}，"
            f"上次提前返回约 {age:.0f} 秒前。已先终止该挂起进程并清理{chain_tail}；"
            "本次命令已从头开始正常执行。"
        )

    def _format_wait(self, text: str, prompt: str) -> str:
        p = (prompt or "").strip()[:200]
        body = (text or "").rstrip()
        parts = []
        if body:
            parts.append(body)
        parts.append(
            "[疑似等待输入] 命令尚未结束，输出停在疑似交互提示处；提示符识别可能失误，"
            "是否真的在等待输入由你判断。进程保持运行（未终止），本次调用提前返回当前画面。\n"
            f"识别到的疑似提示（最后一行）：{p}"
        )
        parts.append(
            "可采取的措施（再次调用 shell，command 留空；是否采取由你判断）：\n"
            "- 判断它在等输入：input=\"...\" 发送输入（可多行，自动补换行）；\n"
            "- 判断输入已足够或要它收尾：close_stdin=true 发送 EOF（可与 input 同用）；\n"
            "- 判断它卡在当前操作、想中断/结束：signal=\"INT\"（Ctrl+C 类中断）、\"TERM\"（请求结束）、"
            "\"KILL\"（强制结束；另支持 \"TSTP\" 暂停 / \"CONT\" 恢复 / \"HUP\" / \"QUIT\"）；\n"
            "- 判断其实不是等待（只是刷屏/帧短暂停顿）：什么都不传直接再调用一次继续等；\n"
            "- 判断不该继续这个交互：直接传新的 command（会先终止当前挂起进程），"
            "或改用非交互参数/把输入写入文件后重定向。"
        )
        return _truncate_output("\n".join(parts), self.max_output_chars)

    def _format_stall(self, text: str, elapsed: float, idle: float) -> str:
        body = (text or "").rstrip()
        parts = [
            f"[疑似未终结 · 已 {idle:.0f} 秒无新输出] 命令尚未结束（本轮已运行 {elapsed:.1f} 秒，"
            "最近一段时间没有新输出）；进程保持运行，先返回当前画面供你判断。"
            "它可能是：正在等待输入（提示符未被识别）、正在处理但暂无输出、"
            "或不会自行结束的持续输出/常驻类命令（如 top/watch/日志跟随）。"
        ]
        parts.append("当前已产生的输出：\n" + (body if body else "（暂无输出）"))
        parts.append(
            "可采取的措施（再次调用 shell，command 留空；是否采取由你判断）：\n"
            "- 判断还在正常运行、只是慢：不传参数直接调用继续等（静默窗口自动加倍）；"
            "也可传 stall_seconds=更大值 重设本次窗口（0=关闭提前返回，一直等到结束或 timeout）；\n"
            "- 判断疑似在等输入：传 input=\"...\" 发送一行；判断要它收尾：传 close_stdin=true 发送 EOF；"
            "想中断/停止它：传 signal=\"INT\"/\"TERM\"/\"KILL\"（TSTP/CONT 仅 POSIX）；\n"
            "- 判断不该继续（卡住/持续输出类/写法不对）：直接传新的 command（会先终止当前进程），"
            "或按上面画面改写（非交互参数/有限次数/拆分步骤/补详细日志）。"
        )
        return _truncate_output("\n".join(parts), self.max_output_chars)

    def _format_running(self, text: str, elapsed: float, idle: float) -> str:
        body = (text or "").rstrip()
        parts = [
            f"[疑似未终结 · 本轮已持续运行 {elapsed:.0f} 秒未结束] 命令仍在产生输出"
            f"（最近一次输出在 {idle:.1f} 秒前），未见结束迹象；进程保持运行，先返回当前画面供你判断。"
            "它可能是：正常推进中的长任务、持续刷新的监视/跟随类命令（如 top/watch、日志跟随、循环打印），"
            "或尚未结束的交互会话。"
        ]
        parts.append("当前已产生的输出：\n" + (body if body else "（暂无输出）"))
        parts.append(
            "可采取的措施（再次调用 shell，command 留空；是否采取由你判断）：\n"
            "- 判断仍在正常推进、不用打断：不传参数直接调用继续等（窗口自动加倍，返回间隔变长）；"
            "也可传 stall_seconds=更大值 重设窗口，0=关闭提前返回（一直等到结束或 timeout）；\n"
            "- 若是持续刷新/跟随类命令、想看清当前内容：传入 signal=\"INT\"/\"TERM\"/\"KILL\" 中断它，"
            "或直接传新 command 放弃并改为一次性写法（如 top -b -n 1、限定行数/次数/采样时长）；\n"
            "- 判断疑似在等输入：传 input=\"...\" 发送一行；判断要它收尾：传 close_stdin=true 发送 EOF；\n"
            "- 判断卡住或写法不对：直接传新的 command（会先终止当前进程）再改写。"
        )
        return _truncate_output("\n".join(parts), self.max_output_chars)

    @staticmethod
    def _cleanup_meta(meta) -> None:
        for p in (meta or {}).get("paths") or ():
            try:
                os.unlink(p)
            except OSError:
                pass

    def _finish_bash(self, meta, text, rc, timed_out, timeout):
        self._cleanup_meta(meta)
        if not timed_out:
            token = (meta or {}).get("token")
            text, rc2, new_cwd = self._extract_state(text, token, rc)
            rc = rc2
            if new_cwd and os.path.isdir(new_cwd):
                self.cwd = new_cwd
        return self._finalize(text, rc, timed_out, timeout)

    def _build_script(self, cmd: str, token: str) -> str:
        mark_rc = f"{MARK_PREFIX}{token}__RC=%s"
        mark_cwd = f"{MARK_PREFIX}{token}__CWD=%s"
        save_fn = (
            "__myagent_save_state() {\n"
            "  __myagent_rc=$?\n"
            f"  printf '\\n{mark_rc}\\n' \"$__myagent_rc\"\n"
            f"  printf '{mark_cwd}\\n' \"$PWD\"\n"
            "}\n"
            "trap __myagent_save_state EXIT\n"
        )
        return save_fn + cmd + "\n"

    def _extract_state(
        self, text: str, token: str, fallback_rc: Optional[int]
    ) -> Tuple[str, Optional[int], Optional[str]]:
        rc_re = re.compile(
            rf"^{re.escape(MARK_PREFIX)}{token}__RC=(-?\d+)$", re.M
        )
        cwd_re = re.compile(
            rf"^{re.escape(MARK_PREFIX)}{token}__CWD=(.*)$", re.M
        )
        rc_val = None
        cwd_val = None
        m = rc_re.search(text)
        if m:
            rc_val = int(m.group(1))
            text = text[: m.start()] + text[m.end():]
        m2 = cwd_re.search(text)
        if m2:
            cwd_val = m2.group(1).strip() or None
            text = text[: m2.start()] + text[m2.end():]
        if rc_val is None:
            rc_val = fallback_rc
        return text, rc_val, cwd_val

    def _spawn(self, cmd: str, token: str) -> Tuple[subprocess.Popen, str]:
        script = self._build_script(cmd, token)
        fd, path = tempfile.mkstemp(prefix="myagent_shell_", suffix=".sh")
        try:
            os.write(fd, script.encode("utf-8"))
        finally:
            os.close(fd)
        env = (
            {k: v for k, v in os.environ.items() if k in _ISO_ENV_KEYS}
            if self.isolated
            else os.environ.copy()
        )
        env.setdefault("LANG", "C.UTF-8")
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            ["/bin/bash", "--norc", "--noprofile", path],
            cwd=self.cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return proc, path

    def _drive_session(self, sess, meta, timeout, on_output):
        text, rc, status, prompt = sess.run_turn(
            timeout, on_output, self.max_output_chars
        )
        if status in ("wait", "stall", "running"):
            raise _WaitInput(text, prompt, sess, meta, reason=status)
        if status == "timeout":
            self._last_output_active = sess.last_active_timeout
            sess.cleanup()
            return text, rc, True
        sess.cleanup()
        return text, rc, False

    def _execute(self, cmd: str, timeout: float, on_output=None) -> Tuple[str, int]:
        token = uuid.uuid4().hex[:16]
        meta = {"token": token, "paths": ()}
        try:
            proc, path = self._spawn(cmd, token)
        except OSError as e:
            return self._finalize(f"无法启动 bash: {e}", 1, False, timeout)
        meta["paths"] = (path,)
        sess = _ProcSession(
            proc, allow_wait=True, stall_after=getattr(self, "_active_stall", 0.0)
        )
        try:
            text, rc, timed_out = self._drive_session(sess, meta, timeout, on_output)
        except _WaitInput:
            raise
        except Exception:
            sess.cleanup()
            self._cleanup_meta(meta)
            raise
        return self._finish_bash(meta, text, rc, timed_out, timeout)

    @staticmethod
    def _kill_group(proc: subprocess.Popen) -> None:
        _kill_proc_group(proc)

    @staticmethod
    def _classify_timeout(text: str, still_outputting: bool = False) -> Tuple[str, str]:
        """按超时前最近的输出归类（口径与 Windows 版一致）。"""
        tail = (text or "").strip()
        if not tail:
            return (
                "期间无输出",
                "超时期间没有任何输出，可能卡在网络/锁/死循环，或程序只缓冲输出。"
                "建议加输出/详细日志参数（如 python -u、--verbose）或拆小步骤定位；"
                "若确认是正常长耗时任务，可显式传更大的 timeout。",
            )
        recent = tail[-1500:]
        lines = [ln.strip() for ln in recent.splitlines() if ln.strip()]
        last_line = lines[-1] if lines else ""
        win = "\n".join(lines[-2:])[-400:]
        looks_prompt = bool(_PROMPT_RE.search(win)) or (
            0 < len(last_line) <= 200
            and last_line.endswith((":", "：", "?", "？", ">", ">>>", "...", "…"))
        )
        if still_outputting:
            return (
                "持续输出不止",
                "命令到超时前仍在不断产生输出。若是监控/跟随类命令（如 top/watch、持续 ping、日志跟随），"
                "它本身不会自行结束：请改成有限次数的写法（只取一次快照、限定次数/时长、只看前 N 行）"
                "或重定向到文件后再读取需要的部分，不要原样重试（若只想先看当前画面，可在调用时传较小的"
                " stall_seconds，持续输出达到约 3 倍该值仍未结束时 shell 会先返回画面快照并保留进程）；"
                "若确是会结束的正常长任务（安装/构建/批处理），"
                "可显式加大 timeout（上限 600 秒）或改为后台执行。",
            )
        if looks_prompt:
            return (
                "疑似等待输入",
                "输出停在疑似交互提示处。若是交互式命令，请单独重新执行它——停在提示符时"
                "会提前返回疑似等待提示（[疑似等待输入]），再用 input/close_stdin 继续；"
                "也可改用非交互参数（-y/--yes/--non-interactive）或把输入写入文件/管道提供。",
            )
        if _PROGRESS_RE.search(recent):
            return (
                "长时间运行中",
                "命令仍有输出并在推进（安装/构建/下载等），只是超过了本次等待上限。"
                "确认是正常耗时任务时，可显式传更大的 timeout 重试（上限 600 秒）或改为后台执行。",
            )
        return (
            "已有输出但未完成",
            "命令已产生输出但未在限定时间结束，可能处理量过大或仍在工作。"
            "请缩小处理范围/拆分步骤，或确认是正常长耗时任务后显式增大 timeout（上限 600 秒）。",
        )

    def _finalize(
        self, text: str, rc: Optional[int], timed_out: bool, timeout: float
    ) -> Tuple[str, int]:
        text = _normalize_text(text)
        if timed_out:
            kind, guide = self._classify_timeout(
                text, still_outputting=self._last_output_active
            )
            note = (
                f"[命令执行超时：{kind}] 超过 {timeout:g} 秒未正常结束，已终止其进程组；"
                f"以上为终止前已产生的输出。{guide}"
                f"（按约定，合法命令不应触发超时：未正常结束视为当前写法不可用，请按提示修正后执行；"
                f"单次上限 {MAX_TIMEOUT} 秒。）"
            )
            out = f"{text}\n{note}" if text else note
            return _truncate_output(out, self.max_output_chars), ERR_TIMEOUT
        out = text
        if rc not in (0, None):
            tail = f"[exit code: {rc}]"
            out = f"{text}\n{tail}" if text else tail
        return _truncate_output(out, self.max_output_chars), ERR_OK


if __name__ == "__main__":
    shell = PtyShell()
    while True:
        try:
            text = input(">:")
        except (EOFError, KeyboardInterrupt):
            break
        resp, err = shell.send(text)
        print(f"[err={err}]")
        print(resp)
