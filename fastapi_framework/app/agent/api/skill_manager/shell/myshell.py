# -*- coding: utf-8 -*-
"""Windows CMD 执行层：无状态子进程 + 目录持久 + 多行命令分段执行。

为什么重写（针对旧 PTY 方案的结构性问题）：
- 旧实现维护一个常驻 cmd.exe + 读线程 + echo 标记协议，把多行命令按行拆开发送：
  1) 逐行发送会破坏引号跨行的命令（典型：多行 python -c "..."），第一行引号未闭合
     导致 cmd 进入续行，后续行与 __END__ 标记全部被吞进字符串，每次空等 30s*2 才探测，
     再等 30s 才确认卡死 -- 这就是历史上 60s 甚至上百秒的"假卡死"。
  2) 重建终端与读线程存在竞态（droped 标志被重置后旧线程会自行 init 出第二个 PTY）。
  3) 回显、提示符、ANSI 控制码混在输出里；交互式命令（python/pause/more）能永久挂起。

新实现：
1. 每条命令在独立子进程中执行（退出码天然由进程返回，无需回显/哨兵猜测，线程安全）。
   会话状态不靠常驻进程，而由 PtyShell 实例保存：cwd + 环境变量增量（脚本通道前后
   `set` 快照差分）。
2. 执行通道（正确性优先：能证明与 CMD 语义等价才走直执行/分段，否则交回 CMD 通道）：
   - 分段执行（_run_segments）：把命令按引号外的 && / || / & / 换行拆成多段，
     每段独立选择 direct 或 cmd 通道，并严格保持 && / || 短路语义；
     cd 段由 Python 直接处理（工作目录跨调用保持）。
   - direct 执行（_run_exec）：把命令名解析为 .exe/.com 后，参数文本**原样**拼进
     CreateProcess 命令行，不经 cmd、也不自行分词/转义（引号状态按 C 运行时规则识别
     \\" 转义），子进程自己按 C 规则解析参数：支持引号内换行、转义引号、引号内 & | < >。
     仅当段内不存在会被 CMD 展开的 %变量%（引号内 CMD 同样展开）时才直执行，
     否则退回 CMD 通道（引号跨行且含 %变量% 的段无法安全传递，直接明确拒绝）。
   - cmd 通道：不改状态且单行的用 `cmd.exe /d /s /c "chcp 65001>nul & <cmd>"`；
     多行或可能改环境变量的，写临时 .cmd 脚本执行并回写退出码/最终目录/env 快照；
     含交互式 for 变量（单百分号）时走 stdin 交互通道（保持交互式 cmd 语法语义）。
3. 交互与观察：stdin 保持打开；运行中提前返回（进程不终止，在会话内挂起）有两类触发，
   返回文案只描述“疑似”状态供 LLM 自行判断，不下绝对结论：
   a) 识别到疑似交互提示（Password:/>>>/(y/n)/请按任意键… 或行尾像提示符且无换行）且短暂静止
      → 返回 [疑似等待输入] 与识别到的最后一行；
   b) 无新输出达到停顿窗口（默认 10 秒，stall_seconds 可调/可关）→ 返回 [疑似未终结·已 N 秒无新输出]
      的画面快照，不猜它是否在等输入（可能是等待输入/无输出处理/持续输出类命令），供观察决策。
   c) 持续有新输出但本轮运行达到 3×停顿窗口仍未结束（窗口为 0 时关闭）→ 返回
      [疑似未终结·本轮已持续运行 N 秒未结束] 的画面快照（进程不杀），用于观察持续刷屏/常驻类命令。
   下一次调用（command 留空）可传 input 发送输入（即使未识别提示符也可发）、close_stdin 发 EOF、
   signal 发控制信号（INT 中断 / TERM 请求结束 / KILL 强制结束；Windows 无 POSIX 的 HUP/QUIT/TSTP/CONT）、
   什么都不传继续等待（停顿窗口自动翻倍）、或传新 command（自动终止旧进程）。
   若外部丢失了上一次提前返回的状态，shell 内部仍保留挂起状态；下一次新命令的返回会携带
   [上一状态提示]（说明该命令是在仍有旧挂起状态下接收的、旧进程已被终止/或已过期清理）。
   其余成对 req/resp 命令仍同步返回，不做异步任务/轮询；观察也是同步早返回，不是并发查询。
4. 超时：仅作为“未识别为等待输入、也不结束”的兜底（渐进终止：先 CTRL_BREAK 温和请求并宽限，
   仍未退出再 taskkill /F /T 强杀进程树），返回已产生输出；
   按超时前输出粗分类原因（无输出/持续输出不止/疑似等待输入/长时间运行中/已有输出），给出改法。
   按约定，正常合法命令不应触发超时——超时视为该命令当前写法不可用（按提示改法：交互用
   input/close_stdin、监控类改有限次数、长耗时任务预先调大 timeout 或拆分），不做重试拦截。
5. 输出：stdout/stderr 合并为管道，按块 os.read 增量解码，实时回调给界面（节流合并），捕获缓冲
   有硬上限（超出丢中段、保留头+尾状态标记），防止 top 一类持续刷屏命令把内存/SSE 打爆；
   完整文本按 utf-8 优先、gb18030 回退解码、超长截断保留头尾；非零退出码末尾标注 [exit code: N]。
6. 环境：子进程注入 PYTHONUTF8=1 / PYTHONIOENCODING=utf-8（防止 Python 在 GBK 控制台
   输出中文/韩文时 UnicodeEncodeError），cmd 通道统一先 chcp 65001（中文/韩文不乱码）。
7. 隔离终端（isolated=True）：独立临时工作目录 + 最小宿主环境，不共享主会话 cwd/env/挂起进程；
   供局部执行节点/半沙箱使用（当前是状态隔离，后续沙箱策略在 spawn 处包装）。
8. 内部自愈：曾被 drop/异常的会话实例再次使用时自动恢复，LLM 无需感知 restart；空闲会话由
   ShellSkill 定时回收（TTL 可配），不设数量上限。

参考了 bytedance/trae-agent 的 bash_tool 思路（持久会话 + 退出码哨兵 + 超时即作废），
但这里不采用"常驻 shell + 括号块"：实测 Windows cmd 的括号块同样无法传递引号跨行的
多行 python -c 参数；且常驻会话在超时后必须整体重建、`!` 受延迟展开影响。
独立子进程 + argv 直传 + 分段 cd 既消除了卡死重建，也能真正执行多行参数命令。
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
from typing import List, Optional, Sequence, Tuple

from ...agent_config import get_config

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_TIMEOUT = 120          # 单次命令默认超时（秒）
MAX_TIMEOUT = 600              # 单次命令允许的最大超时（秒）
DEFAULT_MAX_OUTPUT_CHARS = 60000
# 实时回调合并节流：持续刷屏（top/watch/进度条）时限制推送频率与单条大小
STREAM_FLUSH_INTERVAL = 0.12
STREAM_FLUSH_MAX_CHARS = 8192
# 实时回调给前端的累计字符上限（防止超长输出拖垮 SSE）；最终返回仍走原有截断
MAX_STREAM_CALLBACK_CHARS = 200_000
# 捕获缓冲保底上限（字节）：超出后丢弃中段、保留头(前 256KB)+尾，避免持续输出撑爆内存
CAPTURE_MIN_BYTES = 4_000_000
CAPTURE_HEAD_BYTES = 256_000

ERR_OK = 0
ERR_INVALID = -1               # 空命令 / 无法启动 / 无法安全传递（明确拒绝执行）
ERR_TIMEOUT = -2               # 命令超时，已终止进程树
ERR_WAIT_INPUT = 1             # 命令停在交互提示等待输入：进程保持运行，可继续 input/close_stdin/新命令

# 提前返回（进程挂起、不杀）的两类触发：
#  1) 识别到交互提示（快路径）：提示符尾部 + 短暂静止 → 立即交还控制权，提示可 input/EOF
#  2) 静默停顿快照（兜底观察）：无新输出达到停顿窗口 → 把当前画面与状态交还模型判断，
#     不猜它是否在等输入（漏识别提示符/无提示符等待/卡死/慢任务都能看到现场）
INPUT_ACTIVE_IDLE = 0.12       # 强提示符的最小静止间隙（输出持续刷屏时也能在间隙识别）
INPUT_PROMPT_IDLE = 0.45       # 泛化提示符静止阈值（无换行行尾 + 行尾像提示符）
INPUT_GENERIC_IDLE = 0.9       # 泛化行尾（: ? > … 且无换行）静止阈值
DEFAULT_STALL_SECONDS = 10.0   # 默认静默停顿窗口（秒）；0 表示关闭停顿早返回
CONTINUOUS_SNAPSHOT_FACTOR = 3.0  # 持续有新输出时：本轮运行达到 3×窗口仍未结束也返回画面快照（窗口为 0 则关闭）
STALL_BACKOFF_MAX = 60.0       # 仅继续等待时停顿窗口逐次翻倍的上限（秒）
INPUT_MAX_PENDING_AGE = 1800   # 挂起的交互进程最长保留秒数（再次调用时过期清理）
# 渐进终止：先请求温和结束（Windows: CTRL_BREAK 控制台事件），等待该秒数仍未退出才强杀进程树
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
# Windows 下仅支持暂停进程的 INT/TERM/KILL（没有 POSIX 的 HUP/QUIT/TSTP/CONT）
_WIN_SUPPORTED_SIGNALS = ("INT", "TERM", "KILL")
# 隔离终端保留的最小环境变量（其余宿主环境变量不继承，避免外部状态泄漏）
_ISO_ENV_KEYS = {
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "OSNAME",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "PUBLIC",
}
# 辅助判断进程组是否还活着（POSIX）
def _parse_signal_name(raw) -> "Tuple[Optional[str], str]":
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
            f"不支持的 signal: {raw!r}；可用 INT(中断/Ctrl+C)、TERM(请求结束)、KILL(强制结束)"
            "（POSIX 另支持 HUP/QUIT/TSTP/CONT）"
        )
    return name, ""


def _hidden_startupinfo():
    """Windows 隐藏控制台窗口（同时保留控制台，便于发送 CTRL_BREAK 控制事件）。"""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si

MARK_PREFIX = "__MYAGENT__"

# 交互提示判定（只看最后一行；用于超时归类时也复用）
_PROMPT_RE = re.compile(
    r"(?im)(?:^|[>\s])(?:>>>\s*$|\.\.\.\s*$|password\s*[:：]|passphrase\s*[:：]|pin\s*[:：]"
    r"|(?:user\s*name|login)\s*[:：]|enter\s+[^\n]{0,40}[:：]|press\s+any\s+key|按任意键"
    r"|more\?\s*$|--\s*more\s*--|"
    r"(?:continue|proceed)\?\s*\[?y/?n\]?|are\s+you\s+sure[^\n]*\?|confirm[^\n]*\?|"
    r"\[y/n\]\s*$|\(y/n\)\s*$|请输入[^\n]{0,30}[:：]\s*$|请确认|"
    r"in\s*\[\d*\]:\s*$|\b(?:mysql|sql|diskpart)\s*>\s*$)"
)
# 末行提示符判定专用（允许提示符前带旋转字符/进度字符，如 "*Enter value: "）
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
# 可能改动会话环境变量的关键字（单行命令命中时改走 .cmd 脚本通道以回写 env 快照）
_ENV_MUTATE_RE = re.compile(r"(?i)\b(set|path|pushd|popd|cd|chdir|subst|doskey)\b")
_DYNAMIC_ENV_KEYS = {"CD", "DATE", "TIME", "RANDOM", "ERRORLEVEL"}
_FORCED_ENV_KEYS = {"PYTHONUTF8", "PYTHONIOENCODING", "PYTHONUNBUFFERED"}

# 命令通道前置：把控制台代码页切到 UTF-8，避免中文/韩文命令行参数与输出变成乱码或 ??。
_CHCP_PREFIX = "chcp 65001>nul & "

# cmd.exe 内建命令（不能直接 CreateProcess）
_CMD_INTERNALS = {
    "assoc", "break", "call", "cd", "chdir", "cls", "color", "copy", "date", "del",
    "dir", "echo", "endlocal", "erase", "exit", "for", "ftype", "goto", "if", "md",
    "mkdir", "mklink", "move", "path", "pause", "popd", "prompt", "pushd", "rd",
    "rem", "ren", "rename", "rmdir", "set", "setlocal", "shift", "start", "time",
    "title", "type", "ver", "verify", "vol",
}

# 会改变 cmd 会话状态的内建：一旦出现就不能按段拆分（拆分后状态不跨段共享）。
_SESSION_STATE_INTERNALS = {
    "set", "setlocal", "endlocal", "path", "pushd", "popd", "call", "start",
    "exit", "goto", "shift", "subst", "assoc", "ftype", "doskey", "cd", "chdir",
}

# 交互式 for 变量（命令行语法 for %i ...，批处理里要写 %%i）
_INTERACTIVE_FOR_RE = re.compile(r"(?is)\bfor\b[^\r\n]*?\s%[A-Za-z](?![A-Za-z0-9_%])")

_CD_RE = re.compile(r"^cd(?=$|\s)", re.I)
_DRIVE_ONLY_RE = re.compile(r"^[A-Za-z]:$")

# 状态标记（用于脚本通道/stdin 通道回写退出码与最终目录）
_STATE_RE_TMPL = r"^{prefix}{token}__RC=(-?\d+)__CWD=(.*)$"

__ADMIN_ON__ = False
__DEBUG_ON__ = False


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def printm(msg):
    if __DEBUG_ON__:
        print(msg)


def _cfg_int(path: str, default: int, lo: int, hi: int) -> int:
    """读取整数配置，缺失/类型不符时回退默认值并夹取范围。"""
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

def _decode_output(raw: Optional[bytes]) -> str:
    """管道字节解码：utf-8 优先，失败退回 gb18030（尽量只做一次整体判断）。"""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip("\n")


def _truncate_output(text: str, max_chars: int) -> str:
    if not text or not max_chars or len(text) <= max_chars:
        return text
    total = len(text)
    head = max(1, int(max_chars * 0.6))
    tail = max(1, max_chars - head - 120)
    note = f"\n...[输出过长已截断：原 {total} 字符，仅保留前 {head} 与后 {tail} 字符]...\n"
    return text[:head] + note + text[-tail:]


def _strip_quoted(text: str) -> str:
    """把双引号（含 \\" 转义）内的内容替换成空格，仅用于关键词语法判断，不用于执行。"""
    out: List[str] = []
    in_q = False
    bs = 0
    for ch in text:
        if ch == "\\":
            bs += 1
            out.append(" " if in_q else ch)
            continue
        if ch == '"':
            if bs % 2 == 0:
                in_q = not in_q
            out.append(" ")
            bs = 0
            continue
        bs = 0
        out.append(" " if in_q else ch)
    return "".join(out)


