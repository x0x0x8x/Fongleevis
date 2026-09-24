import json
from pathlib import Path
from typing import Dict, Any, Optional, List
import time
from .common import BaseSkill, SkillResult
from .mcp_client import MCPClient
from .mcp_server_skill import MCPServerSkill


class SkillManager:
    def __init__(self):
        self.base_skills: List[BaseSkill] = []
        self.dynamic_skills: List[BaseSkill] = []
        self.mcp_skills: List[BaseSkill] = []
        self.all_skills: Dict[str, BaseSkill] = {}

        self._mcp_client = MCPClient()
        self._mcp_config: Dict = {}

        base_tool_cnt = self._load_base_skills()
        if base_tool_cnt == 0:
            raise RuntimeError("No base skills loaded!")

        self._load_dynamic_skills()
        self._load_mcp_skills()
        self._aggregate_skills()

        skill_names = list(self.all_skills.keys())
        print(f"Loaded {len(skill_names)} skills: {', '.join(skill_names)}")

    @staticmethod
    def _load_skills_from_config(config_path: Path) -> Dict[str, Any]:
        """从配置文件读取技能配置"""
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)

    def _load_base_skills(self) -> int:
        """加载基础技能"""
        current_dir = Path(__file__).parent
        config_path = current_dir / "base_skills.json"

        if not config_path.exists():
            print(f"Warning: Base skills config not found: {config_path}")
            return 0

        config = self._load_skills_from_config(config_path)

        for skill_name, skill_config in config.items():
            if not skill_config.get("enabled", True):
                print(f"Skipping disabled skill: {skill_name}")
                continue

            skill_path = skill_config.get("path")
            if not skill_path:
                print(f"Warning: Skill '{skill_name}' has no path, skipping")
                continue

            skill_instance = self._load_skill_from_path(skill_name, skill_path)
            if skill_instance is not None:
                self.base_skills.append(skill_instance)

        return len(self.base_skills)

    def _load_dynamic_skills(self) -> int:
        """加载动态技能"""
        current_dir = Path(__file__).parent
        config_path = current_dir / "dynamic_skills.json"

        if not config_path.exists():
            print(f"Warning: Dynamic skills config not found: {config_path}")
            return 0

        config = self._load_skills_from_config(config_path)

        for skill_name, skill_config in config.items():
            if not skill_config.get("enabled", True):
                print(f"Skipping disabled dynamic skill: {skill_name}")
                continue

            skill_path = skill_config.get("path")
            if not skill_path:
                print(f"Warning: Dynamic skill '{skill_name}' has no path, skipping")
                continue

            skill_instance = self._load_skill_from_path(skill_name, skill_path)
            if skill_instance is not None:
                self.dynamic_skills.append(skill_instance)

        self._aggregate_skills()
        return len(self.dynamic_skills)

    def _load_skill_from_path(self, skill_name: str, skill_path: str):
        """从路径加载单个技能"""
        try:
            path_obj = Path(skill_path)
            if not path_obj.exists():
                print(f"Warning: Skill path not found: {skill_path}")
                return None

            init_file = path_obj / "__init__.py"
            if not init_file.exists():
                print(f"Warning: No __init__.py found in {skill_path}")
                return None

            import importlib.util
            import sys

            parent_dir = str(path_obj.parent)
            if parent_dir not in sys.path:
                sys.path.insert(0, parent_dir)

            project_root = path_obj.parent.parent.parent.parent
            if str(project_root) not in sys.path:
                sys.path.insert(0, str(project_root))

            # 计算技能在项目中的完整点分包名（如 app.agent.api.skill_manager.shell），
            # 这样技能内部的相对导入（如 from ...agent_config import ...）才能正确向上解析；
            # 若目录不在任何包内，则退回为顶层模块名。
            module_name = skill_name
            _cur = path_obj
            while (_cur.parent / "__init__.py").exists():
                module_name = f"{_cur.parent.name}.{module_name}"
                _cur = _cur.parent

            spec = importlib.util.spec_from_file_location(
                module_name,
                init_file,
                submodule_search_locations=[str(path_obj)]
            )

            if spec is None or spec.loader is None:
                print(f"Warning: Cannot load module from {skill_path}")
                return None

            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)

            if not hasattr(module, "Skill"):
                print(f"Warning: Module '{skill_name}' has no 'Skill' class")
                return None

            skill_class = getattr(module, "Skill")
            skill_instance = skill_class()
            skill_instance._path = skill_path

            if hasattr(skill_instance, "init"):
                skill_instance.init()

            print(f"Loaded skill: {skill_name} from {skill_path}")
            return skill_instance

        except Exception as e:
            print(f"Error loading skill '{skill_name}': {e}")
            import traceback
            traceback.print_exc()
            return None

    def _load_mcp_skills(self) -> int:
        """加载 MCP 工具为 Skill（每个 Server 只注册 1 个 Skill）"""
        current_dir = Path(__file__).parent
        config_path = current_dir / "mcp_servers.json"

        if not config_path.exists():
            print(f"[MCP] Config not found: {config_path}")
            return 0

        with open(config_path, 'r', encoding='utf-8') as f:
            self._mcp_config = json.load(f)

        count = 0
        for server_name, server_config in self._mcp_config.items():
            if not server_config.get("enabled", True):
                continue

            if not self._mcp_client.start_server(server_name, server_config):
                print(f"[MCP] Failed to start server: {server_name}")
                continue

            tools = self._mcp_client.list_tools(server_name)
            if not tools:
                print(f"[MCP] No tools found from server: {server_name}")
                continue

            # ✅ 每个 Server 只创建 1 个 Skill
            skill = MCPServerSkill(
                server_name=server_name,
                tools=tools,
                mcp_client=self._mcp_client
            )
            self.mcp_skills.append(skill)
            count += 1

            tool_names = [t.get("name") for t in tools if t.get("name")]
            print(f"[MCP] Loaded {len(tools)} tools from server '{server_name}' as one skill: {skill.name}")

        return count

    def _aggregate_skills(self) -> Dict[str, BaseSkill]:
        """聚合所有技能"""
        skills = {}

        for skill in self.base_skills:
            if skill.name in skills:
                raise ValueError(f"Duplicate skill: {skill.name}")
            skills[skill.name] = skill

        for skill in self.dynamic_skills:
            if skill.name in skills:
                raise ValueError(f"Duplicate skill: {skill.name}")
            skills[skill.name] = skill

        # MCP 技能名称已经是 mcp.{server_name}，不会再冲突
        for skill in self.mcp_skills:
            if skill.name in skills:
                # 如果还是冲突，加后缀
                skill.name = f"{skill.name}_1"
            skills[skill.name] = skill

        self.all_skills = skills
        return skills

    def regist_new_dynamic_skills(self, name: str) -> bool:
        """注册新的动态技能（单个）"""
        current_dir = Path(__file__).parent
        config_path = current_dir / "dynamic_skills.json"

        if not config_path.exists():
            print(f"Warning: Dynamic skills config not found: {config_path}")
            return False

        try:
            config = self._load_skills_from_config(config_path)
        except Exception as e:
            print(f"Error loading config: {e}")
            return False

        if name not in config:
            print(f"Warning: Skill '{name}' not found in dynamic_skills.json")
            return False

        skill_config = config[name]

        if not skill_config.get("enabled", True):
            print(f"Warning: Skill '{name}' is disabled in config")
            return False

        skill_path = skill_config.get("path")
        if not skill_path:
            print(f"Warning: Skill '{name}' has no path in config")
            return False

        if name in self.all_skills:
            print(f"Warning: Skill '{name}' already exists, skipping")
            return False

        for existing_skill in self.dynamic_skills:
            if hasattr(existing_skill, '_path') and existing_skill._path == skill_path:
                print(f"Warning: Path '{skill_path}' already used by skill '{existing_skill.name}', skipping")
                return False

        skill_instance = self._load_skill_from_path(name, skill_path)
        if skill_instance is None:
            print(f"Warning: Failed to load skill '{name}' from {skill_path}")
            return False

        self.dynamic_skills.append(skill_instance)
        self._aggregate_skills()
        print(f"Successfully registered dynamic skill: {name}")
        return True

    def unregist_dynamic_skills(self, name: str) -> bool:
        """注销动态技能（单个）"""
        if name not in self.all_skills:
            print(f"Warning: Skill '{name}' not found")
            return False

        for skill in self.base_skills:
            if skill.name == name:
                print(f"Warning: Cannot unregister base skill '{name}'")
                return False

        for i, skill in enumerate(self.dynamic_skills):
            if skill.name == name:
                if hasattr(skill, 'drop'):
                    try:
                        skill.drop()
                    except Exception as e:
                        print(f"Warning: Error dropping skill '{name}': {e}")

                self.dynamic_skills.pop(i)
                print(f"Removed dynamic skill: {name}")
                self._aggregate_skills()
                return True

        print(f"Warning: Skill '{name}' not found in dynamic_skills")
        return False

    def reload_mcp_skills(self):
        """重新加载 MCP 工具"""
        for skill in self.mcp_skills:
            skill.drop()
        self.mcp_skills.clear()
        self._load_mcp_skills()
        self._aggregate_skills()

    def execute(self, skill_name: str, **kwargs) -> SkillResult:
        """执行指定技能"""
        skill = self.all_skills.get(skill_name)
        if skill is None:
            return SkillResult(
                success=False,
                error_message=f"Skill not found: {skill_name}",
                data=None,
            )
        return skill.execute(**kwargs)

    def get_all_tool_descriptions(self) -> List[dict]:
        """获取所有技能的工具描述"""
        descriptions = []
        for skill in self.all_skills.values():
            descriptions.append(skill.get_tool_description())
        return descriptions

    def get_all_tool_info(self) -> str:
        """获取所有技能的简要信息列表，格式：[name]: description"""
        info_lines = []
        for skill in self.all_skills.values():
            tool_desc = skill.get_tool_description()
            name = tool_desc.get("function", {}).get("name", "unknown")
            # 从 get_tool_info 获取完整描述，或直接从 tool_desc 提取
            info_lines.append(f"[{name}]: {skill.get_tool_info()}")
        return "\n".join(info_lines)

    def drop(self):
        """清理所有技能"""
        for skill in self.base_skills:
            if hasattr(skill, 'drop'):
                skill.drop()
        for skill in self.dynamic_skills:
            if hasattr(skill, 'drop'):
                skill.drop()
        for skill in self.mcp_skills:
            if hasattr(skill, 'drop'):
                skill.drop()
        self._mcp_client.stop_all()


