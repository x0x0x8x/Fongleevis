# 动态Skill插拔注册指南

> 适用组件：`app/agent/api/skill_manager`（SkillManager 技能管理系统）
> 本文档基于对该组件源码与配置的完整探查（含 common.py / skill_main.py / mcp_client.py / mcp_server_skill.py / fileio / shell 子包及三个 JSON 注册表）编写。

## 一、组件整体说明

### 1.1 三类技能

| 类型 | 存储位置 | 加载时机 | 运行时管理 |
|------|----------|----------|-----------|
| base（基础技能） | base_skills.json | 启动时加载 | 受保护，不可注销 |
| dynamic（动态技能） | dynamic_skills.json | 启动时加载 | 支持运行时注册/注销（唯一支持插拔的类型），且持久化 |
| mcp（MCP 技能） | mcp_servers.json | 启动时加载 | 仅支持整体 reload_mcp_skills() |

- **base**：系统内置基础能力（如 shell、fileio），由 `_load_base_skills` 在初始化阶段加载；若配置为 0 个会抛出 RuntimeError。
- **dynamic**：通过注册表配置动态挂载的技能目录，可经由 `register_dynamic_skill` / `unregister_dynamic_skill`（或 HTTP 接口）在运行时插拔，是唯一支持运行时增删的技能类型。**注册与注销都会写回 `dynamic_skills.json`**；注销为**物理清除**：内存实例、配置条目与 `sys.modules` 模块缓存一并清理（不删除技能源码目录）。
- **mcp**：每个 MCP Server 封装为 1 个 Skill（name 形如 `mcp.{server_name}`），通过 JSON-RPC 2.0 / stdio 协议与子进程通信（见 mcp_client.py）。

### 1.2 核心类

- **SkillManager**（skill_main.py）：技能容器核心类。持有 `base_skills` / `dynamic_skills` / `mcp_skills` 三个 List 及聚合总表 `all_skills: Dict[str, BaseSkill]`。模块级单例 `skill_manager`，由 `init_skill_manager()` 惰性创建，模块加载时自动初始化。内部有 `_state_lock`（RLock）串行化插拔/配置读写，`_executing` 记录各技能在途执行数（执行中的动态技能拒绝注销）。
- **SkillManagerError**（skill_main.py）：动态技能管理错误，携带 `message` / `status_code` / `code`，路由层直接映射为 HTTP 状态码（400/403/404/409/500）。
- **BaseSkill**（common.py）：技能抽象基类。字段 `name: str`（子类提供）；抽象方法 5 个：`init()` / `execute(**kwargs) -> SkillResult` / `drop()` / `get_tool_description() -> dict` / `get_tool_info() -> str`。
- **SkillResult**（common.py）：TypedDict，结构为 `{success: bool, error_message: Optional[str], data: Optional[str]}`，是技能执行的统一返回类型。
- **MCPServerSkill**（mcp_server_skill.py）：`name = "mcp.{server_name}"`；字段 `_server_name` / `_tools` / `_mcp_client` / `_tool_names`；`execute(tool, args)` 路由到 MCP 工具。
- 派生技能示例：**FileIOSkill**（name="fileio"，封装 FileIO 底层，对外暴露批量操作）、**ShellSkill**（name="shell"，按平台区分 Windows cmd / Linux bash，封装 PtyShell）。

### 1.3 JSON 配置注册表

三个 JSON 文件均以 `SkillManager(config_dir=...)` 传入的配置目录为基准定位（默认 `Path(skill_main.py).parent`；测试可注入临时目录隔离）：

- **base_skills.json**：基础技能注册表，形如 `{"shell": {path: ...}, "fileio": {path: ...}}`。
- **dynamic_skills.json**：动态技能注册表，形如 `{"browser": {path: ..., enabled: false}, ...}`（当前 browser / mobile_ctrl 均为 disabled）。
- **mcp_servers.json**：MCP 服务器注册表，形如 `{"interactive-shell": {command, args, cwd, enabled}}`。

### 1.4 加载顺序

初始化顺序：`_load_base_skills` → `_load_dynamic_skills` → `_load_mcp_skills` → `_aggregate_skills`（重建 all_skills 总表并打印技能清单）。

## 二、注册/注销/插拔相关接口与参数

### 2.1 register_dynamic_skill(name: str, path: Optional[str] = None) -> dict

运行时加载/启用一个动态技能并持久化。前置校验（失败抛 `SkillManagerError`）：