# CMD 内置动态变量（不在进程环境里，但命令行/批处理里会被展开）
_CMD_DYNAMIC_VARS = {
    "CD", "DATE", "TIME", "RANDOM", "ERRORLEVEL", "CMDEXTVERSION", "CMDCMDLINE",
}


def _cmd_would_expand_percent(seg: str, env_keys) -> bool:
    """段内是否存在会被 CMD 展开的 %变量%（CMD 对引号内同样展开）。

    仅用于判断段能否安全走 direct（绕过 CMD）：
    - %TEMP% 这类在环境里（或 CMD 动态变量）存在 → 会被 CMD 替换 → direct 不等价，不能用；
    - Python 格式化里不配对的单 %（如 '%d' % 3）或未定义变量名 → CMD 命令行原样保留，
      direct 原样传参与之等价，可继续直执行（不误伤常见写法）；
    - '%%' 空名不触发（命令行下 CMD 保持 '%%' 原样，批处理才折叠为 '%'，那是脚本通道语义）。
    """
    if "%" not in seg:
        return False
    i, n = 0, len(seg)
    while i < n:
        if seg[i] != "%":
            i += 1
            continue
        j = seg.find("%", i + 1)
        if j == -1:
            return False
        inner = seg[i + 1:j]
        name = inner.split(":", 1)[0].strip().upper()
        if name and (name in env_keys or name in _CMD_DYNAMIC_VARS):
            return True
        i = j + 1
    return False


def _split_utf8_chunk(data: bytes) -> Tuple[Optional[str], bytes]:
    """把新到的字节尽量按 UTF-8 解码，末尾不完整的多字节序列留给下一块。

    返回 (text, remaining)：text=None 表示这段不是合法 UTF-8（调用方回退 gb18030 整段解）。
    仅用于实时预览（最终结果仍按整段缓冲统一解码）。
    """
    n = len(data)
    for cut in range(0, 4):
        end = n - cut
        if end <= 0:
            return "", data
        try:
            return data[:end].decode("utf-8"), data[end:]
        except UnicodeDecodeError as e:
            # 错误正好落在截断处且只涉及末尾 ≤3 字节 → 视为跨块的不完整字符，多切一点再试
            if e.end == end and (end - e.start) <= 3:
                continue
            return None, b""
    return None, b""


def _utf8_safe_head(b: bytes) -> bytes:
    """截断缓冲头部时去掉末尾可能被切开的 UTF-8 字符（非 UTF-8 内容原样返回）。"""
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
    """截断缓冲尾部时去掉开头可能被切开的 UTF-8 续字节（非 UTF-8 内容原样返回）。"""
    for skip in range(0, 4):
        if skip >= len(b):
            break
        try:
            b[skip:].decode("utf-8")
            return b[skip:]
        except UnicodeDecodeError:
            continue
    return b


def _has_interactive_for(cmd: str) -> bool:
    """是否含命令行形态的 for %i（批处理模式只认 %%i）；忽略引号里的文本。"""
    return bool(_INTERACTIVE_FOR_RE.search(_strip_quoted(cmd or "")))


def _has_quoted_newline(seg: str) -> bool:
    """是否存在落在双引号内部的换行（\" 不算引号边界；与 C 运行时参数解析同规则）。"""
    in_q = False
    bs = 0
    for ch in seg:
        if ch == "\\":
            bs += 1
            continue
        if ch == '"':
            if bs % 2 == 0:
                in_q = not in_q
            bs = 0
            continue
        if ch == "\n" and in_q:
            return True
        bs = 0
    return False


def _split_cmd_segments(cmd: str) -> Optional[List[Tuple[Optional[str], str]]]:
    """按 CMD 顶层连接符拆分命令。

    返回 [(连接符, 段文本), ...]；连接符是相对前一段的：None / '&&' / '||' / '&'。
    引号内（含换行）内容原样保留。遇到引号外的 | < > ( ) ^ % 时返回 None，
    表示必须交给完整 CMD 通道解释（管道、重定向、括号块、变量展开、转义符）。
    """
    segs: List[Tuple[Optional[str], str]] = []
    buf: List[str] = []
    conn: Optional[str] = None
    in_q = False
    i, n = 0, len(cmd)

    def flush(next_conn: Optional[str]) -> None:
        nonlocal buf, conn
        segs.append((conn, "".join(buf).strip()))
        buf = []
        conn = next_conn

    while i < n:
        ch = cmd[i]
        if ch == '"':
            # 与 C 运行时一致的反斜杠转义：奇数个反斜杠后的引号是参数里的字面引号，不切换引号状态
            k = i - 1
            while k >= 0 and cmd[k] == "\\":
                k -= 1
            if (i - 1 - k) % 2 == 0:
                in_q = not in_q
            buf.append(ch)
            i += 1
            continue
        if in_q:
            buf.append(ch)
            i += 1
            continue
        if ch == "|":
            if i + 1 < n and cmd[i + 1] == "|":
                flush("||")
                i += 2
                continue
            return None
        if ch in "<>()^%":
            return None
        if ch == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                flush("&&")
                i += 2
                continue
            flush("&")
            i += 1
            continue
        if ch == "\n":
            if "".join(buf).strip():
                flush("&")
            i += 1
            continue
        buf.append(ch)
        i += 1

    if in_q:
        return None
    tail = "".join(buf).strip()
    if tail:
        segs.append((conn, tail))
    if not segs or any(not seg for _, seg in segs):
        return None
    return segs


