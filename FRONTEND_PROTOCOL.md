# Fongleevis Agent 前端对接协议

> 协议版本：`fongleevis-agent/1.0` · 适用范围：`/agent/*` · 唯一协议面，无新旧双轨

本文档是第三方前端替换/对接后端的**唯一契约**。当前内置前端 `vue-agentui` 是该协议的一个实现。后端由 `app/agent/api/protocol.py` 对 `/agent/*` 响应做统一信封归一化（顶层严格限定为 §2 的 5 个字段），并规范化 SSE 帧与负载，不改变既有业务语义。

---

## 1. 连接约定

| 项 | 约定 |
|---|---|
| Base URL | 后端根地址，如 `https://www.sweetmido.cn` 或 `http://127.0.0.1:5000`；所有端点前置 `/agent` |
| 内容类型 | 请求 `application/json`（`/agent/memory/db/import` 除外，为原始二进制）；响应 `application/json` 或 `text/event-stream` |
| 字符编码 | UTF-8 |
| 响应头 | 所有 `/agent/*` 响应带 `X-Protocol-Version: fongleevis-agent/1.0`，并暴露 `X-Request-Id` |
| 请求体上限 | `10 MB`（`SFA_MAX_CONTENT_LENGTH` 可覆盖）；`/agent/memory/db/import` 单独上限 `256 MB` |
| 允许方法 | `GET / POST / PUT / DELETE / PATCH / OPTIONS` |
| Host | 请求 `Host` 必须命中后端 `SFA_ALLOWED_HOSTS`（这是后端自身域名白名单，与前端 Origin 无关） |
| 跨域 | **`/agent/*` 允许任意独立域名前端跨域对接**；后端回显请求的 `Origin`，`Access-Control-Allow-Credentials` 不开启。其他站点路径仍走 `CORS_ALLOWED_ORIGINS` 白名单。需要收回时设 `SFA_CORS_ALLOW_ALL=0` |
| 凭据 | 默认不依赖 Cookie。配置 `SFA_AGENT_API_TOKEN` 后，除 `GET /agent/health` 外所有 `/agent/*` 请求必须带 `Authorization: Bearer <token>`；未配置则保持开放 |

### 浏览器预检

`OPTIONS /agent/chat` 等跨域预检由后端 CORS 层直接返回 200，携带：

```http
Access-Control-Allow-Origin: https://your-frontend.example
Access-Control-Allow-Methods: GET, POST, PUT, DELETE, PATCH, OPTIONS
Access-Control-Allow-Headers: Authorization, Content-Type, X-Request-Id
Access-Control-Expose-Headers: X-Request-Id
Vary: Origin
```

前端使用标准 `fetch`（不要设置 `credentials: 'include'`，除非后端另行开启凭据与 `SameSite=None`）。

---

## 2. 统一响应信封

### 成功（HTTP 2xx）

```json
{
  "protocol": "fongleevis-agent/1.0",
  "success": true,
  "data": { "...": "业务载荷" },
  "error_detail": null,
  "request_id": "a1b2c3d4e5f6..."
}
```

- `data` 恒为业务载荷，顶层**仅含** `protocol` / `success` / `data` / `error_detail` / `request_id` 五个字段，不再出现旧平铺字段（`deleted_count`、`updated_fields`、`message` 等均归一到 `data` 内）。

### 失败（HTTP 4xx / 5xx，或业务 `success: false`）

```json
{
  "protocol": "fongleevis-agent/1.0",
  "success": false,
  "data": null,
  "error_detail": {
    "code": "404",
    "message": "会话不存在",
    "request_id": "a1b2c3d4e5f6..."
  },
  "request_id": "a1b2c3d4e5f6..."
}
```

- `error_detail.code` 为业务错误码字符串或 HTTP 状态码字符串，`error_detail.message` 为可读原因。
- 错误统一读 `error_detail`，顶层不再有 `detail` / `message` / `error`。

### 非 JSON 响应例外

`GET /agent/memory/db/export`（SQLite 二进制流）与 `GET /agent/memory/attachment/{attachment_id}`（原始文件字节或纯文本）返回原始响应体，**不套 JSON 信封**，客户端不要执行 `JSON.parse`。两者仍带 `X-Protocol-Version` / `X-Request-Id` 及下载/状态头；出错时仍返回上述统一错误信封。`POST /agent/memory/db/import` 上传原始字节流，成功后仍返回统一成功信封。

### 常见状态码

| 状态码 | 含义 |
|---|---|
| 400 | 入参错误、缺少必填字段、附件格式/模型能力不匹配 |
| 401 | Bearer token 缺失或错误 |
| 403 | 非协议面路径的 Origin 不在白名单 |
| 404 | 会话/消息/技能/附件不存在 |
| 413 | 请求体超限 |
| 422 | Pydantic 参数校验失败 |
| 503 | `ConfigGuard` 判定配置与环境不匹配（`code="config_env_mismatch"`），禁止会话操作；配置/健康检查/技能端点不受阻断。`error_detail.message` 会逐项列出出错的配置键、原因与修正建议（例如 `ai_router.auth.deepseek1：…（建议：…）`），前端应原样展示；完整结构化明细见同字段中的键名与 `GET /agent/health` 的 `config_guard.issues[]` |

---

## 3. REST 端点全表（33 个）

### 3.1 会话与会话记忆（10）

| 方法 | 路径 | 请求 | `data` / 响应要点 |
|---|---|---|---|
| GET | `/agent/sessions` | `?include_metadata=true` | `SessionListItem[]` |
| POST | `/agent/sessions` | `CreateSessionRequest` | `Session`（含 `session_id`、`work_dir`、元数据） |
| GET | `/agent/sessions/{session_id}` | — | `SessionDetail`（含 `messages: ChatMessage[]`、`memory_count`） |
| PUT | `/agent/sessions/{session_id}` | `{name?, description?, tags?}` | 更新后的 `Session` 元数据 |
| DELETE | `/agent/sessions/{session_id}` | — | 级联删除会话工作目录、索引及该空间全部记忆/事件/消息；全局经验不受影响 |
| GET | `/agent/sessions/by-name/{name}` | — | 按会话名称精确查找并返回 `Session`（可选能力，不存在 404） |
| POST | `/agent/sessions/get-or-create` | `GetOrCreateSessionRequest`（`session_id` 必填） | `Session` |
| GET | `/agent/sessions/{session_id}/memories` | — | `{session_id, total, memories: {id, summary}[]}` |
| DELETE | `/agent/sessions/{session_id}/memories/{memory_id}` | — | 以用户视角的 **req/resp 最小成对区间**为原子删除，连同对应事件与衍生记忆；返回 `deleted_message_ids`、`deleted_events`、`deleted_memories` |
| DELETE | `/agent/sessions/{session_id}/memories` | — | 清空该会话全部记忆，返回 `deleted_count` |

