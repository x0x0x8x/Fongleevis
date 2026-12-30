# -*- coding: utf-8 -*-
"""ConfigGuard 单测：路径/模型校验、状态机自动重扫、路由与 CLI 阻断。"""
import asyncio
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from app.agent.api import agent_config, config_guard
from app.agent.api.config_guard import ConfigGuardState, ConfigIssue, scan_config


def _base_config(tmpdir: str) -> dict:
    return {
        "ai_router": {
            "models": {
                "m1": {"base_url": "https://api.example.com/v1/chat", "auth": "k1"},
            },
            "auth": {"k1": "sk-real-token"},
            "logging": {"persist_path": tmpdir},
        },
        "agent": {
            "defaults": {"model": "m1"},
            "logging": {"goal_orchestrator_log_path": tmpdir},
            "root": {
                "default_root_dir": tmpdir,
                "default_workspace_dir": tmpdir,
            },
            "memory": {"model_cache_dir": tmpdir},
            "safety": {"readonly_path": tmpdir},
        },
    }


class TestScanConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cg_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ok_config_no_issues(self):
        issues = scan_config(_base_config(self.tmp), is_windows=True)
        self.assertEqual(issues, [], [i.to_dict() for i in issues])

    def test_windows_missing_drive_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["logging"]["persist_path"] = "Z:\\no_such_drive_xyz\\log"
        issues = scan_config(cfg, is_windows=True)
        errs = [i for i in issues if i.severity == "error"]
        self.assertEqual(len(errs), 1, [i.to_dict() for i in issues])
        self.assertEqual(errs[0].key, "ai_router.logging.persist_path")
        self.assertEqual(errs[0].code, "path_drive_missing")
        self.assertIn("Z:", errs[0].message)

    def test_linux_windows_path_is_warning_only(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["logging"]["persist_path"] = "Z:\\no_such_drive_xyz\\log"
        issues = scan_config(cfg, is_windows=False)
        errors = [i for i in issues if i.severity == "error"]
        warns = [i for i in issues if i.severity == "warning"]
        self.assertEqual(errors, [], [i.to_dict() for i in issues])
        self.assertTrue(any(i.key == "ai_router.logging.persist_path" and i.code == "foreign_windows_path"
                            for i in warns), [i.to_dict() for i in issues])
        self.assertTrue(all(i.code == "foreign_windows_path" for i in warns))

    def test_unknown_key_windows_path_is_scanned_generically(self):
        cfg = _base_config(self.tmp)
        cfg["other_module"] = {"extra_dir": "Z:\\somewhere"}
        issues = scan_config(cfg, is_windows=True)
        errs = [i for i in issues if i.severity == "error"]
        self.assertTrue(any(i.key == "other_module.extra_dir" and i.code == "path_drive_missing" for i in errs),
                        [i.to_dict() for i in issues])

    def test_shell_command_string_not_flagged(self):
        cfg = _base_config(self.tmp)
        cfg["agent"]["shell"] = {"default_work_dir_main": "cd c:\\", "default_work_dir_test": "cd d:\\"}
        issues = scan_config(cfg, is_windows=True)
        self.assertEqual(issues, [], [i.to_dict() for i in issues])

    def test_existing_dir_missing_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["agent"]["safety"]["readonly_path"] = os.path.join(self.tmp, "not_exists_dir")
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.key == "agent.safety.readonly_path" and i.code == "path_missing"
                            for i in issues), [i.to_dict() for i in issues])

    def test_path_pointing_to_file_is_error(self):
        f = os.path.join(self.tmp, "a_file.txt")
        with open(f, "w", encoding="utf-8") as fp:
            fp.write("x")
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["logging"]["persist_path"] = f
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.key == "ai_router.logging.persist_path" and i.code == "path_not_dir"
                            for i in issues), [i.to_dict() for i in issues])

    def test_relative_dir_config_accepted(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["logging"]["persist_path"] = "./logs_cg_relative"
        issues = scan_config(cfg, is_windows=True)
        self.assertEqual([i for i in issues if i.severity == "error"], [], [i.to_dict() for i in issues])

    def test_empty_paths_use_default_no_error(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["logging"]["persist_path"] = ""
        cfg["agent"]["memory"]["model_cache_dir"] = ""
        issues = scan_config(cfg, is_windows=True)
        self.assertEqual(issues, [], [i.to_dict() for i in issues])

    def test_unknown_default_model_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["agent"]["defaults"]["model"] = "nope"
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.code == "default_model_unknown" for i in issues), [i.to_dict() for i in issues])

    def test_models_missing_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["models"] = {}
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.code == "models_missing" for i in issues), [i.to_dict() for i in issues])

    def test_placeholder_auth_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["auth"]["k1"] = "YOUR_API_KEY"
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.code == "model_auth_invalid" for i in issues), [i.to_dict() for i in issues])

    def test_missing_auth_ref_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["auth"] = {}
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.code == "model_auth_invalid" for i in issues), [i.to_dict() for i in issues])

    def test_invalid_base_url_is_error(self):
        cfg = _base_config(self.tmp)
        cfg["ai_router"]["models"]["m1"]["base_url"] = "ftp://x"
        issues = scan_config(cfg, is_windows=True)
        self.assertTrue(any(i.code == "model_base_url_invalid" for i in issues), [i.to_dict() for i in issues])

    def test_empty_config_is_error(self):
        issues = scan_config({}, is_windows=True)
        self.assertEqual(issues[0].code, "config_empty")


