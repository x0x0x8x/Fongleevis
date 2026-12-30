/**
 * Fongleevis Agent 前端对接协议类型定义
 * 对应 FRONTEND_PROTOCOL.md · protocol: "fongleevis-agent/1.0"
 * 所有 /agent/* 端点均适用统一响应信封与 SSE 事件联合类型。
 */

export const PROTOCOL_VERSION = 'fongleevis-agent/1.0' as const;

// ==================== 统一响应信封 ====================

export interface ErrorDetail {
  code: string;
  message: string;
  request_id: string;
}

export interface ApiEnvelope<T> {
  protocol: typeof PROTOCOL_VERSION;
  success: boolean;
  data: T | null;
  error_detail: ErrorDetail | null;
  request_id: string;
}

// ==================== 通用业务对象 ====================

export type AgentContentBlock =
  | { type: 'text'; text: string }
  | { type: 'image_url'; image_url: { url: string; detail?: string } }
  | { type: 'file'; file: { name: string; data: string } };

export type AgentMessageInput = string | AgentContentBlock[];

export interface SessionMeta {
  name: string;
  description: string;
  tags: string[];
  created_at: string | null;
  updated_at: string | null;
  memory_count?: number;
}

export interface Session extends SessionMeta {
  session_id: string;
  work_dir: string;
}

export interface SessionListItem extends Partial<SessionMeta> {
  session_id: string;
  work_dir?: string;
  exists?: boolean;
  in_memory?: boolean;
}

export interface ChatMessage {
  role: 'user' | 'assistant' | 'system' | 'tool';
  content: string;
  summary?: string;
  created_at?: string;
  task_id?: number | null;
  req_id?: string | null;
  thinking?: string;
  images?: string[];
  attachments?: { name: string; size: number }[];
  tool_calls?: any[];
  tool_call_id?: string;
  stats?: { call_count?: number; total_tokens: number; total_time: number };
}

export interface SessionDetail extends SessionMeta {
  session_id: string;
  work_dir: string;
  messages: ChatMessage[];
}

export interface MemorySummary {
  id: string;
  summary: string;
}

export interface CreateSessionRequest {
  session_id?: string;
  name?: string;
  description?: string;
  tags?: string[];
  model?: string;
  temperature?: number;
}

export interface GetOrCreateSessionRequest extends CreateSessionRequest {
  session_id: string;
}

export interface UpdateSessionRequest {
  name?: string;
  description?: string;
  tags?: string[];
}

export interface QueuedItem {
  id: string;
  content: string;
  created_at?: number;
  origin?: string;
}

export interface ChatRequest {
  message: AgentMessageInput;
  session_id: string;
  model?: string;
  queued_items?: QueuedItem[];
}

/** 已废弃：协议无流式/非流式开关，/agent/chat 恒返回 SSE，正式回复取 done.reply。保留类型仅为平滑迁移。 */
export interface ChatSyncData {
  content: string;
  stats: { llm_call_count?: number; llm_total_tokens?: number; llm_total_time?: number };
  session_id: string;
}

// ==================== 中途控制 / 安全校验 ====================

export interface InterruptRequest { session_id: string; reason?: string; }
export interface InterruptData { session_id: string; active_turns: number; message: string; }

export interface GuideRequest { session_id: string; message: string; }
export interface GuideData {
  session_id: string;
  guidance_id: string | null;
  guidance_ids: string[];
  message_id: string | null;
  active_turns: number;
  message: string;
}

export interface GuideCancelRequest {
  session_id: string;
  guidance_ids: string[];
  message_id?: string | null;
}
export interface GuideCancelData {
  session_id: string;
  canceled: boolean;
  removed_ids: string[];
  message_deleted: boolean;
}

export interface VerifyRequest { verify_id: string; is_safe: boolean; reason?: string; }

export type SafeVerifyBlock =
  | { type: 'text'; text: string }
  | { type: 'image_url'; image_url: { url: string } }
  | { type: 'file'; file: { name: string; url?: string; size?: number; mime?: string } }
  | { type: 'audio_url'; audio_url: { url: string } }
  | { type: 'video_url'; video_url: { url: string } };

export interface SafeVerifyAction {
  id: string;
  label: string;
  result: boolean;
  variant?: 'primary' | 'secondary' | 'danger';
}