def _extract_head(seg: str) -> Optional[Tuple[str, str]]:
    """取段首可执行名与**原样**参数文本（参数不再分词/重组，直接交子进程自己解析）。

    返回 (head_token, raw_args)；无法安全判定时返回 None（整条退回 CMD 通道）。
    行首 `@` 是 CMD 的回显抑制符（如 `@python -c "..."`），解析命令名时剥离，
    不进入 direct 命令行；走 CMD 通道时仍按原段交给 cmd 解释。
    """
    s = seg.strip()
    if not s:
        return None
    if s.startswith("@") and len(s) > 1 and not s[1].isspace():
        s = s[1:]
    if s[0] == '"':
        # 引号包裹的路径：找未被奇数反斜杠转义的闭合引号
        j = 1
        while j < len(s):
            if s[j] == '"':
                k = j - 1
                while k >= 1 and s[k] == "\\":
                    k -= 1
                if (j - 1 - k) % 2 == 0:
                    break
            j += 1
        if j >= len(s):
            return None
        head = s[1:j]
        if not head or '"' in head:
            return None
        return head, s[j + 1:].lstrip()
    m = re.match(r"^([^\s]+)(?:\s+(.*))?$", s, re.S)
    if not m:
        return None
    head = m.group(1)
    if '"' in head or "=" in head:
        return None
    return head, (m.group(2) or "").strip()


_PY_BASENAMES = {
    "python", "python.exe", "python3", "python3.exe",
    "py", "py.exe", "python3w.exe", "pythonw.exe",
}


def _is_python_head(head_token: str) -> bool:
    base = os.path.basename((head_token or "").strip('"')).lower()
    return base in _PY_BASENAMES or (
        base.startswith("python") and base.endswith(".exe")
    )


def _win_argv_from_args(arg_text: str) -> List[str]:
    """用 Windows CommandLineToArgvW 解析参数文本，与 python.exe C 运行时看到的 argv 完全一致。"""
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.INT)]
    shell32.CommandLineToArgvW.restype = ctypes.c_void_p
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    argc = wintypes.INT()
    argv = shell32.CommandLineToArgvW(f'"python.exe" {arg_text}', ctypes.byref(argc))
    if not argv:
        raise ValueError("CommandLineToArgvW 解析失败")
    try:
        out = []
        for i in range(argc.value):
            pval = ctypes.cast(argv + i * ctypes.sizeof(ctypes.c_void_p), ctypes.POINTER(wintypes.LPWSTR))
            out.append(str(pval.contents.value or ""))
        return out
    finally:
        kernel32.LocalFree(argv)


def _find_dash_c_quoted_span(raw_args: str) -> Optional[Tuple[int, int, int]]:
    """在 python raw_args 中定位首个 -c 及其紧跟的双引号参数。

    返回 (dash_c_start, code_open_quote_idx, code_close_end_idx_exclusive)；
    引号闭合规则与 C 运行时一致（奇数反斜杠后的引号为字面引号）。
    """
    i, n = 0, len(raw_args)
    while i < n:
        while i < n and raw_args[i].isspace():
            i += 1
        if i >= n or raw_args[i] in "&|<>":
            return None
        tstart = i
        in_q = False
        tok_chars: List[str] = []
        while i < n:
            ch = raw_args[i]
            if ch == '"':
                k = i - 1
                while k >= 0 and raw_args[k] == "\\":
                    k -= 1
                if (i - 1 - k) % 2 == 0:
                    in_q = not in_q
                    i += 1
                    continue
                tok_chars.append(ch)
                i += 1
                continue
            if not in_q and (ch.isspace() or ch in "&|<>"):
                break
            tok_chars.append(ch)
            i += 1
        tok = "".join(tok_chars)
        if tok == "-c" and not in_q:
            while i < n and raw_args[i].isspace():
                i += 1
            if i < n and raw_args[i] == '"':
                qopen = i
                j = i + 1
                while j < n:
                    if raw_args[j] == '"':
                        k = j - 1
                        while k >= 0 and raw_args[k] == "\\":
                            k -= 1
                        if (j - 1 - k) % 2 == 0:
                            return tstart, qopen, j + 1
                    j += 1
            return None
        if i == tstart:
            i += 1
    return None


def _split_raw_segments_loose(cmd: str) -> List[Tuple[str, str]]:
    """按 CMD 顶层连接符（&& / || / & / 换行 / |）宽松切分，保留每段前的连接符。

    与 _split_cmd_segments 不同：引号外 > < % 等不判失败（它们属于段内重定向文本），
    仅用于给多行 python 片段做定位改写，不做静态执行判定。
    """
    segs: List[Tuple[str, str]] = []
    buf: List[str] = []
    conn = ""
    in_q = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == '"':
            k = i - 1
            while k >= 0 and cmd[k] == "\\":
                k -= 1
            if (i - 1 - k) % 2 == 0:
                in_q = not in_q
            buf.append(ch)
            i += 1
            continue
        if not in_q:
            if ch == "&" or ch == "|":
                op = ch
                if i + 1 < n and cmd[i + 1] == ch and ch in ("&", "|"):
                    op = ch * 2
                    i += 2
                else:
                    i += 1
                segs.append((conn, "".join(buf)))
                buf = []
                conn = op
                continue
            if ch == "\r" and i + 1 < n and cmd[i + 1] == "\n":
                segs.append((conn, "".join(buf)))
                buf = []
                conn = "\r\n"
                i += 2
                continue
            if ch == "\n":
                segs.append((conn, "".join(buf)))
                buf = []
                conn = "\n"
                i += 1
                continue
        buf.append(ch)
        i += 1
    segs.append((conn, "".join(buf)))
    return segs


def _rewrite_python_for_cmd(cmd: str, path_for) -> Tuple[str, List[Tuple[str, str]]]:
    """把 CMD 不擅长承载的 Python 代码片段改写成临时 .py 执行（对模型透明）。

    支持两类（仅限 python 解释器段）：
      1. `python - <<'EOF' ... EOF` heredoc 块（CMD 原生不支持 heredoc）；
      2. 多行 `python -c "..."`（引号内代码含换行），尤其是混用引号外重定向/管道的场景——
         改写后代码落临时 UTF-8 .py，命令行变为单行 `python "tmp.py" <原重定向/参数后缀>`，
         既不再触发批处理跨行引号中断，也不受 CMD 对引号内 %变量% 预展开的影响。
    path_for(index) -> str：由调用方提供临时文件路径分配器。
    返回 (改写后命令, [(path, code), ...])。
    """
    if not cmd or ("python" not in cmd.lower() and "py" not in cmd.lower()):
        return cmd, []
    scripts: List[Tuple[str, str]] = []

    # 1) heredoc：逐行扫描闭合标记，精确提取源码
    lines = cmd.splitlines(keepends=True)
    out_lines: List[str] = []
    hdr_re = re.compile(
        r"^(?P<prefix>.*?)(?P<py>\"[^\"\r\n]*python[^\"\r\n]*\"|[^\s&|<>\"]*(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?)"
        r"\s+-\s*<<\s*['\"]?(?P<tag>[A-Za-z_][A-Za-z0-9_]*)['\"]?[ \t]*(?P<args>.*?)[ \t]*$",
        re.I,
    )
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        stripped_line = raw_line.rstrip("\r\n")
        m = hdr_re.match(stripped_line) if ("<<" in stripped_line and "-" in stripped_line) else None
        if not m or not _is_python_head(m.group("py").strip('"')):
            out_lines.append(raw_line)
            idx += 1
            continue
        tag = m.group("tag")
        close_re = re.compile(r"^[ \t]*" + re.escape(tag) + r"[ \t]*(?P<tail>(?:[<>|&].*)?)$")
        end_line = None
        close_tail = ""
        for j in range(idx + 1, len(lines)):
            cm = close_re.match(lines[j].rstrip("\r\n"))
            if cm:
                end_line = j
                close_tail = (cm.group("tail") or "").strip()
                break
        if end_line is None:
            out_lines.append(raw_line)
            idx += 1
            continue
        body = "".join(lines[idx + 1:end_line])
        py_tok = m.group("py")
        prefix = m.group("prefix")
        py_path_quoted = f'"{py_tok.strip(chr(34))}"'
        tmp_path = path_for(len(scripts))
        arg_part = m.group("args").strip()
        repl = f"{prefix}{py_path_quoted} \"{tmp_path}\""
        if arg_part:
            repl += f" {arg_part}"
        if close_tail:
            repl += f" {close_tail}"
        # 保留原行尾换行风格（若原块后面还有后续命令行）
        if end_line + 1 < len(lines) and lines[end_line].endswith(("\n", "\r")):
            repl += "\r\n" if lines[end_line].endswith("\r\n") else "\n"
        out_lines.append(repl)
        scripts.append((tmp_path, body))
        idx = end_line + 1
    step1 = "".join(out_lines)

    # 2) 多行 python -c "..."：段级定位（避免误伤 cd / 其他命令参数）
    if "\n" not in step1:
        return step1, scripts
    loose = _split_raw_segments_loose(step1)
    rebuilt: List[str] = []
    for conn, seg in loose:
        orig_lead = seg[:len(seg) - len(seg.lstrip())]
        body_seg = seg.strip()
        new_seg = seg
        if body_seg and "\n" in body_seg:
            s_rest = body_seg
            if s_rest.startswith("@") and len(s_rest) > 1 and not s_rest[1].isspace():
                s_rest = s_rest[1:]
            parsed = _extract_head(s_rest)
            if parsed is not None and _is_python_head(parsed[0]):
                head_token = parsed[0]
                pos = 0
                if s_rest.startswith('"'):
                    pos = 1
                    while pos < len(s_rest) and s_rest[pos] != '"':
                        pos += 1
                    pos = min(len(s_rest), pos + 1)
                else:
                    while pos < len(s_rest) and not s_rest[pos].isspace():
                        pos += 1
                raw_tail = s_rest[pos:]
                raw_args_txt = raw_tail.lstrip()
                dash_c_info = _find_dash_c_quoted_span(raw_args_txt)
                if dash_c_info is not None:
                    dc_start, qopen, qend = dash_c_info
                    raw_inner = raw_args_txt[qopen + 1:qend - 1]
                    if "\n" in raw_inner:
                        try:
                            argv_tail = _win_argv_from_args(raw_args_txt[:qend])
                            c_idx = argv_tail.index("-c")
                            code = argv_tail[c_idx + 1]
                        except Exception:
                            code = raw_inner.replace('\\"', '"')
                        pre_flags = raw_args_txt[:dc_start].strip()
                        after = raw_args_txt[qend:]
                        tmp_path = path_for(len(scripts))
                        head_part = py_tok_quoted(head_token)
                        if pre_flags:
                            head_part += f" {pre_flags}"
                        head_part += f' "{tmp_path}"'
                        sep_space = "" if (not after or after[0].isspace() or after[0] in "<>&|") else " "
                        new_seg = f"{orig_lead}{head_part}{sep_space}{after}"
                        scripts.append((tmp_path, code))
        rebuilt.append(f"{conn}{new_seg}")
    return "".join(rebuilt), scripts


