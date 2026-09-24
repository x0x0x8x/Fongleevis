from winpty import PtyProcess
import time
import threading
import queue
import uuid
import concurrent.futures

from ...agent_config import get_config, IS_WINDOWS

TAG_START = "__START__"
TAG_END = "__END__"
TAG_DUMMY = "__DUMMY__"
LOOP_READ_TIMEOUT = 30
LOOP_READ_TIMEOUT_MAX = 30
INTERACTIVE_COMMAND_ON = False
__ADMIN_ON__ = False
__DEBUG_ON__ = False

SHELL_ANSI_END_FLAG_WIN = '\x1b\\'
SHELL_ANSI_START_FLAG_WIN = '\x1b]'


def clean_text(text: str) -> str:
    if not text:
        return text

    # ==================== 第一步：删除 窗口标题码 \x1b]0;...\x1b\ ====================
    while True:
        start = text.find('\x1b]0;')
        if start == -1:
            break
        end = text.find('\x1b\\', start + 3)
        if end == -1:
            break
        text = text[:start] + text[end + 2:]

    # ==================== 第二步：删除 CSI 控制码 \x1b[...字母 ====================
    while True:
        start = text.find('\x1b[')
        if start == -1:
            break
        end = start + 2
        while end < len(text):
            c = text[end]
            if c.isalpha():
                break
            end += 1
        text = text[:start] + text[end + 1:]

    return text


def remove_carriage_return(text: str) -> str:
    if not text:
        return text
    return text.replace('\r', '')


def pty_write_init(p, base_cmd):
    p.write('@echo off\r\n')
    p.write('chcp 65001\r\n')
    if base_cmd:
        p.write(f"{base_cmd}\r\n")
        while True:
            line = p.readline()
            if base_cmd in line:
                break
            time.sleep(0.1)
    p.write(f"echo __init__ & echo {TAG_END}\r\n")
    while True:
        line = p.readline()
        if "__init__" in line:
            break
        time.sleep(0.1)
    while True:
        line = p.readline()
        if TAG_END in line:
            break
        time.sleep(0.1)
    return


def get_dummy_str():
    return uuid.uuid4().hex


def printm(str):
    global __DEBUG_ON__
    if __DEBUG_ON__:
        print(str)


def clear_queue(q):
    while not q.empty():
        try:
            q.get_nowait()
        except:
            break


def replace_lf_to_crlf(text: str) -> str:
    result = []
    i = 0
    length = len(text)

    while i < length:
        if text[i] == '\r' and i + 1 < length and text[i + 1] == '\n':
            result.append('\r\n')
            i += 2
        elif text[i] == '\n':
            result.append('\r\n')
            i += 1
        else:
            result.append(text[i])
            i += 1

    return ''.join(result)


