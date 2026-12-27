# -*- coding: utf-8 -*-
"""后备队列（排队任务）仲裁器。

当一次用户任务正常结束、而后备队列里还有用户中途发来但"不属于当前任务"的消息时，
由 Master 角色统一仲裁整个后备队列：

- 必须从队头开始（队头消息作为新任务开始执行）；
- 可把与队头同类 / 相关 / 适合一起完成的其他排队消息一并选中，合并成**一条**
  任务指令一次性执行（理论上不同任务也可合并，等价于用户一次发来一条包含多个
  任务的单条指令）；
- 也可以只摘出与前序命令/队头相关的消息一起做，其余消息保持原顺序继续排队，
  等本次合并任务完成后再进入下一轮仲裁。

仲裁仅做"选哪些 + 合并成什么指令"，不改变原始消息内容；LLM 失败或输出非法时
退化为"只取队头一条消息按原文执行"，保证队列不会卡死或丢消息。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from .p_ai_router import chat_completions

ARBITRATION_TOOL_NAME = "queue_arbitrate"

ARBITRATION_TOOL_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": ARBITRATION_TOOL_NAME,
        "description": (
            "对后备队列里的消息进行仲裁：选取本轮要收取/执行的子集，"
            "把选中的用户指导合并为一条完整的新任务指令；选中的助手阶段正式消息只作收取落记忆，"
            "不并入任务指令；未选中的消息保持原顺序继续排队。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "selected_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "本次要执行的排队消息 ID 列表（必须包含队头 ID；按队列原顺序给出）。"
                    ),
                },
                "merged_instruction": {
                    "type": "string",
                    "description": (
                        "把 selected_ids 中用户指导消息合并后的单条任务指令：完整保留每条消息的"
                        "原始要求、对象与限定条件，不遗漏、不篡改；若本轮没有选中用户指导消息则留空。"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "简要说明为什么这样选择和合并（以及其余消息为何继续排队）。",
                },
            },
            "required": ["selected_ids", "merged_instruction", "reason"],
        },
    },
}

_SYSTEM_PROMPT = (
    "你是任务编排系统的 Master 级调度仲裁器。\n"
    "上一项任务执行期间积压了两类未落记忆的消息，现进入后备队列仲裁：\n"
    "  A. 用户指导（origin=user_guidance）：用户发来但不属于当时任务的新要求；\n"
    "  B. 助手阶段正式回复（origin=assistant_message）：执行中已提前发给用户、但尚未被节点"
    "    收取进任务的中途产物。\n"
    "你需要把**整个后备队列**一起仲裁，决定哪些本轮收取/执行、哪些继续排队。\n"
    "规则：\n"
    "1. 若队头是用户指导，必须选中队头（作为本轮新任务开始执行）；若队头是助手阶段回复，"
    "   可自由判断是否收取，不必强制选中；\n"
    "2. 用户指导：同类/相关/可像一条包含多任务的指令那样一起完成的，可一并选中并合并；"
    "   顺序敏感或冲突的继续排队；\n"
    "3. 助手阶段回复：只决定本轮是否收取进任务并写入记忆，选中后**不得**并入 merged_instruction、"
    "   不当作用户指令重新执行；不收取则继续排队；\n"
    "4. merged_instruction 只由选中的用户指导合并而成，完整保留原始要求与限定条件；"
    "   若本轮没有选中任何用户指导则留空字符串；\n"
    "5. 只能通过调用 queue_arbitrate 工具返回结果，不要输出其它内容。"
)


def _fallback_result(items: List[Dict[str, Any]], reason: str) -> Dict[str, Any]:
    head = items[0]
    guidance_heads = [it for it in items if str(it.get("origin") or "guidance") != "assistant_message"]
    first_guidance = guidance_heads[0] if guidance_heads else None
    selected = [str(head.get("id"))]
    if first_guidance and str(first_guidance.get("id")) != selected[0]:
        selected.append(str(first_guidance.get("id")))
    return {
        "selected_ids": selected,
        "merged_instruction": str(first_guidance.get("content") or "").strip() if first_guidance else "",
        "reason": reason,
        "fallback": True,
    }


def _extract_tool_args(resp: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(resp, dict):
        return None
    choices = resp.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        return None
    tool_calls = message.get("tool_calls") or []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        if not isinstance(fn, dict):
            continue
        if fn.get("name") != ARBITRATION_TOOL_NAME:
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            return raw_args
        if isinstance(raw_args, str):
            text = raw_args.strip()
            if text.startswith("```"):
                text = text.strip("`")
                if text.lower().startswith("json"):
                    text = text[4:]
            try:
                parsed = json.loads(text)
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
    return None


def _format_time(ts: Any) -> str:
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return ""
    try:
        return time.strftime("%H:%M:%S", time.localtime(value))
    except Exception:
        return ""


def arbitrate_standby_queue(
    items: List[Dict[str, Any]],
    *,
    model: str,
    previous_task: str = "",
    previous_reply: str = "",
    temperature: float = 0.2,
    top_p: float = 0.95,
    max_tokens: int = 1200,
    thinking: bool = False,
) -> Dict[str, Any]:
    """仲裁后备队列，返回 {selected_ids, merged_instruction, reason, fallback}。

    items 为按时间 FIFO 排列的后备队列快照（每项含 id / content / created_at）。
    """
    clean_items: List[Dict[str, Any]] = [
        {
            "id": str(it.get("id") or it.get("message_id") or ""),
            "content": str(it.get("content") or "").strip(),
            "created_at": it.get("created_at"),
            "origin": str(it.get("origin") or "guidance"),
        }
        for it in (items or [])
        if isinstance(it, dict) and str(it.get("id") or it.get("message_id") or "").strip()
        and str(it.get("content") or "").strip()
    ]
    if not clean_items:
        return {"selected_ids": [], "merged_instruction": "", "reason": "", "fallback": False}
    if len(clean_items) == 1:
        it = clean_items[0]
        is_guidance = it["origin"] != "assistant_message"
        return {
            "selected_ids": [it["id"]],
            "merged_instruction": it["content"] if is_guidance else "",
            "reason": "队列仅有一条消息，直接处理",
            "fallback": False,
        }

    head_id = clean_items[0]["id"]
    head_is_guidance = clean_items[0]["origin"] != "assistant_message"
    lines: List[str] = []
    for idx, it in enumerate(clean_items, 1):
        ts = _format_time(it.get("created_at"))
        meta = f"id={it['id']}" + (f" | 时间={ts}" if ts else "")
        if it["origin"] == "assistant_message":
            meta += " | 类型=助手阶段正式回复（只决定收取落记忆，不作为新任务指令）"
        else:
            meta += " | 类型=用户指导"
        if idx == 1 and head_is_guidance:
            meta += " | 队头（必须选中）"
        lines.append(f"{idx}. [{meta}]\n{it['content']}")

    prev_task_text = str(previous_task or "").strip()
    prev_reply_text = str(previous_reply or "").strip()
    if len(prev_reply_text) > 1200:
        prev_reply_text = prev_reply_text[:1200] + "…"

    user_prompt = (
        "【上一项已完成任务】\n"
        f"任务：{prev_task_text or '（未知）'}\n"
        f"结果摘要：{prev_reply_text or '（无）'}\n\n"
        f"【后备队列（按时间 FIFO，共 {len(clean_items)} 条）】\n"
        + "\n".join(lines)
        + "\n\n请仲裁：调用 queue_arbitrate 返回 selected_ids、"
        "merged_instruction（仅由选中的用户指导合并；无用户指导选中时留空）与 reason。"
    )

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    try:
        resp = chat_completions(
            model=model,
            messages=messages,
            max_tokens=max(256, int(max_tokens or 1200)),
            tools=[ARBITRATION_TOOL_SCHEMA],
            tool_choice="auto",
            temperature=temperature if temperature is not None else 0.2,
            top_p=top_p if top_p is not None else 0.95,
            thinking_enabled=bool(thinking),
        )
    except Exception as e:
        return _fallback_result(clean_items, f"仲裁 LLM 调用失败，按队头顺序执行: {e}")

    raw = _extract_tool_args(resp)
    if not raw:
        return _fallback_result(clean_items, "仲裁未返回有效工具调用，按队头顺序执行")

    valid_ids = [it["id"] for it in clean_items]
    valid_set = set(valid_ids)
    selected: List[str] = []
    raw_selected = raw.get("selected_ids")
    if isinstance(raw_selected, str):
        raw_selected = [raw_selected]
    if isinstance(raw_selected, list):
        for sid in raw_selected:
            sid = str(sid).strip()
            if sid in valid_set and sid not in selected:
                selected.append(sid)
    if head_is_guidance and head_id not in selected:
        selected.insert(0, head_id)
    # 保持队列原顺序（队头在前）
    selected = [sid for sid in valid_ids if sid in selected]
    if not selected:
        if head_is_guidance:
            return _fallback_result(clean_items, "仲裁结果为空，按队头顺序执行")
        return {"selected_ids": [], "merged_instruction": "", "reason": "", "fallback": False}

    by_id = {it["id"]: it for it in clean_items}
    selected_guidance = [sid for sid in selected if by_id[sid]["origin"] != "assistant_message"]
    merged = str(raw.get("merged_instruction") or "").strip()
    if not selected_guidance:
        merged = ""
    elif len(selected_guidance) == 1:
        # 只选一条用户指导时以原消息为准，避免仲裁改写用户原始要求
        merged = by_id[selected_guidance[0]]["content"]
    elif not merged:
        merged = "\n".join(
            f"{i}. {by_id[sid]['content']}" for i, sid in enumerate(selected_guidance, 1)
        )

    reason = str(raw.get("reason") or "").strip()
    return {
        "selected_ids": selected,
        "merged_instruction": merged,
        "reason": reason,
        "fallback": False,
    }


__all__ = [
    "ARBITRATION_TOOL_NAME",
    "ARBITRATION_TOOL_SCHEMA",
    "arbitrate_standby_queue",
]