def py_tok_quoted(head_token: str) -> str:
    t = (head_token or "").strip()
    if t.startswith('"') and t.endswith('"'):
        return t
    if " " in t:
        return f'"{t}"'
    return t


def _parse_cd_segment(seg: str) -> Optional[Tuple[bool, Optional[str]]]:
    """识别纯 cd 段：返回 (是否 /d 强制切换盘符, 目标路径或 None 表示显示当前目录)。"""
    if not _CD_RE.match(seg):
        return None
    rest = seg[2:].strip()
    force_drive = False
    if rest[:2].lower() == "/d" and (len(rest) == 2 or rest[2].isspace()):
        force_drive = True
        rest = rest[2:].strip()
    if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
        rest = rest[1:-1].strip()
    if "%" in rest:
        # 含环境变量占位符：交给 CMD 展开，并由脚本通道回写最终目录
        return None
    if rest.lower() in ("/?",):
        return None
    if _DRIVE_ONLY_RE.match(rest) or rest == "-":
        return None
    if not rest:
        return force_drive, None
    return force_drive, rest


def _resolve_executable(token: str, cwd: Optional[str] = None) -> Optional[str]:
    """把命令 head 解析为可直接 CreateProcess 的可执行文件；内建/批处理返回 None。

    查找顺序对齐 CMD：shell 工作目录 cwd 优先，其次 PATH。
    不能用进程 cwd：shell 的 cd 只改状态不改进程目录，否则会解析到错误的同名程序。
    """
    if not token:
        return None
    low = token.lower()
    if low in _CMD_INTERNALS:
        return None
    try:
        if os.sep in token or (os.altsep and os.altsep in token):
            # 带路径的命令按 shell 的 cwd 解析（shutil.which 对带分隔符的 token 直接使用原文）
            cand = token if os.path.isabs(token) else os.path.join(cwd or os.getcwd(), token)
            path = shutil.which(cand)
        else:
            env_path = os.environ.get("PATH") or ""
            search = (cwd + os.pathsep + env_path) if cwd else (env_path or None)
            path = shutil.which(token, path=search)
    except Exception:
        path = None
    if not path:
        return None
    # .bat/.cmd 需要 cmd 解释器；只允许真正的 PE 可执行
    if not path.lower().endswith((".exe", ".com")):
        return None
    return path


def _is_powershell_head(token: str) -> bool:
    """PowerShell 不直执行：直执行时其管道输出按控制台 OEM 代码页编码（中文/韩文变 ?），
    经 cmd 通道的 chcp 65001 前缀执行才能保证 UTF-8 输出。"""
    base = os.path.basename((token or "").strip('"')).lower()
    return base in ("powershell", "powershell.exe", "pwsh", "pwsh.exe")


def _can_run_by_segments(
    segs: Sequence[Tuple[Optional[str], str]],
    cwd: Optional[str] = None,
    env_keys=None,
) -> bool:
    """整条命令能否按段执行：所有段都可解析，且直执行段的 CMD 语义等价。

    等价性约束：会被 CMD 展开的 %变量%（引号内 CMD 同样展开）不能绕过 CMD 直执行；
    普通段遇到这种情况时整条退回 CMD 通道（让 CMD 按原生语义展开）。
    """
    if not segs:
        return False
    env_keys = env_keys or set()
    for _conn, seg in segs:
        if _parse_cd_segment(seg) is not None:
            continue
        if _has_interactive_for(seg):
            return False
        parsed = _extract_head(seg)
        if parsed is None:
            return False
        head_token, _raw_args = parsed
        head = head_token.lower()
        if head in _SESSION_STATE_INTERNALS:
            return False
        if _has_quoted_newline(seg):
            # 引号跨行参数无法经 cmd 传递，必须走 direct；否则整条退回 cmd 通道
            if head in _CMD_INTERNALS or _resolve_executable(head_token, cwd) is None:
                return False
            if _is_powershell_head(head_token):
                return False
            if _cmd_would_expand_percent(seg, env_keys):
                # 跨行段含会被 CMD 展开的 %变量%：direct 不等价、cmd 又传不了 → 由
                # _execute 的混合边界预检给出明确拒绝（不会静默执行错语义）
                return False
        elif head not in _CMD_INTERNALS and not _is_powershell_head(head_token):
            # 本段会走 direct：含 CMD 会展开的 %变量% 时退回完整 CMD 通道
            if _resolve_executable(head_token, cwd) is not None and _cmd_would_expand_percent(
                seg, env_keys
            ):
                return False
    return True


def _clean_stdin_noise(text: str) -> str:
    """清理 stdin 交互通道输出的 cmd banner / 提示符 / More? 提示。"""
    if not text:
        return text
    out = []
    for line in text.split("\n"):
        if line.startswith("Microsoft Windows [") or line.startswith("(c) Microsoft Corporation"):
            continue
        line = re.sub(r"^[A-Za-z]:\\[^>\n]*>", "", line)
        line = line.replace("More? ", "")
        out.append(line)
    return "\n".join(out)


def _wait_proc_exit(proc: subprocess.Popen, seconds: float) -> bool:
    """等待进程退出最多 seconds 秒；返回是否已退出。"""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        try:
            if proc.poll() is not None:
                return True
        except Exception:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def _ctrl_break_proc(proc: subprocess.Popen) -> bool:
    """向进程组发送 CTRL_BREAK（Windows 下最接近 Ctrl+C 的温和中断/结束请求）。"""
    ev = getattr(signal, "CTRL_BREAK_EVENT", None)
    if ev is None:
        return False
    try:
        os.kill(proc.pid, ev)
        return True
    except Exception:
        return False