`CreateSessionRequest`：`{session_id?, name?, description?, tags?, model?, temperature?}`。

### 3.2 聊天（1）

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| POST | `/agent/chat` | `ChatRequest` | 恒为 `text/event-stream`（SSE 事件流，**无流式/非流式开关**） |

```ts
interface ChatRequest {
  message: string | AgentContentBlock[]   // 纯文本或 text / image_url / file 内容块
  session_id: string                      // 必填，须先创建会话
  model?: string
  queued_items?: QueuedItem[]             // 前端持有的排队任务批量提交
}
```

> `ChatRequest` **不携带**上一轮任务/回复上下文（历史 `previous_task` / `previous_reply` 已随后端全链路移除）：普通消息只发 `message` + `session_id`（+ 可选 `model`），排队项按 `queued_items` 提交。请勿再附加上一轮文本，否则会造成跨会话内容串写。

**内容块格式**（`message` 为数组时，`media_content.parse_agent_message` 逐块校验，任一不合格整条请求 400）：

| 块 | 结构 | 校验要求 |
|---|---|---|
| `text` | `{"type":"text","text":"…"}` | `text` 为字符串 |
| `image_url` | `{"type":"image_url","image_url":{"url":"…"}}` | `url` 只能 `http(s)://` 或 `data:image/…;base64,…` |
| `file` | `{"type":"file","file":{"name":"报告.pdf","data":"data:application/pdf;base64,…"}}` | `data` 必须是**完整** base64 data URL：`document_content._decode_data_url` 先校验 `startswith("data:")`，再要求头部含 `;base64`。**只发剥掉头的裸 base64 会直接 400** |

文档限额：单文件 10MB、最多 5 个、合计 30MB；解析出的文本单文件上限 50k 字符、合计 150k。

> **回复非流式**：后端编排统一基于 toolcall，正式回复必须等编排完整产出后才一次性给出，因此协议不提供、也不接受流式/非流式开关（无 `stream` 字段）。SSE 通道仅用于**流式推送思考过程与执行进度**（`thinking` / `tool_progress` / `usage` / `tree` / `safe_verify` / `queued_plan` 等事件），**正式回复只认终态 `done.reply`（完整字符串）**。客户端必须始终按 SSE 消费 `/agent/chat` 响应。

`message` 支持 `{type:'text', text}`、`{type:'image_url', image_url:{url, detail?}}`、`{type:'file', file:{name, data}}`。带图片时要求当前默认模型开启 `multimodal.image`，否则返回 400 并给出可读原因。

#### 3.2.1 契约自检命令与前端构建标准

`/mock` 与 `/mock-tree` 是**协议内置的无 LLM 自检命令**，用于直接验证新前端组件与后端的对接：作为 `ChatRequest.message` 经 `POST /agent/chat` 发送，后端回放硬编码 SSE 事件序列，**不调用 LLM、不写记忆与会话历史**。它们是离线验收服务 `protocol_verify.py --serve` 的权威回放命令，也是逐组件验证渲染管线的直接手段。

| 命令 | 适用范围 | 回放内容 | 应验证的前端组件 |
|---|---|---|---|
| `/mock` | 真实后端 + 验收服务 | **单任务流全场景压力回放**（真实后端约 80 帧 SSE，覆盖单任务流事件类型；**不发射 `tree`**，树状拆解统一由 `/mock-tree` 回放）：`thinking`（普通进度 + `kind="assistant_message"` 的 `deliverable` / `chitchat` / `guidance_queued` 三种形态）、`tool_progress`（多条 shell 增量输出，含 `new_call` / `cmd`）、`queued_plan`（2 条合并执行，`remaining` 为空，避免回放结束后前端残留排队）、`usage`、`content`、`final`、`done`（其中 `content`/`final` 为兼容保留，真实业务不发射，回放用于验证前端容错） | 进度条目与长列表截断、长参数折叠、中途产物/即时回复/排回执常显、工具实时输出、用量统计、排队提示、终态回复；亦可用作产品演示 |
| `/mock-tree` | 真实后端 + 验收服务 | 深度 5、非对称分支的 14 节点树：逐层 `tree` 快照（顶层 4 个任务，任务 2 下 3 个、任务 3 下 1 个，任务 7 下 2 个、任务 10 下 2 个、任务 11 再下挂 2 个叶子于第 5 层）；含 2 条 `thinking(kind="assistant_message", msg_kind="deliverable")` 中途阶段产物（纯临时展示，不落记忆、不进后备队列，终态回复仍只认 `done.reply`） | 左侧任务树与节点详情弹窗、深层缩进/连线与横向滚动、祖先链展示（见 §4.2）、中途产物常显气泡（见 §4.1） |

验收服务另有 `__verify__`（触发 `safe_verify` 人在环往返）与 `__stream_error__`（触发 SSE `error` 终态），**仅 `protocol_verify.py --serve` 支持，真实后端不识别**，不得作为普通用户命令提示。

**`/` 指令提示标准**：聊天输入框以 `/` 开头时，前端必须弹出可支持指令提示，至少列出 `scope="protocol"` 的全部命令（当前为 `/mock`、`/mock-tree`）及各自用途；`scope="verify-service"` 的命令仅允许在验收/测试模式提示。权威清单由 `GET /__protocol_commands` 提供（每项含 `command` / `scope` / `summary` / `prompt` / `expect_events` / `llm` / `writes_memory`，顶层 `slash_prompt_scope="protocol"`），前端可内置同一份或在启动时拉取。注意：`/` 本身应只触发**前端本地提示**，不作为业务 `message` 发往后端；离线验收服务对误发的 `/` 会在 `done.reply` 兜底回传可支持指令清单，前端不应依赖该兜底。

**前端构建标准（必须遵守）**：

1. **原样透传**：`/mock`、`/mock-tree` 必须原样放入 `ChatRequest.message` 发送，不得本地拦截、改写或替换成前端自造假数据；仍须先建会话，满足 `session_id` 必填，并按 SSE 消费响应。
2. **按 §4 消费事件**：结构化事件（`usage` / `tree` / `safe_verify` / `queued_task` / `queued_plan`）的 `data` 恒为对象，不再二次 `JSON.parse`；文本事件（`thinking` / `content` / `final` / `tool_progress`）的 `data` 恒为字符串；按 `\n\n` 切帧，跳过 `: keepalive` 与 `[DONE]` 哨兵。
3. **终态唯一权威**：只认 `done.reply` 展示最终回复、`error` + `error_detail` 展示错误，`final` 为兼容事件可忽略。
4. **不依赖回放文案**：不同环境（真实后端 `mock_stream.py`、验收服务、本地视觉 mock）的 `thinking` 文本与 `done.reply` 文案允许不同；前端只应依赖**事件类型、`data` 类型与终态结构**，不得硬编码某句提示语或"任务完成汇报"文案。