1. 名称非法（仅允许字母/数字/下划线/连字符，且不以数字开头）→ 400 `invalid_name`
2. `name` 已存在于 all_skills（已加载动态技能 / 基础技能 / MCP 技能）→ 409 `already_exists`
3. `path` 提供：必须为绝对路径、目录存在且包含 `__init__.py` → 否则 400 `invalid_path`
4. `path` 为空：`name` 必须在 dynamic_skills.json 中已有配置且含 path → 否则 404 `not_configured`
5. 路径已被其他动态技能占用（配置或运行态）→ 409 `path_conflict`
6. 技能包结构/协议不合法 → 400 `load_failed`（同时清理已写入 sys.modules 的半成品模块并调用已初始化实例的 `drop()`）：
   - `__init__.py` 必须导出 `Skill` 类（不能是实例/函数），且支持无参实例化、非抽象类
   - 实例必须有 `name` 属性，非空、符合命名规则，且**与注册名一致**
   - 必须实现可调用方法：`init` / `execute` / `drop` / `get_tool_description` / `get_tool_info`
   - `init()` 不得抛异常；`get_tool_info()` 必须返回非空字符串
   - `get_tool_description()` 必须返回合法 OpenAI function 工具描述：`type="function"`、`function.name` 合法（≤64 字符）、`function.description` 非空、`function.parameters` 为 `type="object"` 且含 `properties` dict；`required` 若存在必须为字符串列表且都在 `properties` 中；整体可 JSON 序列化

成功流程：清理技能目录历史模块缓存 → `_load_skill_from_path` 加载（importlib 构造包 spec → exec_module → 要求暴露 `Skill` 类 → 实例化、调 `init()`，记录 `_path` 与 `_module_name`）→ 写回 dynamic_skills.json（`{path, enabled: true}`，同目录临时文件 + `os.replace` 原子落盘）→ 加入 dynamic_skills → `_aggregate_skills()` 重建总表。落盘失败则回滚运行态（drop + 清理模块）。返回技能条目（含 `loaded/loaded/path/enabled/tool_name/description/module_name`）。

旧接口 `regist_new_dynamic_skills(name) -> bool` 保留：内部走 `register_dynamic_skill(name)`（仅在 JSON 已有配置时可用，配置为 disabled 时会被置为 enabled），成功 True / 失败 False。

### 2.2 unregister_dynamic_skill(name: str) -> dict

运行时注销动态技能（**物理清除**）。流程：

1. 命中 base_skills → 403 `base_protected`（基础技能受保护）
2. 命中 mcp_skills → 400 `mcp_unsupported`（MCP 仅支持整体 reload）
3. 该技能有在途执行（`_executing[name] > 0`）→ 409 `in_flight`（执行结束后重试）
4. 既不在运行态也不在 dynamic_skills.json → 404 `not_found`
5. **先从 dynamic_skills.json 删除该条目并原子写回**（重启不再复活；若条目仅为 disabled 未加载，也会被清除）
6. 若技能已加载：调 `drop()` → 从 dynamic_skills 移除 → 重建 all_skills → 清理 sys.modules 中该技能模块及其子模块（按 `_module_name` 前缀 + 按源文件路径兜底清理，并 `importlib.invalidate_caches()`）

返回 `{name, removed_from_runtime, removed_from_config, purged_modules}`。仅删除注册信息与模块缓存，**不删除技能源码目录**。

旧接口 `unregist_dynamic_skills(name) -> bool` 保留，内部走上述物理清除流程。

### 2.3 reload_mcp_skills()

整体重载 MCP 技能（MCP 技能不支持单独插拔，需整体 reload）。

### 2.4 drop()

清理全部技能（不再注销动态技能条目，仅调各技能 `drop()`），并停止所有 MCP 客户端子进程（内部调用 `_mcp_client.stop_all()`）。

### 2.5 execute(skill_name, **kwargs)

技能执行入口：`execute(name, **kwargs)` 路由到对应技能的 `execute(**kwargs)`，返回 `SkillResult`。执行期间在 `_executing[name]` 计数，执行结束（finally）递减；用于阻止注销正在执行的动态技能。

### 2.6 list_dynamic_skills() / describe_all_skills()

- `list_dynamic_skills()`：合并 dynamic_skills.json 配置与运行态加载状态，返回条目列表（name/path/enabled/loaded/in_flight/module_name/tool_name/description），已加载优先排序。
- `describe_all_skills()`：返回 `{dynamic, base, mcp}` 三类技能清单，供管理界面展示。
- `get_all_tool_descriptions()` / `get_all_tool_info()`：遍历 all_skills 聚合各技能工具清单，用于向 LLM 暴露技能/工具。编排层无缓存（入口层 `goal_orchestrator.py` 每次调用实时读取），注册/注销后下一次 LLM 请求即生效。

