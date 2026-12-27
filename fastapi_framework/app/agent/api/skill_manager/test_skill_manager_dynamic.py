"""动态技能在线插拔（注册/注销持久化 + 模块物理清理 + 在途保护 + 路由映射）单元测试。

运行方式（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.skill_manager.test_skill_manager_dynamic -v
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from app.agent.api.skill_manager.skill_main import SkillManager, SkillManagerError

_SKILL_TEMPLATE = '''import time


class Skill:
    name = "__NAME__"

    def init(self):
        self.inited = True

    def execute(self, **kwargs):
        if __SLEEP__:
            time.sleep(__SLEEP__)
        return {"success": True, "error_message": None, "data": "ok:__NAME__:" + str(kwargs)}

    def drop(self):
        pass

    def get_tool_description(self):
        return {
            "type": "function",
            "function": {
                "name": "__TOOL__",
                "description": "tool __NAME__",
                "parameters": {"type": "object", "properties": {}},
            },
        }

    def get_tool_info(self):
        return "info __NAME__"
'''


def _make_skill_dir(root: Path, name: str, tool_name: str = None, sleep: float = 0.0) -> Path:
    skill_dir = root / f"skill_{name}"
    skill_dir.mkdir(parents=True, exist_ok=True)
    code = (
        _SKILL_TEMPLATE
        .replace("__NAME__", name)
        .replace("__TOOL__", tool_name or f"{name}_tool")
        .replace("__SLEEP__", repr(sleep))
    )
    (skill_dir / "__init__.py").write_text(code, encoding="utf-8")
    return skill_dir


class SkillManagerDynamicTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        base_dir = _make_skill_dir(self.root, "basek", tool_name="base_tool")
        self.dyn_a_dir = _make_skill_dir(self.root, "dyn_a")
        self.dyn_b_dir = _make_skill_dir(self.root, "dyn_b")

        (self.root / "base_skills.json").write_text(
            json.dumps({"basek": {"path": str(base_dir), "enabled": True}}),
            encoding="utf-8",
        )
        (self.root / "dynamic_skills.json").write_text(
            json.dumps({
                "dyn_a": {"path": str(self.dyn_a_dir), "enabled": True},
                "dyn_b": {"path": str(self.dyn_b_dir), "enabled": False},
            }),
            encoding="utf-8",
        )
        self.sm = SkillManager(config_dir=self.root)

    def tearDown(self):
        try:
            self.sm.drop()
        except Exception:
            pass
        for mod in list(sys.modules.keys()):
            if mod.split(".")[0] in {"basek", "dyn_a", "dyn_b", "dyn_c", "dyn_d", "dyn_slow", "broken", "boom"}:
                sys.modules.pop(mod, None)
        self._tmp.cleanup()

    def _config(self):
        return json.loads((self.root / "dynamic_skills.json").read_text(encoding="utf-8"))

    # ---------- 基础加载/列表 ----------

    def test_initial_load_and_list(self):
        self.assertIn("basek", self.sm.all_skills)
        self.assertIn("dyn_a", self.sm.all_skills)
        self.assertNotIn("dyn_b", self.sm.all_skills)

        entries = {e["name"]: e for e in self.sm.list_dynamic_skills()}
        self.assertTrue(entries["dyn_a"]["loaded"])
        self.assertEqual(entries["dyn_a"]["tool_name"], "dyn_a_tool")
        self.assertFalse(entries["dyn_b"]["loaded"])
        self.assertFalse(entries["dyn_b"]["enabled"])

        all_desc = self.sm.describe_all_skills()
        self.assertEqual([b["name"] for b in all_desc["base"]], ["basek"])
        self.assertEqual({d["name"] for d in all_desc["dynamic"]}, {"dyn_a", "dyn_b"})

    # ---------- 在线注册 + 持久化 ----------

    def test_register_new_skill_persists(self):
        new_dir = _make_skill_dir(self.root, "dyn_c")
        entry = self.sm.register_dynamic_skill("dyn_c", str(new_dir))

        self.assertTrue(entry["loaded"])
        self.assertEqual(entry["tool_name"], "dyn_c_tool")
        self.assertIn("dyn_c", self.sm.all_skills)
        self.assertIn("dyn_c", sys.modules)
        self.assertIn("dyn_c", self._config())
        self.assertTrue(self._config()["dyn_c"]["enabled"])

        tool_names = [d["function"]["name"] for d in self.sm.get_all_tool_descriptions()]
        self.assertIn("dyn_c_tool", tool_names)

    def test_register_without_path_enables_configured_skill(self):
        entry = self.sm.register_dynamic_skill("dyn_b")
        self.assertTrue(entry["loaded"])
        self.assertIn("dyn_b", self.sm.all_skills)
        self.assertTrue(self._config()["dyn_b"]["enabled"])

    def test_register_without_path_unknown_rejected(self):
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("not_configured")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_register_conflict_and_validation(self):
        # 已加载重名
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("dyn_a", str(self.dyn_a_dir))
        self.assertEqual(ctx.exception.status_code, 409)
        # 基础技能重名
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("basek", str(self.dyn_a_dir))
        self.assertEqual(ctx.exception.status_code, 409)
        # 路径被其他动态技能占用
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("dyn_x", str(self.dyn_a_dir))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "path_conflict")
        # 非法名称 / 路径
        for bad_name in ("1abc", "a/b", "", "bad name"):
            with self.assertRaises(SkillManagerError) as ctx:
                self.sm.register_dynamic_skill(bad_name, str(self.dyn_a_dir))
            self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("dyn_rel", "relative/path")
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("dyn_missing", str(self.root / "not_exist"))
        self.assertEqual(ctx.exception.status_code, 400)
        empty_dir = self.root / "skill_no_init"
        empty_dir.mkdir()
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("dyn_no_init", str(empty_dir))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_register_broken_skill_cleans_sys_modules(self):
        broken_dir = self.root / "skill_broken"
        broken_dir.mkdir()
        (broken_dir / "__init__.py").write_text("class NotSkill:\n    pass\n", encoding="utf-8")
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("broken", str(broken_dir))
        self.assertEqual(ctx.exception.code, "load_failed")
        self.assertNotIn("broken", sys.modules)
        self.assertNotIn("broken", self._config())
        self.assertNotIn("broken", self.sm.all_skills)

        boom_dir = self.root / "skill_boom"
        boom_dir.mkdir()
        (boom_dir / "__init__.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill("boom", str(boom_dir))
        self.assertEqual(ctx.exception.code, "load_failed")
        self.assertNotIn("boom", sys.modules)
        self.assertNotIn("boom", self.sm.all_skills)

    # ---------- 注销：物理清除 ----------

    def test_unregister_purges_runtime_config_and_modules(self):
        new_dir = _make_skill_dir(self.root, "dyn_c")
        self.sm.register_dynamic_skill("dyn_c", str(new_dir))
        self.assertIn("dyn_c", sys.modules)

        result = self.sm.unregister_dynamic_skill("dyn_c")

        self.assertTrue(result["removed_from_runtime"])
        self.assertTrue(result["removed_from_config"])
        self.assertIn("dyn_c", result["purged_modules"])
        self.assertNotIn("dyn_c", self.sm.all_skills)
        self.assertNotIn("dyn_c", sys.modules)
        self.assertNotIn("dyn_c", self._config())
        # 目录仍在（不删源码资产）
        self.assertTrue(new_dir.exists())

        # 物理清除后重新加载可拿到新代码（新工具名）
        (new_dir / "__init__.py").write_text(
            (new_dir / "__init__.py").read_text(encoding="utf-8").replace("dyn_c_tool", "dyn_c_tool_v2"),
            encoding="utf-8",
        )
        entry = self.sm.register_dynamic_skill("dyn_c", str(new_dir))
        self.assertEqual(entry["tool_name"], "dyn_c_tool_v2")

    def test_unregister_loaded_configured_skill(self):
        result = self.sm.unregister_dynamic_skill("dyn_a")
        self.assertTrue(result["removed_from_runtime"])
        self.assertTrue(result["removed_from_config"])
        self.assertNotIn("dyn_a", self.sm.all_skills)
        self.assertNotIn("dyn_a", sys.modules)
        self.assertNotIn("dyn_a", self._config())

    def test_unregister_unloaded_configured_skill_purges_config(self):
        result = self.sm.unregister_dynamic_skill("dyn_b")
        self.assertFalse(result["removed_from_runtime"])
        self.assertTrue(result["removed_from_config"])
        self.assertNotIn("dyn_b", self._config())
        self.assertNotIn("dyn_b", self.sm.all_skills)

        # 再次注销已不存在 → 404
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.unregister_dynamic_skill("dyn_b")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_unregister_base_rejected_and_config_untouched(self):
        base_cfg_before = (self.root / "base_skills.json").read_text(encoding="utf-8")
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.unregister_dynamic_skill("basek")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("basek", self.sm.all_skills)
        self.assertEqual((self.root / "base_skills.json").read_text(encoding="utf-8"), base_cfg_before)

    def test_unregister_unknown_404(self):
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.unregister_dynamic_skill("ghost")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_unregister_in_flight_rejected_then_allowed(self):
        slow_dir = _make_skill_dir(self.root, "dyn_slow", sleep=0.6)
        self.sm.register_dynamic_skill("dyn_slow", str(slow_dir))

        worker = threading.Thread(target=self.sm.execute, args=("dyn_slow",), daemon=True)
        worker.start()

        deadline = time.time() + 3
        while time.time() < deadline and self.sm._executing.get("dyn_slow", 0) <= 0:
            time.sleep(0.01)
        self.assertGreater(self.sm._executing.get("dyn_slow", 0), 0)

        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.unregister_dynamic_skill("dyn_slow")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "in_flight")
        self.assertIn("dyn_slow", self.sm.all_skills)
        self.assertIn("dyn_slow", self._config())

        worker.join(timeout=5)
        self.assertNotIn("dyn_slow", self.sm._executing)

        result = self.sm.unregister_dynamic_skill("dyn_slow")
        self.assertTrue(result["removed_from_runtime"])
        self.assertNotIn("dyn_slow", self.sm.all_skills)
        self.assertNotIn("dyn_slow", self._config())

    # ---------- 旧布尔接口兼容 ----------

    def test_legacy_boolean_api(self):
        self.assertFalse(self.sm.regist_new_dynamic_skills("dyn_a"))  # 已加载
        # 新配置一个 disabled 条目，旧接口可启用加载
        dyn_d_dir = _make_skill_dir(self.root, "dyn_d")
        cfg = self._config()
        cfg["dyn_d"] = {"path": str(dyn_d_dir), "enabled": False}
        (self.root / "dynamic_skills.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.assertTrue(self.sm.regist_new_dynamic_skills("dyn_d"))
        self.assertIn("dyn_d", self.sm.all_skills)

        # 旧注销接口同样物理清除
        self.assertTrue(self.sm.unregist_dynamic_skills("dyn_a"))
        self.assertNotIn("dyn_a", self.sm.all_skills)
        self.assertNotIn("dyn_a", self._config())
        self.assertNotIn("dyn_a", sys.modules)
        self.assertFalse(self.sm.unregist_dynamic_skills("basek"))
        self.assertIn("basek", self.sm.all_skills)


class SkillRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.agent import routes as agent_routes
        cls.routes = agent_routes

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        base_dir = _make_skill_dir(root, "basek", tool_name="base_tool")
        (root / "base_skills.json").write_text(
            json.dumps({"basek": {"path": str(base_dir), "enabled": True}}),
            encoding="utf-8",
        )
        (root / "dynamic_skills.json").write_text("{}", encoding="utf-8")
        self.sm = SkillManager(config_dir=root)
        self.root = root
        self.patcher = mock.patch.object(self.routes, "skill_manager", self.sm)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        try:
            self.sm.drop()
        except Exception:
            pass
        for mod in list(sys.modules.keys()):
            if mod.split(".")[0] in {"basek", "dyn_r"}:
                sys.modules.pop(mod, None)
        self._tmp.cleanup()

    def test_route_list_register_unregister(self):
        from fastapi import HTTPException

        resp = self.routes.list_skills()
        payload = json.loads(resp.body)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["base"][0]["name"], "basek")

        skill_dir = _make_skill_dir(self.root, "dyn_r")
        resp = self.routes.register_skill(self.routes.RegisterSkillRequest(name="dyn_r", path=str(skill_dir)))
        payload = json.loads(resp.body)
        self.assertTrue(payload["success"])
        self.assertTrue(payload["data"]["loaded"])

        resp = self.routes.unregister_skill("dyn_r")
        payload = json.loads(resp.body)
        self.assertTrue(payload["success"])
        self.assertTrue(payload["data"]["removed_from_config"])

        with self.assertRaises(HTTPException) as ctx:
            self.routes.unregister_skill("dyn_r")
        self.assertEqual(ctx.exception.status_code, 404)

        with self.assertRaises(HTTPException) as ctx:
            self.routes.unregister_skill("basek")
        self.assertEqual(ctx.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx:
            self.routes.register_skill(self.routes.RegisterSkillRequest(name="bad/name", path=str(skill_dir)))
        self.assertEqual(ctx.exception.status_code, 400)


class SkillProtocolValidationTest(unittest.TestCase):
    """在线注册必须严格符合技能协议：结构/命名/方法/工具描述/tool_info 全部校验并回滚。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        base_dir = _make_skill_dir(self.root, "basek", tool_name="base_tool")
        (self.root / "base_skills.json").write_text(
            json.dumps({"basek": {"path": str(base_dir), "enabled": True}}),
            encoding="utf-8",
        )
        (self.root / "dynamic_skills.json").write_text("{}", encoding="utf-8")
        self.sm = SkillManager(config_dir=self.root)
        self._counter = 0

    def tearDown(self):
        try:
            self.sm.drop()
        except Exception:
            pass
        for mod in list(sys.modules.keys()):
            if mod.startswith("proto_") or mod == "basek":
                sys.modules.pop(mod, None)
        self._tmp.cleanup()

    def _write(self, code: str):
        self._counter += 1
        name = f"proto_{self._counter}"
        skill_dir = self.root / f"skill_{name}"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "__init__.py").write_text(code.replace("__NAME__", name), encoding="utf-8")
        return name, skill_dir

    def _valid_code(self) -> str:
        return _SKILL_TEMPLATE.replace("__NAME__", "__NAME__").replace("__SLEEP__", "False")

    def _assert_rejected(self, name, skill_dir, expected_fragment):
        with self.assertRaises(SkillManagerError) as ctx:
            self.sm.register_dynamic_skill(name, str(skill_dir))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "load_failed")
        self.assertIn(expected_fragment, ctx.exception.message)
        self.assertNotIn(name, self.sm.all_skills)
        self.assertNotIn(name, self._config())
        self.assertNotIn(name, sys.modules)

    def _config(self):
        return json.loads((self.root / "dynamic_skills.json").read_text(encoding="utf-8"))

    def test_structural_protocol_violations_rejected(self):
        cases = [
            ("Skill 必须是类", "Skill = 42\n"),
            ("未导出 Skill 类", "class NotSkill:\n    pass\n"),
        ]
        for fragment, code in cases:
            name, d = self._write(code)
            self._assert_rejected(name, d, fragment)

        base = self._valid_code()
        # 缺少必需方法 drop
        name, d = self._write(base.replace("    def drop(self):\n        pass\n", ""))
        self._assert_rejected(name, d, "缺少必需方法: drop")

        # name 与注册名不一致
        name, d = self._write(base.replace('name = "__NAME__"', 'name = "someone_else"'))
        self._assert_rejected(name, d, "必须与注册名")
        # name 缺失
        name, d = self._write(base.replace('    name = "__NAME__"\n', ""))
        self._assert_rejected(name, d, "属性 name")

    def test_init_failure_rejected_and_drop_called(self):
        marker = self.root / "dropped.txt"
        code = f'''class Skill:
    name = "__NAME__"

    def init(self):
        raise RuntimeError("init boom")

    def drop(self):
        with open(r"{marker}", "w", encoding="utf-8") as f:
            f.write("dropped")

    def execute(self, **kwargs):
        return {{"success": True, "error_message": None, "data": "ok"}}

    def get_tool_description(self):
        return {{"type": "function", "function": {{"name": "__NAME__", "description": "d", "parameters": {{"type": "object", "properties": {{}}}}}}}}

    def get_tool_info(self):
        return "info"
'''
        name, d = self._write(code)
        self._assert_rejected(name, d, "init() 执行失败")
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8"), "dropped")

    def test_tool_description_protocol_violations_rejected(self):
        base = self._valid_code()
        replacements = [
            ('"type": "function"', '"type": "tool"', "顶层 type"),
            ('"name": "__TOOL__"', '"name": "bad tool name"', "function.name"),
            ('"description": "tool __NAME__"', '"description": "   "', "function.description"),
            ('"parameters": {"type": "object", "properties": {}}', '"parameters": {"type": "object"}', "properties"),
            (
                '"parameters": {"type": "object", "properties": {}}',
                '"parameters": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]}',
                "未定义的参数",
            ),
            ('return "info __NAME__"', 'return "   "', "get_tool_info()"),

        ]
        for old, new, fragment in replacements:
            self.assertIn(old, base)
            name, d = self._write(base.replace(old, new))
            self._assert_rejected(name, d, fragment)

    def test_non_json_serializable_tool_description_rejected(self):
        code = '''class Skill:
    name = "__NAME__"

    def init(self):
        pass

    def drop(self):
        pass

    def execute(self, **kwargs):
        return {"success": True, "error_message": None, "data": "ok"}

    def get_tool_description(self):
        return {"type": "function", "function": {"name": "__NAME__", "description": "d", "parameters": {"type": "object", "properties": {"x": {"type": "string", "default": object()}}}}}

    def get_tool_info(self):
        return "info"
'''
        name, d = self._write(code)
        self._assert_rejected(name, d, "无法序列化为 JSON")


if __name__ == "__main__":
    unittest.main()