# ========== 测试函数 ==========

def test_list_skills():
    """测试1: 查看当前所有技能列表"""
    print("\n" + "=" * 70)
    print("📋 测试1: 查看所有技能列表")
    print("=" * 70)

    sm = init_skill_manager()

    print(f"\n✅ 加载的技能总数: {len(sm.all_skills)}")
    print("\n技能列表:")
    for name in sorted(sm.all_skills.keys()):
        skill = sm.all_skills[name]
        try:
            desc = skill.get_tool_description()
            desc_text = desc.get("function", {}).get("description", "")
        except:
            desc_text = ""
        print(f"  - {name}: {desc_text[:80]}...")

    base = [n for n in sm.all_skills.keys() if not n.startswith("mcp.")]
    mcp = [n for n in sm.all_skills.keys() if n.startswith("mcp.")]
    print(f"\n📊 统计: 原生技能 {len(base)} 个, MCP 工具 {len(mcp)} 个")

    return sm


def test_mcp_start_session(sm):
    """测试2: MCP - 启动 Shell 会话"""
    print("\n" + "=" * 70)
    print("🧪 测试2: MCP - start_shell_session")
    print("=" * 70)

    skill_name = "mcp.interactive-shell"
    if skill_name not in sm.all_skills:
        print(f"❌ 未找到 {skill_name}")
        return None

    print(f"📌 调用: sm.execute('{skill_name}', tool='start_shell_session', args={{'cols': 120, 'rows': 40}})")
    result = sm.execute(
        skill_name,
        tool="start_shell_session",
        args={"cols": 120, "rows": 40}
    )

    print(f"   成功: {result['success']}")
    if result['success']:
        print(f"   返回: {result['data']}")
        try:
            data = json.loads(result['data'])
            session_id = data.get('sessionId')
            print(f"   ✅ 会话 ID: {session_id}")
            return session_id
        except json.JSONDecodeError:
            print(f"   ⚠️ 返回数据不是 JSON: {result['data'][:100]}")
            return None
    else:
        print(f"   ❌ 错误: {result['error_message']}")
        return None