export interface SafeVerifyPayload {
  verify_id: string;
  timeout: number;
  kind: 'approval' | 'notice' | 'request_media' | (string & {});
  severity: 'info' | 'warning' | 'danger' | 'success';
  title: string;
  subtitle: string;
  reason: string;
  blocks: SafeVerifyBlock[];
  details?: { label: string; value: string; code?: boolean }[];
  actions?: SafeVerifyAction[];
}

// ==================== 配置 / 技能 / 健康 ====================

export interface ConfigUpdateRequest {
  updates?: Record<string, any>;
  save_to_file?: boolean;
}

export interface ConfigGuardIssue {
  key: string;
  value: any;
  code: string;
  severity: 'error' | 'warning';
  message: string;
  hint: string;
}

export interface ConfigGuardState {
  ok: boolean;
  blocked: boolean;
  scanned_at: string;
  config_path?: string;
  errors?: number;
  warnings?: number;
  issues: ConfigGuardIssue[];
}

export interface ConfigUpdateData {
  updated_fields: string[];
  failed_fields: string[];
  config_guard: ConfigGuardState;
}

/** 基础/MCP 技能条目（只读，不可通过 HTTP 装卸） */
export interface SkillBrief {
  name: string;
  loaded: boolean;
  /** 对 LLM 暴露的 function.name */
  tool_name: string | null;
  /** 工具描述，截断至 500 字 */
  description: string;
}

/** 动态技能条目（可通过 POST/DELETE /agent/skills 装卸） */
export interface DynamicSkillEntry extends SkillBrief {
  /** 技能目录绝对路径 */
  path: string | null;
  /** 已加载恒为 true；未加载时取 dynamic_skills.json 中的配置值（非 HTTP 可写开关） */
  enabled: boolean;
  /** 当前在途执行任务数 */
  in_flight: number;
  module_name: string | null;
}

/** 兼容旧字段：动态条目用 DynamicSkillEntry，基础/MCP 用 SkillBrief */
export interface SkillEntry {
  name: string;
  loaded?: boolean;
  path?: string | null;
  enabled?: boolean;
  in_flight?: number;
  module_name?: string | null;
  tool_name?: string | null;
  description?: string;
  [key: string]: any;
}

/** GET /agent/skills 的 data；注意第三组键名是 base，不是 basic */
export interface SkillDescribeResponse {
  dynamic: DynamicSkillEntry[];
  base: SkillBrief[];
  mcp: SkillBrief[];
  [key: string]: any;
}

export interface HealthData {
  status: 'healthy';
  gateway: string;
  total_requests: number;
  config_ok: boolean;
  config_guard: ConfigGuardState;
}

// ==================== 记忆可视化 ====================

export interface MemorySpace {
  space_id: string;
  space_name: string;
  event_count: number;
  memory_count: number;
  message_count: number;
  experience_count: number;
  /** 仅全局经验组（space_id = "__global_experience__"）为 true */
  is_global_experience?: boolean;
}

export interface MemorySpacesData {
  /** 记忆服务层字段，与信封 success 同义；客户端以信封 success 为准 */
  success: boolean;
  total: number;
  spaces: MemorySpace[];
}

export interface TimelineMemory {
  memory_id: number;
  /** Unix 秒（浮点） */
  timestamp: number;
  content: string;
  memory_type: number;
}

export interface TimelineAttachment {
  attachment_id: number;
  kind: string;
  name: string | null;
  mime: string | null;
  storage_mime: string | null;
  size_bytes: number;
  raw_size_bytes: number;
  width: number | null;
  height: number | null;
  preview_width: number | null;
  preview_height: number | null;
  /** 1 = fuzzy（原件已降级替换），0 = exact */
  compressed: 0 | 1;
  doc_id: string | null;
  has_content: boolean;
  has_text: boolean;
}

export interface TimelineEventNode {
  kind: 'event';
  event_id: number;
  timestamp: number;
  /** null = 游离事件（不隶属任何顶层任务） */
  task_id: number | null;
  content: string;
  memories: TimelineMemory[];
  attachments: TimelineAttachment[];
}

export interface TimelineExperience {
  kind: 'experience';
  exp_id: number;
  timestamp: number;
  content: string;
  token_count: number;
}

