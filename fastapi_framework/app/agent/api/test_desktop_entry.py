# -*- coding: utf-8 -*-
"""desktop_entry 与打包种子准备的单测（仅独立发行版仓库使用）。"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class DesktopEntryBootstrapTest(unittest.TestCase):
    def setUp(self):
        self.de = _load_module("fh_desktop_entry_test", _REPO_ROOT / "desktop_entry.py")
        self.tmp = tempfile.mkdtemp(prefix="fh_boot_test_")
        self.old_cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_init_and_second_run_preserves_user_changes(self):
        data_dir = Path(self.tmp) / "portable" / "data"
        try:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SFA_SECRET_KEY", None)
                self.de.prepare_external_data(data_dir)
                self.assertTrue(os.path.isfile(data_dir / "config.json"))
                self.assertTrue(os.path.isfile(data_dir / "registry.json"))
                self.assertTrue(os.path.isfile(data_dir / "skills" / "base_skills.json"))
                self.assertTrue(os.path.isfile(data_dir / "skills" / "shell" / "__init__.py"))
                self.assertEqual(Path(os.environ[self.de.ENV_SKILLS_DIR]), data_dir / "skills")

                env1 = (data_dir / ".env").read_text(encoding="utf-8")
                secret1 = env1.split("=", 1)[1].strip()
                self.assertEqual(len(secret1), 64, ".env 应生成 32 字节随机 hex 密钥")

                # 用户修改配置、.env、技能目录文件后再次启动
                cfg_obj = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
                cfg_obj["user_custom_marker"] = "keep_me_123"
                (data_dir / "config.json").write_text(json.dumps(cfg_obj), encoding="utf-8")
                (data_dir / ".env").write_text("SFA_SECRET_KEY=my_fixed_custom_secret_123456\n", encoding="utf-8")
                (data_dir / "skills" / "user_note.txt").write_text("user skill file", encoding="utf-8")

                for k in list(os.environ):
                    if k == "SFA_SECRET_KEY" or k in (self.de.ENV_DATA_DIR, self.de.ENV_SKILLS_DIR):
                        os.environ.pop(k, None)
                self.de.prepare_external_data(data_dir)

                cfg2 = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg2.get("user_custom_marker"), "keep_me_123")
                self.assertIn("my_fixed_custom_secret_123456", (data_dir / ".env").read_text(encoding="utf-8"))
                self.assertEqual(os.environ.get("SFA_SECRET_KEY"), "my_fixed_custom_secret_123456")
                self.assertTrue((data_dir / "skills" / "user_note.txt").exists())
        finally:
            os.chdir(self.old_cwd)


class BuildSeedStagingTest(unittest.TestCase):
    def test_seed_contains_config_registry_and_clean_skills(self):
        br = _load_module("fh_build_release_test", _REPO_ROOT / "packaging" / "build_release.py")
        tmp = tempfile.mkdtemp(prefix="fh_seed_test_")
        try:
            seed = br.prepare_seed_dir(Path(tmp))
            self.assertTrue((seed / "config.json").is_file())
            self.assertTrue((seed / "registry.json").is_file())
            self.assertTrue((seed / "skills" / "base_skills.json").is_file())
            self.assertTrue((seed / "skills" / "shell" / "__init__.py").is_file())
            self.assertTrue((seed / "skills" / "fileio" / "__init__.py").is_file())
            leaked = list((seed / "skills").rglob("test_*.py")) + list((seed / "skills").rglob("__pycache__"))
            self.assertEqual(leaked, [])
            # 种子 config 使用相对路径，外置到 data 后自然落在 data 下
            cfg = json.loads((seed / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["ai_router"]["logging"]["persist_path"], "./log")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