class PtyShell:
    def __init__(self, base_cmd=None):
        self.firstInit = True
        self.isRerunning = False
        self._abort_current_operation = False
        self._rebuild_lock = threading.Lock()
        self._last_error = None  # 新增：记录最后一次错误信息
        printm(f"[PtyShell] 初始化, base_cmd={base_cmd}")
        self.init(base_cmd=base_cmd)

    def __del__(self):
        printm("[PtyShell] 析构, 调用 drop()")
        self.drop()

    def init(self, base_cmd = None):
        printm(f"[PtyShell.init] 开始初始化, firstInit={self.firstInit}")
        if self.firstInit:
            self.shell_output_queue = queue.Queue()
            self.bg_readline_server_run = False
            self.droped = False
            self.base_cmd = base_cmd
        try:
            self.pty = PtyProcess.spawn([
                "cmd.exe",
                "/q",
                "/k",
                "mode con crt"
            ])
            printm(f"[PtyShell.init] PtyProcess.spawn 成功, pid={self.pty.pid}")
        except Exception as e:
            printm(f"[PtyShell.init] PtyProcess.spawn 失败: {e}")
            raise

        time.sleep(0.5)
        printm("[PtyShell.init] 调用 pty_write_init...")
        pty_write_init(self.pty, self.base_cmd)
        printm("[PtyShell.init] pty_write_init 完成")

        if self.firstInit:
            printm("[PtyShell.init] 启动后台读取线程...")
            self.th = self.run_pty_readline_th()
            wait_start = time.time()
            while not self.bg_readline_server_run:
                time.sleep(0.1)
                if time.time() - wait_start > 10:
                    printm("[PtyShell.init] 后台线程启动超时 10s")
                    raise TimeoutError("后台读取线程启动超时")
            printm(f"[PtyShell.init] 后台线程已启动, 耗时 {time.time() - wait_start:.2f}s")
        self.firstInit = False
        printm("[PtyShell.init] 初始化完成")

    def run_pty_readline_th(self):
        printm("[PtyShell.run_pty_readline_th] 进入")

        def loop_readline():
            th_loop_count = 0
            while True:
                try:
                    th_loop_count += 1
                    if th_loop_count % 100 == 0:
                        printm(f"[PtyShell.loop_readline] 心跳: 已循环 {th_loop_count} 次, queue_size={self.shell_output_queue.qsize()}")

                    resp = self.pty.readline()

                    if not resp and not self.pty.isalive():
                        printm("[PtyShell.loop_readline] resp 为空且 pty 已终止")
                        raise Exception("pty 已终止且无输出")

                    printm(f"[PtyShell.loop_readline] raw resp: {repr(resp)}")

                except Exception as e:
                    printm(f"[PtyShell.loop_readline] 异常: {e}, droped={self.droped}, isRerunning={self.isRerunning}")
                    if self.droped:
                        printm("[PtyShell.loop_readline] 终端正常关闭，退出线程")
                        return
                    else:
                        printm(f"[PtyShell.loop_readline] 终端异常关闭: {e}, 准备重启...")
                        self.isRerunning = True
                        try:
                            self.init()
                        except Exception as init_err:
                            printm(f"[PtyShell.loop_readline] 重启失败: {init_err}")
                            self.isRerunning = False
                            raise
                        self.isRerunning = False
                        printm("[PtyShell.loop_readline] 重启完成")
                        continue

                if resp:
                    try:
                        cleaned = clean_text(resp)
                        printm(f"[PtyShell.loop_readline] clean_text 后: {repr(cleaned)}")
                        if cleaned:
                            self.shell_output_queue.put(cleaned)
                            printm(f"[PtyShell.loop_readline] pushQ: {repr(cleaned)}")
                    except Exception as e:
                        printm(f"[PtyShell.loop_readline] clean_text 或 put 失败: {e}, 原始数据: {repr(resp)}")

        t = threading.Thread(target=loop_readline, daemon=True)
        t.start()
        printm("[PtyShell.run_pty_readline_th] 后台读取线程已启动")
        self.bg_readline_server_run = True
        return t

    def drop(self):
        printm("[PtyShell.drop] 开始关闭终端")
        self.droped = True
        try:
            self.pty.close()
            printm("[PtyShell.drop] pty.close() 成功")
        except Exception as e:
            printm(f"[PtyShell.drop] pty.close() 异常: {e}")
        printm("[PtyShell.drop] 完成")

    def __read(self, last_cmd):
        printm(f"[PtyShell.__read] 开始读取, last_cmd={repr(last_cmd)}...")
        err = 0
        full_cmd = last_cmd
        dummy_cmd = f"echo {get_dummy_str()} & echo {TAG_END}\r\n"
        buff = []
        timeout_cnt = 0
        read_start_time = time.time()

        if self._abort_current_operation:
            printm("[PtyShell.__read] 检测到中止标记，提前退出")
            return "", -1

        while True:
            if self._abort_current_operation:
                printm("[PtyShell.__read] 检测到中止标记，退出读取循环")
                err = -1
                break

            try:
                line = self.shell_output_queue.get(timeout=LOOP_READ_TIMEOUT)
                printm(f"[PtyShell.__read] popQ: {repr(line)}")

                if full_cmd in line:
                    printm(f"[PtyShell.__read] 跳过 full_cmd 回显")
                    continue

                line = remove_carriage_return(line)

                if TAG_END in line:
                    printm(f"[PtyShell.__read] 收到 TAG_END, 读取结束, buff_size={len(buff)}, 耗时 {time.time() - read_start_time:.2f}s")
                    break

                buff.append(line)

            except queue.Empty:
                timeout_cnt += 1
                printm(f"[PtyShell.__read] 超时 {timeout_cnt}/{LOOP_READ_TIMEOUT}秒, queue_size={self.shell_output_queue.qsize()}")

                if timeout_cnt >= 2:
                    printm(f"[PtyShell.__read] 达到超时上限, 发送 dummy_cmd 尝试恢复")
                    try:
                        self.pty.write(dummy_cmd)
                        self.pty.sendeof()
                        printm(f"[PtyShell.__read] 已发送 dummy_cmd 和 sendeof")
                    except Exception as e:
                        printm(f"[PtyShell.__read] 发送 dummy_cmd 失败: {e}")
                        err = -1
                        break

                    start = time.perf_counter()
                    dummy_received = False
                    dummy_retry_count = 0
                    MAX_DUMMY_RETRY = 10

                    while True:
                        if self._abort_current_operation:
                            printm("[PtyShell.__read] dummy 等待中检测到中止标记")
                            err = -1
                            break

                        try:
                            line = self.shell_output_queue.get(block=True, timeout=2)
                            printm(f"[PtyShell.__read] dummy 等待中收到: {repr(line)}")
                            if dummy_cmd in line:
                                dummy_received = True
                                printm(f"[PtyShell.__read] 收到 dummy_cmd 回显, 恢复成功")
                                break
                            cost_ms = (time.perf_counter() - start) * 1000
                            if cost_ms >= LOOP_READ_TIMEOUT_MAX:
                                printm(f"[PtyShell.__read] dummy 等待超时 {LOOP_READ_TIMEOUT_MAX}ms")
                                break
                        except queue.Empty:
                            dummy_retry_count += 1
                            if dummy_retry_count >= MAX_DUMMY_RETRY:
                                printm(f"[PtyShell.__read] dummy 重试 {MAX_DUMMY_RETRY} 次仍无响应，放弃")
                                break
                            printm(f"[PtyShell.__read] dummy 等待中超时, 重试 {dummy_retry_count}/{MAX_DUMMY_RETRY}")
                            continue

                    if not dummy_received:
                        printm("[PtyShell.__read] 未收到 dummy_cmd 回显, 可能终端已卡死")
                        err = -2
                    break

        resp = ""
        for line in buff:
            if full_cmd in line or dummy_cmd in line:
                continue
            elif TAG_END in line:
                continue
            elif TAG_START in line:
                continue
            elif TAG_DUMMY in line:
                continue
            resp += line

        if timeout_cnt > 0:
            resp += f"shell command timeout... or triggered interactive commands! (timeout_cnt={timeout_cnt})\n"
            err = -2

        printm(f"[PtyShell.__read] 完成, resp_len={len(resp)}, err={err}, 总耗时 {time.time() - read_start_time:.2f}s")
        if resp:
            printm(f"[PtyShell.__read] resp: {repr(resp)}...")
        return resp, err

    def __write(self, cmd):
        printm(f"[PtyShell.__write] 开始, cmd={repr(cmd)}...")
        err = 0

        if not cmd or cmd.strip() == "":
            printm("[PtyShell.__write] 拦截空命令")
            return "", -1

        cmd = self._convert_powershell_command(cmd)

        full_cmd = f"echo {TAG_START} & {cmd} & echo {TAG_END}\r\n"
        printm(f"[PtyShell.__write] full_cmd: {repr(full_cmd)}...")

        wait_start = time.time()
        while self.isRerunning:
            if time.time() - wait_start > 30:
                printm("[PtyShell.__write] 等待重启超时 30s")
                return "shell error: 等待重启超时", -1
            time.sleep(0.1)
        printm(f"[PtyShell.__write] isRerunning=False, 等待 {time.time() - wait_start:.2f}s")

        try:
            self.pty.write(full_cmd)
            printm("[PtyShell.__write] pty.write 成功")
        except Exception as e:
            printm(f"[PtyShell.__write] pty.write 异常: {e}, 尝试重启")
            try:
                self.init()
                self.pty.write(full_cmd)
                printm("[PtyShell.__write] 重启后写入成功")
            except Exception as e2:
                printm(f"[PtyShell.__write] 重启后写入仍失败: {e2}")
                return f"shell error", -1

        result = self.__read(last_cmd=full_cmd)
        printm(f"[PtyShell.__write] 完成, err={result[1]}")
        return result

    def __multi_line_write(self, lines):
        printm(f"[PtyShell.__multi_line_write] 开始, line_count={len(lines)}")
        resp = ""
        err = 0
        for i, cmd in enumerate(lines):
            printm(f"[PtyShell.__multi_line_write] 执行第 {i + 1}/{len(lines)} 行: {repr(cmd)}...")
            tmp, terr = self.__write(cmd)
            resp += tmp
            if err == 0:
                err = terr
        printm(f"[PtyShell.__multi_line_write] 完成, resp_len={len(resp)}, err={err}")
        return resp, err

    def _convert_powershell_command(self, cmd: str) -> str:
        import base64
        import re

        pattern = r'powershell\s+-Command\s+"(.+)"'
        match = re.search(pattern, cmd, re.IGNORECASE | re.DOTALL)

        if match:
            ps_cmd = match.group(1)
            printm(f"[PtyShell] 检测到 PowerShell 命令，转换中...")
            utf16le = ps_cmd.encode('utf-16le')
            encoded = base64.b64encode(utf16le).decode('ascii')
            new_cmd = f'powershell -EncodedCommand {encoded}'
            printm(f"[PtyShell] 转换后: {new_cmd[:100]}...")
            return new_cmd

        return cmd

    def _rebuild_shell(self):
        """重建 PTY 终端，丢弃卡死的旧实例"""
        with self._rebuild_lock:
            printm("[PtyShell._rebuild_shell] 开始重建终端...")

            # 关闭旧终端
            try:
                self.droped = True
                if hasattr(self, 'pty'):
                    self.pty.close()
                    printm("[PtyShell._rebuild_shell] 旧 pty 已关闭")
            except Exception as e:
                printm(f"[PtyShell._rebuild_shell] 关闭旧 pty 异常: {e}")

            # 重置状态
            self.firstInit = True
            self.droped = False
            self.isRerunning = False
            self._abort_current_operation = False

            # 清空旧队列
            if hasattr(self, 'shell_output_queue'):
                clear_queue(self.shell_output_queue)

            # 重新初始化
            try:
                self.init(self.base_cmd)
                printm("[PtyShell._rebuild_shell] 重建完成")
                self._last_error = None  # 重建成功，清除错误
            except Exception as e:
                printm(f"[PtyShell._rebuild_shell] 重建失败: {e}")
                self._last_error = str(e)
                raise

    def send(self, cmd, timeout=300):
        """
        发送命令到 PTY 终端，带超时控制

        Args:
            cmd: 要执行的命令
            timeout: 超时时间（秒），默认 120 秒

        Returns:
            (response, err_code): 响应内容和错误码
            err_code == -3 表示终端崩溃已重建，命令未执行
        """
        printm(f"[PtyShell.send] 收到命令: {repr(cmd)}, 超时={timeout}s")

        if not cmd or cmd.strip() == "":
            printm("[PtyShell.send] 拦截空命令")
            return "", -1

        if __ADMIN_ON__:
            if "/kill" in cmd:
                printm("[PtyShell.send] 执行 /kill")
                self.__kill()
                return "killed", 0
            elif "/debug_on" in cmd:
                __DEBUG_ON__ = True
                printm("[PtyShell.send] debug 开启")
                return "debug turn on", 0
            elif "/debug_off" in cmd:
                __DEBUG_ON__ = False
                printm("[PtyShell.send] debug 关闭")
                return "debug turn off", 0

        # 清空队列
        q_before = self.shell_output_queue.qsize()
        clear_queue(self.shell_output_queue)
        printm(f"[PtyShell.send] 清空队列, 原有 {q_before} 条")

        # 重置中止标记
        self._abort_current_operation = False

        start = time.perf_counter()

        # 使用线程池执行实际命令，带超时控制
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self._send_internal, cmd)
            try:
                resp, err = future.result(timeout=timeout)
                cost = time.perf_counter() - start
                printm(f"[PtyShell.send] 完成, 耗时 {cost:.3f}s, resp_len={len(resp) if resp else 0}, err={err}")
                return resp, err
            except concurrent.futures.TimeoutError:
                cost = time.perf_counter() - start
                printm(f"[PtyShell.send] ⚠️ 超时 {timeout}s，实际耗时 {cost:.3f}s，强制重建终端")

                # 设置中止标记，让后台线程和 __read 尽快退出
                self._abort_current_operation = True

                # 重建终端
                try:
                    self._rebuild_shell()
                    # 返回明确提示，err_code = -3 表示"崩溃已重建，命令未执行"
                    return "shell 崩溃，已自动重建，请重试", -3
                except Exception as e:
                    printm(f"[PtyShell.send] 重建终端失败: {e}")
                    # 如果重建失败，尝试强制重置
                    try:
                        self.firstInit = True
                        self.droped = False
                        self.init(self.base_cmd)
                        return "shell 崩溃，已自动重建，请重试", -3
                    except Exception as e2:
                        return f"shell 崩溃且重建失败: {e2}", -1
            except Exception as e:
                cost = time.perf_counter() - start
                printm(f"[PtyShell.send] 执行异常: {e}, 耗时 {cost:.3f}s")
                return f"shell error: {e}", -1

    def _send_internal(self, cmd):
        """
        内部执行命令的实际方法
        """
        lines = cmd.splitlines()
        printm(f"[PtyShell._send_internal] 命令行数: {len(lines)}")

        try:
            if len(lines) == 1:
                resp = self.__write(cmd)
            else:
                resp = self.__multi_line_write(lines)
            return resp
        except Exception as e:
            printm(f"[PtyShell._send_internal] 执行异常: {e}")
            return f"shell error: {e}", -1

    def __kill(self):
        printm("[PtyShell.__kill] 执行 kill, sig=9")
        try:
            self.pty.kill(sig=9)
            printm("[PtyShell.__kill] kill 成功")
        except Exception as e:
            printm(f"[PtyShell.__kill] kill 失败: {e}")
            raise