export interface TimelineLink {
  /** memory_id 的字符串形式 */
  from: string;
  to: string;
  count: number;
}

export interface MemoryTimelineData {
  /** 记忆服务层字段；客户端以信封 success 为准 */
  success: boolean;
  space_id: string;
  total_events: number;
  offset: number;
  limit: number;
  /** 仅 event 节点，按 timestamp 升序、event_id 升序 */
  nodes: TimelineEventNode[];
  /** 仅 offset=0 的第一页返回，最多 100 条 */
  experiences: TimelineExperience[];
  /** 该空间全部横向关联边，按 count 降序（不受分页影响） */
  links: TimelineLink[];
}

export interface MemoryUpdateRequest {
  space_id: string;
  kind: 'memory' | 'event' | 'experience';
  id: number;
  content: string;
}
export interface MemoryUpdateData {
  success: boolean;
  kind: string;
  id: number;
}
export interface MemoryDeleteRequest {
  space_id: string;
  memory_ids?: number[];
  event_ids?: number[];
  exp_ids?: number[];
}
/**
 * POST /agent/memory/delete 的响应。
 * 注意防泄露边界：只传 memory_ids 不会删除父 event.raw_content，
 * 不可用于删除整轮交互；应按 event_ids 删除整条事件，
 * 或走会话成对接口 DELETE /agent/sessions/{id}/memories/{mid}（见协议 §3.7.2）。
 */
export interface MemoryDeleteData {
  success: boolean;
  deleted: { memories: number; events: number; experiences: number; links: number };
}

// ==================== SSE 事件联合类型 ====================

export interface SseCommon {
  percent?: number | null;
  protocol: typeof PROTOCOL_VERSION;
  request_id: string;
}

export interface SseThinking extends SseCommon {
  type: 'thinking';
  data: string;
  /** 存在且为 assistant_message 时，代表独立正式助手消息（中途插话/阶段产物） */
  kind?: 'assistant_message';
  message_id?: string;
  msg_kind?:
    | 'deliverable'
    | 'guidance_ack'
    | 'guidance_adopted'
    | 'guidance_queued'
    | 'guidance_forwarded'
    | 'chitchat';
  status?: 'running' | 'done';
  task_id?: number | null;
  created_at?: number;
  note?: string;
  attachments?: any[];
  guidance_id?: string;
}

/** 仅兼容保留：真实后端不发射 content 事件（/mock 回放会发送以验证前端容错），可安全忽略，正式回复只认 done.reply */
export interface SseContent extends SseCommon { type: 'content'; data: string; }
export interface SseUsage extends SseCommon {
  type: 'usage';
  data: UsageStats;
}
export interface UsageStats { total_tokens: number; total_time: number; call_count: number; }

/** 兼容保留事件（真实业务不发射；/mock 回放会发送以验证容错）：终态以 done.reply 为唯一权威，新前端可忽略 */
export interface SseFinal extends SseCommon { type: 'final'; data: string; }
export interface TreeTask {
  id: number | string;
  description: string;
  output_type?: '中间' | '交付';
}

/** `tree` 事件负载：某一层级的一次快照（不是整棵树）。深度无固定上限（受 agent.planner.max_depth 限制），分支可能非对称，见 §4.2 */
export interface TreeState {
  depth: number;
  cur_id: number | string | null;
  parent_id: number | string;
  cur_task: string;
  parent_task: string;
  task_list: TreeTask[];
  task_list_id: (number | string)[];
  subtasks_done?: boolean;
  plan_revision?: number;
  msg_chunk?: string;
}

export interface SseTree extends SseCommon {
  type: 'tree';
  /** 单层树快照；客户端需按 parent_id 递归拼装，禁止假设固定层数 */
  data: TreeState;
}
export interface SseToolProgress extends SseCommon {
  type: 'tool_progress';
  data: string;
  tool?: string;
  tool_call_id?: string;
  new_call?: boolean;
  cmd?: string;
}
export interface SseSafeVerify extends SseCommon {
  type: 'safe_verify';
  data: SafeVerifyPayload;
}
export interface QueuedPlanPayload {
  selected_ids: string[];
  merged_instruction: string;
  remaining: QueuedItem[];
  reason: string;
  fallback: boolean;
}
/** 兼容保留类型；当前后端不主动发射，新前端无需依赖 */
export interface SseQueuedTask extends SseCommon {
  type: 'queued_task';
  data?: Record<string, any>;
}
export interface SseQueuedPlan extends SseCommon {
  type: 'queued_plan';
  data: QueuedPlanPayload;
  selected_ids?: string[];
  merged_instruction?: string;
  remaining?: QueuedItem[];
  reason?: string;
}
export interface SseDone extends SseCommon {
  type: 'done';
  success: boolean;
  reply: string;
  data?: undefined;
}
export interface SseError extends SseCommon {
  type: 'error';
  error: string;
  error_detail: ErrorDetail;
  data?: undefined;
}

