# 动态Skill插拔注册指南

> 适用组件：`app/agent/api/skill_manager`（SkillManager 技能管理系统）
> 本文档基于对该组件源码与配置的完整探查（含 common.py / skill_main.py / mcp_client.py / mcp_server_skill.py / fileio / shell 子包及三个 JSON 注册表）编写。

## 一、组件整体说明

### 1.1 三类技能

SkillManager 将技能分为三类：

| 类型 | 存储位置 | 加载时机 | 运行时管理 |
|------|----------|----------|-----------|
| base（基础技能） | base_skills.json | 启动时加载 | 受保护，不可注销 |
| dynamic（动态技能） | dynamic_skills.json | 启动时加载 | 支持运行时注册/注销（唯一支持插拔的类型） |
| mcp（MCP 技能） | mcp_servers.json | 启动时加载 | 仅支持整体 reload_mcp_skills() |

- **base**：系统内置基础能力（如 shell、fileio），由 `_load_base_skills` 在初始化阶段加载；若配置为 0 个会抛出 RuntimeError。
- **dynamic**：通过注册表配置动态挂载的技能目录，可经由 `regist_new_dynamic_skills` / `unregist_dynamic_skills` 在运行时插拔，是唯一支持运行时增删的技能类型。
- **mcp**：每个 MCP Server 封装为 1 个 Skill（name 形如 `mcp.{server_name}`），通过 JSON-RPC 2.0 / stdio 协议与子进程通信（见 mcp_client.py）。

### 1.2 核心类

- **SkillManager**（skill_main.py）：技能容器核心类。持有 `base_skills` / `dynamic_skills` / `mcp_skills` 三个 List 及聚合总表 `all_skills: Dict[str, BaseSkill]`。模块级单例 `skill_manager`，由 `init_skill_manager()` 惰性创建，模块加载时自动初始化。
- **BaseSkill**（common.py）：技能抽象基类。字段 `name: str`（子类提供）；抽象方法 5 个：`init()` / `execute(**kwargs) -> SkillResult` / `drop()` / `get_tool_description() -> dict` / `get_tool_info() -> str`。
- **SkillResult**（common.py）：TypedDict，结构为 `{success: bool, error_message: Optional[str], data: Optional[str]}`，是技能执行的统一返回类型。
- **MCPServerSkill**（mcp_server_skill.py）：`name = "mcp.{server_name}"`；字段 `_server_name` / `_tools` / `_mcp_client` / `_tool_names`；`execute(tool, args)` 路由到 MCP 工具。
- 派生技能示例：**FileIOSkill**（name="fileio"，封装 FileIO 底层，对外暴露批量操作）、**ShellSkill**（name="shell"，按平台区分 Windows cmd / Linux bash，封装 PtyShell）。

### 1.3 JSON 配置注册表

三个 JSON 文件均以 skill_manager 包所在目录（`Path(__file__).parent`）为基准定位：

- **base_skills.json**：基础技能注册表，形如 `{"shell": {path: ...}, "fileio": {path: ...}}`。
- **dynamic_skills.json**：动态技能注册表，形如 `{"browser": {path: ...}}`（注意：当前 browser 的 path 指向目录在工程中缺失）。
- **mcp_servers.json**：MCP 服务器注册表，形如 `{"interactive-shell": {command, args, cwd, enabled}}`。

### 1.4 加载顺序

初始化顺序：`_load_base_skills` → `_load_dynamic_skills` → `_load_mcp_skills` → `_aggregate_skills`（重建 all_skills 总表并打印技能清单）。

## 二、注册/注销/插拔相关接口与参数

### 2.1 regist_new_dynamic_skills(name: str) -> bool

运行时注册一个动态技能。前置校验（任一不满足返回 False）：
1. `name` 不在 dynamic_skills.json 配置中 → False
2. 配置中 `enabled` 为 False → False
3. `path` 为空 → False
4. `name` 已存在于 all_skills（同名冲突）→ False
5. `_path` 已被其他动态技能占用（路径级冲突）→ False

成功流程：`_load_skill_from_path` 加载（校验 path 与 `__init__.py` 存在 → importlib 构造包 spec → exec_module → 要求暴露 `Skill` 类 → 实例化并设置 `_path`、调 `init()`，异常回滚）→ 追加 dynamic_skills → `_aggregate_skills()` 重建总表 → 返回 True。

### 2.2 unregist_dynamic_skills(name: str) -> bool