### 3.3 中途控制与人在环（4）

| 方法 | 路径 | 请求 | 说明 |
|---|---|---|---|
| POST | `/agent/interrupt` | `{session_id, reason?}` | 登记软中断，编排器在最近间隙回传当前进度；无活动任务返回 404 |
| POST | `/agent/guide` | `{session_id, message}` | 非中断中途指导，进入指导队列，在下一笔 LLM 请求中由对应节点判断归属；返回 `guidance_id` / `guidance_ids` |
| POST | `/agent/guide/cancel` | `{session_id, guidance_ids, message_id?}` | 撤销未采纳的指导，返回 `canceled`、`removed_ids`、`message_deleted` |
| POST | `/agent/verify` | `{verify_id, is_safe, reason?}` | 对 SSE `safe_verify` 事件回传确认结果；`verify_id` 无效/过期返回 400 |

### 3.4 配置管理（6）

| 方法 | 路径 | 请求 | 说明 |
|---|---|---|---|
| GET | `/agent/config` | `?path=&flatten=&full=` | 取配置；`full=true` 取全量 |
| PUT | `/agent/config` | `{updates, save_to_file?}` | 规范请求体；支持点号路径；返回 `updated_fields`、`failed_fields`、`config_guard`。直接传 `updates` 字典为兼容别名，新前端不要使用 |
| POST | `/agent/config/reset` | `{keep_other_modules?}` | 重置默认配置 |
| POST | `/agent/config/reload` | `{config_path?}` | 重新加载配置文件 |
| GET | `/agent/config/default-model` | — | `{default_model}` |
| PUT | `/agent/config/default-model` | `{model}` | 设置默认模型 |

#### 3.4.1 配置项说明表

`GET /agent/config?full=true` 返回完整嵌套对象（两棵顶层树：`ai_router` 模型路由、`agent` 运行策略）；`flatten=true` 返回以点号拼接路径为键的扁平字典。前端表单/回写用点号路径最方便，`PUT /agent/config` 的 `updates` 接受点号路径（如 `agent.defaults.model`）或嵌套字典。

> - 顶层若出现 `"agent.defaults.model"` 这类**带点号的键**，是历史写入方式留下的脏数据，不生效、也不会覆盖嵌套真值，可直接忽略。
> - 路径类字段（目录）会经 `config_guard` 校验，不可创建/不可写会体现在 `failed_fields` 或 `config_guard.issues`，并按 mtime 自动重扫。`config_guard.issues[]` 每项含 `key`（配置键）、`value`（当前值）、`code`（问题码）、`severity`（`error`/`warning`）、`message`（具体原因）、`hint`（修正建议），前端可直接逐条展示；`blocked=true` 时 503 的 `error_detail.message` 也已汇总同样的 `key：message（建议：hint）` 明细。
> - `ai_router.auth` 下是**明文上游 API Key**，`GET /agent/config` 原样返回；前端只应原样回传，不要渲染、落盘或写日志。
> - 各表“默认”列取自发行仓随包的 `config.json`，不是代码里的兜底常量；运行环境实际值以 `GET /agent/config` 为准。

**agent.defaults（对话默认参数）**

| 键 | 默认 | 作用 |
|---|---|---|
| `agent.defaults.model` | `deepseek-flash` | 默认模型，必须是 `ai_router.models` 下的某个键；新建会话与 `/agent/chat` 未带 `model` 时使用。可单独用 `PUT /agent/config/default-model` 修改 |
| `agent.defaults.thinking` | `false` | 默认是否开启思考模式 |
| `agent.defaults.temperature` | `0.7` | 采样温度 |
| `agent.defaults.max_tokens` | `393216` | 单次回复最大输出 token |
| `agent.defaults.top_p` | `0.95` | 核采样 top_p |
| `agent.defaults.context_max_length` | `1024000` | 上下文长度上限，用于长内容（技能响应等）的截断判断 |
| `agent.defaults.safe_verify_timeout` | `600` | 人在环确认（SSE `safe_verify`）等待用户回传的最长秒数，超时按失败处理 |

**agent.executor / agent.planner（执行与规划策略）**

| 键 | 默认 | 作用 |
|---|---|---|
| `agent.executor.max_retries` | `10` | 执行阶段重试次数上限 |
| `agent.executor.max_verify_retries` | `100` | 校验/验收重试次数上限 |
| `agent.executor.max_tool_iterations` | `50` | 单个任务内工具调用迭代上限（防死循环） |
| `agent.executor.persist_size_threshold` | `16384` | 大内容落盘阈值（历史参数，当前实现未直接读取） |
| `agent.executor.history_compression_enabled` | `true` | 是否开启会话历史压缩 |
| `agent.executor.history_compression_threshold_token` | `768000` | 触发历史压缩的 token 阈值 |
| `agent.planner.max_depth` | `20` | 计划树最大深度 |
| `agent.planner.max_replan_limit` | `10` | 最大重规划次数 |
| `agent.planner.max_error_retry_cnt` | `3` | 规划/执行出错时的重试次数 |

**agent.root（工作目录）**

| 键 | 默认 | 作用 |
|---|---|---|
| `agent.root.default_root_dir` | `./agentspace` | 会话与项目根目录（产物默认落盘根） |
| `agent.root.default_workspace_dir` | `./temp` | 默认工作目录；任务未指定落盘位置时写这里 |

**agent.memory（记忆系统）**

| 键 | 默认 | 作用 |
|---|---|---|
| `agent.memory.backend` | `ai` | 记忆后端：`ai` = SQLite + 向量（新实现），`legacy` = 旧实现 |
| `agent.memory.model_cache_dir` | `./model_cache` | 本地向量模型缓存目录 |
| `agent.memory.docstore_dir` | `./docstore_data` | 附件文档存储（docstore）目录 |
| `agent.memory.recent.include_recent` | `false` | 是否把最近对话直接注入记忆上下文 |
| `agent.memory.recent.recent_n` | `2` | 注入的最近对话条数 |
| `agent.memory.recent.recent_max_tokens` | `1500` | 最近对话注入的 token 上限 |
| `agent.memory.recent.recent_max_size` | `8000` | 最近对话注入原文字符上限 |
| `agent.memory.extract.max_context_chars` | `800` | 提炼记忆时送给 LLM 的上下文最大字符数 |
| `agent.memory.extract.thinking_level` | `low` | 记忆提炼调用的思考等级 |
| `agent.memory.extract.llm_query_enabled` | `false` | 是否用 LLM 生成检索词（关闭时用规则生成） |
| `agent.memory.attachments.level1_bytes` | `20971520` | 附件总量超过该字节数（20MB）触发压缩 |
| `agent.memory.attachments.level2_bytes` | `83886080` | 附件总量超过该字节数（80MB）丢弃最旧附件并清理 docstore，直至回落 |
| `agent.memory.attachments.image_max_edge` | `768` | 图片附件压缩后的最长边（像素） |
| `agent.memory.attachments.image_jpeg_quality` | `78` | 图片压缩的 JPEG 质量（30–95） |
| `agent.memory.attachments.text_max_chars` | `800` | 文本附件入库保留的最大字符数 |
| `agent.memory.attachments.recall_ref_chars` | `2000` | 附件内容进入记忆引用段的字符预算 |