export type AgentSseEvent =
  | SseThinking
  | SseContent
  | SseUsage
  | SseFinal
  | SseTree
  | SseToolProgress
  | SseSafeVerify
  | SseQueuedTask
  | SseQueuedPlan
  | SseDone
  | SseError;

/** 解析 SSE 帧：跳过 `: keepalive` 注释与 `[DONE]` 哨兵。 */
export function parseAgentSseLine(line: string): AgentSseEvent | null {
  if (!line.startsWith('data: ')) return null;
  const payload = line.slice(6).trim();
  if (!payload || payload === '[DONE]') return null;
  const obj = JSON.parse(payload);
  if (!obj || typeof obj.type !== 'string') return null;
  return obj as AgentSseEvent;
}

/** 读取统一响应信封：非 2xx 或 success=false 时抛出带 error_detail 的错误。 */
export async function readEnvelope<T>(response: Response): Promise<T> {
  const body = (await response.json()) as ApiEnvelope<T>;
  if (!response.ok || !body.success || body.data === null) {
    const err = new Error(body.error_detail?.message || `HTTP ${response.status}`) as Error & {
      status?: number;
      detail?: ErrorDetail | null;
    };
    err.status = response.status;
    err.detail = body.error_detail;
    throw err;
  }
  return body.data;
}

// ==================== 契约自检命令与 "/" 提示标准 ====================

/** protocol: 真实后端与离线验收服务均支持；verify-service: 仅 protocol_verify.py --serve 支持 */
export type AgentCommandScope = 'protocol' | 'verify-service';

export interface ProtocolCommand {
  command: string;
  scope: AgentCommandScope;
  summary: string;
  /** 用于前端 "/" 指令提示的短文案；验收服务专用命令为空串 */
  prompt: string;
  expect_events: string[];
  llm: false;
  writes_memory: false;
}

export interface ProtocolCommandsResponse {
  protocol: typeof PROTOCOL_VERSION;
  slash_prompt_scope: 'protocol';
  commands: ProtocolCommand[];
}

/** "/" 指令提示只列出 scope === 'protocol' 的命令；"/" 本身不发送到后端 */
export const SLASH_PROMPT_SCOPE: AgentCommandScope = 'protocol';

/** 与 GET /__protocol_commands 同源的权威命令清单 */
export const PROTOCOL_COMMANDS: readonly ProtocolCommand[] = [
  {
    command: '/mock',
    scope: 'protocol',
    summary: '单任务流契约自检：回放单任务流事件类型（不含 tree，树状拆解见 /mock-tree）',
    prompt: '预览完整事件流（进度 / 产物 / 工具 / 用量 / 排队 / 终态）',
    expect_events: ['thinking', 'content', 'tool_progress', 'usage', 'queued_plan', 'final', 'done'],
    llm: false,
    writes_memory: false,
  },
  {
    command: '/mock-tree',
    scope: 'protocol',
    summary: '任务树契约自检：回放含 tree 事件的树状拆解序列',
    prompt: '预览任务树拆解',
    expect_events: ['thinking', 'tree', 'tool_progress', 'done'],
    llm: false,
    writes_memory: false,
  },
  {
    command: '__verify__',
    scope: 'verify-service',
    summary: '触发 safe_verify 人在环往返，需回传 POST /agent/verify',
    prompt: '',
    expect_events: ['thinking', 'safe_verify', 'done'],
    llm: false,
    writes_memory: false,
  },
  {
    command: '__stream_error__',
    scope: 'verify-service',
    summary: '触发 SSE error 终态与 error_detail',
    prompt: '',
    expect_events: ['thinking', 'error'],
    llm: false,
    writes_memory: false,
  },
];