运行时注销一个动态技能。流程：
1. `name` 不在 all_skills → False
2. 命中 base_skills → False（基础技能受保护，不可注销）
3. 在 dynamic_skills 中找到 → 调 `drop()` 后 pop(i) → `_aggregate_skills()` 重建 → 返回 True
4. 仅存在于 mcp_skills → False（MCP 不支持本接口注销）

### 2.3 reload_mcp_skills()

整体重载 MCP 技能（MCP 技能不支持单独插拔，需整体 reload）。

### 2.4 drop()

清理全部技能，并停止所有 MCP 客户端子进程（内部调用 `_mcp_client.stop_all()`）。

### 2.5 execute()

技能执行入口：`execute(name, **kwargs)` 路由到对应技能的 `execute(**kwargs)`，返回 `SkillResult`。

### 2.6 get_all_tool_descriptions() / get_all_tool_info()

遍历 all_skills，分别聚合各技能的 `get_tool_description()` / `get_tool_info()`，用于向 LLM 暴露技能/工具清单。注册或注销后通过 `_aggregate_skills()` 重建总表即立即反映到这两个接口。

## 三、动态注册具体操作步骤与示例

### 3.1 动态注册完整流程示例（以 browser 为例）

**步骤 1：在 dynamic_skills.json 中配置技能**

```json
{
  "browser": {
    "path": "C:/my/workspace/website/app/agent/skills/browser",
    "enabled": true
  }
}
```

配置字段说明：
- **name（键名）**：技能唯一标识，注册时与 all_skills 判重。
- **path**：技能包目录的绝对路径，必须包含 `__init__.py`，且模块需暴露 `Skill` 类。
- **enabled**：必须为 `true`；为 `false` 时注册直接返回 False。

**步骤 2：调用注册接口**

```python
from app.agent.api.skill_manager import skill_manager

result = skill_manager.regist_new_dynamic_skills("browser")
print(result)  # True 表示注册成功
```

注册成功后，all_skills 立即包含 "browser"，`get_all_tool_descriptions()` / `get_all_tool_info()` 随之更新。

**步骤 3：执行技能**

```python
from app.agent.api.skill_manager import SkillResult

sr: SkillResult = skill_manager.execute("browser", action="open", url="https://example.com")
if sr["success"]:
    print(sr["data"])
else:
    print(sr["error_message"])
```

### 3.2 注销示例

```python
result = skill_manager.unregist_dynamic_skills("browser")
print(result)  # True 表示注销成功；注销后 all_skills 中不再包含 browser
```

### 3.3 前置校验要点汇总

- 路径校验：path 非空、目录存在、包含 `__init__.py`。
- enabled 校验：必须为 true。
- 同名冲突：name 不得与 all_skills 中已有技能重名。
- 路径冲突：_path 不得与其他动态技能重复。
- base 保护：base 技能不可注销。

## 四、LLM 执行注意事项

1. **base 技能不可注销**：`unregist_dynamic_skills` 命中 base_skills 会返回 False，切勿尝试注销 shell / fileio 等基础技能。
2. **同名冲突规则**：base 与 dynamic 同名 → 触发 ValueError（硬冲突）；mcp 同名 → 自动改名加 "_1" 后缀（软容忍）。
3. **path 前缀一致性**：base_skills.json 中 shell 与 fileio 的 path 前缀不一致（website 根 vs fastapi_framework），配置新技能时务必使用与 skill_manager 部署位置一致的绝对路径，避免误配导致加载失败。
4. **_aggregate_skills 重建生效**：注册/注销仅修改 dynamic_skills 列表，实际生效依赖 `_aggregate_skills()` 重建 all_skills；接口内部已自动调用，无需手工触发。
5. **browser 路径缺失风险**：dynamic_skills.json 中 browser 技能的 path 指向目录在当前工程目录清单中不存在，注册启用前需先补齐目录与 `__init__.py`，否则加载会失败。
6. **mcp 技能默认未启用**：mcp_servers.json 中 interactive-shell 的 enabled=false，默认不加载 MCP 技能；启用需修改配置并调用 `reload_mcp_skills()`。
7. **技能模块契约**：动态技能包必须暴露 `Skill` 类（继承 BaseSkill 并实现 init / execute / drop / get_tool_description / get_tool_info），否则 `_load_skill_from_path` 抛错并回滚。
8. **返回值约定**：所有插拔接口返回 bool（True=成功，False=失败且不抛异常）；执行接口返回 SkillResult（success / error_message / data）。LLM 侧应依据返回值判断结果，而非依赖异常。