**agent.safety / agent.logging / agent.inspector**

| 键 | 默认 | 作用 |
|---|---|---|
| `agent.safety.enable` | `false` | 是否向编排器注入安全策略提示 |
| `agent.safety.restricted_path` | `""` | 禁止读写的目录 |
| `agent.safety.readonly_path` | `""` | 只读目录（可读不可改，配置后须真实存在） |
| `agent.safety.user_safety_config` | `""` | 追加到安全策略中的自定义规则文本 |
| `agent.logging.level` | `full` | 编排器日志级别：`full` / `compact` / `none` |
| `agent.logging.enable_thinking_log` | `true` | 是否把模型思考内容写入日志 |
| `agent.logging.goal_orchestrator_log_path` | `./log` | 编排器日志目录 |
| `agent.inspector.max_tool_calls` | `8` | 复核检察官单次最多工具调用次数 |
| `agent.inspector.max_parallel_calls` | `4` | 复核检察官工具并行调用上限 |

**ai_router.defaults / ai_router.gateway（模型路由）**

| 键 | 默认 | 作用 |
|---|---|---|
| `ai_router.defaults.reasoning_effort` | `low` | 推理力度（`low` / `medium` / `high` 等） |
| `ai_router.defaults.temperature` | `0.7` | 上游默认采样温度 |
| `ai_router.defaults.top_p` | `0.95` | 上游默认 top_p |
| `ai_router.defaults.max_tokens` | `32768` | 上游默认最大输出 token |
| `ai_router.defaults.thinking_level` | `low` | 思考等级（支持分级的模型使用） |
| `ai_router.defaults.enable_thinking` | `false` | 上游默认是否开启思考 |
| `ai_router.gateway.timeout` | `600` | 上游 HTTP 超时（秒） |
| `ai_router.gateway.max_retries` | `50` | 上游请求重试次数 |
| `ai_router.gateway.max_wait_seconds` | `30` | 限流排队的最长等待秒数，超时强制放行并告警 |
| `ai_router.gateway.fake_streaming` | `false` | 把上游非流式响应包装成流式输出（内部兼容/调试用） |
| `ai_router.gateway.log_level` | `full` | 路由调用日志级别：`full` / `compact` / `none` |
| `ai_router.gateway.persist_chunks` | `false` | 是否把流式分块落盘 |
| `ai_router.gateway.debug` | `false` | 路由调试开关 |
| `ai_router.logging.persist_to_disk` | `true` | 是否将路由日志落盘 |
| `ai_router.logging.persist_path` | `./log` | 路由日志目录 |

**ai_router.models.<模型ID>（模型定义；键名即前端模型下拉可用的模型 ID）**

| 键（相对 `ai_router.models.<ID>`） | 默认示例 | 作用 |
|---|---|---|
| `api_type` | `chat_completions` | 上游接口类型 |
| `base_url` | `https://api.deepseek.com/v1/chat/completions` | 上游请求地址 |
| `model` | `deepseek-v4-flash` | 发给上游的实际模型名 |
| `auth` | `deepseek1` | 引用 `ai_router.auth.<名称>` 的**键名**（不是密钥本身）；可为 `null` 或省略（该模型请求不带 `Authorization` 头，适用于本地网关）；多个模型可填同一个名称，实现**单 key 多模型**，详见下文「模型 ↔ Key 的引用关系」 |
| `supports_thinking` | `true` | 该模型是否支持思考参数 |
| `thinking_config.type` | `boolean` | 思考参数的形态（布尔开关等） |
| `thinking_config.param_path` | `enable_thinking` | 思考开关写入请求体的字段名 |
| `thinking_config.supports_levels` | `false` | 是否支持思考等级（多档） |
| `thinking_config.enabled_value` | `true` | 开启思考时写入的值 |
| `multimodal.image` / `audio` / `video` / `document` / `output_audio` | 见配置 | 各模态能力声明（前端据此决定是否允许附件类型） |
| `extra_body` | `{}` | 透传到上游请求体的附加字段 |

**ai_router.auth.<名称>（上游 API Key 表）**

| 键 | 说明 |
|---|---|
| `ai_router.auth.<名称>` | 上游 API Key（明文，字符串），`<名称>` 是自定的凭据名；由 `ai_router.models.<ID>.auth` 按名称引用；`GET /agent/config` 会原样返回 |

**模型 ↔ Key 的引用关系（单 key 多模型，一对多）**

`ai_router.auth` 与 `ai_router.models` 是平铺的两张表，**靠名字单向引用**：

- `ai_router.auth` 是 `凭据名 → API Key 字符串` 的映射（如 `"deepseek1": "sk-..."`）；
- `ai_router.models.<模型ID>.auth` 存的是 `ai_router.auth` 里的**键名**，不是密钥本身；
- 一个 `<名称>` 可以被任意多个模型填进各自的 `auth` 字段，即**一把 key 对应多个模型**（发行仓当前配置即如此：`deepseek-v4-flash` 与 `deepseek-flash` 的 `auth` 都是 `deepseek1`；`local-model` 无 `auth`，不发 `Authorization` 头）；一个模型只引用一个凭据名。

由此决定的编辑语义（前端实现配置表单/校验时需遵守）：

| 操作 | 影响 |
|---|---|
| 修改 `ai_router.auth.<名称>` 的值 | 所有引用该名称的模型同时生效，无需、也不应逐个模型改 |
| 新建模型并填已有的 `<名称>` | 直接复用该 key（单 key 多模型），无需复制 key |
| 删除 / 重命名 `ai_router.auth.<名称>` | 所有引用它的模型变成悬空引用，请求取凭据失败；前端若允许改名/删除凭据，必须同步更新引用它的模型的 `auth` 字段（或禁止直接改名） |
| `models.<ID>.auth` 为 `null` / 缺省 | 该模型不鉴权 |

`config_guard` 的 `model_auth_invalid` **只校验当前默认模型** `agent.defaults.model` 所引用的那一个 `<名称>`（值为空、缺失或以 `YOUR_` 开头报 error，`key` 为 `ai_router.auth.<名称>`）；**非默认模型**引用的占位 / 缺失 key 不会在 `config_guard.issues` 中报出，只有它被设为默认模型、或在 `/agent/chat` 显式指定 `model` 用到时才会暴露。前端写回 `ai_router.auth.<名称>` 时应原样回传（不要裁剪首尾空白、不把打码后的显示值当新 key 写回）。

### 3.5 动态 / 基础 / MCP 技能（3）