class TestGuardStateMachine(unittest.TestCase):
    """scan_now / get_state 按 config.json mtime 自动重扫与恢复。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cg_state_")
        self.cfg_path = os.path.join(self.tmp, "config.json")

        self._saved = {
            "abs_path": agent_config._CONFIG_FILE_ABSOLUTE_PATH,
            "cfg_path": agent_config._CONFIG_FILE_PATH,
            "full": agent_config._FULL_CONFIG,
            "state": config_guard._state,
            "sig": config_guard._printed_signature,
        }
        # 隔离到临时配置文件
        agent_config._CONFIG_FILE_ABSOLUTE_PATH = self.cfg_path
        config_guard._state = None
        config_guard._printed_signature = None

    def tearDown(self):
        agent_config._CONFIG_FILE_ABSOLUTE_PATH = self._saved["abs_path"]
        agent_config._CONFIG_FILE_PATH = self._saved["cfg_path"]
        agent_config._FULL_CONFIG = self._saved["full"]
        config_guard._state = self._saved["state"]
        config_guard._printed_signature = self._saved["sig"]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_cfg(self, cfg: dict):
        with open(self.cfg_path, "w", encoding="utf-8") as fp:
            json.dump(cfg, fp, ensure_ascii=False)

    def test_mtime_refresh_blocks_then_recovers(self):
        bad = _base_config(self.tmp)
        # 用平台无关的占位符鉴权错误触发阻断（Windows 盘符路径在 Linux 下按设计仅告警不阻断）
        bad["ai_router"]["auth"]["k1"] = "YOUR_PLACEHOLDER"
        self._write_cfg(bad)
        agent_config._FULL_CONFIG = bad

        with mock.patch("builtins.print"):
            st = config_guard.scan_now()
        self.assertTrue(st.blocked, st.snapshot())
        self.assertTrue(any(i.code == "model_auth_invalid" for i in st.errors))

        # 外部修好 config.json -> 下一次 get_state 自动 reload + 重扫并解除阻断
        good = _base_config(self.tmp)
        self._write_cfg(good)
        with mock.patch("builtins.print"):
            st2 = config_guard.get_state()
        self.assertFalse(st2.blocked, st2.snapshot())
        self.assertEqual(st2.errors, [])

    def test_content_change_with_identical_mtime_still_reloads(self):
        # 回归：Linux ext4 coarse clock 下同一 jiffy 内两次写入 st_mtime_ns 相同，也必须重扫
        bad = _base_config(self.tmp)
        bad["ai_router"]["auth"]["k1"] = "YOUR_PLACEHOLDER"
        self._write_cfg(bad)
        agent_config._FULL_CONFIG = bad
        with mock.patch("builtins.print"):
            st = config_guard.scan_now()
        self.assertTrue(st.blocked)
        fixed_mtime = os.stat(self.cfg_path).st_mtime_ns

        good = _base_config(self.tmp)
        self._write_cfg(good)
        os.utime(self.cfg_path, ns=(fixed_mtime, fixed_mtime))
        self.assertEqual(os.stat(self.cfg_path).st_mtime_ns, fixed_mtime)

        with mock.patch("builtins.print"):
            st2 = config_guard.get_state()
        self.assertFalse(st2.blocked, st2.snapshot())
        self.assertEqual(st2.errors, [])

    def test_broken_json_reload_blocks(self):
        good = _base_config(self.tmp)
        self._write_cfg(good)
        agent_config._FULL_CONFIG = good
        with mock.patch("builtins.print"):
            st = config_guard.scan_now()
        self.assertFalse(st.blocked)

        # 破坏 JSON -> mtime 变化 -> reload 失败 -> 阻断并给出 reload_failed
        with open(self.cfg_path, "w", encoding="utf-8") as fp:
            fp.write("{ not valid json")
        # 显式推进 mtime，避免同时间片写入导致 mtime 未变而不触发重扫
        future = os.stat(self.cfg_path).st_mtime + 10
        os.utime(self.cfg_path, (future, future))
        with mock.patch("builtins.print"):
            st2 = config_guard.get_state()
        self.assertTrue(st2.blocked)
        self.assertTrue(any(i.code == "config_reload_failed" for i in st2.errors), st2.snapshot())


class TestRouteAndCliGuard(unittest.TestCase):
    def _blocked_state(self):
        st = ConfigGuardState(
            issues=[ConfigIssue("ai_router.logging.persist_path", "H:\\x", "path_drive_missing",
                                "error", "盘符 H:\\ 不存在", "换个目录")],
            scanned_at="2026-01-01 00:00:00",
            config_path="config.json",
        )
        return st

    def test_config_guard_block_helper(self):
        from app.agent import routes
        with mock.patch.object(routes.config_guard, "get_state", return_value=self._blocked_state()):
            resp = routes._config_guard_block()
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 503)
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["code"], "config_env_mismatch")
        self.assertTrue(body["config_guard"]["blocked"])
        self.assertEqual(body["config_guard"]["issues"][0]["code"], "path_drive_missing")
        # 阻断消息必须带具体配置键、原因与修正建议，不能只给笼统提示
        self.assertIn("ai_router.logging.persist_path", body["detail"])
        self.assertIn("盘符 H:\\ 不存在", body["detail"])
        self.assertIn("换个目录", body["detail"])

    def test_route_returns_503_when_blocked(self):
        from app.agent import routes
        with mock.patch.object(routes.config_guard, "get_state", return_value=self._blocked_state()):
            resp = asyncio.run(routes.list_sessions(True))
            self.assertEqual(resp.status_code, 503)
            resp_chat = asyncio.run(routes.chat(routes.ChatRequest(message="hi", session_id="s1")))
            self.assertEqual(resp_chat.status_code, 503)
            body = json.loads(resp_chat.body.decode("utf-8"))
            self.assertEqual(body["code"], "config_env_mismatch")

    def test_unblocked_helper_returns_none(self):
        from app.agent import routes
        ok_state = ConfigGuardState(issues=[], scanned_at="2026-01-01 00:00:00")
        with mock.patch.object(routes.config_guard, "get_state", return_value=ok_state):
            self.assertIsNone(routes._config_guard_block())

    def test_cli_refuses_when_blocked(self):
        from app.agent import cli
        with mock.patch.object(config_guard, "get_state", return_value=self._blocked_state()):
            with mock.patch("builtins.print"):
                rc = cli.run_cli(["--list"])
        self.assertEqual(rc, 2)

    def test_guard_exception_does_not_lock_service(self):
        from app.agent import routes
        with mock.patch.object(routes.config_guard, "get_state", side_effect=RuntimeError("boom")):
            with mock.patch("builtins.print"):
                self.assertIsNone(routes._config_guard_block())


if __name__ == "__main__":
    unittest.main(verbosity=2)
