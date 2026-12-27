import importlib
import importlib.util
import inspect
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Any, Optional, List
from .common import BaseSkill, SkillResult
from .mcp_client import MCPClient
from .mcp_server_skill import MCPServerSkill


class SkillManagerError(Exception):
    """动态技能管理错误，携带建议的 HTTP 状态码与错误码，供路由层映射。"""

    def __init__(self, message: str, status_code: int = 400, code: str = "skill_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


# 技能名会作为字典键、模块名与配置键使用，限制为安全标识符字符
_SKILL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]*$")
# 对 LLM 暴露的 function.name 约束
_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]{0,63}$")


class SkillManager:
    def __init__(self, config_dir: Optional[Path] = None):
        self.base_skills: List[BaseSkill] = []
        self.dynamic_skills: List[BaseSkill] = []
        self.mcp_skills: List[BaseSkill] = []
        self.all_skills: Dict[str, BaseSkill] = {}

        # 配置目录：默认与 skill_main.py 同目录；测试可注入临时目录隔离；
        # 打包冻结版通过 MYAGENT_SKILLS_DIR 指向外置可写 data/skills
        env_skills_dir = (os.environ.get("MYAGENT_SKILLS_DIR") or "").strip()
        if config_dir is not None:
            self._config_dir = Path(config_dir)
        elif env_skills_dir:
            self._config_dir = Path(env_skills_dir)
        else:
            self._config_dir = Path(__file__).parent
        self._dynamic_config_path = self._config_dir / "dynamic_skills.json"

        # 并发控制：插拔/配置读写串行化；_executing 记录各技能在途执行数
        self._state_lock = threading.RLock()
        self._executing: Dict[str, int] = {}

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
        config_path = self._config_dir / "base_skills.json"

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
        config_path = self._dynamic_config_path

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

    def _protocol_error(self, message: str) -> SkillManagerError:
        """动态技能协议校验错误（统一 400/load_failed，message 指明具体不合规项）。"""
        return SkillManagerError(f"技能协议校验失败：{message}", 400, "load_failed")

    def _instantiate_and_validate_skill(self, expected_name: str, skill_class: Any) -> BaseSkill:
        """校验 Skill 类/实例的协议契约（不执行 init，不产生副作用）。"""
        if not isinstance(skill_class, type):
            raise self._protocol_error("__init__.py 中的 Skill 必须是类，而不是实例或函数")
        if inspect.isabstract(skill_class):
            raise self._protocol_error(f"Skill 类 {skill_class.__name__} 是抽象类，存在未实现的抽象方法")

        try:
            skill_instance = skill_class()
        except Exception as e:
            raise self._protocol_error(
                f"Skill 类 {skill_class.__name__} 无法无参实例化（构造函数需支持 Skill()）: {e}"
            )

        skill_name = getattr(skill_instance, "name", None)
        if not isinstance(skill_name, str) or not skill_name.strip():
            raise self._protocol_error("实例必须提供非空字符串属性 name")
        if not _SKILL_NAME_RE.match(skill_name):
            raise self._protocol_error(
                f"name='{skill_name}' 不合法：仅允许字母、数字、下划线和连字符，且不能以数字开头"
            )
        if skill_name != expected_name:
            raise self._protocol_error(
                f"实例 name='{skill_name}' 必须与注册名 '{expected_name}' 一致"
            )

        required_methods = ("init", "execute", "drop", "get_tool_description", "get_tool_info")
        missing = [m for m in required_methods if not callable(getattr(skill_instance, m, None))]
        if missing:
            raise self._protocol_error(f"缺少必需方法: {', '.join(missing)}")

        return skill_instance

    def _validate_skill_outputs(self, skill_instance: BaseSkill) -> None:
        """校验 init 之后的对外协议输出：tool description 结构与 tool_info。"""
        try:
            tool_desc = skill_instance.get_tool_description()
        except Exception as e:
            raise self._protocol_error(f"get_tool_description() 执行失败: {e}")

        if not isinstance(tool_desc, dict):
            raise self._protocol_error("get_tool_description() 必须返回 dict")
        if tool_desc.get("type") != "function":
            raise self._protocol_error("tool description 顶层 type 必须为 'function'")

        fn = tool_desc.get("function")
        if not isinstance(fn, dict):
            raise self._protocol_error("tool description 缺少 function 对象")

        tool_name = fn.get("name")
        if not isinstance(tool_name, str) or not _TOOL_NAME_RE.match(tool_name):
            raise self._protocol_error(
                "function.name 必须是非空字符串，仅含字母/数字/下划线/连字符，长度不超过 64"
            )

        fn_description = fn.get("description")
        if not isinstance(fn_description, str) or not fn_description.strip():
            raise self._protocol_error("function.description 必须是非空字符串")

        params = fn.get("parameters")
        if not isinstance(params, dict) or params.get("type") != "object":
            raise self._protocol_error("function.parameters 必须为 type='object' 的 dict")
        props = params.get("properties")
        if not isinstance(props, dict):
            raise self._protocol_error("function.parameters.properties 必须为 dict")
        for prop_name, prop_schema in props.items():
            if not isinstance(prop_schema, dict):
                raise self._protocol_error(f"参数 {prop_name} 的 schema 必须为 dict")
        required = params.get("required", [])
        if not isinstance(required, list) or any(not isinstance(r, str) for r in required):
            raise self._protocol_error("function.parameters.required 必须为字符串列表")
        unknown_req = [r for r in required if r not in props]
        if unknown_req:
            raise self._protocol_error(
                f"function.parameters.required 引用了未定义的参数: {', '.join(unknown_req)}"
            )

        try:
            json.dumps(tool_desc, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            raise self._protocol_error(f"tool description 无法序列化为 JSON: {e}")

        try:
            tool_info = skill_instance.get_tool_info()
        except Exception as e:
            raise self._protocol_error(f"get_tool_info() 执行失败: {e}")
        if not isinstance(tool_info, str) or not tool_info.strip():
            raise self._protocol_error("get_tool_info() 必须返回非空字符串")

    def _cleanup_failed_skill(self, skill_instance: Any, module_name: Optional[str], skill_path: str) -> None:
        if skill_instance is not None and hasattr(skill_instance, "drop"):
            try:
                skill_instance.drop()
            except Exception:
                pass
        self._purge_skill_modules(module_name)
        self._purge_modules_under_path(skill_path)

    def _load_skill_from_path(self, skill_name: str, skill_path: str, strict: bool = False):
        """从路径加载单个技能。

        strict=True（在线注册）时协议/加载错误以 SkillManagerError 抛出具体原因；
        strict=False（启动加载）仅记录警告并返回 None，不阻断其余技能启动。
        """
        module_name: Optional[str] = None
        skill_instance: Any = None
        try:
            path_obj = Path(skill_path).expanduser()
            if not path_obj.is_absolute():
                # 配置允许写相对路径：基准为技能配置所在目录（skill_manager/）
                path_obj = (self._config_dir / path_obj).resolve()
            skill_path = str(path_obj)
            if not path_obj.exists():
                raise self._protocol_error(f"技能目录不存在: {skill_path}")

            init_file = path_obj / "__init__.py"
            if not init_file.exists():
                raise self._protocol_error(f"技能目录缺少 __init__.py: {skill_path}")

            parent_dir = str(path_obj.parent)
            if parent_dir not in sys.path:
                sys.path.insert(0, parent_dir)

            # 判断是否为打包版外置技能目录（不在源码 __init__.py 包链内，但需完整包命名空间）
            env_skills_dir = (os.environ.get("MYAGENT_SKILLS_DIR") or "").strip()
            in_external_skills = False
            if env_skills_dir:
                try:
                    path_obj.resolve().relative_to(Path(env_skills_dir).expanduser().resolve())
                    in_external_skills = True
                except ValueError:
                    in_external_skills = False

            if not in_external_skills:
                project_root = path_obj.parent.parent.parent.parent
                if str(project_root) not in sys.path:
                    sys.path.insert(0, str(project_root))

            # 计算技能在项目中的完整点分包名（如 app.agent.api.skill_manager.shell），
            # 这样技能内部的相对导入（如 from ...agent_config import ...）才能正确向上解析；
            # 若目录不在任何包内，则退回为顶层模块名；打包版外置技能目录则归属当前
            # skill_manager 所在包命名空间，确保 from ...agent_config 等跨层相对导入可用。
            module_name = skill_name
            _cur = path_obj
            while (_cur.parent / "__init__.py").exists():
                module_name = f"{_cur.parent.name}.{module_name}"
                _cur = _cur.parent
            if in_external_skills and "." not in module_name and __package__:
                module_name = f"{__package__}.{skill_name}"

            spec = importlib.util.spec_from_file_location(
                module_name,
                init_file,
                submodule_search_locations=[str(path_obj)]
            )

            if spec is None or spec.loader is None:
                raise self._protocol_error(f"无法从该目录构造模块: {skill_path}")

            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)

            if not hasattr(module, "Skill"):
                raise self._protocol_error("__init__.py 未导出 Skill 类")

            skill_class = getattr(module, "Skill")
            skill_instance = self._instantiate_and_validate_skill(skill_name, skill_class)
            skill_instance._path = skill_path
            # 记录模块名，注销时用于物理清理 sys.modules（含子模块）
            skill_instance._module_name = module_name

            try:
                skill_instance.init()
            except Exception as e:
                raise self._protocol_error(f"init() 执行失败: {e}")

            self._validate_skill_outputs(skill_instance)

            print(f"Loaded skill: {skill_name} from {skill_path}")
            return skill_instance

        except SkillManagerError as e:
            # 协议/加载失败回滚：drop 已初始化实例 + 清理已写入 sys.modules 的半成品模块
            self._cleanup_failed_skill(skill_instance, module_name, skill_path)
            print(f"Warning: {e.message}")
            if strict:
                raise
            return None
        except Exception as e:
            self._cleanup_failed_skill(skill_instance, module_name, skill_path)
            print(f"Error loading skill '{skill_name}': {e}")
            import traceback
            traceback.print_exc()
            if strict:
                raise SkillManagerError(f"技能 '{skill_name}' 加载失败：{e}", 400, "load_failed")
            return None

    def _load_mcp_skills(self) -> int:
        """加载 MCP 工具为 Skill（每个 Server 只注册 1 个 Skill）"""
        config_path = self._config_dir / "mcp_servers.json"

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

    # ==================== 动态技能在线插拔（持久化 + 模块物理清理） ====================

    @staticmethod
    def _validate_skill_name(name: str) -> str:
        name = (name or "").strip()
        if not name or not _SKILL_NAME_RE.match(name):
            raise SkillManagerError(
                "技能名称非法：仅允许字母、数字、下划线和连字符，且不能以数字开头",
                400, "invalid_name",
            )
        return name

    @staticmethod
    def _normalize_skill_path(raw_path: str) -> str:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise SkillManagerError("技能路径不能为空", 400, "invalid_path")
        path_obj = Path(raw_path.strip()).expanduser()
        if not path_obj.is_absolute():
            raise SkillManagerError("技能路径必须为绝对路径", 400, "invalid_path")
        if not path_obj.exists() or not path_obj.is_dir():
            raise SkillManagerError(f"技能目录不存在: {path_obj}", 400, "invalid_path")
        path_obj = path_obj.resolve()
        if not (path_obj / "__init__.py").is_file():
            raise SkillManagerError(f"技能目录缺少 __init__.py: {path_obj}", 400, "invalid_path")
        return str(path_obj)

    @staticmethod
    def _path_key(path: str) -> str:
        try:
            return os.path.normcase(os.path.abspath(path))
        except Exception:
            return os.path.normcase(path or "")

    def _read_dynamic_config(self, allow_missing: bool = True) -> Dict[str, Any]:
        """读取 dynamic_skills.json；缺失时按 allow_missing 返回 {} 或抛错。"""
        config_path = self._dynamic_config_path
        if not config_path.exists():
            if allow_missing:
                return {}
            raise SkillManagerError(f"动态技能配置不存在: {config_path}", 500, "config_missing")
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            raise SkillManagerError(f"动态技能配置读取失败: {e}", 500, "config_invalid")
        if not isinstance(data, dict):
            raise SkillManagerError("动态技能配置格式错误：根节点必须为对象", 500, "config_invalid")
        return data

    def _write_dynamic_config(self, config: Dict[str, Any]) -> None:
        """原子写回 dynamic_skills.json（同目录临时文件 + os.replace）。"""
        config_path = self._dynamic_config_path
        tmp_path = config_path.with_name(config_path.name + ".tmp")
        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=4)
            os.replace(tmp_path, config_path)
        except Exception as e:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise SkillManagerError(f"动态技能配置写入失败: {e}", 500, "config_write_failed")

    def _purge_skill_modules(self, module_name: Optional[str]) -> List[str]:
        """按模块名前缀清理 sys.modules（含子模块），物理清除模块缓存。"""
        if not module_name:
            return []
        prefix = module_name + "."
        removed: List[str] = []
        for mod_name in list(sys.modules.keys()):
            if mod_name == module_name or mod_name.startswith(prefix):
                sys.modules.pop(mod_name, None)
                removed.append(mod_name)
        if removed:
            try:
                importlib.invalidate_caches()
            except Exception:
                pass
        return removed

    def _purge_modules_under_path(self, skill_path: str) -> List[str]:
        """按源文件路径清理 sys.modules，兜底清除技能目录下加载的所有模块。"""
        removed: List[str] = []
        try:
            root = self._path_key(skill_path)
        except Exception:
            return removed
        for mod_name, mod in list(sys.modules.items()):
            mod_file = getattr(mod, "__file__", None)
            if not mod_file:
                continue
            try:
                mod_key = os.path.normcase(os.path.abspath(mod_file))
            except Exception:
                continue
            if mod_key == root or mod_key.startswith(root + os.sep):
                sys.modules.pop(mod_name, None)
                removed.append(mod_name)
        if removed:
            try:
                importlib.invalidate_caches()
            except Exception:
                pass
        return removed

    def _skill_brief(self, skill: BaseSkill) -> Dict[str, Any]:
        """提取技能对 LLM 暴露的工具名与描述（供管理界面展示）。"""
        tool_name = None
        description = ""
        try:
            tool_desc = skill.get_tool_description()
            fn = tool_desc.get("function", {}) if isinstance(tool_desc, dict) else {}
            tool_name = fn.get("name")
            description = fn.get("description", "") or ""
        except Exception:
            pass
        return {"tool_name": tool_name, "description": description[:500]}

    def _dynamic_skill_entry(
        self,
        name: str,
        instance: Optional[BaseSkill],
        config: Dict[str, Any],
    ) -> Dict[str, Any]:
        cfg = config.get(name) if isinstance(config.get(name), dict) else {}
        loaded = instance is not None
        brief = self._skill_brief(instance) if loaded else {"tool_name": None, "description": ""}
        return {
            "name": name,
            "path": getattr(instance, "_path", None) if loaded else cfg.get("path"),
            "enabled": True if loaded else bool(cfg.get("enabled", False)),
            "loaded": loaded,
            "in_flight": self._executing.get(name, 0),
            "module_name": getattr(instance, "_module_name", None) if loaded else None,
            **brief,
        }

    def register_dynamic_skill(self, name: str, path: Optional[str] = None) -> Dict[str, Any]:
        """
        在线加载/启用动态技能并持久化到 dynamic_skills.json。

        - path 提供：新增或更新配置项（enabled=true）并加载（技能目录需含 __init__.py 且暴露 Skill 类）
        - path 为空：使用 dynamic_skills.json 已有配置（置 enabled=true）并加载
        - 成功后立即对后续 LLM 请求生效（编排层每次实时读取 all_skills）
        """
        name = self._validate_skill_name(name)
        with self._state_lock:
            if name in self.all_skills:
                raise SkillManagerError(
                    f"技能 '{name}' 已存在（已加载动态技能、基础技能或 MCP 技能）",
                    409, "already_exists",
                )

            config = self._read_dynamic_config(allow_missing=True)
            entry = config.get(name)
            if path is not None:
                skill_path = self._normalize_skill_path(path)
            else:
                if not isinstance(entry, dict) or not entry.get("path"):
                    raise SkillManagerError(
                        f"动态技能 '{name}' 未在 dynamic_skills.json 中配置，请提供 path",
                        404, "not_configured",
                    )
                skill_path = self._normalize_skill_path(entry["path"])

            # 路径不得被其他动态技能占用（配置或运行态）
            for other_name, other_cfg in config.items():
                if other_name == name or not isinstance(other_cfg, dict):
                    continue
                other_path = other_cfg.get("path")
                if other_path and self._path_key(other_path) == self._path_key(skill_path):
                    raise SkillManagerError(
                        f"路径已被动态技能 '{other_name}' 占用: {skill_path}",
                        409, "path_conflict",
                    )
            for existing in self.dynamic_skills:
                if existing.name == name:
                    continue
                if self._path_key(getattr(existing, "_path", "")) == self._path_key(skill_path):
                    raise SkillManagerError(
                        f"路径已被动态技能 '{existing.name}' 占用: {skill_path}",
                        409, "path_conflict",
                    )

            # 重新加载前清掉该目录历史模块，避免拿到旧代码/旧子模块
            self._purge_modules_under_path(skill_path)
            skill_instance = self._load_skill_from_path(name, skill_path, strict=True)
            if skill_instance is None:
                raise SkillManagerError(
                    f"技能 '{name}' 加载失败：请检查技能包结构（需 __init__.py 且暴露 Skill 类）与服务日志",
                    400, "load_failed",
                )

            # 先加载成功再落盘配置，落盘失败回滚运行态
            new_config = dict(config)
            new_config[name] = {"path": skill_path, "enabled": True}
            try:
                self._write_dynamic_config(new_config)
            except SkillManagerError:
                try:
                    if hasattr(skill_instance, "drop"):
                        skill_instance.drop()
                except Exception:
                    pass
                self._purge_skill_modules(getattr(skill_instance, "_module_name", None))
                self._purge_modules_under_path(skill_path)
                raise

            self.dynamic_skills.append(skill_instance)
            self._aggregate_skills()
            print(f"Successfully registered dynamic skill: {name}")
            return self._dynamic_skill_entry(name, skill_instance, new_config)

    def unregister_dynamic_skill(self, name: str) -> Dict[str, Any]:
        """
        在线注销动态技能（物理清除）：
        1) 校验非 base / 非 MCP / 无在途执行；
        2) 从 dynamic_skills.json 删除条目标并原子写回（重启不再复活）；
        3) drop 实例、移出内存、重建 all_skills；
        4) 清理 sys.modules 中该技能模块及其子模块。
        仅删除注册信息与模块缓存，不删除技能源码目录。
        """
        name = (name or "").strip()
        if not name:
            raise SkillManagerError("技能名称不能为空", 400, "invalid_name")
        with self._state_lock:
            if any(skill.name == name for skill in self.base_skills):
                raise SkillManagerError(f"基础技能 '{name}' 不可注销", 403, "base_protected")
            if any(skill.name == name for skill in self.mcp_skills):
                raise SkillManagerError(f"MCP 技能 '{name}' 不支持单个注销", 400, "mcp_unsupported")

            in_flight = self._executing.get(name, 0)
            if in_flight > 0:
                raise SkillManagerError(
                    f"动态技能 '{name}' 正在执行中（{in_flight} 个任务），请稍后再注销",
                    409, "in_flight",
                )

            target_idx = next(
                (i for i, skill in enumerate(self.dynamic_skills) if skill.name == name),
                None,
            )
            skill_instance = self.dynamic_skills[target_idx] if target_idx is not None else None

            config = self._read_dynamic_config(allow_missing=True)
            in_config = name in config
            if skill_instance is None and not in_config:
                raise SkillManagerError(f"动态技能 '{name}' 不存在", 404, "not_found")

            # 先持久化删除注册表条目（物理清除），再清理运行态，避免重启后“复活”
            removed_from_config = False
            if in_config:
                new_config = dict(config)
                new_config.pop(name, None)
                self._write_dynamic_config(new_config)
                removed_from_config = True

            removed_from_runtime = False
            removed_modules: List[str] = []
            if skill_instance is not None:
                skill_path = str(getattr(skill_instance, "_path", "") or "")
                if hasattr(skill_instance, "drop"):
                    try:
                        skill_instance.drop()
                    except Exception as e:
                        print(f"Warning: Error dropping skill '{name}': {e}")
                self.dynamic_skills.pop(target_idx)
                removed_modules.extend(
                    self._purge_skill_modules(getattr(skill_instance, "_module_name", None))
                )
                if skill_path:
                    for mod_name in self._purge_modules_under_path(skill_path):
                        if mod_name not in removed_modules:
                            removed_modules.append(mod_name)
                self._aggregate_skills()
                removed_from_runtime = True
                print(f"Removed dynamic skill: {name}")

            return {
                "name": name,
                "removed_from_runtime": removed_from_runtime,
                "removed_from_config": removed_from_config,
                "purged_modules": removed_modules,
            }

    # ---- 旧布尔接口（兼容保留，内部走持久化流程） ----

    def regist_new_dynamic_skills(self, name: str) -> bool:
        """注册新的动态技能（单个，兼容旧接口；持久化 + 失败返回 False）"""
        try:
            self.register_dynamic_skill(name)
            return True
        except SkillManagerError as e:
            print(f"Warning: {e.message}")
            return False
        except Exception as e:
            print(f"Error registering dynamic skill '{name}': {e}")
            return False

    def unregist_dynamic_skills(self, name: str) -> bool:
        """注销动态技能（单个，物理清除；兼容旧接口，失败返回 False）"""
        try:
            self.unregister_dynamic_skill(name)
            return True
        except SkillManagerError as e:
            print(f"Warning: {e.message}")
            return False
        except Exception as e:
            print(f"Error unregistering dynamic skill '{name}': {e}")
            return False

    def reload_mcp_skills(self):
        """重新加载 MCP 工具"""
        with self._state_lock:
            for skill in self.mcp_skills:
                skill.drop()
            self.mcp_skills.clear()
            self._load_mcp_skills()
            self._aggregate_skills()

    def execute(self, skill_name: str, _progress_callback=None, **kwargs) -> SkillResult:
        """执行指定技能（记录在途计数，执行中的动态技能拒绝注销）。

        _progress_callback: 编排层内部注入的运行中进度回调（不进 LLM 参数/日志），
        仅透传给支持的技能（当前为 shell），用于把命令运行中的输出实时推给前端。
        """
        skill = self.all_skills.get(skill_name)
        if skill is None:
            return SkillResult(
                success=False,
                error_message=f"Skill not found: {skill_name}",
                data=None,
            )
        with self._state_lock:
            self._executing[skill_name] = self._executing.get(skill_name, 0) + 1
        try:
            if _progress_callback is not None:
                return skill.execute(progress_callback=_progress_callback, **kwargs)
            return skill.execute(**kwargs)
        finally:
            with self._state_lock:
                remaining = self._executing.get(skill_name, 0) - 1
                if remaining <= 0:
                    self._executing.pop(skill_name, None)
                else:
                    self._executing[skill_name] = remaining

    def list_dynamic_skills(self) -> List[Dict[str, Any]]:
        """列出动态技能：合并 dynamic_skills.json 配置与运行态加载状态。"""
        with self._state_lock:
            config = dict(self._read_dynamic_config(allow_missing=True))
            runtime = {skill.name: skill for skill in self.dynamic_skills}
            names = list(dict.fromkeys(list(config.keys()) + list(runtime.keys())))
            entries = [
                self._dynamic_skill_entry(name, runtime.get(name), config)
                for name in names
            ]
            entries.sort(key=lambda item: (not item["loaded"], item["name"]))
            return entries

    def describe_all_skills(self) -> Dict[str, Any]:
        """管理界面用：返回动态/基础/MCP 三类技能清单。"""
        with self._state_lock:
            return {
                "dynamic": self.list_dynamic_skills(),
                "base": [
                    {"name": skill.name, "loaded": True, **self._skill_brief(skill)}
                    for skill in self.base_skills
                ],
                "mcp": [
                    {"name": skill.name, "loaded": True, **self._skill_brief(skill)}
                    for skill in self.mcp_skills
                ],
            }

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
        with self._state_lock:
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