| 方法 | 路径 | 请求 | `data` / 响应要点 |
|---|---|---|---|
| GET | `/agent/skills` | — | `{dynamic, base, mcp}` 三类技能清单 |
| POST | `/agent/skills` | `{name, path?}` | 在线加载并启用动态技能，返回动态技能条目，立即生效 |
| DELETE | `/agent/skills/{name}` | — | 在线注销动态技能（不删源码目录），返回 `{name, ...}` |

**三类技能的划分与可操作性**：

| 组 | 来源 | 是否可装卸 | 说明 |
|---|---|---|---|
| `dynamic` | `dynamic_skills.json` + 运行态加载实例 | 可装卸（POST / DELETE） | 用户在线注册的动态技能；`enabled` 等状态同时反映配置文件与运行态 |
| `base` | `base_skills.json`（如 `shell`、`fileio`） | **只读** | 随服务启动加载的基础技能，禁止注销；只能在配置文件中改 `enabled` 并重启生效 |
| `mcp` | `mcp_servers.json` | **只读** | 外部 MCP 服务提供的技能，随服务启动加载，不支持单个注销 |

`GET /agent/skills` 的 `data`：

```ts
interface SkillBrief {
  name: string;
  loaded: boolean;
  tool_name: string | null;     // 对 LLM 暴露的 function.name
  description: string;          // 工具描述（截断至 500 字）
}

interface DynamicSkillEntry extends SkillBrief {
  path: string | null;          // 技能目录绝对路径
  enabled: boolean;             // 已加载恒为 true；未加载时取配置值
  in_flight: number;            // 当前在途执行任务数
  module_name: string | null;
}

interface SkillDescribeResponse {
  dynamic: DynamicSkillEntry[];
  base: SkillBrief[];
  mcp: SkillBrief[];
}
```

**`enabled` 开关语义（前端无需做启用/禁用 toggle）**：

- `enabled` 是**配置文件字段**（`base_skills.json` / `dynamic_skills.json` / `mcp_servers.json` 在启动时读取），**HTTP 不提供「仅切换 enabled 而不装卸」的接口**。
- 动态技能的「启用」即 `POST /agent/skills`（加载并把该配置项置 `enabled=true`，编排层实时读取 `all_skills`，立即对后续请求生效）；「停用」即 `DELETE /agent/skills/{name}`（从内存、`dynamic_skills.json` 与 `sys.modules` 中物理清除，重启不再复活，但不删技能源码目录）。
- 因此技能面板只需「加载动态技能」和「注销动态技能」两种操作，**不应给动态/基础/MCP 技能渲染启用开关**；直接改配置文件里的 `enabled` 不会在运行时生效，须重启服务。

**装卸约束与错误**：

- `POST /agent/skills`：`name` 须匹配 `^[A-Za-z_][A-Za-z0-9_\-]*$`；`path` **必须是绝对路径**且目录内含 `__init__.py` 并暴露 `Skill` 类；`path` 省略时须已在 `dynamic_skills.json` 中有 `path` 配置。名称与路径都不能与已有动态/基础/MCP 技能冲突。
- `DELETE /agent/skills/{name}`：仅允许注销动态技能，且该技能不能有在途执行。
- 常见错误：`400` 名称/路径非法、技能包加载失败、不支持单个注销 MCP 技能；`403` 试图注销基础技能；`404` 技能不存在或未配置 `path`；`409` 技能已存在、路径被占用、技能正在执行中。错误按 §2 统一信封返回。**已知缺口**：路由层虽把 `SkillManagerError` 的具体原因放进 `HTTPException.detail`，但 `app/core/errors.py:32-35` 的统一 HTTP 异常处理只按状态码取通用文案（如 400 `Bad Request`、409 `Request Error`），会覆盖该 `detail`，因此 `error_detail.message` 目前拿不到技能专属原因；前端不应依赖它展示具体错误文案。

### 3.6 健康检查（1）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/agent/health` | `{status:"healthy", gateway:"LLMGateway", total_requests, config_ok, config_guard}`；即使配置了 Bearer token 也无需鉴权 |

### 3.7 记忆可视化与管理（8）

| 方法 | 路径 | 请求 | 说明 |
|---|---|---|---|
| POST | `/agent/memory/warmup` | — | 后台预热本地向量模型，前端在线期间定时心跳保活 |
| GET | `/agent/memory/spaces` | — | 枚举记忆空间及各空间数据量；全局经验单独成组 |
| GET | `/agent/memory/timeline` | `?space_id=&offset=0&limit=200` | 单空间时间线（event + memory）+ 横向关联 + 全局经验 |
| POST | `/agent/memory/update` | `{space_id, kind, id, content}`，`kind ∈ memory/event/experience` | 编辑正文；memory 类型会重新编码并重建索引 |
| POST | `/agent/memory/delete` | `{space_id, memory_ids?, event_ids?, exp_ids?}` | 选择性删除并级联清理关联边、重建索引；**防泄露边界见 §3.7.2** |
| GET | `/agent/memory/attachment/{attachment_id}` | `?download=0|1&mode=file|text` | 取附件文件/提取文本；响应头 `X-Attachment-State: exact|fuzzy`、`X-Attachment-Mode` |
| GET | `/agent/memory/db/export` | — | 下载单个 SQLite 记忆库文件 |
| POST | `/agent/memory/db/import` | 原始 `.db` 字节流（≤256MB） | 整库替换当前记忆（不做合并），高权限操作 |

#### 3.7.1 记忆可视化响应结构（均位于 `data` 内）

`GET /agent/memory/spaces`：

```ts
interface MemorySpace {
  space_id: string;
  space_name: string;
  event_count: number;
  memory_count: number;
  message_count: number;
  experience_count: number;
  is_global_experience?: boolean;   // 仅全局经验组（space_id = "__global_experience__"）为 true
}

interface MemorySpacesData {
  success: boolean;                 // 记忆服务层字段，与信封 success 同义；客户端以信封 success 为准
  total: number;
  spaces: MemorySpace[];
}
```

`GET /agent/memory/timeline?space_id=<id>&offset=0&limit=200`（`space_id` 必填，空间不存在返回 404；`offset ≥ 0`，`limit` 取值 1–1000，默认 200）：

