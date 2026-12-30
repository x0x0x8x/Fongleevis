"""模拟模式（不走 LLM）：按写死的流程通过 SSE 输出进度 / 树 / 回复事件。

用途：验证前端进度与树渲染，并可作为产品演示回放。
  /mock          单任务流全场景压力回放：不发射 tree（树状拆解只由 /mock-tree 回放），
                 覆盖 thinking 含 assistant_message 三种形态 / tool_progress /
                 queued_plan / usage / content / final / done
  /mock-tree     树状拆解模拟：深度 5、非对称分支的 14 节点树（按真实任务节奏延时，全程约 47 秒），
                 含 kind="assistant_message" 的 deliverable 中途阶段产物（纯临时展示）

触发方式（在聊天框直接发送命令）：
  /mock          单任务流模拟
  /mock-tree     树状拆解模拟（深度 5 / 非对称分支）

模拟流程不调用 LLM、不读写记忆库、不写入会话历史；仅复用现有 `/agent/chat` SSE 协议，
事件格式与真实后端一致（thinking / tree / tool_progress / queued_plan / usage / content / final / done）。
"""

import json
from typing import Any, Dict, List, Optional, Tuple


# ============================================================
# 命令识别
# ============================================================
def detect_mock_command(text: Optional[str]) -> Optional[str]:
    """识别模拟命令，返回 'single'（单任务流）/ 'tree'（树状拆解）/ None。"""
    raw = (text or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if not (low == "/mock" or low.startswith("/mock ") or low.startswith("/mock-") or low.startswith("/mock\t")):
        return None
    if low.startswith("/mock-tree") or low.startswith("/mock tree"):
        return "tree"
    return "single"


# ============================================================
# SSE 事件构造（与 session.chat_stream 输出协议保持一致）
# ============================================================
def _sse(event: Dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _thinking(text: str, percent: Optional[float] = None) -> Dict[str, Any]:
    return {"type": "thinking", "data": text, "percent": percent}


def _content(text: str) -> Dict[str, Any]:
    return {"type": "content", "data": text, "percent": None}


def _tree(state: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "tree", "data": json.dumps(state, ensure_ascii=False), "percent": None}


def _done(reply: str, success: bool = True) -> Dict[str, Any]:
    return {"type": "done", "success": success, "reply": reply}


def _tree_state(
    depth: int,
    cur_id: int,
    parent_id: int,
    cur_task: str,
    parent_task: str,
    task_list: List[Dict[str, Any]],
    task_list_id: List[int],
) -> Dict[str, Any]:
    return {
        "depth": depth,
        "cur_id": cur_id,
        "parent_id": parent_id,
        "cur_task": cur_task,
        "parent_task": parent_task,
        "task_list": task_list,
        "task_list_id": task_list_id,
        "msg_chunk": "",
    }


# ============================================================
# 扩展事件构造（与真实后端附加字段保持一致）
# ============================================================
def _assistant_message(
    text: str,
    *,
    message_id: str,
    msg_kind: str,
    status: str,
    task_id: Optional[int],
    created_at: float,
    note: str = "",
    attachments: Optional[List[Dict[str, Any]]] = None,
    guidance_id: Optional[str] = None,
) -> Dict[str, Any]:
    """复用 thinking 通道的 assistant_message 事件（见协议 §4.1）。"""
    ev: Dict[str, Any] = {
        "type": "thinking",
        "data": text,
        "percent": None,
        "kind": "assistant_message",
        "message_id": message_id,
        "msg_kind": msg_kind,
        "status": status,
        "task_id": task_id,
        "created_at": created_at,
        "attachments": attachments or [],
    }
    if note:
        ev["note"] = note
    if guidance_id:
        ev["guidance_id"] = guidance_id
    return ev


def _tool_progress(
    text: str,
    *,
    tool: str,
    tool_call_id: str,
    new_call: bool = False,
    cmd: str = "",
) -> Dict[str, Any]:
    """shell 等长耗时工具的运行中增量输出（new_call=True 为首帧，带 cmd 预览）。"""
    ev: Dict[str, Any] = {
        "type": "tool_progress",
        "data": text,
        "percent": None,
        "tool": tool,
        "tool_call_id": tool_call_id,
    }
    if new_call:
        ev["new_call"] = True
        ev["cmd"] = " ".join(str(cmd or "").split())[:160]
    return ev


def _usage(total_tokens: int, total_time: float, call_count: int) -> Dict[str, Any]:
    return {
        "type": "usage",
        "data": {
            "total_tokens": total_tokens,
            "total_time": total_time,
            "call_count": call_count,
        },
        "percent": None,
    }


def _queued_plan(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "queued_plan", "data": payload, "percent": None}


def _final(text: str) -> Dict[str, Any]:
    return {"type": "final", "data": text, "percent": None}


# ============================================================
# 场景一：单任务流模拟（全场景压力回放 + 产品演示）
# ============================================================
def _single_scenario() -> Tuple[str, List[Tuple[float, str]]]:
    """单任务流全场景回放：覆盖单任务流事件类型，并兼顾产品演示。

    不发射 tree 事件（树状拆解仅由 /mock-tree 回放，避免把非树状任务渲染成树）。
    覆盖的事件类型：
      thinking（普通进度 + kind=assistant_message 的 deliverable / chitchat / guidance_queued）
      tool_progress（vitest / vite build / npm audit 的运行中增量输出）
      queued_plan（2 条排队指令合并执行，无剩余，避免任务结束后前端残留排队）
      usage（结束时 LLM 调用统计）
      content / final（兼容保留事件，用于验证前端容错）
      done（终态；正式回复只认 done.reply）
    """
    lv1 = [
        {"id": 1, "description": "盘点本次改动的文件与影响范围", "output_type": "中间"},
        {"id": 2, "description": "运行类型检查与单元测试", "output_type": "中间"},
        {"id": 3, "description": "执行生产构建并核对产物", "output_type": "中间"},
        {"id": 4, "description": "依赖安全审计", "output_type": "中间"},
        {"id": 5, "description": "输出发布说明草稿", "output_type": "交付"},
    ]
    lv2 = [
        {"id": 6, "description": "运行 vue-tsc 类型检查", "output_type": "中间"},
        {"id": 7, "description": "运行 vitest 单元测试", "output_type": "中间"},
        {"id": 8, "description": "定位并复核失败用例", "output_type": "中间"},
    ]
    all_tasks = {t["id"]: t["description"] for lv in (lv1, lv2) for t in lv}

    content_chunks = [
        "## 发版前回归报告\n\n",
        "**结论：通过（可发布）** —— 类型检查、单元测试、生产构建与依赖审计全部通过；",
        "仅 1 项低风险提示已记录。\n\n",
        "| 检查项 | 结果 | 关键数据 |\n",
        "|---|---|---|\n",
        "| 改动盘点 | ✅ | 14 个文件，+486 / −173 行 |\n",
        "| 类型检查 `vue-tsc` | ✅ | 0 错误 |\n",
        "| 单元测试 `vitest` | ✅ | 132 通过 / 0 失败（修复后重跑） |\n",
        "| 生产构建 `vite build` | ✅ | 产物 412 KB，gzip 128 KB |\n",
        "| 依赖安全审计 `npm audit` | ✅ | 0 高危 / 2 中危（均为 devDependencies） |\n\n",
        "### 关键变更\n\n",
        "1. 网关层统一按五键信封解析，移除旧平铺字段读取；\n",
        "2. 对话请求去掉 `stream` 字段，SSE 恒为过程流，正式回复只认 `done.reply`；\n",
        "3. 任务树按 `depth` 与 `parent_id` 递归拼装，支持深层与非对称分支；\n",
        "4. 配置保存支持点号路径写入，默认模型接口读取/写入恢复正常。\n\n",
        "### 回归中处理的问题\n\n",
        "- `src/api/gateway.spec.ts` 首轮 1 项失败：断言仍期望旧平铺字段，更新为五键信封后通过；\n",
        "- 构建产物首轮超出体积阈值，移除重复 polyfill 后回落至 412 KB；\n",
        "- 依赖审计 2 项中危均在 devDependencies，已记录升级建议。\n\n",
        "### 排队指令处理\n\n",
        "- 已合并 2 条排队指令（体积对比 + 发布说明补充），本轮已全部执行，无剩余排队项；\n",
        "- 本版本产物 412 KB（gzip 128 KB），**较上一版本 −3.2%**。\n\n",
        "### 发布说明草稿\n\n",
        "> 本版本为可插拔前端协议收敛版本：不提供流式开关，SSE 仅推送过程事件；",
        "REST 统一五键信封；修复默认模型设置与配置点号路径写入；",
        "任务树支持任意深度（前端请按 §4.2 递归渲染）。\n\n",
        "**后续建议**：下个迭代升级 2 项中危 devDependencies；发版后可补充录制两分钟演示视频。\n",
    ]
    reply = "".join(content_chunks)

    steps: List[Tuple[float, Dict[str, Any]]] = [
        (0.20, _thinking("开始执行:发版前回归（静态检查 / 类型检查 / 单测 / 构建 / 依赖审计）\n")),
        # ---- 任务 1：盘点改动 ----
        (0.22, _thinking(f"当前任务:{all_tasks[1]}...\n", 0.03)),
        (0.22, _thinking('toolcal[list_files][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src","recursive":true,"include":["*.ts","*.vue"],"exclude":["node_modules","dist"]}]\n')),
        (0.22, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/api/gateway.ts","line_start":1,"line_end":420}]\n')),
        (0.22, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/composables/useChat.ts","line_start":740,"line_end":860}]\n')),
        (0.25, _thinking(f"完成任务:{all_tasks[1]}\n", 0.08)),
        (0.35, _assistant_message(
            "**阶段产物 · 改动盘点**\n\n本次改动集中在 `src/api/gateway.ts`、`src/composables/useChat.ts` 与 "
            "`components/agent-tree-visualizer/`，共 14 个文件、+486 / −173 行；未新增对外接口，仅收敛错误信封解析。",
            message_id="am_mock_0001",
            msg_kind="deliverable",
            status="running",
            task_id=1,
            created_at=1767000012.0,
            note="其余部分仍在执行中",
        )),
        # ---- 任务 2：类型检查与单测 ----
        (0.22, _thinking(f"当前任务:{all_tasks[2]}...\n", 0.12)),
        (0.22, _thinking(f"当前任务:{all_tasks[6]}...\n", 0.16)),
        (0.25, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npx vue-tsc --noEmit --pretty false"}]\n')),
        (0.22, _thinking(f"完成任务:{all_tasks[6]}\n", 0.20)),
        (0.22, _thinking(f"当前任务:{all_tasks[7]}...\n", 0.24)),
        (0.22, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npx vitest run --reporter=verbose --coverage false"}]\n')),
        (0.15, _tool_progress(
            "", tool="shell", tool_call_id="tc_mock_001", new_call=True,
            cmd="cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npx vitest run --reporter=verbose --coverage false",
        )),
        (0.12, _tool_progress(" ✓ src/utils/progressFeed.spec.ts (12 tests) 48ms\n", tool="shell", tool_call_id="tc_mock_001")),
        (0.12, _tool_progress(" ✓ src/components/ProgressFeed.spec.ts (9 tests) 63ms\n", tool="shell", tool_call_id="tc_mock_001")),
        (0.12, _tool_progress(" ❯ src/api/gateway.spec.ts (18 tests | 1 failed) 121ms\n", tool="shell", tool_call_id="tc_mock_001")),
        (0.12, _tool_progress("   × 解析统一信封并兼容旧平铺字段 31ms\n", tool="shell", tool_call_id="tc_mock_001")),
        (0.20, _thinking("执行失败:src/api/gateway.spec.ts 1 项断言失败（仍期望旧平铺字段），已记录并转定位\n", 0.30)),
        (0.22, _thinking(f"当前任务:{all_tasks[8]}...\n", 0.34)),
        (0.22, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/api/gateway.spec.ts","line_start":40,"line_end":120}]\n')),
        (0.22, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npx vitest run src/api/gateway.spec.ts --reporter=dot"}]\n')),
        (0.15, _tool_progress(
            "", tool="shell", tool_call_id="tc_mock_002", new_call=True,
            cmd="cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npx vitest run src/api/gateway.spec.ts --reporter=dot",
        )),
        (0.12, _tool_progress(" Test Files  1 passed (1)\n", tool="shell", tool_call_id="tc_mock_002")),
        (0.12, _tool_progress("      Tests  18 passed (18)\n", tool="shell", tool_call_id="tc_mock_002")),
        (0.35, _assistant_message(
            "单元测试已重跑通过：`gateway.spec.ts` 18/18，当前进入生产构建阶段，预计 1 分钟内完成。",
            message_id="am_mock_0002",
            msg_kind="chitchat",
            status="done",
            task_id=None,
            created_at=1767000028.0,
            guidance_id="g_mock_001",
        )),
        (0.22, _thinking(f"完成任务:{all_tasks[8]}\n", 0.40)),
        (0.22, _thinking(f"完成任务:{all_tasks[7]}\n", 0.44)),
        (0.35, _assistant_message(
            "已排入消息队列，待当前任务结束后执行：补充与上个版本的产物体积对比",
            message_id="am_mock_0003",
            msg_kind="guidance_queued",
            status="done",
            task_id=None,
            created_at=1767000031.0,
            guidance_id="g_mock_queue_1",
        )),
        (0.22, _thinking(f"完成任务:{all_tasks[2]}\n", 0.48)),
        # ---- 排队任务仲裁（2 条合并执行，无剩余）----
        (0.30, _queued_plan({
            "selected_ids": ["q_1", "q_2"],
            "merged_instruction": "补充与上个版本的产物体积对比，并把对比写入发布说明草稿",
            "remaining": [],
            "reason": "合并 2 条排队指令为一次补充要求；无剩余排队项",
            "fallback": False,
        })),
        (0.25, _thinking("收到排队任务仲裁结果：合并 2 条补充要求（体积对比 + 发布说明），无剩余\n", 0.52)),
        # ---- 任务 3：生产构建 ----
        (0.22, _thinking(f"当前任务:{all_tasks[3]}...\n", 0.56)),
        (0.25, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npm run build -- --mode production --logLevel info --report --minify false --sourcemap true --outDir dist_mock_preview"}]\n')),
        (0.15, _tool_progress(
            "", tool="shell", tool_call_id="tc_mock_003", new_call=True,
            cmd="cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npm run build -- --mode production --report --minify false --sourcemap true --outDir dist_mock_preview",
        )),
        (0.12, _tool_progress("vite v6.0.3 building for production...\n", tool="shell", tool_call_id="tc_mock_003")),
        (0.12, _tool_progress("✓ 168 modules transformed.\n", tool="shell", tool_call_id="tc_mock_003")),
        (0.12, _tool_progress("dist/assets/index-C8mOq2xa.js   412.36 kB │ gzip: 128.24 kB\n", tool="shell", tool_call_id="tc_mock_003")),
        (0.18, _thinking("验收结果:产物 412 KB（gzip 128 KB），较上一版本 −3.2%\n", 0.64)),
        (0.22, _thinking(f"完成任务:{all_tasks[3]}\n", 0.68)),
        # ---- 任务 4：依赖审计 ----
        (0.22, _thinking(f"当前任务:{all_tasks[4]}...\n", 0.72)),
        (0.25, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npm audit --json --omit=optional"}]\n')),
        (0.15, _tool_progress(
            "", tool="shell", tool_call_id="tc_mock_004", new_call=True,
            cmd="cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npm audit --json --omit=optional",
        )),
        (0.12, _tool_progress("2 moderate severity vulnerabilities\n", tool="shell", tool_call_id="tc_mock_004")),
        (0.18, _thinking("验收结果:0 高危 / 2 中危（均为 devDependencies），已记录升级建议\n", 0.78)),
        (0.22, _thinking(f"完成任务:{all_tasks[4]}\n", 0.82)),
        # ---- 任务 5：发布说明草稿 ----
        (0.22, _thinking(f"当前任务:{all_tasks[5]}...\n", 0.86)),
        (0.22, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/CHANGELOG.md","line_start":1,"line_end":80}]\n')),
        (0.25, _thinking('toolcal[write_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/docs/RELEASE_NOTES_DRAFT.md","content_length":1180}]\n')),
        (0.22, _thinking(f"完成任务:{all_tasks[5]}\n", 0.92)),
        (0.25, _thinking("验收结果:5 项检查全部通过，1 个失败用例已修复重跑，2 条排队指令已合并执行\n", 0.96)),
        (0.20, _thinking("验收完成\n", 0.98)),
        # ---- 统计与收尾 ----
        (0.20, _usage(48210, 86.4, 17)),
        (0.20, _thinking("任务全部完成\n", 100.0)),
    ]
    for chunk in content_chunks:
        steps.append((0.10, _content(chunk)))
    steps.append((0.25, _final(reply)))
    steps.append((0.30, _done(reply)))

    return reply, [(delay, _sse(event)) for delay, event in steps]


# ============================================================
# 场景二：树状拆解模拟（深度 5 + 非对称分支）
# ============================================================
def _tree_scenario() -> Tuple[str, List[Tuple[float, str]]]:
    """深度 5、非对称分支的树状拆解回放（验证前端对多层、非对称树的渲染）。

    树形（括号内为任务 id）：
      1 调研进度事件流与前端解析逻辑（叶子）
      2 拆解并验证树节点详情弹窗（3 个子任务）
        5 检查节点点击后详情弹窗的展示位置（叶子）
        6 核对超长描述在节点卡片上的截断与省略（叶子）
        7 验证详情弹窗内容可滚动查看全文（2 个子任务）
          9 构造超长描述与多层嵌套的测试数据（叶子）
          10 验证深层层级链的回溯与高亮（2 个子任务）
            11 核对祖先链高亮在深层嵌套下的表现（2 个子任务）
              13 核对第 5 层缩进与父子连线是否越界（叶子）
              14 核对最小缩放比例下 5 层节点的可读性（叶子）
            12 核对滚动区域高度与嵌套滚动条行为（叶子）
      3 验证长命令在左侧 THINKING 面板中的折叠与展开效果（1 个子任务）
        8 折叠态下长参数省略与「展开」按钮点击回显（叶子）
      4 汇总结果并输出说明（叶子）
    """
    parent_task = "演示：树状任务拆解（模拟，深度 5 / 非对称分支）"

    # 第 1 层：4 个顶层任务，只有任务 2、3 有子任务
    lv1 = [
        {"id": 1, "description": "调研进度事件流与前端解析逻辑", "output_type": "中间"},
        {
            "id": 2,
            "description": "拆解并验证树节点详情弹窗：确认超长任务描述在节点卡片上的截断效果，以及点击节点后能查看完整描述、状态、进度与层级信息",
            "output_type": "中间",
        },
        {"id": 3, "description": "验证长命令在左侧 THINKING 面板中的折叠与展开效果", "output_type": "中间"},
        {"id": 4, "description": "汇总结果并输出说明", "output_type": "交付"},
    ]
    # 任务 2 下的第 2 层子任务（3 个，仅任务 7 继续下拆到第 3 层）
    lv2_under_2 = [
        {"id": 5, "description": "检查节点点击后详情弹窗的展示位置", "output_type": "中间"},
        {"id": 6, "description": "核对超长描述在节点卡片上的截断与省略", "output_type": "中间"},
        {"id": 7, "description": "验证详情弹窗内容可滚动查看全文", "output_type": "中间"},
    ]
    # 任务 3 下的第 2 层子任务（仅 1 个，与任务 2 的 3 个形成宽度不对称）
    lv2_under_3 = [
        {"id": 8, "description": "折叠态下长参数省略与「展开」按钮点击回显", "output_type": "中间"},
    ]
    # 任务 7 下的第 3 层子任务（2 个，仅任务 10 继续下拆到第 4 层）
    lv3_under_7 = [
        {"id": 9, "description": "构造超长描述与多层嵌套的测试数据", "output_type": "中间"},
        {"id": 10, "description": "验证深层层级链的回溯与高亮", "output_type": "中间"},
    ]
    # 任务 10 下的第 4 层子任务（2 个，仅任务 11 继续下拆到第 5 层）
    lv4_under_10 = [
        {"id": 11, "description": "核对祖先链高亮在深层嵌套下的表现", "output_type": "中间"},
        {"id": 12, "description": "核对滚动区域高度与嵌套滚动条行为", "output_type": "中间"},
    ]
    # 任务 11 下的第 5 层子任务（2 个叶子，只有一条祖先链走到 5 层，整体非对称）
    lv5_under_11 = [
        {"id": 13, "description": "核对第 5 层缩进与父子连线是否越界", "output_type": "中间"},
        {"id": 14, "description": "核对最小缩放比例下 5 层节点的可读性", "output_type": "中间"},
    ]

    all_tasks = {
        t["id"]: t["description"]
        for lv in (lv1, lv2_under_2, lv2_under_3, lv3_under_7, lv4_under_10, lv5_under_11)
        for t in lv
    }

    def snap(depth: int, cur: int, parent: int, tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
        """构造某一层的一次 tree 快照：task_list 只含该层同级任务。"""
        return _tree_state(
            depth,
            cur,
            parent,
            all_tasks[cur],
            parent_task if parent == 0 else all_tasks[parent],
            tasks,
            [t["id"] for t in tasks],
        )

    t1, t2, t3, t4 = (all_tasks[i] for i in (1, 2, 3, 4))

    content_chunks = [
        "## 树状拆解模拟完成（深度 5 / 非对称分支）\n\n",
        "本流程通过写死的 `tree` 事件回放一棵 **5 层深、非对称** 的任务树（共 14 个节点）：\n\n",
        "- 🌳 第 1 层 4 个任务（id 1–4），只有任务 2、3 有子任务，任务 1、4 为叶子\n",
        "- 🌿 任务 2 下挂 3 个子任务（id 5–7），只有任务 7 继续下挂\n",
        "- 🌲 任务 7 下挂 2 个子任务（id 9、10），只有任务 10 继续下挂\n",
        "- 🎋 任务 10 下挂 2 个子任务（id 11、12），只有任务 11 继续下挂到第 5 层（id 13、14）\n",
        "- 🍃 任务 3 下只挂 1 个子任务（id 8），与任务 2 的 3 个形成宽度不对称\n\n",
        "- 📐 节点卡片上的长描述会被截断，完整内容在详情弹窗中滚动查看\n",
        "- 🧭 深度每多 1 层，缩进、父子连线与横向滚动都要跟着走，不能写死层数\n\n",
        "> 发送后点击「中断」可在任意步骤暂停；模拟不会调用 LLM 或写入记忆。\n",
    ]
    reply = "".join(content_chunks)

    # 延迟按真实任务节奏放大（读文件/跑检查数秒、切任务与收尾有停顿），全程约 45 秒
    steps: List[Tuple[float, Dict[str, Any]]] = [
        (0.50, _thinking("开始执行:演示树状任务拆解流程（模拟，深度 5 / 非对称分支）\n")),
        # ---- 第 1 层：任务 1（叶子）----
        (0.70, _tree(snap(1, 1, 0, lv1))),
        (0.60, _thinking(f"当前任务:{t1}...\n", 0.03)),
        (1.50, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/composables/useChat.ts","line_start":374,"line_end":470}]\n')),
        (0.80, _thinking(f"完成任务:{t1}\n", 0.08)),
        (0.35, _assistant_message(
            "**阶段产物 · 进度事件流盘点**\n\n已完成 `useChat.ts` 中 SSE 进度与 "
            "`assistant_message` 解析逻辑核对，顶层树形分支仍在执行中，后续以完整树快照与终态回复为准。",
            message_id="am_tree_0001",
            msg_kind="deliverable",
            status="running",
            task_id=1,
            created_at=1767000112.0,
            note="其余部分仍在执行中",
        )),
        # ---- 第 1 层：任务 2 → 第 2 层（3 个子任务）----
        (0.60, _tree(snap(1, 2, 0, lv1))),
        (0.60, _thinking(f"当前任务:{t2}...\n", 0.11)),
        (0.60, _tree(snap(2, 5, 2, lv2_under_2))),
        (0.60, _thinking(f"当前任务:{all_tasks[5]}...\n", 0.14)),
        (1.30, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/components/agent-tree-visualizer/AgentTree.vue","line_start":1486,"line_end":1560}]\n')),
        (0.70, _thinking(f"完成任务:{all_tasks[5]}\n", 0.18)),
        (0.60, _tree(snap(2, 6, 2, lv2_under_2))),
        (0.60, _thinking(f"当前任务:{all_tasks[6]}...\n", 0.21)),
        (1.30, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/components/agent-tree-visualizer/core/size.ts","line_start":60,"line_end":110}]\n')),
        (0.70, _thinking(f"完成任务:{all_tasks[6]}\n", 0.25)),
        (0.60, _tree(snap(2, 7, 2, lv2_under_2))),
        (0.60, _thinking(f"当前任务:{all_tasks[7]}...\n", 0.28)),
        # ---- 第 3 层：任务 7 下的 9、10 ----
        (0.60, _tree(snap(3, 9, 7, lv3_under_7))),
        (0.60, _thinking(f"当前任务:{all_tasks[9]}...\n", 0.32)),
        (1.60, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npx vue-tsc --noEmit --pretty false"}]\n')),
        (0.70, _thinking(f"完成任务:{all_tasks[9]}\n", 0.36)),
        (0.60, _tree(snap(3, 10, 7, lv3_under_7))),
        (0.60, _thinking(f"当前任务:{all_tasks[10]}...\n", 0.40)),
        # ---- 第 4 层：任务 10 下的 11、12 ----
        (0.60, _tree(snap(4, 11, 10, lv4_under_10))),
        (0.60, _thinking(f"当前任务:{all_tasks[11]}...\n", 0.44)),
        (1.30, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/components/agent-tree-visualizer/core/tree.ts","line_start":40,"line_end":135}]\n')),
        # ---- 第 5 层：任务 11 下的 13、14 ----
        (0.60, _tree(snap(5, 13, 11, lv5_under_11))),
        (0.60, _thinking(f"当前任务:{all_tasks[13]}...\n", 0.48)),
        (1.30, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/components/agent-tree-visualizer/core/layout.ts","line_start":1,"line_end":120}]\n')),
        (0.70, _thinking(f"完成任务:{all_tasks[13]}\n", 0.52)),
        (0.35, _assistant_message(
            "**阶段产物 · 第 5 层布局核对**\n\n`core/layout.ts` 的缩进与父子连线未越界，"
            "继续验证最小缩放比例下 5 层节点的可读性。",
            message_id="am_tree_0002",
            msg_kind="deliverable",
            status="running",
            task_id=13,
            created_at=1767000138.0,
            note="其余部分仍在执行中",
        )),
        (0.60, _tree(snap(5, 14, 11, lv5_under_11))),
        (0.60, _thinking(f"当前任务:{all_tasks[14]}...\n", 0.56)),
        (2.00, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npm run build -- --mode production --logLevel info --report --minify false --sourcemap true --outDir dist_mock_tree_preview"}]\n')),
        (0.70, _thinking(f"完成任务:{all_tasks[14]}\n", 0.60)),
        (0.70, _thinking(f"完成任务:{all_tasks[11]}\n", 0.64)),
        # ---- 回到第 4 层：任务 12（叶子）----
        (0.60, _tree(snap(4, 12, 10, lv4_under_10))),
        (0.60, _thinking(f"当前任务:{all_tasks[12]}...\n", 0.68)),
        (1.30, _thinking('toolcal[read_file][{"path":"E:/MoveDisk/WorkSpace/agentUI/vue-agentui/src/components/agent-tree-visualizer/core/interaction.ts","line_start":1,"line_end":90}]\n')),
        (0.70, _thinking(f"完成任务:{all_tasks[12]}\n", 0.72)),
        (0.60, _thinking(f"完成任务:{all_tasks[10]}\n", 0.76)),
        (0.60, _thinking(f"完成任务:{all_tasks[7]}\n", 0.79)),
        (0.60, _thinking(f"完成任务:{t2}\n", 0.82)),
        # ---- 第 1 层：任务 3 → 第 2 层（只有 1 个子任务）----
        (0.60, _tree(snap(1, 3, 0, lv1))),
        (0.60, _thinking(f"当前任务:{t3}...\n", 0.85)),
        (0.60, _tree(snap(2, 8, 3, lv2_under_3))),
        (0.60, _thinking(f"当前任务:{all_tasks[8]}...\n", 0.88)),
        (1.80, _thinking('toolcal[shell][{"command":"cd E:/MoveDisk/WorkSpace/agentUI/vue-agentui && npm run build -- --mode production --logLevel info --report --minify false --sourcemap true --outDir dist_mock_tree_preview"}]\n')),
        (0.60, _thinking(f"完成任务:{all_tasks[8]}\n", 0.91)),
        (0.60, _thinking(f"完成任务:{t3}\n", 0.93)),
        # ---- 第 1 层：任务 4（叶子）----
        (0.60, _tree(snap(1, 4, 0, lv1))),
        (0.60, _thinking(f"当前任务:{t4}...\n", 0.95)),
        (1.00, _thinking("验收结果:树共 14 个节点，最大深度 5 层，分支宽度 4/3/1/2/2/2 非对称\n", 0.98)),
        (0.60, _thinking(f"完成任务:{t4}\n", 1.0)),
        (0.80, _thinking("任务全部完成\n", 100.0)),
    ]
    for chunk in content_chunks:
        steps.append((0.35, _content(chunk)))
    steps.append((0.50, _final(reply)))
    steps.append((0.50, _done(reply)))

    return reply, [(delay, _sse(event)) for delay, event in steps]


# ============================================================
# 对外入口
# ============================================================
def build_mock_stream(kind: str) -> Optional[Tuple[str, List[Tuple[float, str]]]]:
    """按命令类型返回 (最终回复, [(延迟秒, SSE 行), ...])。未知类型返回 None。"""
    if kind == "single":
        return _single_scenario()
    if kind == "tree":
        return _tree_scenario()
    return None
