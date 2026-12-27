# -*- coding: utf-8 -*-
"""runtime_paths 冻结/源码路径基准与外置技能命名空间单测（离线、不联网）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.agent.api import runtime_paths

_REPO_ROOT = Path(__file__).resolve().parents[4]


class RuntimePathsTest(unittest.TestCase):
    def test_non_frozen_returns_none_even_with_env(self):
        with mock.patch.dict(os.environ, {runtime_paths.ENV_RUNTIME_DATA_DIR: "D:/should_be_ignored"}):
            self.assertIsNone(runtime_paths.data_dir())

    def test_frozen_default_and_override(self):
        fake_bin = Path(tempfile.gettempdir()).resolve() / "fh_fake_bin"
        fake_exe = fake_bin / ("FongleevisHarness.exe" if os.name == "nt" else "FongleevisHarness")
        with mock.patch.object(sys, "frozen", True, create=True), \
             mock.patch.object(sys, "executable", str(fake_exe)), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(runtime_paths.ENV_RUNTIME_DATA_DIR, None)
            d = runtime_paths.data_dir()
            self.assertIsNotNone(d)
            self.assertEqual(d.parent, fake_bin)
            self.assertEqual(d.name, "data")

            custom = "/tmp/fh_custom_data"
            with mock.patch.dict(os.environ, {runtime_paths.ENV_RUNTIME_DATA_DIR: custom}):
                self.assertEqual(str(runtime_paths.data_dir()), str(Path(custom).resolve()))


class FrozenConfigSubprocessTest(unittest.TestCase):
    """在独立子进程中模拟 sys.frozen=True 后首次 import 模块，避免污染当前进程配置单例。"""

    def test_agent_config_and_memory_paths_relocate_under_data(self):
        code = r'''
import json, sys, tempfile
from pathlib import Path
d = Path(sys.argv[1]).resolve()
sys.frozen = True
sys.executable = str(d / "FongleevisHarness")
sys._MEIPASS = str(d / "_internal")
import app.agent.api.agent_config as ac
import app.agent.api.memory_manager_src.ai_memory as am
print("RESULT_JSON=" + json.dumps({
    "cfg": ac._CONFIG_FILE_ABSOLUTE_PATH,
    "root": ac.PROJECT_ROOT,
    "db": am.DEFAULT_AI_DB_PATH,
}))
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(_REPO_ROOT / "fastapi_framework")
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            r = subprocess.run(
                [sys.executable, "-X", "utf-8", "-c", code, tmp],
                capture_output=True, text=True, env=env, timeout=60,
            )
            self.assertEqual(r.returncode, 0, f"subprocess failed:\n{r.stderr}\n{r.stdout}")
            line = next(l for l in r.stdout.splitlines() if l.startswith("RESULT_JSON="))
            info = json.loads(line[len("RESULT_JSON="):])
            expected_data = str(Path(tmp).resolve() / "data")
            self.assertEqual(os.path.abspath(info["cfg"]), os.path.join(expected_data, "config.json"))
            self.assertEqual(os.path.abspath(info["root"]), expected_data)
            self.assertEqual(os.path.abspath(info["db"]), os.path.join(expected_data, "ai_memory.db"))


class ExternalSkillsNamespaceTest(unittest.TestCase):
    """外置技能目录不在源码 __init__.py 包链内，仍须支持 from ...agent_config 相对导入。"""

    def test_external_skills_env_uses_package_namespace_and_loads(self):
        from app.agent.api.skill_manager.skill_main import SkillManager

        tmp = tempfile.mkdtemp(prefix="fh_ext_skills_")
        try:
            sk_root = Path(tmp) / "skills"
            pkg_dir = sk_root / "rel_skill"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "__init__.py").write_text(
                "from ...agent_config import get_config\n"
                "from app.agent.api.skill_manager.common import BaseSkill\n"
                "class Skill(BaseSkill):\n"
                "    name = 'rel_skill'\n"
                "    def init(self):\n"
                "        pass\n"
                "    def drop(self):\n"
                "        pass\n"
                "    def get_tool_description(self):\n"
                "        return {'type': 'function', 'function': {'name': 'rel_skill', 'description': 't', 'parameters': {'type': 'object', 'properties': {}}}}\n"
                "    def get_tool_info(self):\n"
                "        return 'rel_skill tool info'\n"
                "    def execute(self, **kwargs):\n"
                "        return {'success': True, 'data': callable(get_config)}\n",
                encoding="utf-8",
            )
            (sk_root / "base_skills.json").write_text(
                json.dumps({"rel_skill": {"path": "rel_skill", "enabled": True}}), encoding="utf-8"
            )
            (sk_root / "dynamic_skills.json").write_text("{}", encoding="utf-8")
            (sk_root / "mcp_servers.json").write_text("{}", encoding="utf-8")

            with mock.patch.dict(os.environ, {"MYAGENT_SKILLS_DIR": str(sk_root)}):
                sm = SkillManager()
            names = [s.name for s in sm.base_skills]
            self.assertEqual(names, ["rel_skill"])
            sk = sm.base_skills[0]
            self.assertEqual(getattr(sk, "_module_name", ""), "app.agent.api.skill_manager.rel_skill")
            res = sk.execute()
            ok = res["success"] if isinstance(res, dict) else res.success
            data = res["data"] if isinstance(res, dict) else res.data
            self.assertTrue(ok)
            self.assertTrue(data)
        finally:
            # 清理 sys.modules 中的测试技能模块，避免污染其他测试
            for k in [k for k in sys.modules if k.endswith(".rel_skill") or k == "rel_skill"]:
                sys.modules.pop(k, None)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