```ts
interface TimelineMemory {
  memory_id: number;
  timestamp: number;                // Unix 秒（浮点）
  content: string;                  // 记忆点正文
  memory_type: number;
}

interface TimelineAttachment {
  attachment_id: number;
  kind: string;                     // 如 image / file / audio 等
  name: string | null;
  mime: string | null;
  storage_mime: string | null;
  size_bytes: number;               // 库内存储大小（fuzzy 后可能小于原件）
  raw_size_bytes: number;           // 原件大小
  width: number | null;
  height: number | null;
  preview_width: number | null;
  preview_height: number | null;
  compressed: 0 | 1;                // 1 = fuzzy（原件已降级替换），0 = exact
  doc_id: string | null;
  has_content: boolean;             // 可请求 /agent/memory/attachment/{id}?mode=file 取原文件
  has_text: boolean;                // 可请求 /agent/memory/attachment/{id}?mode=text 取提取文本
}

interface TimelineEventNode {
  kind: 'event';
  event_id: number;
  timestamp: number;
  task_id: number | null;           // null = 游离事件（不隶属任何顶层任务）
  content: string;                  // 事件原文 raw_content
  memories: TimelineMemory[];       // 该 event 下衍生的记忆点
  attachments: TimelineAttachment[]; // 附件元信息（不含二进制/正文）
}

interface TimelineExperience {
  kind: 'experience';
  exp_id: number;
  timestamp: number;
  content: string;
  token_count: number;
}

interface TimelineLink {
  from: string;                     // memory_id 的字符串形式
  to: string;
  count: number;                    // 共现/关联次数
}

interface MemoryTimelineData {
  success: boolean;                 // 记忆服务层字段；客户端以信封 success 为准
  space_id: string;
  total_events: number;             // 该空间 event 总数（用于分页）
  offset: number;
  limit: number;
  nodes: TimelineEventNode[];       // 仅 event 节点，按 timestamp 升序、event_id 升序
  experiences: TimelineExperience[]; // 全局经验：仅 offset=0 的第一页返回，最多 100 条
  links: TimelineLink[];            // 该空间全部横向关联边，按 count 降序（不受分页影响）
}
```

- **分页按 event 计**：`nodes` 只包含 event 节点，每条 event 自带其 `memories` 与 `attachments`；`total_events` 是空间内 event 总数，与 `nodes.length` 不同。
- **经验与关联边不是节点**：`experiences` 只在第一页（`offset=0`）附带；`links` 每次返回该空间全部关联边，前端可只渲染两端都在当前页节点内的边。
- **编辑** `POST /agent/memory/update` 的 `data`：`{success, kind, id}`（`id` 为被编辑条目数字 ID）；**删除** `POST /agent/memory/delete` 的 `data`：`{success, deleted: {memories, events, experiences, links}}`，各项为实际删除条数（删除 memory/event 会级联清理关联边并重建该空间索引）。
- 上述 `data.success` 为记忆服务层自带字段，与信封顶层 `success` 同义但独立；统一以**信封**`success` 判断成败、从 `data` 取业务字段。

#### 3.7.2 删除口径与防泄露边界（前端必须遵守）

用户前端只可见「一问一答」这对 req/resp，后端 `ai_event.raw_content`（原文）与 `ai_memory`（记忆点）对用户不可见。**删除必须以最小成对交互为原子单位**：若只删可见部分而留下不可见原文/记忆，后续召回时原文会作为 `event_raw` 带回，造成已删内容泄露（详见 §3.1 的 `DELETE /agent/sessions/{session_id}/memories/{memory_id}`）。

`POST /agent/memory/delete` 是记忆可视化管理的选择性删除，其实际删除范围为：

| 参数 | 实际删除 | 是否足以防泄露 |
|---|---|---|
| `memory_ids` | 仅 `ai_memory` 行与 `memory_links` 关联边，**不删父 `ai_event.raw_content`** | **否**：原文仍留在库中，可被召回带回；前端不得用「单删记忆点」冒充删除一整轮交互 |
| `event_ids` | `ai_event` 原文 + 其下全部 `ai_memory`、`ai_attachment` 与关联边（不删会话表 `ai_message`） | 是（针对不可见原文与记忆）；若要连同会话消息一起成对删除，应走 §3.1 的会话记忆删除接口 |
| `exp_ids` | `ai_experience` 全局经验（独立存储，不挂在事件下） | 与事件原文无关 |

因此：在记忆时间线/可视化界面提供删除时，**对普通记忆点应按其所属 `event_id` 删除整条事件（或引导到会话的成对删除接口），不要只提交 `memory_ids` 单删**；全局经验可按 `exp_ids` 独立删除。

**消息级能力边界（现状，非文档遗漏）**：协议只有「按轮删除」与「清空会话全部记忆」两个删除端点，没有单条消息删除；`POST /agent/chat` 也没有编辑重发、引用重跑或分支回退之类的参数，`done` 只返回 `success` / `reply`，不含本轮 `message_id`。因此前端只能对**已落库的历史消息**提供删除（删除单位=该消息所属的一整轮问答），实时发出的气泡要等刷新出历史后才可删；单条删除、编辑重发属于后端能力缺失，需先补接口与语义（编辑会破坏成对关系与记忆一致性），不能靠前端拼凑。

---

## 4. SSE 事件协议（`POST /agent/chat`，恒为 `text/event-stream`）

> `/agent/chat` 没有流式/非流式开关：响应恒为 SSE。**流式的是思考与执行过程，不是正式回复**——正式回复经 toolcall 编排完整产出后，由终态 `done.reply` 一次性完整给出。前端把 SSE 当作"过程事件 + 终态完整结果"的通道即可，不应假设回复正文会逐字增量推送。

帧格式：每行 `data: <JSON>\n\n`；保活注释行 `: keepalive\n\n` 每约 10 秒发送，客户端直接忽略；流结束以 `done` 或 `error` 事件为终态（也兼容 `[DONE]` 哨兵）。

**负载统一规则**：结构化事件的 `data` 恒为 JSON 对象（不再双重编码为 JSON 字符串），文本事件的 `data` 恒为字符串。所有 JSON 事件帧带 `protocol` 与 `request_id` 字段，与 REST 信封一致。

| `type` | `data` 类型 | 说明 |
|---|---|---|
| `thinking` | `string` | 执行进度文本（可折叠日志）。当顶层 `kind="assistant_message"` 时为**独立正式助手消息**（中途插话/阶段产物/提前交付），应常显，见 §4.1 |
| `content` | `string` | 文本片段事件（仅兼容保留：**真实后端不发射**；`/mock` 回放会发送以验证前端容错，前端可安全忽略，不得当作正式回复） |
| `usage` | 对象 `{total_tokens, total_time, call_count}` | LLM 调用统计；`total_time` 单位是**秒**（`time.time()` 差值），前端不得再当毫秒除 1000 |
| `final` | `string` | 兼容保留事件（真实业务不发射；`/mock` 回放会发送以验证前端容错），新前端忽略即可；终态唯一权威是 `done.reply` |
| `tree` | 对象 `TreeState` | 任务拆解与执行树快照（单层）。树可能很深且非对称，客户端必须按任意深度处理，见 §4.2 |
| `tool_progress` | `string`（增量文本） | 长耗时工具实时输出；顶层另有 `tool`、`tool_call_id`、`new_call`、`cmd`、`percent` |
| `safe_verify` | 对象 `SafeVerifyPayload` | 高风险操作确认 / 人类在环通知，见 §5 |
| `queued_task` | 保留事件类型 | 兼容保留；当前后端不主动发射，新前端无需依赖 |
| `queued_plan` | 对象 `{selected_ids, merged_instruction, remaining, reason, fallback}` | 排队任务仲裁结果；`remaining` 打回前端继续排队 |
| `done` | 无 `data`，顶层 `success: boolean`、`reply: string` | **终态**。收到后结束本次流并展示最终回复 |
| `error` | 无 `data`，顶层 `error: string`、`error_detail: ErrorDetail` | **终态**。展示错误原因并结束流 |

