# -*- coding: utf-8 -*-
"""shell 模块回归测试（覆盖旧 PTY 方案的卡死/多行/编码/超时等问题）。

运行：
    cd ./fastapi_framework
    PYTHONPATH=. python app/agent/api/skill_manager/shell/test_shell.py
"""

import os
import platform
import shutil
import sys
import tempfile
import time
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

IS_WINDOWS = platform.system() == "Windows"
if IS_WINDOWS:
    from app.agent.api.skill_manager.shell.myshell import (
        PtyShell,
        ERR_TIMEOUT,
        ERR_WAIT_INPUT,
    )
else:
    from app.agent.api.skill_manager.shell.myshell_linux import (
        PtyShell,
        ERR_TIMEOUT,
        ERR_WAIT_INPUT,
    )


def _python_token() -> str:
    exe = shutil.which("python") or sys.executable
    return f'"{exe}"'


def _cd_cmd(path: str) -> str:
    if IS_WINDOWS:
        return f'cd /d "{path}"'
    return f'cd "{path}"'


PY = _python_token()


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path.strip()))


class CrossPlatformShellTest(unittest.TestCase):
    """通用行为：多行命令、cwd 持久、退出码、超时、交互 EOF、输出截断。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shell_test_")
        self.shell = PtyShell()

    def tearDown(self):
        try:
            self.shell.drop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_simple_echo(self):
        out, err = self.shell.send("echo hello")
        self.assertEqual(err, 0)
        self.assertIn("hello", out)

    def test_multiline_python_c_with_cd_prefix(self):
        """回归：引号跨行的多行 python -c（旧实现逐行发送导致 60s 假卡死）。"""
        code = "\nx = 1 + 2\nprint('result', x)\nprint('中文输出')\n"
        cmd = f"{_cd_cmd(self.tmp)} && {PY} -c \"{code}\""
        t0 = time.time()
        out, err = self.shell.send(cmd, timeout=20)
        cost = time.time() - t0
        self.assertEqual(err, 0, out)
        self.assertLess(cost, 10, f"多行命令执行过慢: {cost:.2f}s")
        self.assertIn("result 3", out)
        self.assertIn("中文输出", out)
        self.assertEqual(os.path.normcase(os.path.normpath(self.shell.cwd)),
                         os.path.normcase(os.path.normpath(self.tmp)))

    def test_cd_persists_between_calls(self):
        out, err = self.shell.send(_cd_cmd(self.tmp))
        self.assertEqual(err, 0, out)
        self.assertEqual(os.path.normcase(os.path.normpath(self.shell.cwd)),
                         os.path.normcase(os.path.normpath(self.tmp)))
        out, err = self.shell.send(f'{PY} -c "import os; print(os.getcwd())"')
        self.assertEqual(err, 0, out)
        self.assertEqual(os.path.normcase(os.path.normpath(out.strip().splitlines()[-1])),
                         os.path.normcase(os.path.normpath(self.tmp)))

    def test_nonzero_exit_code_reported(self):
        out, err = self.shell.send(f'{PY} -c "import sys; print(\'boom\'); sys.exit(3)"')
        self.assertEqual(err, 0)
        self.assertIn("boom", out)
        self.assertIn("[exit code: 3]", out)

    def test_interactive_input_does_not_hang(self):
        """交互提示：提前返回 [等待输入]（进程保持运行），close_stdin 发 EOF 后正常结束。"""
        t0 = time.time()
        out, err = self.shell.send(f'{PY} -c "input(\'p:\')"', timeout=15)
        cost = time.time() - t0
        self.assertLess(cost, 5, f"交互命令等待过久: {cost:.2f}s")
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("等待输入", out)
        self.assertIn("p:", out)
        t0 = time.time()
        out2, err2 = self.shell.send(close_stdin=True, timeout=15)
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(err2, 0, out2)
        self.assertIn("EOFError", out2)

    def test_timeout_returns_partial_output_within_bound(self):
        t0 = time.time()
        out, err = self.shell.send(
            f'{PY} -c "import time; print(\'started\', flush=True); time.sleep(20)"',
            timeout=2,
        )
        cost = time.time() - t0
        self.assertEqual(err, ERR_TIMEOUT, out)
        self.assertLess(cost, 10, f"超时未及时终止: {cost:.2f}s")
        self.assertIn("started", out)
        self.assertIn("超时", out)

    def test_long_output_truncated(self):
        self.shell.max_output_chars = 2000
        out, err = self.shell.send(f'{PY} -c "print(\'x\' * 10000)"')
        self.assertEqual(err, 0)
        self.assertLess(len(out), 2600)
        self.assertIn("截断", out)

    def test_instances_have_independent_cwd(self):
        other = PtyShell()
        try:
            base = os.getcwd()
            self.shell.send(_cd_cmd(self.tmp))
            self.assertEqual(_norm(self.shell.cwd), _norm(self.tmp))
            self.assertEqual(_norm(other.cwd), _norm(base))
            out, _ = other.send(f'{PY} -c "import os; print(os.getcwd())"')
            self.assertEqual(_norm(out.strip().splitlines()[-1]), _norm(base))
        finally:
            other.drop()


@unittest.skipUnless(IS_WINDOWS, "Windows CMD 专属用例")
class WindowsCmdShellTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shell_test_")
        self.shell = PtyShell()

    def tearDown(self):
        try:
            self.shell.drop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_multiline_python_c_standalone(self):
        code = "\nprint('a')\nprint('b')\n"
        out, err = self.shell.send(f'{PY} -c "{code}"')
        self.assertEqual(err, 0, out)
        self.assertEqual(out.strip().splitlines()[-2:], ["a", "b"])

    def test_multiline_two_lines_with_cd(self):
        out, err = self.shell.send(f'cd /d "{self.tmp}"\necho second')
        self.assertEqual(err, 0, out)
        self.assertIn("second", out)
        self.assertEqual(os.path.normcase(os.path.normpath(self.shell.cwd)),
                         os.path.normcase(os.path.normpath(self.tmp)))

    def test_cd_show_current_dir(self):
        self.shell.send(f'cd /d "{self.tmp}"')
        out, err = self.shell.send("cd")
        self.assertEqual(err, 0)
        self.assertIn(os.path.normpath(self.tmp).rstrip("\\"), out)
        self.assertEqual(os.path.normcase(os.path.normpath(self.shell.cwd)),
                         os.path.normcase(os.path.normpath(self.tmp)))

    def test_for_loop_single_line(self):
        out, err = self.shell.send("for %i in (1 2 3) do @echo item %i")
        self.assertEqual(err, 0, out)
        for i in ("item 1", "item 2", "item 3"):
            self.assertIn(i, out)

    def test_multiline_for_block(self):
        out, err = self.shell.send("for %i in (1 2) do (\n  echo blk %i\n)")
        self.assertEqual(err, 0, out)
        self.assertIn("blk 1", out)
        self.assertIn("blk 2", out)
        self.assertNotIn("Microsoft Windows", out)
        self.assertNotIn("More?", out)

    def test_short_circuit_and_or(self):
        out, err = self.shell.send(
            f'{PY} -c "import sys; sys.exit(1)" && echo NEVER'
        )
        self.assertEqual(err, 0)
        self.assertNotIn("NEVER", out)
        self.assertIn("[exit code: 1]", out)

        out, err = self.shell.send(
            f'{PY} -c "import sys; sys.exit(1)" || echo FALLBACK'
        )
        self.assertEqual(err, 0, out)
        self.assertIn("FALLBACK", out)
        self.assertNotIn("[exit code:", out)

    def test_redirect_goes_to_cmd_channel(self):
        target = os.path.join(self.tmp, "out.txt")
        out, err = self.shell.send(f'echo hi>{target} && type "{target}"')
        self.assertEqual(err, 0, out)
        self.assertIn("hi", out)

    def test_cmd_script_channel_keeps_cmd_semantics(self):
        # 含 % 变量的多行命令走 .cmd 脚本通道；批处理逐行解析，set 对下一行生效
        out, err = self.shell.send("set MYAGENT_T=xyz\necho %MYAGENT_T%")
        self.assertEqual(err, 0, out)
        self.assertIn("xyz", out)

    def test_quoted_ampersand_kept_inside_quotes(self):
        out, err = self.shell.send('echo "a&b"')
        self.assertEqual(err, 0, out)
        self.assertIn("a&b", out)

    def test_utf8_python_output(self):
        out, err = self.shell.send(f'{PY} -c "print(\'한국어 테스트\')"')
        self.assertEqual(err, 0, out)
        self.assertIn("한국어 테스트", out)

    def test_unicode_filename_argument(self):
        fname = "韩语测试_文件.txt"
        with open(os.path.join(self.tmp, fname), "w", encoding="utf-8") as f:
            f.write("内容OK")
        self.shell.send(f'cd /d "{self.tmp}"')
        code = "print(open('%s', encoding='utf-8').read())" % fname
        out, err = self.shell.send(f'{PY} -c "{code}"')
        self.assertEqual(err, 0, out)
        self.assertIn("内容OK", out)

    def test_mixed_cmd_internal_and_quoted_newline_now_supported(self):
        """set 等 CMD 内建 + 多行 python -c：底层自动转临时 .py，正常执行且 set 环境变量可持久。"""
        out, err = self.shell.send(
            'set MYAGENT_X=1 && ' + PY + ' -c "\nimport os\nprint(6 * 7, os.environ.get(\'MYAGENT_X\'))\n"'
        )
        self.assertEqual(err, 0, out)
        self.assertIn("42 1", out)
        self.assertNotIn("is not recognized", out)
        self.assertNotIn("命令未执行", out)

    def test_executable_resolves_against_shell_cwd(self):
        """可执行文件查找以 shell 的 cwd 为准（不能用进程 cwd）。"""
        from app.agent.api.skill_manager.shell.myshell import _resolve_executable

        fake = os.path.join(self.tmp, "fake_tool_xyz.exe")
        with open(fake, "wb") as f:
            f.write(b"MZ")
        self.assertEqual(_norm(_resolve_executable("fake_tool_xyz", cwd=self.tmp)), _norm(fake))
        self.assertIsNone(_resolve_executable("fake_tool_xyz"))

    def test_timeout_message_guides_larger_timeout(self):
        out, err = self.shell.send(f'{PY} -c "import time; time.sleep(5)"', timeout=1)
        self.assertEqual(err, -2)
        self.assertIn("timeout", out)

    def test_escaped_quotes_and_ampersand_inside_quotes(self):
        """转义引号 \\" 与引号内 & 等元字符交给子进程解析，不再被分词拆坏。"""
        out, err = self.shell.send('python -c "print(\\"hi\\")"')
        self.assertEqual(err, 0, out)
        self.assertIn("hi", out)

        out, err = self.shell.send('python -c "print(\\"a&b\\")"')
        self.assertEqual(err, 0, out)
        self.assertIn("a&b", out)

        code = '\nprint(\\"line1\\")\nprint(1 + 1)\n'
        out, err = self.shell.send(f'python -c "{code}"')
        self.assertEqual(err, 0, out)
        self.assertIn("line1", out)
        self.assertIn("2", out)

    def test_quoted_for_percent_text_not_mistaken_as_interactive_for(self):
        """引号内的 for %i 文本不应被误判为交互式 for；原文应完整传给子进程。"""
        code = "\nprint('for %i in (1 2)')\nprint('done')\n"
        out, err = self.shell.send(f'{PY} -c "{code}"')
        self.assertEqual(err, 0, out)
        self.assertIn("for %i in (1 2)", out)
        self.assertIn("done", out)

    def test_cd_with_env_var_persists(self):
        """含 %VAR% 的 cd 走 cmd 脚本通道，最终目录仍由状态标记回写。"""
        if not (os.environ.get("TEMP") or os.environ.get("TMP")):
            self.skipTest("no TEMP")
        out, err = self.shell.send('cd /d "%TEMP%"')
        self.assertEqual(err, 0, out)
        expect = os.environ.get("TEMP") or os.environ.get("TMP")
        self.assertEqual(_norm(self.shell.cwd), _norm(expect))

    def test_env_var_persists_across_calls(self):
        out, err = self.shell.send("set MYAGENT_PERSIST=hello_123")
        self.assertEqual(err, 0, out)
        self.assertNotIn("__MYAGENT__", out)
        out, err = self.shell.send("echo %MYAGENT_PERSIST%")
        self.assertEqual(err, 0, out)
        self.assertIn("hello_123", out)
        out, err = self.shell.send(
            'python -c "import os; print(os.environ.get(\'MYAGENT_PERSIST\'))"'
        )
        self.assertEqual(err, 0, out)
        self.assertIn("hello_123", out)
        # 清空后不再继承
        self.shell.send("set MYAGENT_PERSIST=")
        out, _ = self.shell.send("echo [%MYAGENT_PERSIST%]")
        self.assertNotIn("hello_123", out)

    def test_timeout_reason_classification(self):
        out, err = self.shell.send(
            'python -c "import time; time.sleep(5)"', timeout=1
        )
        self.assertEqual(err, -2)
        self.assertIn("期间无输出", out)

        out, err = self.shell.send(
            'python -c "import time; print(\'Downloading 10%\', flush=True); time.sleep(5)"',
            timeout=1,
        )
        self.assertEqual(err, -2)
        self.assertIn("长时间运行中", out)

        out, err = self.shell.send(
            'python -c "import time; print(\'Password:\', flush=True); time.sleep(5)"',
            timeout=1,
        )
        self.assertEqual(err, -2)
        self.assertIn("疑似等待输入", out)

    def test_timeout_does_not_block_retry_or_claim_blocking(self):
        """超时只是等待上限：不做重试拦截，提示里不出现“拦截”，加大 timeout 可成功。"""
        cmd = 'python -c "import time; time.sleep(2.5)"'
        out, err = self.shell.send(cmd, timeout=1)
        self.assertEqual(err, -2, out)
        self.assertNotIn("拦截", out)
        self.assertIn("超时", out)
        out, err = self.shell.send(cmd, timeout=5)
        self.assertEqual(err, 0, out)

    def test_quoted_env_var_expansion_matches_cmd(self):
        """引号内 %VAR% 在 CMD 里也会展开：直执行段遇可展开变量必须退回 CMD 通道。"""
        expect = os.environ.get("TEMP") or os.environ.get("TMP")
        if not expect:
            self.skipTest("no TEMP/TMP")
        out, err = self.shell.send(f'{PY} -c "print(\'%TEMP%\')"')
        self.assertEqual(err, 0, out)
        self.assertIn(os.path.normcase(expect), os.path.normcase(out))

    def test_python_percent_format_not_mistaken_for_cmd_var(self):
        """Python 格式化里的单 %（'%d' % 3）不会被 CMD 当作变量，仍走直执行不误伤。"""
        out, err = self.shell.send(f'{PY} -c "print(\'%d\' % 3)"')
        self.assertEqual(err, 0, out)
        self.assertIn("3", out)
        code = "\nprint('%d' % 3)\nprint('%s' % 'ok')\n"
        out, err = self.shell.send(f'{PY} -c "{code}"')
        self.assertEqual(err, 0, out)
        self.assertEqual(out.strip().splitlines()[-2:], ["3", "ok"])

    def test_multiline_quoted_with_expandable_var_now_supported(self):
        """跨行引号内带 %TEMP%：源码落临时 .py，不被 CMD 预展开破坏，原样按 Python 语义执行。"""
        out, err = self.shell.send(f'{PY} -c "\nprint(\'%TEMP%\')\n"')
        self.assertEqual(err, 0, out)
        self.assertIn("%TEMP%", out)
        self.assertNotIn("命令未执行", out)

    def test_multiline_python_c_with_redirect_and_temp_cleanup(self):
        """多行 python -c 混引号外重定向 2>&1：stdout/stderr 均落文件，临时 .py 用完即删。"""
        target = os.path.join(self.tmp, "redir_out.txt")
        out, err = self.shell.send(
            f'{PY} -c "\nimport sys\nprint(\'hello-ml\')\nprint(\'err-ml\', file=sys.stderr)\n" > "{target}" 2>&1'
        )
        self.assertEqual(err, 0, out)
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        self.assertIn("hello-ml", content)
        self.assertIn("err-ml", content)
        leftover = [p for p in os.listdir(tempfile.gettempdir()) if p.startswith("myagent_pysnippet_")]
        self.assertEqual(leftover, [], f"临时 py 未清理: {leftover}")

    def test_python_heredoc_and_cd_chain(self):
        """python - <<'EOF' 直接执行，支持 cd 链与闭合标记后重定向，且不残留临时文件。"""
        target = os.path.join(self.tmp, "heredoc_out.txt")
        cmd = (
            f'cd /d "{self.tmp}" && python - <<\'EOF\'\n'
            "for i in range(3):\n"
            "    print('hd', i)\n"
            "with open('check_cwd.txt', 'w', encoding='utf-8') as f:\n"
            "    f.write('cwd-ok')\n"
            f"EOF > \"{target}\""
        )
        out, err = self.shell.send(cmd)
        self.assertEqual(err, 0, out)
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        for i in range(3):
            self.assertIn(f"hd {i}", content)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "check_cwd.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "EOF")))
        leftover = [p for p in os.listdir(tempfile.gettempdir()) if p.startswith("myagent_pysnippet_")]
        self.assertEqual(leftover, [], f"heredoc 临时 py 未清理: {leftover}")

    def test_empty_env_snapshot_never_removes_path(self):
        """空/0 字节 env_after 快照一律视为未采集成功，不触发环境差分删除 PATH 等变量。"""
        from app.agent.api.skill_manager.shell.myshell import PtyShell as WinPtyShell
        fd, p = tempfile.mkstemp(prefix="test_empty_env_", suffix=".txt")
        os.close(fd)
        try:
            self.assertIsNone(self.shell._parse_env_snapshot(p))
            before = {"PATH": ("PATH", r"C:\Windows\System32")}
            self.shell._apply_env_delta(before, {})
            self.assertNotIn("PATH", self.shell._env_removed)
            # 模拟批处理中途崩溃未写 env_after：跑一条真实错误批处理后 chcp 仍能正常找到
            self.shell.send(f'{PY} -c "def bad(:\n" > "{os.path.join(self.tmp, "e.txt")}" 2>&1')
            out2, err2 = self.shell.send("chcp 65001")
            self.assertNotIn("'chcp' is not recognized", out2)
            self.assertNotIn("chcp 不是内部或外部命令", out2)
        finally:
            try:
                os.unlink(p)
            except OSError:
                pass

    def test_at_prefix_direct_execution(self):
        """行首 @（CMD 回显抑制符）不应妨碍识别命令并直执行多行参数。"""
        out, err = self.shell.send(f'@{PY} -c "\nprint(6 * 7)\n"')
        self.assertEqual(err, 0, out)
        self.assertIn("42", out)

    def test_stream_callback_receives_progress_incrementally(self):
        """运行中实时回调：分批输出应按时间先后增量到达（不是结束后才一次性给）。"""
        seen = []
        t0 = time.time()
        code = "import time\nfor i in range(3):\n    print('tick', i, flush=True)\n    time.sleep(0.45)"
        out, err = self.shell.send(f'{PY} -c "{code}"', on_output=lambda c: seen.append((time.time() - t0, c)))
        cost = time.time() - t0
        self.assertEqual(err, 0, out)
        self.assertGreaterEqual(len(seen), 3, seen)
        self.assertLess(seen[0][0], cost * 0.6, f"首批输出未实时到达: {seen}")
        joined = "".join(c for _, c in seen)
        self.assertIn("tick 0", joined)
        self.assertIn("tick 2", joined)
        self.assertEqual(joined.replace("\r\n", "\n").strip(), out.strip())

    def test_stream_callback_prompt_visible_then_input_eof(self):
        """交互提示在运行中就能实时看到；提前返回等待输入后再发 EOF 结束。"""
        seen = []
        t0 = time.time()
        out, err = self.shell.send(
            f'{PY} -c "input(\'p:\')"', timeout=15, on_output=lambda c: seen.append((time.time() - t0, c))
        )
        cost = time.time() - t0
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertLess(cost, 3, f"交互提示未及时返回: {cost:.2f}s")
        self.assertTrue(any("p:" in c for _, c in seen), seen)
        out2, err2 = self.shell.send(close_stdin=True, timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("EOFError", out2)

    def test_python_i_interactive_prompt_then_exit(self):
        """python -i（REPL）提示可见并提前返回等待输入；发 exit() 后正常结束，不挂到超时。"""
        seen = []
        t0 = time.time()
        out, err = self.shell.send(
            f'{PY} -i -c "print(\'start\')"', timeout=10,
            on_output=lambda c: seen.append((time.time() - t0, c)),
        )
        cost = time.time() - t0
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertLess(cost, 3, f"python -i 等待输入返回过慢: {cost:.2f}s")
        self.assertIn("start", out)
        self.assertIn(">>>", out)
        self.assertIn(">>>", "".join(c for _, c in seen))
        t0 = time.time()
        out2, err2 = self.shell.send(input_text="exit()", timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertLess(time.time() - t0, 3)

    def test_silent_long_running_command_not_killed_by_input_detection(self):
        """长时间无输出但正常的命令（不读 stdin）不能被“等待输入”逻辑误杀。"""
        out, err = self.shell.send(f'{PY} -c "import time; time.sleep(2.5); print(\'ok\')"', timeout=10)
        self.assertEqual(err, 0, out)
        self.assertIn("ok", out)

    def test_stream_callback_for_cmd_channel(self):
        """CMD 通道（非直执行段）同样支持实时增量回调。"""
        seen = []
        t0 = time.time()
        out, err = self.shell.send(
            "echo first & ping -n 2 127.0.0.1 >nul & echo second",
            timeout=10,
            on_output=lambda c: seen.append((time.time() - t0, c)),
        )
        self.assertEqual(err, 0, out)
        self.assertGreaterEqual(len(seen), 2, seen)
        self.assertLess(seen[0][0], 0.8, f"CMD 通道首批输出未实时到达: {seen}")

    def test_continuous_output_timeout_classified_as_streaming(self):
        """top/watch 一类持续刷屏命令：超时应归类“持续输出不止”，并给出有限次数写法建议。"""
        code = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.05)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=1)
        self.assertEqual(err, -2, out)
        self.assertIn("持续输出不止", out)
        self.assertIn("有限次数", out)
        self.assertNotIn("疑似等待输入", out)

    def test_streaming_ping_like_classified_as_streaming(self):
        out, err = self.shell.send("ping -n 10 127.0.0.1", timeout=2.5)
        self.assertEqual(err, -2, out)
        self.assertIn("持续输出不止", out)

    def test_history_prompt_text_does_not_misclassify_streaming_timeout(self):
        """历史输出里的 Password: 不能把持续刷屏的超时误判成“疑似等待输入”。"""
        code = (
            "import time\nprint('Password:', flush=True)\n"
            "for i in range(500):\n    print('line', i, flush=True)\n    time.sleep(0.01)"
        )
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=1.5)
        self.assertEqual(err, -2, out)
        self.assertIn("持续输出不止", out)
        self.assertNotIn("疑似等待输入", out)

    def test_spinner_with_prompt_input_then_send_input(self):
        """边刷进度边等 stdin：提示符在刷屏中也能识别并提前返回，随后 input 仍能送达并完成。"""
        code = (
            "import sys,time,threading\n"
            "def spin():\n"
            "    while True:\n"
            "        print('*', end='', flush=True); time.sleep(0.25)\n"
            "threading.Thread(target=spin, daemon=True).start()\n"
            "x = input('Enter value: ')\n"
            "print('GOT', x, flush=True)\n"
        )
        t0 = time.time()
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10)
        cost = time.time() - t0
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertLess(cost, 2.5, f"提示符未被及时识别: {cost:.2f}s")
        self.assertIn("等待输入", out)
        t0 = time.time()
        out2, err2 = self.shell.send(input_text="ok", timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertLess(time.time() - t0, 3)
        self.assertIn("GOT ok", out2.replace("*", ""))

    def test_live_callbacks_throttled_for_bursty_output(self):
        """高频刷屏时回调节流合并（不会每个块都推事件），且内容不丢。"""
        seen = []
        t0 = time.time()
        code = "import time\nfor i in range(120):\n    print('tick', i, flush=True)\n    time.sleep(0.01)"
        out, err = self.shell.send(
            f'{PY} -c "{code}"', timeout=10,
            on_output=lambda c: seen.append((time.time() - t0, c)),
        )
        self.assertEqual(err, 0, out)
        joined = "".join(c for _, c in seen)
        self.assertIn("tick 0", joined)
        self.assertIn("tick 119", joined)
        # 约 1.2s 的输出原始块数远多于 20；节流后应明显更少
        self.assertLessEqual(len(seen), 20, f"回调未节流: {len(seen)} 次")

    def test_heavy_output_bounded_preview_and_tail_kept(self):
        """大量输出：捕获缓冲有上限、预览到上限后提示省略、最终仍保留尾部内容。"""
        seen = []
        code = (
            "line = 'x' * 1000\n"
            "for i in range(8000):\n"
            "    print(line, flush=True)\n"
            "print('TAIL_MARKER_42', flush=True)"
        )
        t0 = time.time()
        out, err = self.shell.send(
            f'{PY} -c "{code}"', timeout=30, on_output=lambda c: seen.append(c)
        )
        cost = time.time() - t0
        self.assertEqual(err, 0, out[-200:])
        self.assertLess(cost, 20, f"大量输出处理过慢: {cost:.2f}s")
        joined = "".join(seen)
        self.assertLessEqual(len(joined), 200_000 + 500, f"实时预览未封顶: {len(joined)}")
        self.assertIn("省略", joined)
        self.assertIn("TAIL_MARKER_42", out)

    def test_stall_snapshot_returns_without_killing_then_resume(self):
        """静默停顿快照：shell 自己判断“太久没输出”提前返回当前画面；进程保留，续步后正常完成。"""
        code = "import time; print('begin', flush=True); time.sleep(1.8); print('end')"
        t0 = time.time()
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.7)
        cost = time.time() - t0
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertLess(cost, 2.5, f"停顿快照未及时返回: {cost:.2f}s")
        self.assertIn("疑似未终结", out)
        self.assertIn("begin", out)
        self.assertNotIn("end", out)
        # 续步（不喂输入，只等）→ 正常结束
        out2, err2 = self.shell.send(timeout=10, stall_seconds=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("end", out2)

    def test_continuous_output_snapshot_and_resume(self):
        """持续输出型命令（一直有新输出、不会静默）：运行到约 3×窗口仍未结束时也返回画面快照，进程保留。"""
        code = (
            "import time\n"
            "for i in range(8):\n"
            "    print('tick', i, flush=True)\n"
            "    time.sleep(0.5)\n"
            "print('finished')\n"
        )
        cmd = f'{PY} -c "{code}"'
        t0 = time.time()
        out, err = self.shell.send(cmd, timeout=15, stall_seconds=1)
        cost = time.time() - t0
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertLess(cost, 5.5, f"持续输出快照未及时返回: {cost:.2f}s")
        self.assertIn("疑似未终结", out)
        self.assertIn("持续运行", out)
        self.assertIn("tick 0", out)
        self.assertNotIn("finished", out)
        # 续等（窗口 10 秒）→ 正常结束
        out2, err2 = self.shell.send(timeout=15, stall_seconds=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("finished", out2)

    def test_unrecognized_prompt_stall_then_input_works(self):
        """提示符没被识别出来也能工作：停顿快照暴露输出 → LLM 直接 input，进程仍能收到输入。"""
        code = "print('请输入编号', flush=True); x = input(); print('GOT', x)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.7)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("疑似未终结", out)
        self.assertIn("请输入编号", out)
        out2, err2 = self.shell.send(input_text="42", timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("GOT 42", out2)

    def test_stall_seconds_zero_disables_early_return(self):
        code = "import time; time.sleep(1.1); print('ok')"
        t0 = time.time()
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0)
        self.assertEqual(err, 0, out)
        self.assertIn("ok", out)
        self.assertGreaterEqual(time.time() - t0, 1.0)

    def test_multi_step_interactive_and_abandon_by_new_command(self):
        code = "a = input('A:'); print('a=', a); b = input('B:'); print('b=', b)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("A:", out)
        out, err = self.shell.send(input_text="first", timeout=10)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("a= first", out.replace("\r", ""))
        self.assertIn("B:", out)
        out, err = self.shell.send(input_text="second", timeout=10)
        self.assertEqual(err, 0, out)
        self.assertIn("b= second", out.replace("\r", ""))
        # 再开一个等待中的进程，然后用新命令放弃它
        out, err = self.shell.send(f'{PY} -c "input(\'Q:\')"', timeout=10)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        t0 = time.time()
        out, err = self.shell.send("echo recovered", timeout=10)
        self.assertEqual(err, 0, out)
        self.assertLess(time.time() - t0, 3)
        self.assertTrue(out.startswith("[上一状态提示]"), out[:120])
        self.assertIn("上一命令未终结挂起状态时接收的", out)
        self.assertIn("疑似等待输入", out)
        self.assertIn("recovered", out)

    def test_lost_state_notice_on_new_command_and_expired_pending(self):
        """外部丢失提前返回状态：内部仍保留挂起状态，新命令返回携带 [上一状态提示]；
        过期被清理时也会在后续返回中说明。"""
        code = "import time; print('RUN1', flush=True); time.sleep(5)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.6)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("疑似未终结", out)
        out2, err2 = self.shell.send("echo after-stall", timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertTrue(out2.startswith("[上一状态提示]"), out2[:120])
        self.assertIn("上一命令未终结挂起状态时接收的", out2)
        self.assertIn("疑似长时间无新输出", out2)
        self.assertIn("after-stall", out2)
        # 交互等待挂起 -> 人为令其过期 -> 新命令返回仍说明旧状态已被清理
        out, err = self.shell.send(f'{PY} -c "x = input(\'Enter: \'); print(x)"', timeout=10)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIsNotNone(self.shell._pending)
        self.shell._pending.created -= 99999
        out3, err3 = self.shell.send("echo after-expire", timeout=10)
        self.assertEqual(err3, 0, out3)
        self.assertTrue(out3.startswith("[上一状态提示]"), out3[:120])
        self.assertIn("超过保留时限", out3)
        self.assertIn("after-expire", out3)

    def test_silent_stdin_reader_observed_then_close_stdin(self):
        """无提示符的静默 stdin 读取：停顿快照看到状态后 close_stdin 发 EOF，避免一直挂到超时。"""
        code = "import sys; print('READ:', repr(sys.stdin.read()))"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.7)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("疑似未终结", out)
        self.assertIn("暂无输出", out)
        out2, err2 = self.shell.send(close_stdin=True, timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("READ: ''", out2)

    def test_chain_and_script_channel_interactive_resume(self):
        """&& 分段里后段交互、以及脚本通道（set + 交互）都能挂起再继续并保持状态。"""
        out, err = self.shell.send(
            f'{_cd_cmd(self.tmp)} && {PY} -c "input(\'K:\'); print(\'chain-done\')"',
            timeout=10,
        )
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        out, err = self.shell.send(input_text="go", timeout=10)
        self.assertEqual(err, 0, out)
        self.assertIn("chain-done", out)

        code = (
            "set MYAGENT_WAIT=77\n"
            f'{PY} -c "import os; print(\'ENV\', os.environ.get(\'MYAGENT_WAIT\')); '
            "input('S:'); print('SCRIPT-END')\""
        )
        out, err = self.shell.send(code, timeout=10)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("ENV 77", out)
        out, err = self.shell.send(input_text="done", timeout=10)
        self.assertEqual(err, 0, out)
        self.assertIn("SCRIPT-END", out)
        out, err = self.shell.send("echo %MYAGENT_WAIT%")
        self.assertEqual(err, 0, out)
        self.assertIn("77", out)

    def test_signal_int_terminates_pending(self):
        """挂起进程可用 signal=INT 控制（替代 Ctrl+C），并返回观察到的结果。"""
        code = "import time; print('SIG_RUN', flush=True); time.sleep(30)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.5)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        self.assertIn("SIG_RUN", out)
        t0 = time.time()
        out2, err2 = self.shell.send(signal_name="INT", timeout=10, stall_seconds=1)
        self.assertEqual(err2, 0, out2)
        self.assertIn("[已向挂起进程发送信号 INT]", out2)
        self.assertLess(time.time() - t0, 5)
        self.assertIsNone(self.shell._pending)

    def test_signal_kill_terminates_pending(self):
        code = "import time; print('KILL_RUN', flush=True); time.sleep(30)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.5)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        out2, err2 = self.shell.send(signal_name="KILL", timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("[已向挂起进程发送信号 KILL]", out2)
        self.assertIsNone(self.shell._pending)

    def test_signal_and_invalid_signal_without_pending(self):
        out, err = self.shell.send(signal_name="INT")
        self.assertLess(err, 0)
        self.assertIn("没有挂起", out)
        out, err = self.shell.send(signal_name="NOPE")
        self.assertLess(err, 0)
        self.assertIn("不支持的 signal", out)

    @unittest.skipUnless(IS_WINDOWS, "Windows 不支持 TSTP/CONT，报错且保留挂起进程")
    def test_unsupported_signal_keeps_pending(self):
        code = "import time; print('KEEP_RUN', flush=True); time.sleep(30)"
        out, err = self.shell.send(f'{PY} -c "{code}"', timeout=10, stall_seconds=0.5)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        out2, err2 = self.shell.send(signal_name="TSTP", timeout=10)
        self.assertLess(err2, 0)
        self.assertIn("Windows 不支持信号 TSTP", out2)
        self.assertIsNotNone(self.shell._pending)
        # 新命令放弃旧进程，避免残留
        out3, err3 = self.shell.send("echo keep-done", timeout=10)
        self.assertEqual(err3, 0, out3)
        self.assertIn("keep-done", out3)

    @unittest.skipIf(IS_WINDOWS, "POSIX 渐进终止：先 SIGTERM 给进程收尾机会，再 SIGKILL")
    def test_graceful_termination_sigterm_before_kill(self):
        marker = os.path.join(self.tmp, "graceful_marker.txt")
        code = (
            "import signal,time,sys\n"
            f"marker = {marker!r}\n"
            "def _h(s, f):\n"
            "    open(marker, 'w').write('term')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, _h)\n"
            "print('READY', flush=True)\n"
            "time.sleep(30)\n"
        )
        cmd = f'{PY} -c "{code}"'
        out, err = self.shell.send(cmd, timeout=10, stall_seconds=0.6)
        self.assertEqual(err, ERR_WAIT_INPUT, out)
        out2, err2 = self.shell.send("echo after-grace", timeout=10)
        self.assertEqual(err2, 0, out2)
        self.assertIn("after-grace", out2)
        self.assertTrue(os.path.exists(marker), "进程没有收到 SIGTERM 做优雅收尾")

    def test_powershell_chinese_output(self):
        if not shutil.which("powershell"):
            self.skipTest("powershell not available")
        out, err = self.shell.send(
            "powershell -NoProfile -Command \"Write-Output '한국어 확인'\""
        )
        self.assertEqual(err, 0, out)
        self.assertIn("한국어 확인", out)


@unittest.skipUnless(IS_WINDOWS, "Windows CMD 专属用例")
class ShellSkillContractTest(unittest.TestCase):
    def setUp(self):
        from app.agent.api.skill_manager.shell.shell_instr import ShellSkill

        self.ShellSkill = ShellSkill
        self.skill = ShellSkill()
        self.skill.init()
        self.tmp = tempfile.mkdtemp(prefix="shell_skill_test_")

    def tearDown(self):
        try:
            self.skill.drop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_schema_has_interactive_and_stall_properties(self):
        schema = self.skill.get_tool_description()
        props = schema["function"]["parameters"]["properties"]
        for key in ("command", "input", "close_stdin", "signal", "timeout", "stall_seconds"):
            self.assertIn(key, props)
        self.assertEqual(props["timeout"]["type"], "integer")
        self.assertEqual(props["stall_seconds"]["type"], "integer")
        self.assertEqual(props["close_stdin"]["type"], "boolean")
        self.assertEqual(props["signal"]["type"], "string")
        self.assertEqual(schema["function"]["parameters"]["required"], [])

    def test_execute_success_and_session_isolation(self):
        r = self.skill.execute(command='cd /d "' + self.tmp + '"', session_id="s1")
        self.assertTrue(r["success"], r)
        r2 = self.skill.execute(
            command=f'{PY} -c "import os; print(os.getcwd())"', session_id="s1"
        )
        self.assertTrue(r2["success"], r2)
        self.assertIn(os.path.normpath(self.tmp).rstrip("\\"), r2["data"])
        # 另一个会话不受影响
        r3 = self.skill.execute(command="cd", session_id="s2")
        self.assertTrue(r3["success"], r3)
        self.assertNotIn(os.path.normpath(self.tmp), r3["data"])

    def test_execute_timeout_param(self):
        t0 = time.time()
        r = self.skill.execute(
            command=f'{PY} -c "import time; print(\'started\', flush=True); time.sleep(20)"',
            session_id="s1",
            timeout=1,
        )
        cost = time.time() - t0
        self.assertFalse(r["success"])
        self.assertIn("超时", r["error_message"])
        self.assertLess(cost, 10)

    def test_empty_command_rejected(self):
        r = self.skill.execute(command="   ", session_id="s1")
        self.assertFalse(r["success"])

    def test_interactive_wait_then_input_via_skill(self):
        """技能层：等待输入是正常返回（success=True + 说明），后续 input 可继续。"""
        code = "x = input('N:'); print('GOT', x)"
        r = self.skill.execute(command=f'{PY} -c "{code}"', session_id="s1", timeout=10)
        self.assertTrue(r["success"], r)
        self.assertIn("等待输入", r["data"])
        r2 = self.skill.execute(input="xyz", session_id="s1", timeout=10)
        self.assertTrue(r2["success"], r2)
        self.assertIn("GOT xyz", r2["data"])
        # 没有挂起进程时单独传 input 应明确失败
        r3 = self.skill.execute(input="nobody", session_id="s2")
        self.assertFalse(r3["success"])
        self.assertIn("没有挂起", r3["error_message"])

    def test_stall_snapshot_via_skill(self):
        code = "import time; time.sleep(1.5); print('late-ok')"
        r = self.skill.execute(
            command=f'{PY} -c "{code}"',
            session_id="s1",
            timeout=10,
            stall_seconds=1,
        )
        self.assertTrue(r["success"], r)
        self.assertIn("疑似未终结", r["data"])
        r2 = self.skill.execute(session_id="s1", timeout=10, stall_seconds=0)
        self.assertTrue(r2["success"], r2)
        self.assertIn("late-ok", r2["data"])

    def test_progress_callback_forwarded(self):
        """编排层传入的 progress_callback 应收到运行中的增量输出。"""
        seen = []
        code = "import time\nfor i in range(2):\n    print('chunk', i, flush=True)\n    time.sleep(0.3)"
        r = self.skill.execute(
            command=f'{PY} -c "{code}"',
            session_id="s1",
            progress_callback=lambda c: seen.append(c),
        )
        self.assertTrue(r["success"], r)
        self.assertGreaterEqual(len(seen), 2, seen)
        self.assertIn("chunk 0", "".join(seen))
        self.assertIn("chunk 1", "".join(seen))


class ShellSessionManagementTest(unittest.TestCase):
    """技能层会话治理：空闲回收、内部自愈、隔离终端、signal 参数（跨平台）。"""

    def setUp(self):
        from app.agent.api.skill_manager.shell.shell_instr import ShellSkill

        self.ShellSkill = ShellSkill
        self.skill = ShellSkill()
        self.skill.init()

    def tearDown(self):
        try:
            self.skill.drop()
        except Exception:
            pass

    def test_schema_has_signal_property(self):
        props = self.skill.get_tool_description()["function"]["parameters"]["properties"]
        self.assertIn("signal", props)
        self.assertEqual(props["signal"]["type"], "string")

    def test_skill_signal_on_pending(self):
        code = "import time; print('SK_SIG', flush=True); time.sleep(30)"
        r = self.skill.execute(
            command=f'{PY} -c "{code}"', session_id="sig1", stall_seconds=1, timeout=10
        )
        self.assertTrue(r["success"], r)
        self.assertIn("疑似未终结", r["data"])
        r2 = self.skill.execute(session_id="sig1", signal="INT", timeout=10)
        self.assertTrue(r2["success"], r2)
        self.assertIn("已向挂起进程发送信号 INT", r2["data"])

    def test_idle_session_reclaimed(self):
        r = self.skill.execute(command="echo idle-keep", session_id="idleA")
        self.assertTrue(r["success"], r)
        self.assertIn("idleA", self.skill._shells)
        old_shell = self.skill._shells["idleA"]
        # 人为把 TTL 调小并令记录过期，再触发回收
        self.skill._idle_ttl = 60.0
        self.skill._shell_last_used["idleA"] = time.time() - 120
        removed = self.skill.prune_idle_sessions()
        self.assertIn("idleA", removed)
        self.assertNotIn("idleA", self.skill._shells)
        self.assertTrue(old_shell._dropped)
        # 回收后同一 session_id 自动得到新会话，命令可用
        r2 = self.skill.execute(command="echo idle-reborn", session_id="idleA")
        self.assertTrue(r2["success"], r2)
        self.assertIn("idle-reborn", r2["data"])

    def test_dropped_shell_self_heals_without_restart(self):
        r1 = self.skill.execute(command="echo heal-one", session_id="healA")
        self.assertTrue(r1["success"], r1)
        old = self.skill._shells["healA"]
        old.drop()
        # 1) 通过技能再次调用同一 session：内部自动换新实例，LLM 无感
        r2 = self.skill.execute(command="echo heal-two", session_id="healA")
        self.assertTrue(r2["success"], r2)
        self.assertIn("heal-two", r2["data"])
        self.assertIsNot(self.skill._shells["healA"], old)
        # 2) 直接对已 drop 的实例再次 send：内部自愈恢复可用
        out, err = old.send("echo heal-three")
        self.assertEqual(err, 0, out)
        self.assertIn("heal-three", out)

    def test_isolated_terminal_separate_state_and_cleanup(self):
        os.environ["MYAGENT_ISO_PROBE"] = "host-secret"
        iso = None
        root = None
        try:
            iso = self.skill.new_isolated_terminal()
            root = iso._iso_root
            self.assertTrue(iso.isolated)
            self.assertTrue(os.path.isdir(root))
            self.assertEqual(
                os.path.normcase(os.path.normpath(iso.cwd)),
                os.path.normcase(os.path.normpath(root)),
            )
            # 主会话可看到宿主环境变量；隔离终端不继承
            r = self.skill.execute(
                command=f'{PY} -c "import os; print(\'MAINENV\', os.environ.get(\'MYAGENT_ISO_PROBE\'))"',
                session_id="isoMain",
            )
            self.assertIn("MAINENV host-secret", r["data"])
            out, err = iso.send(
                f'{PY} -c "import os; print(\'ISOENV\', os.environ.get(\'MYAGENT_ISO_PROBE\'))"'
            )
            self.assertEqual(err, 0, out)
            self.assertIn("ISOENV None", out)
            # 主会话 cd 不影响隔离终端的 cwd
            self.skill.execute(command=_cd_cmd(tempfile.gettempdir()), session_id="isoMain")
            self.assertNotEqual(
                os.path.normcase(os.path.normpath(self.skill._shells["isoMain"].cwd)),
                os.path.normcase(os.path.normpath(iso.cwd)),
            )
        finally:
            os.environ.pop("MYAGENT_ISO_PROBE", None)
            if iso is not None:
                self.skill.drop_isolated_terminal(iso)
        self.assertFalse(os.path.exists(root))


if __name__ == "__main__":
    unittest.main(verbosity=2)