### 2.7 HTTP 接口（routes.py）

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/agent/skills` | 列出 dynamic / base / mcp 三类技能（含加载状态、tool_name、description） |
| POST | `/agent/skills` | body `{name, path?}`：加载/启用动态技能（path 为空则用已有配置），持久化并立即生效 |
| DELETE | `/agent/skills/{name}` | 注销动态技能（物理清除：内存 + JSON + sys.modules） |

`SkillManagerError` 映射为对应 HTTP 状态码与 `detail` 文本；`success=true` 时返回 `{success, data, message?}`。

### 2.8 前端管理入口

侧栏/抽屉底栏「技能管理」按钮（MagicStick 图标，位于配置按钮左侧）打开 `SkillManagerPanel.vue`：展示动态/基础/MCP 技能列表，支持输入名称+目录加载新技能、加载已有配置、卸载动态技能（带二次确认）。移动端 `AgentHome_m.vue` 同款入口。

## 三、动态注册具体操作步骤与示例

### 3.1 动态注册完整流程示例（以 browser 为例）

**步骤 1：准备技能包目录**（必须包含 `__init__.py` 并暴露 `Skill` 类，例如 `skill_manager/browser/__init__.py`）。

**步骤 2：在线加载（任选其一）**

- HTTP：`POST /agent/skills`，body `{"name": "browser", "path": "E:/.../skill_manager/browser"}`（或前端「技能管理」面板操作）。
- Python：

```python
from app.agent.api.skill_manager import skill_manager, SkillManagerError

try:
    entry = skill_manager.register_dynamic_skill("browser", "E:/.../skill_manager/browser")
    print(entry)  # {name, path, enabled, loaded, tool_name, ...}
except SkillManagerError as e:
    print(e.status_code, e.code, e.message)
```

注册成功后，all_skills 立即包含 "browser"，`get_all_tool_descriptions()` / `get_all_tool_info()` 随之更新，下一次 LLM 请求即可见。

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
result = skill_manager.unregister_dynamic_skill("browser")
print(result)
# {'name': 'browser', 'removed_from_runtime': True, 'removed_from_config': True, 'purged_modules': [...]}
```

或 `DELETE /agent/skills/browser`。注销后 all_skills 不再包含 browser，dynamic_skills.json 不再包含该条目，sys.modules 中相关模块已清理，重启不会自动恢复。

### 3.3 前置校验要点汇总

- 名称：非空、`^[A-Za-z_][A-Za-z0-9_\-]*$`。
- 路径：绝对路径、目录存在、包含 `__init__.py`（否则 400）。
- 协议：`Skill` 类无参可实例化、`name` 与注册名一致、五个必需方法齐全、`init()` 可执行、`get_tool_description()` 必须为合法 function 工具描述（含 `parameters.properties`、`required` 不引用未定义参数、可 JSON 序列化）、`get_tool_info()` 返回非空字符串（违规统一 400 `load_failed`，并回滚实例与模块缓存）。
- enabled：`register_dynamic_skill` 会持久化为 `enabled: true`；通过旧接口 `regist_new_dynamic_skills(name)` 时也会启用 disabled 条目。
- 同名冲突：name 不得与 all_skills 中已有技能重名（409）。
- 路径冲突：path 不得与其他动态技能重复（409）。
- base 保护：base 技能不可注销（403）；MCP 不可单个注销（400）。

## 四、LLM 执行注意事项

1. **base 技能不可注销**：`unregister_dynamic_skill` 命中 base_skills 返回 403，切勿尝试注销 shell / fileio 等基础技能。
2. **同名冲突规则**：base 与 dynamic 同名 → 触发 ValueError（硬冲突）；mcp 同名 → 自动改名加 "_1" 后缀（软容忍）。注册接口会提前拦截重名。
3. **path 前缀一致性**：base_skills.json 中 shell 与 fileio 的 path 前缀不一致（website 根 vs fastapi_framework），配置新技能时务必使用与 skill_manager 部署位置一致的绝对路径，避免误配导致加载失败。
4. **_aggregate_skills 重建生效**：注册/注销内部已自动调用，无需手工触发。
5. **技能模块契约**：动态技能包必须暴露 `Skill` 类（可继承 BaseSkill 并实现 init / execute / drop / get_tool_description / get_tool_info），否则 `_load_skill_from_path` 清理半成品模块并返回失败。
6. **mcp 技能默认未启用**：mcp_servers.json 中 interactive-shell 的 enabled=false，默认不加载 MCP 技能；启用需修改配置并调用 `reload_mcp_skills()`。
7. **在途保护**：技能执行期间注销返回 409，需等待执行完成后重试；`drop()` 不会被并发调用到运行中的技能。
8. **返回值约定**：`register_dynamic_skill` / `unregister_dynamic_skill` 返回 dict，失败抛 `SkillManagerError`；旧接口 `regist_new_dynamic_skills` / `unregist_dynamic_skills` 返回 bool（失败不抛异常）；执行接口返回 SkillResult。
9. **物理清除不删源码**：注销只移除注册表条目、运行态实例与模块缓存；技能源码目录保留在磁盘，如需彻底删除请人工确认后操作。