每条事件的公共字段：`{type, data, percent, protocol, request_id, ...}`；`percent` 为 `number | null`。

### 4.0 错误路径与终态

- **流启动失败**：HTTP 非 2xx，响应体为 §2 统一错误信封（带 `error_detail`），不会出现 SSE 帧。
- **流中失败**：HTTP 200 + `text/event-stream`，以 `error` 事件收尾（带 `error` 与 `error_detail`）。客户端必须同时处理这两条路径。
- **正常收尾**：`done` 事件，`reply` 恒为字符串；收到 `done` 或 `error` 后应立即关闭读取并结束本次会话回合。

### 4.1 中途插话 / 多产物提前交付

复用 `thinking` 通道，用顶层 `kind="assistant_message"` 区分普通进度日志：

```json
{
  "type": "thinking",
  "data": "阶段性产物正文",
  "percent": null,
  "kind": "assistant_message",
  "message_id": "am_1a2b3c4d5e6f",
  "msg_kind": "deliverable",
  "status": "running",
  "task_id": 3,
  "created_at": 1767000000.123,
  "attachments": [],
  "protocol": "fongleevis-agent/1.0"
}
```

`msg_kind` 取值：`deliverable`（阶段产物，展示气泡）、`guidance_ack` / `guidance_adopted` / `guidance_queued` / `guidance_forwarded`（指导相关回执，通常不展示独立气泡）、`chitchat`（任务中即时闲聊回复）。`status` 为 `running | done`。这些都是**纯临时展示**：阶段产物只随 SSE 气泡常显，不落记忆、不进后备队列，也不会作为下一轮上下文；后备队列只接收用户中途指导。

### 4.2 任务树（`tree`）：结构可能很深且非对称，客户端不得假设固定层数

`tree` 事件的 `data` 是**某一层级的快照**，不是整棵树的平铺列表；多次 `tree` 事件按 `parent_id` 拼装成一棵树。**树深没有“只有 2 层”的上限**（真实后端受 `agent.planner.max_depth` 限制，默认 20），且同层分支数可能不对称：有的分支继续下拆、有的已是叶子。

```ts
export interface TreeTask {
  id: number | string;
  description: string;
  output_type?: '中间' | '交付';
}

export interface TreeState {
  depth: number;                     // 本次快照的层级，1 为顶层；无固定上限
  cur_id: number | string | null;    // 当前执行中的任务 id；null 表示本层子任务已全部结束
  parent_id: number | string;        // 本层任务挂载的父任务 id；0 表示根（顶层）
  cur_task: string;                  // 当前任务描述
  parent_task: string;               // 父任务描述
  task_list: TreeTask[];             // 本层全部同级任务
  task_list_id: (number | string)[]; // 与 task_list 一一对应的 id
  subtasks_done?: boolean;           // 本层子任务是否全部结束（进入汇总）
  plan_revision?: number;            // 重规划版本号；变化表示该层任务列表被修订
  msg_chunk?: string;                // 保留字段，通常为空串
}
```

拼装与更新规则：

- 用 `task_list` 建立/更新 `parent_id` 下的节点；`parent_id=0` 为顶层。同一层会随 `cur_id` 变化重复发送多次，**以 `id` 为主键合并**，按 `cur_id` 在 `task_list` 中的位置标出当前 / 已完成态；不要按 `cur_task` 文本匹配，也不要重复创建子树。
- `cur_id=null` 或 `subtasks_done=true`：该层全部节点视为已完成；之后后端可能回到父层继续发送更浅的 `tree` 快照（例如 4 层完成后回到 `depth=1`）。
- `plan_revision` 变大：该层 `task_list` 已被重规划替换，按新列表重建该层节点，而不是追加重复节点。
- `TreeState` 只给本层 `task_list` 与直接父描述 `parent_task`，**不携带完整祖先链**；前端须缓存已收到的各层快照、维护 `id → {parent_id, description}` 映射，据此沿 `parent_id` 向上重建完整层级路径，供节点详情弹窗展示（见下文第 3 条）。

**深度与形态提示（前端必须处理）**：

1. **树可能很深**：自检命令 `/mock-tree` 回放的就是 **深度 5、14 节点、非对称分支** 的树（顶层 4 个任务，任务 2 挂 3 个、任务 3 挂 1 个；任务 7 挂 2 个；任务 10 挂 2 个；任务 11 再挂 2 个叶子到第 5 层，另一分支任务 12 留在第 4 层）。真实任务在 `agent.planner.max_depth`（默认 20）以内还可能更深，前端不得写死层级数。`tree` 事件只来自真实树状编排任务与 `/mock-tree`，`/mock` 单任务流回放**不发射** `tree`（发送 `/mock` 后右侧不应出现任务树节点）。
2. **树可能不对称**：同一层里有的分支继续下拆、有的已经是叶子，同层子任务数从 1 到 N 不等；不要假设各分支等高，也不要为父节点预留固定子节点数量。
3. **布局必须递归 / 迭代**：按 `depth` 计算缩进、父子连线与节点坐标；禁止写死两层布局、固定画布高度或固定节点宽度。深树或宽层时应提供横向 / 纵向滚动、缩放或折叠；节点卡片可截断标题，但点击后的详情弹窗应展示完整层级路径（祖先链）与完整描述。

---

## 5. 人在环确认往返（HITL）

后端发出 `safe_verify` 事件，解析 `data` 得到：

```json
{
  "verify_id": "随机 URL-safe 字符串",
  "timeout": 600,
  "kind": "approval",
  "severity": "warning",
  "title": "安全审查",
  "subtitle": "高风险操作等待你的确认",
  "reason": "纯文本原因",
  "blocks": [{ "type": "text", "text": "..." }],
  "details": [{ "label": "工具", "value": "shell", "code": true }],
  "actions": [{ "id": "...", "label": "...", "result": true }]
}
```

- `kind`：`approval | notice | request_media ...`；`severity`：`info | warning | danger | success`。
- `blocks` 支持 `text`、`image_url`、`file`、`audio_url`、`video_url`。
- `details` 中的敏感键（password/token/secret/authorization/cookie 等）由后端替换为 `***`。
- 客户端在 `timeout` 秒内调用 `POST /agent/verify` 提交 `{verify_id, is_safe, reason}`；后端阻塞等待该回调（服务端超时比 `timeout` 多 2 秒），超时视为拒绝。前端超时也可主动提交 `is_safe: false`。
- 预定义安全规则之外的操作**不弹窗打扰用户**，任务正常完成。