def _kill_proc_tree(proc: subprocess.Popen, grace: float = TERM_GRACE_SECONDS) -> None:
    """渐进终止整个进程树：先温和请求（CTRL_BREAK），宽限等待；仍未退出再 taskkill /F /T。"""
    try:
        if proc is None or proc.poll() is not None:
            return
    except Exception:
        return
    # 1) 温和阶段：CTRL_BREAK 控制台事件（子进程若自行收尾/刷盘可正常退出）
    if grace > 0 and _ctrl_break_proc(proc):
        if _wait_proc_exit(proc, grace):
            return
    # 2) 次温和阶段：taskkill 不带 /F（对 GUI 进程是 WM_CLOSE；控制台进程会立即报错后跳过）
    try:
        if proc.poll() is None:
            r = subprocess.run(
                ["taskkill", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5,
            )
            if r.returncode == 0 and _wait_proc_exit(proc, 0.3):
                return
    except Exception:
        pass
    # 3) 强制阶段：taskkill /F /T 杀整棵进程树，失败再 proc.kill 兜底
    try:
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
        _wait_proc_exit(proc, 0.5)
    except Exception:
        pass


def _send_win_signal(proc: subprocess.Popen, name: str) -> "Tuple[bool, str]":
    """向挂起的 Windows 进程发送控制信号；返回 (是否已发送, 说明)。"""
    try:
        if proc is None or proc.poll() is not None:
            return False, "进程已结束，信号未发送"
    except Exception:
        return False, "进程状态未知，信号未发送"
    if name in ("INT", "TERM"):
        if _ctrl_break_proc(proc):
            return True, "已发送控制台中断/结束请求（CTRL_BREAK）"
        return False, "无法发送控制台控制事件（进程可能没有独立控制台）"
    if name == "KILL":
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
            if r.returncode == 0:
                return True, "已强制终止进程树（taskkill /F /T）"
        except Exception:
            pass
        try:
            proc.kill()
            return True, "已强制结束进程（kill）"
        except Exception as e:
            return False, f"强制终止失败: {e}"
    return False, f"Windows 不支持信号 {name}；可用 INT/TERM/KILL"


def _detect_input_prompt(tail_text: str) -> Optional[Tuple[str, str]]:
    """判断输出尾部是否停在交互提示上。返回 (强度, 提示文本) 或 None。

    只看**最后一行**：提示符必须位于输出末尾；历史里的旧提示词（如 Password:）不参与判定。
    强度 strong=已知提示符形态；generic=行尾像提示符（: ? > ... 等）且未以换行结束。
    """
    if not tail_text:
        return None
    last_nl = tail_text.rfind("\n")
    last_line = tail_text[last_nl + 1:]
    stripped = last_line.strip("\r ").strip()
    if not stripped:
        return None
    if _PROMPT_CORE_RE.search(stripped):
        # 允许提示符前面带进度/旋转字符或前缀词（如 "*Enter value: "）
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

    def __init__(self, text, prompt, sess, kind, meta, chain=None, reason="prompt"):
        super().__init__(prompt or "")
        self.text = text or ""
        self.prompt = prompt or ""
        self.sess = sess
        self.kind = kind
        self.meta = meta or {}
        self.chain = chain
        self.reason = reason       # "prompt" 识别到提示符 | "stall" 静默停顿快照 | "running" 持续输出超窗口快照


class _ProcSession:
    """一个子进程的多轮托管：读线程、捕获缓冲、实时预览回调、提前返回判定。

    一轮结束有三种 status：
      - done: 进程结束（或管道 EOF），rc 有效
      - timeout: 达到本轮等待上限，已杀进程树
      - wait: 识别到交互提示，提前返回（进程保留、stdin 保持打开）
      - stall: 无新输出达到停顿窗口，提前返回画面快照（进程保留，不猜是否等输入）
      - running: 持续有新输出但运行达到窗口倍数仍未结束，提前返回画面快照（进程保留）
    """

    def __init__(self, proc: subprocess.Popen, allow_wait: bool = True, stall_after: float = 0.0):
        self.proc = proc
        self.allow_wait = allow_wait
        self.stall_after = float(stall_after or 0.0)
        self.q: "queue.Queue" = queue.Queue()
        self._EOF = object()
        self.stdin_closed = False
        self.pv_leftover = b""
        self.tail_buf = bytearray()   # 最近输出字节（跨轮累计，供末行提示符判定）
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

    # ---- stdin / 清理 -----------------------------------------------------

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
        """向该进程发送控制信号（INT/TERM/KILL 等），由平台实现。"""
        return _send_win_signal(self.proc, name)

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

    # ---- 一轮执行（直到完成/超时/需要交还控制权） -------------------------

    def run_turn(
        self, timeout: float, on_output=None, max_chars: int = 60000, stall_after=None,
        snapshot_after=None,
    ) -> Tuple[str, Optional[int], str, str]:
        """返回 (本轮输出, 退出码, status, 提示符)。wait/stall 时进程保持运行。"""
        q = self.q
        _EOF = self._EOF
        _NONE = object()
        start = time.monotonic()
        deadline = start + timeout
        stall_after_eff = self.stall_after if stall_after is None else float(stall_after or 0.0)
        # 持续有新输出、但本轮运行太久（默认 3×停顿窗口）也先返回画面快照；窗口为 0 则关闭
        if snapshot_after is not None:
            snap_after_eff = max(0.0, float(snapshot_after or 0.0))
        else:
            snap_after_eff = (
                stall_after_eff * CONTINUOUS_SNAPSHOT_FACTOR if stall_after_eff > 0 else 0.0
            )

        # ---- 捕获缓冲：头 + 滚动尾，硬上限（防持续刷屏撑爆内存） ----
        cap_bytes = max(CAPTURE_MIN_BYTES, min(32_000_000, max_chars * 2 + 1_000_000))
        head_limit = min(CAPTURE_HEAD_BYTES, cap_bytes // 4)
        tail_limit = cap_bytes - head_limit
        head = bytearray()
        tail_deq: "collections.deque[bytes]" = collections.deque()
        tail_size = 0
        dropped = False

        def _capture(data: bytes) -> None:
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

        def _captured_bytes() -> bytes:
            tail_bytes = b"".join(tail_deq)
            if not dropped:
                return bytes(head) + tail_bytes
            return (
                _utf8_safe_head(bytes(head))
                + b"\n...[output omitted: too long]...\n"
                + _utf8_safe_tail(tail_bytes)
            )

        # ---- 实时预览：逐块增量解码 + 节流合并 + 累计上限 ----
        pv_leftover = self.pv_leftover
        pending: List[str] = []
        pending_len = 0
        last_flush = start
        callback_chars = 0
        preview_done = False

        def _flush_preview(force: bool = False) -> None:
            nonlocal pending_len, last_flush, callback_chars, preview_done
            if on_output is None or preview_done or not pending:
                return
            now = time.monotonic()
            if (
                not force
                and now - last_flush < STREAM_FLUSH_INTERVAL
                and pending_len < STREAM_FLUSH_MAX_CHARS
            ):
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

        def _preview_feed(chunk: bytes) -> None:
            nonlocal pv_leftover, pending_len
            if on_output is None or preview_done:
                return
            data = pv_leftover + chunk
            text, pv_leftover = _split_utf8_chunk(data)
            if text is None:
                # 不是合法 UTF-8：整段按 gb18030 回退（与最终解码策略一致）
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
                    # 1) 提示符快路径：必须本轮有新输出作证据（避免历史提示符误判）；
                    #    强提示符只需极短间隙(INPUT_ACTIVE_IDLE)，泛化行尾需更长静止
                    if got_data and not self.stdin_closed and idle >= INPUT_ACTIVE_IDLE:
                        det = _detect_input_prompt(_decode_output(bytes(self.tail_buf)))
                        if det is not None and (det[0] == "strong" or idle >= INPUT_GENERIC_IDLE):
                            prompt = det[1]
                            status = "wait"
                            break
                    # 2) 静默停顿快照：不猜提示符，只看多久没有新输出；进程挂起、不杀
                    if stall_after_eff > 0 and idle >= stall_after_eff:
                        status = "stall"
                        break
                    # 3) 持续输出超窗口快照：一直有新输出但本轮运行到阈值仍未结束；挂起、不杀
                    if snap_after_eff > 0 and (time.monotonic() - start) >= snap_after_eff:
                        status = "running"
                        break

            if timed_out:
                _kill_proc_tree(self.proc)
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
        # 收尾 flush：残留字节与节流窗口内未发出的预览文本
        if on_output is not None and not preview_done:
            if pv_leftover:
                rest = pv_leftover.decode("utf-8", errors="replace")
                pv_leftover = b""
                pending.append(rest)
                pending_len += len(rest)
            _flush_preview(force=True)
            self.pv_leftover = pv_leftover

        rc: Optional[int] = None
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


class _ProcPending:
    """挂起的单个进程（direct/cmdline/script 通道），等待下一次调用继续/观察/输入/放弃。"""

    def __init__(self, shell, sess, kind, meta, prompt, wait_rounds=0):
        self.shell = shell
        self.sess = sess
        self.kind = kind
        self.meta = meta or {}
        self.prompt = prompt or ""
        self.created = time.time()
        self.stall_base = float(sess.stall_after or 0.0)
        self.wait_rounds = wait_rounds
        # 挂起状态快照（用于状态丢失后下一次新命令的 [上一状态提示]）
        self.state_kind = "prompt"
        self.last_elapsed = 0.0
        self.last_idle = 0.0

    def _eff_stall(self, timeout, stall_override=None) -> float:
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
            out, err = self.shell._finalize_channel(self.kind, self.meta, text, rc, True, timeout)
            return _pre(out), err
        self.sess.cleanup()
        out, err = self.shell._finalize_channel(self.kind, self.meta, text, rc, False, timeout)
        return _pre(out), err

    def abandon(self, expired: bool = False) -> str:
        try:
            if self.sess.proc.poll() is None:
                _kill_proc_tree(self.sess.proc)
            self.sess.cleanup()
        except Exception:
            pass
        try:
            self.shell._cleanup_channel_files(self.kind, self.meta)
        except Exception:
            pass
        return self.shell._format_lost_state(
            self.state_kind,
            self.prompt,
            self.created,
            self.last_elapsed,
            self.last_idle,
            expired=expired,
            chain=False,
        )


class _ChainPending:
    """分段命令中某段挂起（等待输入/停顿快照）：保存后续分段，继续完成整条链。"""

    def __init__(self, shell, sess, kind, meta, prompt, segs, next_idx, exec_cwd,
                 wait_rounds=0):
        self.shell = shell
        self.sess = sess
        self.kind = kind
        self.meta = meta or {}
        self.prompt = prompt or ""
        self.segs = segs
        self.next_idx = next_idx
        self.exec_cwd = exec_cwd
        self.created = time.time()
        self.stall_base = float(sess.stall_after or 0.0)
        self.wait_rounds = wait_rounds
        self.state_kind = "prompt"
        self.last_elapsed = 0.0
        self.last_idle = 0.0

    def _eff_stall(self, timeout, stall_override=None) -> float:
        if stall_override is not None:
            self.stall_base = float(stall_override or 0.0)
        if self.stall_base <= 0:
            return 0.0
        eff = self.stall_base * (2 ** min(self.wait_rounds, 3))
        return min(eff, STALL_BACKOFF_MAX, max(timeout, 0.001))

    def resume(self, timeout, on_output, input_text, close_stdin, stall_override=None,
               signal_name=None):
        deadline = time.monotonic() + timeout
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
        if status == "timeout":
            self.shell._pending = None
            self.shell._last_output_active = self.sess.last_active_timeout
            self.sess.cleanup()
            self.shell._cleanup_channel_files(self.kind, self.meta)
            out, err = self.shell._finalize(text, rc, True, timeout)
            return _pre(out), err
        self.sess.cleanup()
        self.shell._cleanup_channel_files(self.kind, self.meta)
        st = {
            "outputs": [text] if text else [],
            "prev_ok": rc == 0,
            "final_rc": rc,
            "exec_cwd": self.exec_cwd,
            "timed_out": False,
        }
        if self.next_idx < len(self.segs):
            if time.monotonic() >= deadline:
                st["timed_out"] = True
            else:
                try:
                    st = self.shell._run_segments_state(
                        self.segs, self.next_idx, st, deadline, on_output
                    )
                except _WaitInput as w:
                    ch = w.chain
                    rounds = 1 if w.reason in ("stall", "running") else 0
                    np = _ChainPending(
                        self.shell,
                        w.sess,
                        w.kind,
                        w.meta,
                        w.prompt,
                        ch["segs"],
                        ch["next_idx"],
                        ch["exec_cwd"],
                        wait_rounds=rounds,
                    )
                    np.state_kind = w.reason if w.reason in ("stall", "running") else "prompt"
                    np.last_elapsed = float(getattr(w.sess, "last_elapsed", 0.0) or 0.0)
                    np.last_idle = float(getattr(w.sess, "last_idle", 0.0) or 0.0)
                    self.shell._pending = np
                    if w.reason in ("stall", "running"):
                        fmt = (
                            self.shell._format_running
                            if w.reason == "running"
                            else self.shell._format_stall
                        )
                        return (
                            _pre(fmt(w.text, w.sess.last_elapsed, w.sess.last_idle)),
                            ERR_WAIT_INPUT,
                        )
                    return _pre(self.shell._format_wait(w.text, w.prompt)), ERR_WAIT_INPUT
        self.shell._pending = None
        out, err = self.shell._finalize(
            "\n".join(x for x in st["outputs"] if x),
            st["final_rc"],
            st["timed_out"],
            timeout,
        )
        return _pre(out), err

    def abandon(self, expired: bool = False) -> str:
        try:
            if self.sess.proc.poll() is None:
                _kill_proc_tree(self.sess.proc)
            self.sess.cleanup()
        except Exception:
            pass
        try:
            self.shell._cleanup_channel_files(self.kind, self.meta)
        except Exception:
            pass
        return self.shell._format_lost_state(
            self.state_kind,
            self.prompt,
            self.created,
            self.last_elapsed,
            self.last_idle,
            expired=expired,
            chain=True,
        )


# ---------------------------------------------------------------------------
# PtyShell
# ---------------------------------------------------------------------------

class PtyShell:
    """Windows CMD 命令执行器（保留类名以兼容既有调用方）。"""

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
            self.cwd: str = root
        else:
            self.cwd = os.getcwd()
        # 会话状态（无 OS 常驻进程，状态由实例保存）：环境变量增量
        self._env_overrides: dict = {}
        self._env_removed: set = set()
        # 最近一次超时前输出是否仍在持续产生（供 _classify_timeout 区分“持续刷屏”与“卡住”）
        self._last_output_active = False
        # 挂起等待输入的交互进程（最多一个；交互式提前返回后可继续/关闭/放弃）
        self._pending = None
        self.default_timeout = (
            self._clamp_timeout(timeout)
            if timeout is not None
            else _cfg_int("agent.shell.timeout", DEFAULT_TIMEOUT, 1, MAX_TIMEOUT)
        )
        self.max_output_chars = _cfg_int(
            "agent.shell.max_output_chars", DEFAULT_MAX_OUTPUT_CHARS, 1000, 10_000_000
        )
        # 静默停顿早返回窗口（秒；0 表示关闭）；可由调用参数 stall_seconds 覆盖
        self.stall_seconds = _cfg_float(
            "agent.shell.stall_seconds", DEFAULT_STALL_SECONDS, 0.0, float(MAX_TIMEOUT)
        )
        self._active_stall = float(self.stall_seconds)
        self._apply_base_cmd(base_cmd)

    # ---- 生命周期 ---------------------------------------------------------

    def __del__(self):
        try:
            self.drop()
        except Exception:
            pass

    def drop(self) -> None:
        """关闭会话：清理挂起进程并丢弃状态（隔离终端同时删除自建临时目录）。"""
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
        self._env_overrides.clear()
        self._env_removed.clear()

    def reset(self) -> None:
        """重置会话状态到初始状态（内部/管理用，不作为 LLM 工具参数）。"""
        with self._lock:
            self._kill_pending_locked()
            self.cwd = self._iso_root if self.isolated and self._iso_root else os.getcwd()
            self._env_overrides.clear()
            self._env_removed.clear()

    def _kill_pending_locked(self) -> None:
        p = self._pending
        self._pending = None
        if p is not None:
            try:
                p.abandon()
            except Exception:
                pass

    def _apply_base_cmd(self, base_cmd: Optional[str]) -> None:
        if not base_cmd:
            return
        text = str(base_cmd).replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            return
        # 形如 "cd /d D:/xxx" 的初始化命令直接解析出目录，避免多起一个进程
        if "&" not in text and "\n" not in text:
            cdinfo = _parse_cd_segment(text)
            if cdinfo is not None:
                ok, new_cwd, _msg = self._apply_cd(cdinfo, self.cwd)
                if ok and new_cwd:
                    self.cwd = new_cwd
                return
        try:
            self.send(text)
        except Exception as e:  # 初始化命令失败不应阻断 shell 创建
            printm(f"[PtyShell] base_cmd 执行失败: {e}")

    # ---- 公共入口 ---------------------------------------------------------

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
    ):
        """执行命令，或继续/控制挂起的进程，返回 (output_text, err_code)。

        on_output: 可选回调 `fn(delta_text)`，命令运行期间输出一到达就增量回调（已节流/合并），
                   用于实时进度展示；最终仍以返回值里的完整文本为准。
        input_text: 向等待输入的交互进程发送的文本（自动补换行）；需配合已挂起的等待状态。
        close_stdin: 关闭挂起进程的 stdin（发 EOF），让它收尾退出。
        stall_seconds: 可选，无新输出超过该秒数就提前返回状态快照（0=关闭；默认读配置 10 秒）。
        signal_name: 可选，向已挂起进程发送控制信号（INT/TERM/KILL，POSIX 另支持 HUP/QUIT/TSTP/CONT），
                     发送后本轮继续观察并返回结果；需配合已挂起的等待状态。
        cmd 为空且未传 input/close_stdin/signal 时：若存在挂起进程则“仅继续等待”（停顿窗口自动翻倍）。

        err_code: 0=命令已执行完毕（非零退出码体现在输出末尾的 [exit code: N]）
                  1=命令停在疑似交互提示/静默停顿（ERR_WAIT_INPUT）：进程保持运行，本次提前返回
                  -1=空命令/无法启动/无法安全传递/当前无等待输入的进程/信号参数非法
                  -2=超时（已终止进程树并返回已产生的输出）
        """
        text = ""
        if cmd is not None:
            text = str(cmd).replace("\r\n", "\n").replace("\r", "\n").strip()
        sig_name, sig_err = _parse_signal_name(signal_name)
        if sig_name and sig_name not in _WIN_SUPPORTED_SIGNALS and not sig_err:
            sig_err = (
                f"Windows 不支持信号 {sig_name}；可用 INT（Ctrl+C 类中断）、TERM（请求结束）、"
                "KILL（强制结束）；TSTP/CONT/HUP/QUIT 仅在 POSIX 支持"
            )
            sig_name = None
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
            expired_note = self._expire_stale_pending()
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
                started = time.perf_counter()
                override = None if stall_seconds is None else self._resolve_stall(stall_seconds)
                out, err = self._pending.resume(
                    tmo,
                    on_output,
                    input_text,
                    close_stdin,
                    stall_override=override,
                    signal_name=sig_name,
                )
                printm(
                    f"[PtyShell.send] 续行耗时 {time.perf_counter() - started:.3f}s "
                    f"err={err} cwd={self.cwd} out_len={len(out)}"
                )
                return out, err

            # 新命令：先终止并清理挂起中的进程（避免后台残留/输入串台）；
            # 返回中显式携带“本次命令是在上一未终结挂起状态下接收的”，补偿外部可能丢失的提前返回提示
            note = expired_note
            if self._pending is not None:
                abandoned = self._pending.abandon()
                note = f"{note}\n{abandoned}" if note else abandoned
                self._pending = None
            self._active_stall = self._resolve_stall(stall_seconds)
            started = time.perf_counter()
            try:
                out, err = self._execute(text, tmo, on_output=on_output)
            except _WaitInput as w:
                self._register_pending(w)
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
            cost = time.perf_counter() - started
            printm(f"[PtyShell.send] 耗时 {cost:.3f}s err={err} cwd={self.cwd} out_len={len(out)}")
            return out, err

    # ---- 交互等待：注册 / 过期 / 文案 --------------------------------------

    def _register_pending(self, w: "_WaitInput") -> None:
        rounds = 1 if w.reason in ("stall", "running") else 0
        state_kind = w.reason if w.reason in ("stall", "running") else "prompt"
        last_elapsed = float(getattr(w.sess, "last_elapsed", 0.0) or 0.0)
        last_idle = float(getattr(w.sess, "last_idle", 0.0) or 0.0)
        if w.chain is not None:
            ch = w.chain
            p = _ChainPending(
                self,
                w.sess,
                w.kind,
                w.meta,
                w.prompt,
                ch["segs"],
                ch["next_idx"],
                ch["exec_cwd"],
                wait_rounds=rounds,
            )
        else:
            p = _ProcPending(
                self, w.sess, w.kind, w.meta, w.prompt, wait_rounds=rounds
            )
        p.state_kind = state_kind
        p.last_elapsed = last_elapsed
        p.last_idle = last_idle
        self._pending = p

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

    def _expire_stale_pending(self) -> str:
        """清理超过保留时限的挂起状态；返回给下一次返回携带的过期说明（无则空串）。"""
        p = self._pending
        if p is None:
            return ""
        if time.time() - p.created > INPUT_MAX_PENDING_AGE:
            note = ""
            try:
                note = p.abandon(expired=True)
            except Exception:
                note = ""
            self._pending = None
            return note
        return ""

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

    @staticmethod
    def _encode_input(input_text) -> bytes:
        s = str(input_text)
        if not s.endswith(("\n", "\r")):
            s += "\r\n"
        return s.encode("utf-8", errors="replace")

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
            "- 判断它在等输入：input=\"...\" 发送输入（可多行，自动补换行；如 input=\"y\"、input=\"exit()\"）；\n"
            "- 判断输入已足够或要它收尾：close_stdin=true 发送 EOF（可与 input 同用）；\n"
            "- 判断它卡在当前操作、想中断/结束：signal=\"INT\"（Ctrl+C 类中断）、\"TERM\"（请求结束）、"
            "\"KILL\"（强制结束；POSIX 另支持 \"TSTP\" 暂停 / \"CONT\" 恢复）；\n"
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

    # ---- 超时原因分类 -----------------------------------------------------

    @staticmethod
    def _classify_timeout(text: str, still_outputting: bool = False) -> Tuple[str, str]:
        """按超时前**最近**的输出归类（只看尾部窗口，避免被历史里的旧提示词误导）。"""
        tail = (text or "").strip()
        if not tail:
            return (
                "期间无输出",
                "超时期间没有任何输出，可能卡在网络/锁/死循环，或程序只缓冲输出。"
                "建议加输出/详细日志参数（如 python -u、--verbose）或拆小步骤定位；"
                "若程序在等标准输入但没有提示符，可把输入写入文件/管道提供，"
                "或改用会打印提示符的交互方式重跑；若确认是正常长耗时任务可显式传更大的 timeout。",
            )
        recent = tail[-1500:]
        lines = [ln.strip() for ln in recent.splitlines() if ln.strip()]
        last_line = lines[-1] if lines else ""
        # 提示符/确认类文案只认最后两行，且必须是输出“停在这里”（still_outputting=False）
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
                "或重定向到文件后再读取需要的部分（若只想先看当前画面，可在调用时传较小的 stall_seconds，"
                "持续输出达到约 3 倍该值仍未结束时 shell 会先返回画面快照并保留进程）；"
                "若确是会结束的正常长任务（安装/构建/批处理），"
                "可预先显式加大 timeout（上限 600 秒）或拆分步骤。",
            )
        if looks_prompt:
            return (
                "疑似等待输入",
                "输出停在疑似交互提示处。若是交互式命令，请单独重新执行它——停在提示符时"
                "会提前返回疑似等待提示（[疑似等待输入]），再用 input/close_stdin 继续"
                "（本次未识别到等待：可能 stdin 已关闭，或提示符直到超时前才出现）；"
                "也可改用非交互参数（-y/--yes/--non-interactive）或把输入写入文件/管道提供。",
            )
        if _PROGRESS_RE.search(recent):
            return (
                "长时间运行中",
                "命令仍在推进（安装/构建/下载等）但超过了等待上限；若是正常的长耗时任务，"
                "请预先显式传更大的 timeout（上限 600 秒）或拆分步骤。",
            )
        return (
            "已有输出但未完成",
            "命令已产生输出但未在限定时间结束，可能处理量过大或仍在工作。"
            "请缩小处理范围/拆分步骤，或确认是正常长耗时任务后显式增大 timeout（上限 600 秒）。",
        )

    # ---- 分发 -------------------------------------------------------------

    def _execute(self, cmd: str, timeout: float, on_output=None) -> Tuple[str, int]:
        # 0) 对 CMD 不友好的 Python 写法（heredoc、多行 python -c 混重定向等）透明改写为临时 .py 执行。
        #    临时文件仅作传输载体，执行结束（含异常）一律在 finally 清理，不污染工作目录。
        tmp_paths: List[str] = []

        def _alloc_path(_idx: int) -> str:
            fd, p = tempfile.mkstemp(prefix="myagent_pysnippet_", suffix=".py")
            os.close(fd)
            tmp_paths.append(p)
            return p

        try:
            rewritten, scripts = _rewrite_python_for_cmd(cmd, _alloc_path)
        except Exception:
            rewritten, scripts = cmd, []
        if rewritten != cmd and scripts:
            try:
                for p, code in scripts:
                    with open(p, "w", encoding="utf-8", newline="") as f:
                        f.write(code)
                return self._execute_cmd(rewritten, timeout, on_output)
            finally:
                for p in tmp_paths:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
        for p in tmp_paths:
            try:
                os.unlink(p)
            except OSError:
                pass
        return self._execute_cmd(cmd, timeout, on_output)

    def _execute_cmd(self, cmd: str, timeout: float, on_output=None) -> Tuple[str, int]:
        # 1) 尝试分段落执行（cd 持久 + 多行参数直执行 + &&/|| 短路）
        segs = _split_cmd_segments(cmd)
        if segs is not None:
            env_keys = {k.upper() for k in self._build_env()}
            if _can_run_by_segments(segs, self.cwd, env_keys):
                return self._run_segments(segs, timeout, on_output)
            # 1b) 静态判定被拒（含 set/for/管道/%变量 等），但命令里又存在「引号内换行且可
            # 直执行」的段：CMD 通道（无论 /c 还是批处理）都无法传递这种参数，直接说清限制，
            # 不再交给 cmd 报乱码错或按错误语义执行。
            if self._has_direct_quoted_newline_seg(segs):
                return self._mixed_boundary_message(), ERR_INVALID

        # 2) CMD 通道
        # 单行且不涉及环境变量变更：直接 cmd /c；
        # 多行、或可能改环境变量（set/path/...）：写临时 .cmd 并回写退出码/目录/env 快照；
        # 含交互式 for 变量：走 stdin 交互通道（保留命令行 %i 语法）。
        needs_env_snapshot = bool(_ENV_MUTATE_RE.search(_strip_quoted(cmd)))
        if "\n" not in cmd and not needs_env_snapshot and not _has_interactive_for(cmd):
            text, rc, timed_out = self._run_cmd_line(cmd, self.cwd, timeout, on_output)
            return self._finalize(text, rc, timed_out, timeout)

        if _has_interactive_for(cmd):
            return self._run_cmd_stdin(cmd, self.cwd, timeout, on_output)
        return self._run_cmd_script(cmd, self.cwd, timeout, on_output)

    # ---- 分段执行 ---------------------------------------------------------

    def _has_direct_quoted_newline_seg(
        self, segs: Sequence[Tuple[Optional[str], str]]
    ) -> bool:
        """是否存在「引号内换行 + 可直执行程序」的段（这类段必须走 direct，CMD 传不了）。"""
        for _conn, seg in segs:
            if not _has_quoted_newline(seg) or _has_interactive_for(seg):
                continue
            parsed = _extract_head(seg)
            if parsed is None:
                continue
            head_token, _raw = parsed
            head = head_token.lower()
            if head in _CMD_INTERNALS or _is_powershell_head(head_token):
                continue
            if _resolve_executable(head_token, self.cwd) is not None:
                return True
        return False

    @staticmethod
    def _mixed_boundary_message() -> str:
        return (
            "[命令未执行] 该命令包含无法通过 Windows CMD 安全传递的写法："
            '「引号内换行」的参数（如多行 python -c "..."）会与 CMD 语法（set/for/重定向/管道/'
            "变量等）冲突；CMD 解析器（命令行与批处理文件都一样）传不了这种参数，"
            "若跨行参数里还带会被 CMD 展开的 %变量%（如 %TEMP%），直执行也会与 CMD 语义不一致。"
            "请拆开处理：先单独发送 CMD 部分；多行代码写成 .py 脚本文件后运行，或把该段单独作为一条命令发送"
            "（跨行参数内的 %变量% 可改用 os.environ 读取或转义为 %%）。"
        )

    def _apply_cd(
        self, cdinfo: Tuple[bool, Optional[str]], cur_cwd: str
    ) -> Tuple[bool, Optional[str], str]:
        """处理 cd 段，返回 (成功, 新目录或 None, 输出文本)。"""
        force_drive, path = cdinfo
        if not path:
            return True, None, cur_cwd
        raw = path.strip()
        drive, _ = os.path.splitdrive(raw)
        if not drive and raw[:1] in ("/", "\\"):
            raw = os.path.splitdrive(cur_cwd)[0] + raw
        if os.path.isabs(raw):
            target = os.path.normpath(raw)
        else:
            target = os.path.normpath(os.path.join(cur_cwd, raw))
        cur_drive = os.path.splitdrive(cur_cwd)[0]
        tgt_drive = os.path.splitdrive(target)[0]
        if not force_drive and cur_drive and tgt_drive and cur_drive.lower() != tgt_drive.lower():
            # CMD 语义：不带 /d 时跨盘符只显示当前目录，不切换
            return True, None, cur_cwd
        if not os.path.isdir(target):
            return False, None, "系统找不到指定的路径。"
        return True, target, ""

    def _run_segments(
        self,
        segs: Sequence[Tuple[Optional[str], str]],
        timeout: float,
        on_output=None,
    ) -> Tuple[str, int]:
        deadline = time.monotonic() + timeout
        st = {
            "outputs": [],
            "prev_ok": True,
            "final_rc": 0,
            "exec_cwd": self.cwd,
            "timed_out": False,
        }
        st = self._run_segments_state(segs, 0, st, deadline, on_output)
        out, err = self._finalize(
            "\n".join(x for x in st["outputs"] if x),
            st["final_rc"],
            st["timed_out"],
            timeout,
        )
        return out, err

    def _run_segments_state(self, segs, start_idx, st, deadline, on_output):
        """从第 start_idx 段继续执行（某段停在交互提示时可挂起，恢复后接着跑）。"""
        for idx in range(start_idx, len(segs)):
            conn, seg = segs[idx]
            if conn == "&&" and not st["prev_ok"]:
                continue
            if conn == "||" and st["prev_ok"]:
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                st["timed_out"] = True
                break

            cdinfo = _parse_cd_segment(seg)
            if cdinfo is not None:
                ok, new_cwd, msg = self._apply_cd(cdinfo, st["exec_cwd"])
                if ok and new_cwd:
                    st["exec_cwd"] = new_cwd
                    self.cwd = new_cwd
                if msg:
                    st["outputs"].append(msg)
                st["prev_ok"] = ok
                st["final_rc"] = 0 if ok else 1
                continue

            parsed = _extract_head(seg)
            exe = None
            raw_args = ""
            if parsed is not None:
                head_token, raw_args = parsed
                if not _is_powershell_head(head_token):
                    exe = _resolve_executable(head_token, st["exec_cwd"])
            try:
                if exe is not None:
                    text, rc, to = self._run_exec(
                        exe, raw_args, st["exec_cwd"], remaining, on_output
                    )
                else:
                    text, rc, to = self._run_cmd_line(
                        seg, st["exec_cwd"], remaining, on_output
                    )
            except _WaitInput as w:
                if w.text:
                    st["outputs"].append(w.text)
                chain = {
                    "segs": segs,
                    "next_idx": idx + 1,
                    "exec_cwd": st["exec_cwd"],
                }
                raise _WaitInput(
                    "\n".join(x for x in st["outputs"] if x),
                    w.prompt,
                    w.sess,
                    w.kind,
                    w.meta,
                    chain=chain,
                    reason=w.reason,
                )
            if text:
                st["outputs"].append(text)
            if to:
                st["timed_out"] = True
                break
            st["prev_ok"] = rc == 0
            st["final_rc"] = rc
        return st

    # ---- 三种执行通道 -----------------------------------------------------

    def _build_env(self) -> dict:
        if self.isolated:
            # 隔离终端：只保留运行命令所需的最小宿主环境，不继承主会话/宿主业务变量
            env = {
                k: v for k, v in os.environ.items() if k.upper() in _ISO_ENV_KEYS
            }
        else:
            env = os.environ.copy()
        # 强制 UTF-8：Python 在 GBK 控制台下输出中文/韩文会 UnicodeEncodeError 或乱码；
        # shell 层统一按 utf-8（失败回退 gb18030）解码管道字节。
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        # 强制无缓冲：管道下 Python 默认块缓冲，进度/提示会等到结束才一次性出现，无法实时看到
        env["PYTHONUNBUFFERED"] = "1"
        # 叠加会话内通过 set 修改过的环境变量（替代旧常驻 cmd 的环境继承）
        if self._env_removed:
            for k in [x for x in env if x.upper() in self._env_removed]:
                env.pop(k, None)
        for k, v in self._env_overrides.items():
            for ek in [x for x in env if x.upper() == k.upper() and x != k]:
                env.pop(ek, None)
            env[k] = v
        return env

    @staticmethod
    def _parse_env_snapshot(path: str) -> Optional[dict]:
        """把 `set > file` 快照解析为 {大写键: (原键名, 值首行)}；文件不可读返回 None。

        只取每个变量的首行：多行/超长环境值在 cmd 内本就无法无损 round-trip，
        但前后两次快照由同一 cmd 进程产生，未改动的变量前后必定一致，不会误判为变更。
        """
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return None
        text = _decode_output(raw) or raw.decode("gb18030", errors="replace")
        out: dict = {}
        for line in text.splitlines():
            if not line or line.startswith("=") or "=" not in line:
                continue
            name, val = line.split("=", 1)
            if not name or name.upper() in _DYNAMIC_ENV_KEYS:
                continue
            out[name.upper()] = (name, val)
        # 空快照视为「未采集成功」（例如批处理中途报错退出，末尾 set > env_after 未执行、
        # 预建的 0 字节文件被原样读回），绝不返回 {} 让上层误判为环境变量被全部清空。
        if not out:
            return None
        return out

    def _apply_env_delta(self, before: dict, after: dict) -> None:
        """按脚本执行前后两次 env 快照的差异更新会话环境变量。"""
        if not before or not after:
            return
        orig_ci = {k.upper(): v for k, v in os.environ.items()}
        for ku, (name, val) in after.items():
            if ku in _FORCED_ENV_KEYS:
                continue
            prev = before.get(ku)
            if prev is not None and prev[1] == val:
                continue
            for ok in [x for x in self._env_overrides if x.upper() == ku]:
                self._env_overrides.pop(ok, None)
            if orig_ci.get(ku) == val:
                self._env_removed.discard(ku)
            else:
                self._env_overrides[name] = val
                self._env_removed.discard(ku)
        for ku in before:
            if ku in _FORCED_ENV_KEYS or ku in after:
                continue
            for ok in [x for x in self._env_overrides if x.upper() == ku]:
                self._env_overrides.pop(ok, None)
            self._env_removed.add(ku)

    # ---- 进程启动 / 单轮执行 / 通道收尾 ------------------------------------

    def _spawn(self, cmdline: str, cwd: str, allow_wait: bool = True) -> _ProcSession:
        # 用“隐藏控制台 + 新进程组”而不是 CREATE_NO_WINDOW：
        # 保留独立控制台才能用 CTRL_BREAK_EVENT 对挂起进程做温和中断/渐进终止。
        proc = subprocess.Popen(
            cmdline,
            cwd=cwd,
            env=self._build_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            startupinfo=_hidden_startupinfo(),
        )
        return _ProcSession(
            proc, allow_wait=allow_wait, stall_after=getattr(self, "_active_stall", 0.0)
        )

    def _drive_session(self, sess, kind, meta, timeout, on_output):
        """跑一轮：done/timeout 清理会话并返回 (text, rc, timed_out)；wait 抛 _WaitInput。"""
        text, rc, status, prompt = sess.run_turn(timeout, on_output, self.max_output_chars)
        if status in ("wait", "stall", "running"):
            raise _WaitInput(text, prompt, sess, kind, meta, reason=status)
        if status == "timeout":
            self._last_output_active = sess.last_active_timeout
            sess.cleanup()
            return text, rc, True
        sess.cleanup()
        return text, rc, False

    @staticmethod
    def _cleanup_channel_files(kind, meta) -> None:
        if not meta:
            return
        for p in meta.get("paths") or ():
            try:
                os.unlink(p)
            except OSError:
                pass

    def _finalize_channel(self, kind, meta, text, rc, timed_out, timeout):
        """按通道类型收尾（状态标记/环境变量快照/临时文件），再统一 finalize。"""
        meta = meta or {}
        if kind in ("script", "stdin"):
            if kind == "stdin":
                text = _clean_stdin_noise(text)
            if not timed_out:
                token = meta.get("token")
                text, rc2, new_cwd = self._extract_state(text, token, rc)
                rc = rc2
                if new_cwd and os.path.isdir(new_cwd):
                    self.cwd = new_cwd
                env_before = meta.get("env_before")
                env_after = meta.get("env_after")
                before_map = self._parse_env_snapshot(env_before) if env_before else None
                after_map = self._parse_env_snapshot(env_after) if env_after else None
                if before_map is not None and after_map is not None:
                    self._apply_env_delta(before_map, after_map)
            self._cleanup_channel_files(kind, meta)
        return self._finalize(text, rc, timed_out, timeout)

    def _run_exec(
        self, exe: str, raw_args: str, cwd: str, timeout: float, on_output=None
    ) -> Tuple[str, Optional[int], bool]:
        """direct 通道：命令行原样 CreateProcess（不经过 cmd，也不再自行分词/转义参数）。

        参数文本与模型写的一致，交给子进程的 C 运行时解析：支持引号内换行、\\" 转义、
        引号内 & | < > 等任意写法。
        """
        cmdline = f'"{exe}"' + (f" {raw_args}" if raw_args else "")
        try:
            sess = self._spawn(cmdline, cwd, allow_wait=True)
        except OSError as e:
            return f"无法启动命令: {e}", 1, False
        return self._drive_session(sess, "direct", {}, timeout, on_output)

    def _run_cmd_line(
        self, cmd: str, cwd: str, timeout: float, on_output=None
    ) -> Tuple[str, Optional[int], bool]:
        """单行 CMD 通道：cmd.exe /d /s /c，前置 chcp 65001 保证中文/韩文编码正确。"""
        inner = _CHCP_PREFIX + cmd
        cmdline = f'cmd.exe /d /s /c "{inner}"'
        printm(f"[PtyShell._run_cmd_line] {cmdline[:200]!r}")
        try:
            sess = self._spawn(cmdline, cwd, allow_wait=True)
        except OSError as e:
            return f"无法启动 cmd: {e}", 1, False
        return self._drive_session(sess, "cmdline", {}, timeout, on_output)

    def _extract_state(
        self, text: str, token: str, fallback_rc: Optional[int]
    ) -> Tuple[str, Optional[int], Optional[str]]:
        """从输出里摘出状态标记行 __MYAGENT__<token>__RC=..__CWD=.."""
        pattern = re.compile(
            _STATE_RE_TMPL.format(prefix=MARK_PREFIX, token=token), re.M
        )
        m = pattern.search(text)
        if not m:
            return text, fallback_rc, None
        rc_val = int(m.group(1))
        cwd_val = m.group(2).strip() or None
        clean = text[: m.start()] + text[m.end():]
        return clean, rc_val, cwd_val

    def _run_cmd_script(
        self, cmd: str, cwd: str, timeout: float, on_output=None
    ) -> Tuple[str, int]:
        """多行 CMD 通道：写临时 .cmd 文件执行（批处理语义）；支持交互等待后继续。"""
        token = uuid.uuid4().hex[:16]
        body = cmd.replace("\n", "\r\n")
        state_line = f"echo {MARK_PREFIX}{token}__RC=%errorlevel%__CWD=%CD%"
        env_before_full = tempfile.mkstemp(prefix="myagent_env_b_", suffix=".txt")
        env_after_full = tempfile.mkstemp(prefix="myagent_env_a_", suffix=".txt")
        os.close(env_before_full[0])
        os.close(env_after_full[0])
        env_before, env_after = env_before_full[1], env_after_full[1]
        script = (
            "@echo off\r\nchcp 65001>nul\r\n"
            + f'set > "{env_before}"\r\n'
            + body + "\r\n" + state_line + "\r\n"
            + f'set > "{env_after}"\r\n'
        )
        fd, path = tempfile.mkstemp(prefix="myagent_shell_", suffix=".cmd")
        os.close(fd)
        meta = {
            "token": token,
            "paths": (path, env_before, env_after),
            "env_before": env_before,
            "env_after": env_after,
        }
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(script)
            cmdline = f'cmd.exe /d /s /c ""{path}""'
            printm(f"[PtyShell._run_cmd_script] script={path} len={len(script)}")
            sess = self._spawn(cmdline, cwd, allow_wait=True)
        except OSError as e:
            self._cleanup_channel_files("script", meta)
            return self._finalize(f"无法启动 cmd: {e}", 1, False, timeout)
        except Exception:
            self._cleanup_channel_files("script", meta)
            raise
        try:
            text, rc, timed_out = self._drive_session(
                sess, "script", meta, timeout, on_output
            )
        except _WaitInput:
            raise
        except Exception:
            self._cleanup_channel_files("script", meta)
            raise
        return self._finalize_channel("script", meta, text, rc, timed_out, timeout)

    def _run_cmd_stdin(
        self, cmd: str, cwd: str, timeout: float, on_output=None
    ) -> Tuple[str, int]:
        """多行 + 交互式 for 变量：stdin 交互通道（保留命令行单百分号语义）。

        脚本整段经 stdin 喂给 cmd 并立即关闭 stdin；该通道不做交互等待（stdin 已被脚本占用）。
        """
        token = uuid.uuid4().hex[:16]
        body = cmd.replace("\n", "\r\n")
        state_line = f"echo {MARK_PREFIX}{token}__RC=%errorlevel%__CWD=%CD%"
        env_before_full = tempfile.mkstemp(prefix="myagent_env_b_", suffix=".txt")
        env_after_full = tempfile.mkstemp(prefix="myagent_env_a_", suffix=".txt")
        os.close(env_before_full[0])
        os.close(env_after_full[0])
        env_before, env_after = env_before_full[1], env_after_full[1]
        payload = (
            "@echo off\r\nchcp 65001>nul\r\n"
            + f'set > "{env_before}"\r\n'
            + body
            + "\r\n" + state_line + "\r\n"
            + f'set > "{env_after}"\r\n'
            + "exit\r\n"
        )
        meta = {
            "token": token,
            "paths": (env_before, env_after),
            "env_before": env_before,
            "env_after": env_after,
        }
        try:
            sess = self._spawn("cmd.exe /d /q", cwd, allow_wait=False)
        except OSError as e:
            self._cleanup_channel_files("stdin", meta)
            return self._finalize(f"无法启动 cmd: {e}", 1, False, timeout)
        sess.write_stdin(payload.encode("utf-8"))
        sess.close_stdin()
        try:
            text, rc, timed_out = self._drive_session(
                sess, "stdin", meta, timeout, on_output
            )
        except Exception:
            self._cleanup_channel_files("stdin", meta)
            raise
        return self._finalize_channel("stdin", meta, text, rc, timed_out, timeout)

    # ---- 进程树与收尾 -----------------------------------------------------

    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        _kill_proc_tree(proc)

    def _finalize(
        self,
        text: str,
        rc: Optional[int],
        timed_out: bool,
        timeout: float,
    ) -> Tuple[str, int]:
        text = _normalize_text(text)
        if timed_out:
            kind, guide = self._classify_timeout(
                text, still_outputting=self._last_output_active
            )
            note = (
                f"[命令执行超时：{kind}] 超过 {timeout:g} 秒未正常结束，已终止其进程树；"
                f"以上为终止前已产生的输出。{guide}"
                f"（按约定，合法命令不应触发超时：未正常结束视为当前写法不可用，请按提示修正后执行；"
                f"单次上限 {MAX_TIMEOUT} 秒。）"
            )
            out = f"{text}\n{note}" if text else note
        else:
            out = text
            if rc not in (0, None):
                tail = f"[exit code: {rc}]"
                out = f"{text}\n{tail}" if text else tail
        return _truncate_output(out, self.max_output_chars), (
            ERR_TIMEOUT if timed_out else ERR_OK
        )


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