def test_mcp_send_input(sm, session_id):
    """测试3: MCP - 发送命令"""
    print("\n" + "=" * 70)
    print("🧪 测试3: MCP - send_shell_input")
    print("=" * 70)

    skill_name = "mcp.interactive-shell"
    if skill_name not in sm.all_skills:
        print(f"❌ 未找到 {skill_name}")
        return

    if not session_id:
        print("❌ 无效的 session_id")
        return

    cmd = "echo 'hello from mcp'\n"
    print(f"📌 调用: sm.execute('{skill_name}', tool='send_shell_input', args={{'sessionId': '{session_id}', 'input': '{cmd.strip()}'}})")
    result = sm.execute(
        skill_name,
        tool="send_shell_input",
        args={"sessionId": session_id, "input": cmd}
    )

    print(f"   成功: {result['success']}")
    if result['success']:
        print(f"   返回: {result['data']}")
    else:
        print(f"   ❌ 错误: {result['error_message']}")


def test_mcp_read_output(sm, session_id):
    """测试4: MCP - 读取输出"""
    print("\n" + "=" * 70)
    print("🧪 测试4: MCP - read_shell_output")
    print("=" * 70)

    skill_name = "mcp.interactive-shell"
    if skill_name not in sm.all_skills:
        print(f"❌ 未找到 {skill_name}")
        return

    if not session_id:
        print("❌ 无效的 session_id")
        return

    print(f"📌 调用: sm.execute('{skill_name}', tool='read_shell_output', args={{'sessionId': '{session_id}', 'mode': 'streaming', 'waitForIdle': 500}})")
    result = sm.execute(
        skill_name,
        tool="read_shell_output",
        args={"sessionId": session_id, "mode": "streaming", "waitForIdle": 500}
    )

    print(f"   成功: {result['success']}")
    if result['success']:
        data_str = result['data']
        print(f"   返回长度: {len(data_str)} 字符")
        print(f"   内容预览: {data_str[:300]}...")
        if len(data_str) > 300:
            print(f"   ... (共 {len(data_str)} 字符)")
    else:
        print(f"   ❌ 错误: {result['error_message']}")


