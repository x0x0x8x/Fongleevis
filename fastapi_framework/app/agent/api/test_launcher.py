# -*- coding: utf-8 -*-
"""根目录 launcher.py 开箱即用逻辑单测（不实际联网、不启动真实服务）。"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_launcher():
    spec = importlib.util.spec_from_file_location("_repo_root_launcher", REPO_ROOT / "launcher.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestLauncherBootstrap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launcher = _load_launcher()

    def setUp(self):
        self.tmpdir_ctx = tempfile.TemporaryDirectory(prefix="launcher_test_")
        self.root = Path(self.tmpdir_ctx.name)
        fw = self.root / "fastapi_framework"
        fw.mkdir()
        (fw / ".env.example").write_text(
            "SFA_SECRET_KEY=replace-with-strong-random-secret\nSFA_DEBUG=0\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmpdir_ctx.cleanup()

    def test_env_created_with_random_secret(self):
        env_file = self.launcher.ensure_framework_env(self.root)
        text = env_file.read_text(encoding="utf-8")
        self.assertIn("SFA_SECRET_KEY=", text)
        self.assertNotIn("replace-with-strong-random-secret", text)
        # 可被框架配置加载并校验通过
        lines = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
        self.assertGreaterEqual(len(lines["SFA_SECRET_KEY"]), 32)

    def test_existing_valid_secret_preserved_and_placeholder_replaced(self):
        env_file = self.root / "fastapi_framework" / ".env"
        env_file.write_text("SFA_SECRET_KEY=my-existing-secret-value\n", encoding="utf-8")
        with mock.patch("builtins.print"):
            self.launcher.ensure_framework_env(self.root)
        self.assertIn("SFA_SECRET_KEY=my-existing-secret-value", env_file.read_text(encoding="utf-8"))

        env_file.write_text("SFA_SECRET_KEY=replace-with-strong-random-secret\n", encoding="utf-8")
        with mock.patch("builtins.print"):
            self.launcher.ensure_framework_env(self.root)
        self.assertNotIn("replace-with-strong-random-secret", env_file.read_text(encoding="utf-8"))

    def test_install_dependencies_skips_when_hash_unchanged_and_fails_fast(self):
        req = self.root / "requirements_windows.txt"
        req.write_text("fastapi>=0.115\n", encoding="utf-8")
        venv_dir = self.root / ".venv"
        py_exe = venv_dir / "Scripts" / "python.exe"
        py_exe.parent.mkdir(parents=True)
        py_exe.touch()

        fake_ok = mock.Mock(returncode=0)
        with mock.patch.object(self.launcher.subprocess, "run", return_value=fake_ok) as run_mock:
            with mock.patch.object(self.launcher.sys, "platform", "win32"):
                self.assertTrue(self.launcher.install_dependencies(py_exe, self.root))
                self.assertEqual(run_mock.call_count, 1)
                # 第二次同哈希 -> 不再调用 pip
                self.assertTrue(self.launcher.install_dependencies(py_exe, self.root))
                self.assertEqual(run_mock.call_count, 1)

        # pip 失败 -> 返回 False，不写 marker，且不再启动服务
        (venv_dir / ".deps_fingerprint").unlink(missing_ok=True)
        fake_fail = mock.Mock(returncode=1)
        with mock.patch.object(self.launcher.subprocess, "run", return_value=fake_fail) as run_mock:
            with mock.patch.object(self.launcher.sys, "platform", "win32"):
                self.assertFalse(self.launcher.install_dependencies(py_exe, self.root))
                self.assertEqual(run_mock.call_count, 1)
        self.assertFalse((venv_dir / ".deps_fingerprint").exists())

    def test_main_stops_when_dependencies_fail(self):
        with mock.patch.object(self.launcher, "check_venv_support", return_value=True), \
             mock.patch.object(self.launcher, "create_venv", return_value=True), \
             mock.patch.object(self.launcher, "get_venv_paths", return_value=(self.root / ".venv", Path("/fake/python"))), \
             mock.patch.object(Path, "exists", return_value=True), \
             mock.patch.object(self.launcher, "install_dependencies", return_value=False), \
             mock.patch.object(self.launcher.subprocess, "run") as run_mock:
            rc = self.launcher.main()
        self.assertEqual(rc, 1)
        run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
