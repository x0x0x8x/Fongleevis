import platform
import threading
import time
from typing import Dict, Optional

from .common import BaseSkill, SkillResult
from ...agent_config import get_config

if platform.system() == "Windows":
    from .myshell import PtyShell, ERR_WAIT_INPUT
else:
    from .myshell_linux import PtyShell, ERR_WAIT_INPUT

MAX_TIMEOUT = 600
DEFAULT_TIMEOUT = 120
DEFAULT_SESSION_IDLE_SECONDS = 1800  # 会话空闲回收（秒）；0=关闭


def _cfg_idle_seconds() -> float:
    try:
        val = get_config("agent.shell.session_idle_seconds")
    except Exception:
        val = None
    if val is None or isinstance(val, (bool, dict, list, str)):
        return float(DEFAULT_SESSION_IDLE_SECONDS)
    try:
        f = float(val)
    except Exception:
        return float(DEFAULT_SESSION_IDLE_SECONDS)
    return max(0.0, min(f, 7 * 86400.0))


class ShellSkill(BaseSkill):
    name = "shell"
    if platform.system() == "Windows":
        description = """Windows CMD 终端（只用 CMD 语法；路径可用 / 或 \\）。shell 用于运行脚本/git/环境命令等；列目录、找文件必须改用 fileio 的 list（禁止 dir /s /b 等递归列目录，禁用 findstr）。

【明确不可用的写法（本机是 CMD，不是 bash，写了必报错或语义错误）】
- 不可用 bash 管道工具：`| head`、`| tail`、`| grep`、`| awk`、`| sed`（CMD 没有这些命令；筛选/截取输出请用 Python 处理或先重定向到文件再用工具读取）；
- 不可用 `;` 串联多条命令（CMD 分隔符是 `&` / `&&` / `||`，`;` 会被当成普通字符）；
- 不可用 `export VAR=...` 设置环境变量（CMD 用 `set VAR=...`，设置后跨调用保持）；
- 不可用 `ls` / `cat` / `grep` / `which` / `pwd` 等 Linux 命令（目录列表用 fileio list，查文件用 fileio）。

【多行 Python 与重定向】直接支持 `python - <<'EOF' ... EOF` 脚本块，以及多行 `python -c "..."`（含引号外混用 `> file` 重定向、管道、`&&` 链式调用，内部会自动安全执行），无需先手工写成 .py 文件（正式脚本需要复用时再写 .py）。

【执行与挂起续步】命令原文执行、支持多行；cwd 与 set 环境变量跨调用保持。每次同步返回于以下之一，进程未结束则保留挂起、下次继续：
① 结束（非零退出码末尾标 [exit code: N]，是命令失败，看错误修正后重跑，勿原样重试）；
② [疑似等待输入]（疑似提示符且短暂静止，识别可能不准，按画面判断）；
③ [疑似未终结] 快照（默认静默 10s 或持续输出超约 3 倍窗口/约30s 未结束；可能只是等输入、静默工作或刷新型命令）。

收到 [疑似等待输入]/[疑似未终结] 后，再次调用 shell：
- command 留空（不传 input/close_stdin/signal）= 继续等待（静默窗口自动加倍；stall_seconds 可重设窗口，0=关闭早返回）；
- input="..." 发送多行输入（自动补换行，未识别提示符也可发）；close_stdin=true 发 EOF（可与 input 同用）；
- signal="INT"/"TERM"/"KILL" 发中断/结束/强杀信号，随后继续观察本轮输出；
- 直接传新 command = 先终止挂起进程再执行新命令。
若提前返回提示丢失，下次新命令结果会以 [上一状态提示] 说明旧挂起状态且旧进程已终止。

【超时与长输出】单次等待上限 timeout（默认 120s，1-600s）。[命令执行超时] 说明当前写法未正常结束，按原因修正（交互补 input/close_stdin、监控改有限次数、长任务调大 timeout 或拆分），勿把超时当常规等待。top/watch/无限 ping/日志跟随等持续刷输出命令不会自结束：写有限次数/时长/前N行或重定向到文件再读，不要靠超大 timeout。输出过长只保留头尾，需大段内容请打印摘要或用 fileio 读。运行输出实时展示给用户。

示例：python script.py ；cd /d C:/work && python build.py
""" 

        command_description = (
            "要执行的 CMD 命令（可多行，支持 python - <<'EOF' 与多行 python -c 混重定向）。"
            "command 留空表示继续等待/观察已挂起进程；交互输入用 input，结束输入用 close_stdin，中断用 signal（详见工具描述）。"
            "禁用 dir /s /b、findstr，勿用 | head/grep、; 分隔、export（分别改用 Python、&& 或 &、set）。列目录用 fileio list。"
        )
    else:
        description = """Linux bash 终端（只用 bash 语法，支持多行/heredoc/引号跨行；cwd 跨调用保持）。shell 用于运行脚本/git 等；列目录、找文件必须改用 fileio 的 list（禁止 find、ls -R 递归列目录）。

【明确不可用的写法（本机是 bash，不是 Windows CMD）】
- 不可用 CMD 变量语法 `%VAR%`（bash 用 `$VAR`）与 `set VAR=...` 赋值（bash 赋值用 `VAR=...` 或 `export VAR=...`）；
- 不可用 `cd /d 路径`（bash 直接 `cd 路径`）；
- 不可用 `dir /b` / `findstr` / `type` 等 CMD 命令与开关（列目录/找文件优先用 fileio list）；
- 不可用 CMD 批处理控制语法（`goto`、批处理循环变量 `%i`；bash 循环变量用 `$i`）。
- 环境变量跨调用不持久（每次是新 bash 进程，仅 cwd 跨调用保持）：同一条命令链内需先 `export VAR=...` 再紧接使用，勿以为一次 `export` 永久有效。

【执行与挂起续步】命令原文执行。每次同步返回于以下之一，进程未结束则保留挂起、下次继续：
① 结束（非零退出码末尾标 [exit code: N]，是命令失败，看错误修正后重跑，勿原样重试）；
② [疑似等待输入]（疑似提示符且短暂静止，识别可能不准，按画面判断）；
③ [疑似未终结] 快照（默认静默 10s 或持续输出超约 3 倍窗口/约30s 未结束；可能只是等输入、静默工作或刷新型命令）。

收到 [疑似等待输入]/[疑似未终结] 后，再次调用 shell：
- command 留空（不传 input/close_stdin/signal）= 继续等待（静默窗口自动加倍；stall_seconds 可重设，0=关闭早返回）；
- input="..." 发送多行输入（自动补换行）；close_stdin=true 发 EOF（可与 input 同用）；
- signal="INT"/"TERM"/"KILL"（另支持 TSTP 暂停、CONT 恢复、HUP、QUIT）发信号后继续观察输出；
- 直接传新 command = 先终止挂起进程再执行新命令。
若提前返回提示丢失，下次新命令结果会以 [上一状态提示] 说明旧挂起状态且旧进程已终止。

【超时与长输出】单次等待上限 timeout（默认 120s，1-600s）。[命令执行超时] 按原因修正写法后执行，勿原样重试或当常规等待。top/watch/无限 ping/日志跟随等持续刷输出命令不会自结束：写有限次数/时长/前N行（如 top -b -n 1）或重定向到文件再读，不要靠超大 timeout。输出过长只保留头尾，需大段内容请打印摘要或用 fileio 读。运行输出实时展示给用户。

示例：python script.py ；cd /workspace/project && python build.py
"""

        command_description = (
            "要执行的 bash 命令（可多行/heredoc；变量用 $VAR，勿用 %VAR%、set VAR=、cd /d、dir /b）。"
            "command 留空表示继续等待/观察已挂起进程；交互输入用 input，结束输入用 close_stdin，信号用 signal（详见工具描述）。"
            "禁止 find、ls -R 递归列目录（用 fileio list）。环境变量跨调用不持久（仅 cwd 持久）。"
        )

    def __init__(self):
        self.shell: Optional[PtyShell] = None
        self._base_command = None
        self._shells: Dict[str, PtyShell] = {}
        self._shell_last_used: Dict[str, float] = {}
        self._active_keys: set = set()
        self._isolated: list = []
        self._lock = threading.RLock()
        self._idle_ttl = _cfg_idle_seconds()
        self._sweeper: Optional[threading.Thread] = None
        self._sweep_stop = threading.Event()

    def init(self, **kwargs):
        base_command = kwargs.get("base_command")
        self._base_command = base_command
        # 默认实例（不带 session_id 的调用方使用）
        self.shell = PtyShell(base_cmd=base_command)
        self._idle_ttl = _cfg_idle_seconds()
        self._start_sweeper()

    def _start_sweeper(self):
        """启动空闲会话回收线程（仅在配置了 TTL 时；不设会话数量上限）。"""
        if self._idle_ttl <= 0:
            return
        with self._lock:
            if self._sweeper is not None and self._sweeper.is_alive():
                return
            self._sweep_stop.clear()
            interval = max(1.0, min(60.0, self._idle_ttl / 4.0))

            def _loop():
                while not self._sweep_stop.wait(interval):
                    try:
                        self.prune_idle_sessions()
                    except Exception:
                        pass

            t = threading.Thread(
                target=_loop, name="shell-session-sweeper", daemon=True
            )
            self._sweeper = t
            t.start()

    def prune_idle_sessions(self, now=None, ttl=None):
        """回收空闲超过 TTL 的会话 shell（清理其挂起进程），返回被回收的 session key 列表。"""
        ttl_val = self._idle_ttl if ttl is None else float(ttl)
        if ttl_val <= 0:
            return []
        now_ts = time.time() if now is None else float(now)
        expired = []
        with self._lock:
            for key, ts in list(self._shell_last_used.items()):
                if key in self._active_keys:
                    continue
                if now_ts - ts <= ttl_val:
                    continue
                shell = self._shells.pop(key, None)
                self._shell_last_used.pop(key, None)
                if shell is not None:
                    expired.append((key, shell))
        for _key, sh in expired:
            try:
                sh.drop()
            except Exception:
                pass
        return [k for k, _ in expired]

    def _get_shell(self, session_id) -> PtyShell:
        """按会话获取执行器；内部自动清理空闲会话、自愈被 drop/异常标记的会话（LLM 无感）。"""
        if not session_id:
            if self.shell is None or getattr(self.shell, "_dropped", False):
                self.shell = PtyShell(base_cmd=self._base_command)
            return self.shell
        # 惰性回收（即使回收线程尚未触发/被关闭也生效）
        try:
            self.prune_idle_sessions()
        except Exception:
            pass
        key = str(session_id)
        now = time.time()
        old = None
        with self._lock:
            shell = self._shells.get(key)
            if shell is None or getattr(shell, "_dropped", False):
                old = shell
                shell = PtyShell(base_cmd=self._base_command)
                self._shells[key] = shell
            self._shell_last_used[key] = now
            self._active_keys.add(key)
        if old is not None:
            try:
                old.drop()
            except Exception:
                pass
        return shell

    def new_isolated_terminal(
        self, session_id=None, workdir=None, base_command=None
    ) -> PtyShell:
        """创建隔离终端（供局部执行节点/半沙箱使用，独立于主会话）。

        - 独立临时工作目录（未指定 workdir 时创建，drop 时删除）+ 最小环境变量；
        - 不共享主会话 cwd/env/挂起进程；可选的 base_command 只在隔离终端内执行；
        - 目前是“状态隔离的独立终端”，后续半沙箱（文件/网络/权限限制）应在此终端的
          spawn 阶段包装策略执行；调用方负责用 drop_isolated_terminal 释放。
        """
        sh = PtyShell(
            base_cmd=base_command,
            isolated=True,
            isolated_root=workdir,
        )
        with self._lock:
            self._isolated.append(sh)
        return sh

    def drop_isolated_terminal(self, shell: PtyShell) -> None:
        with self._lock:
            try:
                self._isolated.remove(shell)
            except ValueError:
                pass
        try:
            shell.drop()
        except Exception:
            pass

    @staticmethod
    def _parse_timeout(raw) -> Optional[float]:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return None
        return min(val, float(MAX_TIMEOUT))

    @staticmethod
    def _parse_stall(raw) -> Optional[float]:
        """静默停顿窗口（秒）；0=关闭；None=用默认配置。"""
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return 0.0
        return min(val, float(MAX_TIMEOUT))

    @staticmethod
    def _parse_bool(raw) -> bool:
        if isinstance(raw, bool):
            return raw
        if raw is None:
            return False
        return str(raw).strip().lower() in ("true", "1", "yes", "y", "on")

    def execute(self, **kwargs) -> SkillResult:
        raw_command = kwargs.get("command")
        command = None
        if raw_command is not None and str(raw_command).strip() != "":
            command = raw_command
        input_text = kwargs.get("input")
        if input_text is not None and not isinstance(input_text, str):
            input_text = str(input_text)
        close_stdin = self._parse_bool(kwargs.get("close_stdin"))
        signal_raw = kwargs.get("signal")
        session_id = kwargs.get("session_id")
        key = str(session_id) if session_id else None
        # 只有 command 缺失/空白且没有 input/close_stdin/signal 时仍允许调用：
        # 可能是“继续等待已挂起的进程”；无挂起进程时由 PtyShell 返回明确错误。
        try:
            shell = self._get_shell(session_id)
        except Exception as e:
            return SkillResult(
                success=False,
                error_message=f"Shell Error: 初始化失败: {e}",
                data=None,
            )
        timeout = self._parse_timeout(kwargs.get("timeout"))
        stall = self._parse_stall(kwargs.get("stall_seconds"))
        # 内部参数（非 LLM 提供）：编排层注入的实时输出回调，用于把运行中的输出增量推给前端
        progress_callback = kwargs.get("progress_callback")
        if not callable(progress_callback):
            progress_callback = None
        try:
            try:
                output, err = shell.send(
                    command,
                    timeout=timeout,
                    on_output=progress_callback,
                    input_text=input_text,
                    close_stdin=close_stdin,
                    stall_seconds=stall,
                    signal_name=signal_raw,
                )
            except Exception as e:
                # 内部自愈：意外异常后丢弃该会话实例，下一次调用自动重建（不把 restart 负担交给 LLM）
                print("shell skill error:", e)
                try:
                    shell.drop()
                except Exception:
                    pass
                return SkillResult(
                    success=False,
                    error_message=f"Shell Error: {e}",
                    data=None,
                )
        finally:
            if key:
                with self._lock:
                    self._active_keys.discard(key)
                    if key in self._shells:
                        self._shell_last_used[key] = time.time()

        if err < 0:
            # 命令未执行完/未开始：超时(-2) / 参数或启动失败(-1)。输出里已包含部分结果与原因说明。
            return SkillResult(
                success=False,
                error_message=f"Shell Error: {output}",
                data=None,
            )
        # err == 0 完成；err == ERR_WAIT_INPUT 挂起（等待输入/静默快照），都是正常同步返回
        return SkillResult(
            success=True,
            error_message=None,
            data=output,
        )

    def get_tool_description(self) -> dict:
        """返回 LLM 格式的 function 结构工具说明"""
        return {
            "type": "function",
            "function": {
                "name": ShellSkill.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": self.command_description,
                        },
                        "input": {
                            "type": "string",
                            "description": "可选：向已挂起进程发送的输入文本（多行、自动补换行）；不与 command 同用",
                        },
                        "close_stdin": {
                            "type": "boolean",
                            "description": "可选：向已挂起进程发送 EOF 使其收尾；可与 input 同用",
                        },
                        "signal": {
                            "type": "string",
                            "description": (
                                "可选：向挂起进程发信号：INT/TERM/KILL"
                                "（Linux 另支持 TSTP/CONT/HUP/QUIT，Windows 不支持）；发后继续观察输出"
                            ),
                        },
                        "timeout": {
                            "type": "integer",
                            "description": f"可选：本次等待上限秒数（1-{MAX_TIMEOUT}，默认 {DEFAULT_TIMEOUT}）；仅长耗时命令按需调大",
                        },
                        "stall_seconds": {
                            "type": "integer",
                            "description": "可选：快照早返回窗口秒数（默认 10；静默达该秒数或持续输出约 3 倍该秒数未结束时返回快照并保留进程；0=关闭早返回）",
                        },
                    },
                    "required": [],
                },
            },
        }

    def get_tool_info(self):
        # 供 all_tool_info 目录展示（Master 规划用），保持精简
        if platform.system() == "Windows":
            return "Windows CMD 命令执行（跑脚本/git/环境命令；禁止 dir /s /b、findstr；列目录找文件用 fileio list）；支持交互 input/EOF/信号与挂起续步。"
        return "Linux bash 命令执行（跑脚本/git 等；禁止 find、ls -R；列目录找文件用 fileio list）；支持交互 input/EOF/信号与挂起续步。"

    def drop(self):
        """关闭所有会话：停止空闲回收线程，清理默认/按会话/隔离终端（含挂起进程与临时目录）。"""
        self._sweep_stop.set()
        sweeper = self._sweeper
        self._sweeper = None
        if sweeper is not None and sweeper.is_alive():
            try:
                sweeper.join(timeout=1.0)
            except Exception:
                pass
        default_shell = self.shell
        self.shell = None
        with self._lock:
            shells = list(self._shells.values())
            self._shells.clear()
            self._shell_last_used.clear()
            self._active_keys.clear()
            shells.extend(self._isolated)
            self._isolated.clear()
        if default_shell is not None:
            shells.append(default_shell)
        for sh in shells:
            try:
                sh.drop()
            except Exception:
                pass