def test_mcp_end_session(sm, session_id):
    """测试5: MCP - 结束会话"""
    print("\n" + "=" * 70)
    print("🧪 测试5: MCP - end_shell_session")
    print("=" * 70)

    skill_name = "mcp.interactive-shell"
    if skill_name not in sm.all_skills:
        print(f"❌ 未找到 {skill_name}")
        return

    if not session_id:
        print("❌ 无效的 session_id")
        return

    print(f"📌 调用: sm.execute('{skill_name}', tool='end_shell_session', args={{'sessionId': '{session_id}'}})")
    result = sm.execute(
        skill_name,
        tool="end_shell_session",
        args={"sessionId": session_id}
    )

    print(f"   成功: {result['success']}")
    if result['success']:
        print(f"   返回: {result['data']}")
    else:
        print(f"   ❌ 错误: {result['error_message']}")


def test_mcp_full_flow():
    """测试6: MCP 完整流程"""
    print("\n" + "=" * 70)
    print("🧪 测试6: MCP 完整流程测试")
    print("=" * 70)

    sm = test_list_skills()

    mcp_skills = [n for n in sm.all_skills.keys() if n.startswith("mcp.")]
    if not mcp_skills:
        print("\n❌ 未发现 MCP 工具，请检查配置")
        return

    print(f"\n✅ 发现 {len(mcp_skills)} 个 MCP 工具: {', '.join(mcp_skills)}")

    session_id = test_mcp_start_session(sm)
    if not session_id:
        print("\n❌ 会话创建失败，终止测试")
        return

    time.sleep(0.5)
    test_mcp_send_input(sm, session_id)
    time.sleep(1)
    test_mcp_read_output(sm, session_id)
    test_mcp_end_session(sm, session_id)

    print("\n" + "=" * 70)
    print("✅ MCP 完整流程测试完成")
    print("=" * 70)


def test_all():
    """运行所有测试"""
    test_mcp_full_flow()


# ========== 全局实例 ==========

skill_manager: Optional[SkillManager] = None


def init_skill_manager():
    global skill_manager
    if skill_manager is None:
        skill_manager = SkillManager()
    return skill_manager


# 模块加载时自动初始化
init_skill_manager()


if __name__ == "__main__":
    import sys
    from pathlib import Path

    project_root = Path(__file__).parent.parent.parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    test_mcp_full_flow()