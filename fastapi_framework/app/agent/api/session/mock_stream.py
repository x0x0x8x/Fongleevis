"""模拟模式（不走 LLM）：按写死的流程通过 SSE 输出进度 / 树 / 回复事件。

用途：验证前端进度展示（单任务流进度条目折叠、树状拆解左侧 THINKING 面板与节点详情弹窗）。

触发方式（在聊天框直接发送命令）：
  /mock          单任务流模拟
  /mock-tree     树状拆解模拟

模拟流程不调用 LLM、不读写记忆库、不写入会话历史；仅复用现有 `/agent/chat` SSE 协议，
事件格式与真实后端一致（thinking / tree / content / done）。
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
# 场景一：单任务流模拟
# ============================================================
def _single_scenario() -> Tuple[str, List[Tuple[float, str]]]:
    content_chunks = [
        "## 模拟任务完成\n\n",
        "这是 **不走 LLM** 的硬编码流程，用于验证进度展示与折叠效果。\n\n",
        "- ✅ 进度条目按行拆分，带状态色与标签\n",
        "- 🔧 工具调用参数较长时默认折叠为两行，点击「展开」查看全文\n",
        "- 📉 展开区可独立滚动，长命令不会淹没后续进度\n",
        "- ⚠️ 失败 / 警告 / 完成等状态使用不同配色\n\n",
        "```text\n",
        "/mock        # 单任务流模拟\n",
        "/mock-tree   # 树状拆解模拟\n",
        "```\n\n",
        "> 模拟过程不会调用 LLM，也不会写入记忆库；发送后点击「中断」可在任意步骤暂停。\n",
    ]
    reply = "".join(content_chunks)

    steps: List[Tuple[float, Dict[str, Any]]] = [
        (0.20, _thinking("开始执行:模拟任务：验证前端进度信息展示\n")),
        (0.45, _thinking("当前任务:检查项目结构与进度事件格式...\n", 0.05)),
        (0.70, _thinking('toolcal[list_files][{"path":"app/agent/api/session","recursive":true,"include":["*.py"]}]\n')),
        (0.55, _thinking("当前任务:读取前端进度解析与展示组件...\n", 0.18)),
        (0.75, _thinking('toolcal[read_file][{"path":"demo-frontend/src/utils/progressFeed.ts","line_start":60,"line_end":167}]\n')),
        (0.75, _thinking('toolcal[read_file][{"path":"demo-frontend/src/components/ProgressFeed.vue","line_start":1,"line_end":220}]\n')),
        (0.55, _thinking("当前任务:构建前端并检查长命令输出...\n", 0.40)),
        (0.80, _thinking('toolcal[shell][{"command":"cd demo-frontend && npm run build -- --mode production --logLevel info --report --minify false --sourcemap true --outDir dist_mock_preview"}]\n')),
        (0.80, _thinking("安全校验异常: 输出目录 dist_mock_preview 不在允许写入范围，已拦截本次写入\n")),
        (0.70, _thinking('toolcal[shell][{"command":"cd demo-frontend && pytest tests/test_mock.py -q"}]\n')),
        (0.65, _thinking("执行失败: 未找到测试文件 tests/test_mock.py，已跳过该步骤\n")),
        (0.50, _thinking("完成任务:检查项目结构与进度事件格式\n", 0.62)),
        (0.45, _thinking("当前任务:整理并输出模拟结果...\n", 0.82)),
        (0.65, _thinking("验收结果:进度流共 12 条记录，长内容已折叠，状态色正常\n", 0.92)),
        (0.45, _thinking("验收完成\n", 0.96)),
        (0.40, _thinking("完成任务:读取前端进度解析与展示组件\n", 1.0)),
        (0.35, _thinking("任务全部完成\n", 100.0)),
    ]
    for chunk in content_chunks:
        steps.append((0.22, _content(chunk)))
    steps.append((0.30, _done(reply)))

    return reply, [(delay, _sse(event)) for delay, event in steps]


# ============================================================
# 场景二：树状拆解模拟
# ============================================================
def _tree_scenario() -> Tuple[str, List[Tuple[float, str]]]:
    parent_task = "演示：树状任务拆解（模拟）"
    task_list = [
        {"id": 1, "description": "调研进度事件流与前端解析逻辑", "output_type": "中间"},
        {
            "id": 2,
            "description": "拆解并验证树节点详情弹窗：确认超长任务描述在节点卡片上的截断效果，以及点击节点后能查看完整描述、状态、进度与层级信息",
            "output_type": "中间",
        },
        {"id": 3, "description": "验证长命令在左侧 THINKING 面板中的折叠与展开效果", "output_type": "中间"},
        {"id": 4, "description": "汇总结果并输出说明", "output_type": "交付"},
    ]
    task_ids = [1, 2, 3, 4]
    t1, t2, t3, t4 = (t["description"] for t in task_list)

    sub_list = [
        {"id": 5, "description": "检查节点点击后详情弹窗的展示位置", "output_type": "中间"},
        {"id": 6, "description": "核对超长描述在节点卡片上的截断与省略", "output_type": "中间"},
        {"id": 7, "description": "验证详情弹窗内容可滚动查看全文", "output_type": "中间"},
    ]
    sub_ids = [5, 6, 7]
    s1, s2, s3 = (t["description"] for t in sub_list)

    def family(cur: int) -> Dict[str, Any]:
        cur_task = next((t["description"] for t in task_list if t["id"] == cur), "")
        return _tree_state(1, cur, 0, cur_task, parent_task, task_list, task_ids)

    def sub_family(cur: int) -> Dict[str, Any]:
        cur_task = next((t["description"] for t in sub_list if t["id"] == cur), "")
        return _tree_state(2, cur, 2, cur_task, t2, sub_list, sub_ids)

    content_chunks = [
        "## 树状拆解模拟完成\n\n",
        "本流程通过写死的 `tree` 事件依次推进 4 个阶段任务，并在第 2 个任务下派生了 3 个子任务。\n\n",
        "- 🌳 点击任意树节点可打开「任务详情」查看完整描述与状态\n",
        "- 📦 节点卡片上的长描述会被截断，完整内容在详情弹窗中滚动查看\n",
        "- 📜 左侧 THINKING 面板只保留最近 24 条，长命令默认折叠\n\n",
        "> 发送后点击「中断」可在任意步骤暂停；模拟不会调用 LLM 或写入记忆。\n",
    ]
    reply = "".join(content_chunks)

    steps: List[Tuple[float, Dict[str, Any]]] = [
        (0.20, _thinking("开始执行:演示树状任务拆解流程（模拟）\n")),
        # ---- 阶段任务 1 ----
        (0.45, _tree(family(1))),
        (0.40, _thinking(f"当前任务:{t1}...\n", 0.05)),
        (0.75, _thinking('toolcal[read_file][{"path":"app/agent/api/session/session.py","line_start":253,"line_end":420}]\n')),
        (0.70, _thinking('toolcal[read_file][{"path":"demo-frontend/src/composables/useChat.ts","line_start":374,"line_end":470}]\n')),
        (0.55, _thinking(f"完成任务:{t1}\n", 0.20)),
        # ---- 阶段任务 2（带深度+1 子任务拆解）----
        (0.40, _tree(family(2))),
        (0.40, _thinking(f"当前任务:{t2}...\n", 0.25)),
        (0.60, _tree(sub_family(5))),
        (0.40, _thinking(f"当前任务:{s1}...\n", 0.30)),
        (0.70, _thinking('toolcal[read_file][{"path":"demo-frontend/src/components/agent-tree-visualizer/AgentTree.vue","line_start":1486,"line_end":1560}]\n')),
        (0.55, _thinking(f"完成任务:{s1}\n", 0.36)),
        (0.35, _tree(sub_family(6))),
        (0.40, _thinking(f"当前任务:{s2}...\n", 0.42)),
        (0.70, _thinking('toolcal[read_file][{"path":"demo-frontend/src/components/agent-tree-visualizer/core/size.ts","line_start":60,"line_end":110}]\n')),
        (0.55, _thinking(f"完成任务:{s2}\n", 0.48)),
        (0.35, _tree(sub_family(7))),
        (0.40, _thinking(f"当前任务:{s3}...\n", 0.54)),
        (0.70, _thinking('toolcal[shell][{"command":"cd demo-frontend && npx vue-tsc --noEmit --pretty false"}]\n')),
        (0.55, _thinking(f"完成任务:{s3}\n", 0.60)),
        (0.45, _thinking(f"完成任务:{t2}\n", 0.65)),
        # ---- 阶段任务 3 ----
        (0.40, _tree(family(3))),
        (0.40, _thinking(f"当前任务:{t3}...\n", 0.70)),
        (0.75, _thinking('toolcal[shell][{"command":"cd demo-frontend && npm run build -- --mode production --logLevel info --report --minify false --sourcemap true --outDir dist_mock_tree_preview"}]\n')),
        (0.55, _thinking(f"完成任务:{t3}\n", 0.80)),
        # ---- 阶段任务 4 ----
        (0.40, _tree(family(4))),
        (0.40, _thinking(f"当前任务:{t4}...\n", 0.85)),
        (0.65, _thinking("验收结果:树节点共 4 个阶段任务 + 3 个拆解子任务，状态流转正常\n", 0.93)),
        (0.45, _thinking("验收完成\n", 0.96)),
        (0.35, _thinking(f"完成任务:{t4}\n", 1.0)),
        (0.30, _thinking("任务全部完成\n", 100.0)),
    ]
    for chunk in content_chunks:
        steps.append((0.22, _content(chunk)))
    steps.append((0.30, _done(reply)))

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