---

## 6. 推荐对接时序

1. `POST /agent/sessions/get-or-create` 取得 `session_id`。
2. `POST /agent/chat`（恒返回 SSE）并用 `ReadableStream` 逐帧解析；按 §4 表格分发事件，最终回复只取 `done.reply`。
3. 任务运行中允许用户发消息：
   - 需要停止 → `POST /agent/interrupt`；
   - 需要补充/修正而继续运行 → `POST /agent/guide`；
   - 撤销未采纳指导 → `POST /agent/guide/cancel`。
4. 收到 `safe_verify` → 展示确认组件 → `POST /agent/verify` 回传。
5. 收到 `done` → 用 `reply` 结束当前回复气泡；若本地还有排队消息，把剩余项通过下一次 `/agent/chat` 的 `queued_items` 提交，由后端仲裁合并。

完整 TypeScript 类型见同目录 [`protocol.d.ts`](./protocol.d.ts)。

---

## 7. 变更与兼容原则

- **一份协议**：不存在旧版/新版协议并存；内置前端与任何第三方前端面向同一契约。
- **严格信封**：`protocol`、`data`、`error_detail`、`X-Protocol-Version` 是唯一契约；REST 响应顶层不再保留旧平铺字段，业务字段一律在 `data` 内，错误一律在 `error_detail` 内。
- **可收回的跨域开关**：`SFA_CORS_ALLOW_ALL=0` 关闭 `/agent/*` 任意 Origin 放行；`SFA_AGENT_API_TOKEN` 开启 Bearer 鉴权。

---

## 8. 纯离线验证与第三方前端能力验收

零第三方依赖、不连真实后端、不调用 LLM、不需要真实 key、不写磁盘：

| 文件 | 作用 |
|---|---|
| [`protocol_verify.py`](./protocol_verify.py) | 默认一键协议自检；`--serve` 前台起离线 mock 服务、接收前端请求并按 case 清单出验收结论 |
| [`protocol_cases.json`](./protocol_cases.json) | 事先写好的能力验收 case 清单（4 必须 + 11 补充），可复制自建 |
| [`protocol_probe.js`](./protocol_probe.js) | **可选**深度校验：前端引入后校验响应信封、字段读取路径与 SSE 帧 |

### 8.1 协议自检（验后端与参考实现）

```bash
python protocol_verify.py                       # 33 端点 + SSE 全事件 + CORS + 鉴权 + 错误信封 + 真实中间件锚定
python protocol_verify.py --token demo-token     # 同时验证 Bearer 鉴权分支
```

逐项输出 `[PASS]` / `[FAIL]`，全过退出码 `0`。若本机存在 `fastapi_framework/app/agent/api/protocol.py`，会把典型响应与 SSE 帧喂给真实后端 `normalize_json` / `_normalize_sse_line`，确认与协议一致。

### 8.2 验收第三方前端（case 驱动，不要求改前端代码）

```bash
python protocol_verify.py --serve [--port 5055] [--token demo-token] [--cases my_cases.json]
```

机制：服务脚本只观察前端实际发出的 `/agent/*` 请求（方法、路径、请求体、是否消费到 SSE 终态、请求头合规性），按 case 清单映射到功能项并分级判定。**前端不需要引入任何探针或改代码**。

1. 把前端 Base URL 指向 `http://127.0.0.1:<port>`。
2. `GET /__protocol_cases` 取出 case 清单，按每条 `hint` 操作前端（例如「输入框输入 `/` 核对指令提示」「发送 `/mock` 或 `/mock-tree`」「任务中点停止」）；`GET /__protocol_commands` 取出权威指令清单，核对 `/` 提示是否包含全部 `scope="protocol"` 命令。
3. `GET /__protocol_audit` 查看结论（Ctrl+C 退出时也会自动打印，退出码 `0`=PASS / `2`=FAIL）。输出包含：**验收结论、已实现功能列表及请求证据、未提供的必须功能、未提供的补充功能**，以及 33 端点覆盖明细与请求违规。

判定分级：

- **必须功能（`required`）**任一缺失 → `FAIL（前端不可用）`，例如连 `POST /agent/chat` 都没对接上；
- 必须功能全过、仅**补充功能（`optional`）**有缺 → `PASS WITH WARNINGS（可用，但缺少补充功能）`，例如没接任务树 `tree` 事件；
- 全部通过 → `PASS`。

默认 case 清单（`protocol_cases.json`，可 `--cases` 自建或覆盖）：

| 分级 | case |
|---|---|
| 必须（4） | `R01` 会话建立与恢复 · `R02` 会话列表/详情 · `R03` 发起对话 · `R04` 流式对话并消费 `done` 终态 |
| 补充（12） | `O01` 中途打断 · `O02` 中途指导/撤销 · `O03` 人在环确认 · `O04` 任务树展示 · `O05` 记忆时间线/空间 · `O06` 会话记忆查看/删除 · `O07` 动态技能装卸 · `O08` 配置管理 · `O09` 附件与记忆库导入导出 · `O10` 排队任务提交 · `O11` 记忆条目编辑/删除 · `O12` `/` 指令提示与 `/mock` 完整事件流自检 |

自建 case 格式（每个 case 命中的端点模板可用 `_template_path` 形式，如 `/agent/sessions/{session_id}`）：

```json
{
  "cases": [{
    "id": "R03", "name": "发起对话", "tier": "required",
    "hint": "在输入框发送一条普通消息",
    "expect": {
      "any": ["POST /agent/chat"],
      "body_contains": ["\"message\"", "\"session_id\""],
      "sse_terminal": true
    }
  }]
}
```

`expect` 字段：`any` 命中任一端点模板；`body_contains` 要求请求体包含全部指定子串；`sse_terminal` 要求该请求流成功写到 `done` / `error` 终态。

`--serve` 下 `POST /agent/chat` 的离线测试指令及 `/` 提示标准见 §3.2.1；机器可读清单由 `GET /__protocol_commands` 提供。

### 8.3 可选深度校验（验前端解析层）

若前端愿意引入 [`protocol_probe.js`](./protocol_probe.js)，可额外捕获「响应解析是否合规」，包括误读已删除的旧平铺字段（`deleted_count` / `updated_fields` / `message` / `error` / `detail`）：

```js
import { installProtocolProbe } from './protocol_probe.js';
const probe = installProtocolProbe({ reportUrl: 'http://127.0.0.1:5055/__protocol_probe' });
// 跑完操作后：
await probe.flush();
```

上报结果并入 `/__protocol_audit`，作为请求证据之外的解析层佐证；不引入不影响 8.2 的能力分级结论。