def test_here_string():
    """测试 PowerShell here-string 在 PTY 中的表现"""
    shell = PtyShell(base_cmd=get_config("agent.shell.default_work_dir_test", "cd c:\\" if IS_WINDOWS else "cd /"))

    cmd1 = r'powershell -Command "Set-Content test.txt @''hello''@"'
    print(f"测试1 - 发送命令: {cmd1}")
    resp1, err1 = shell.send(cmd1)
    if err1 < 0:
        print("[ERROR]")
    print(f"返回结果:\n{resp1}")
    print("-" * 60)

    cmd2 = r'powershell -Command "Write-Host ''Hello from PowerShell''"'
    print(f"测试2 - 发送命令: {cmd2}")
    resp2, err2 = shell.send(cmd2)
    if err2 < 0:
        print("[ERROR]")
    print(f"返回结果:\n{resp2}")
    print("-" * 60)

    cmd3 = r'echo "Hello from CMD"'
    print(f"测试3 - 发送命令: {cmd3}")
    resp3, err3 = shell.send(cmd3)
    if err3 < 0:
        print("[ERROR]")
    print(f"返回结果:\n{resp3}")
    print("-" * 60)


if __name__ == "__main__":

    shell = PtyShell(base_cmd=get_config("agent.shell.default_work_dir_main", "cd c:\\" if IS_WINDOWS else "cd /"))

    while True:
        text = input(">:")
        resp, err = shell.send(text)
        if err == -3:
            print(f"[提示] {resp}")  # 输出: "shell 崩溃，已自动重建，请重试"
        elif err < 0:
            print(f"[ERROR] {resp}")
        else:
            print(resp)