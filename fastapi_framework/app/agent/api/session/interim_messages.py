# -*- coding: utf-8 -*-
"""中途正式助手消息（临时展示 + 指导回执）。

SSE 复用现有 thinking 通道，通过事件顶层 ``kind="assistant_message"`` 与
可折叠的执行进度日志区分：
  - 普通 thinking：进度日志，前端进折叠面板；
  - assistant_message：独立、常显的助手正式消息，带 message_id / msg_kind / status。

阶段产物（deliverable）仅作临时展示：发出即直接展示给用户，不写 ai_event / ai_memory，
也不进入后备队列；本轮完整交付仍由终态 done.reply 给出，记忆按未中途吐出时一样写入。
"""

from __future__ import annotations

import copy
import time
import uuid
from typing import Any, Dict, List, Optional

THINKING_EVENT = "thinking"
ASSISTANT_MESSAGE_KIND = "assistant_message"

MSG_DELIVERABLE = "deliverable"          # 阶段产物（部分完成、仍在执行）
MSG_GUIDANCE_ACK = "guidance_ack"        # 中途指导处理回执（兼容旧字段）
MSG_GUIDANCE_ADOPTED = "guidance_adopted"  # 指导已被本轮采纳吸收（前端不展示气泡）
MSG_GUIDANCE_QUEUED = "guidance_queued"    # 消息进入排队队列（前端不展示气泡）
MSG_GUIDANCE_FORWARDED = "guidance_forwarded"  # 本层判定不归属，已转交上级判定（前端不展示气泡）
MSG_CHITCHAT = "chitchat"                # 任务中插入的纯闲聊即时回复

STATUS_RUNNING = "running"
STATUS_DONE = "done"


def gen_interim_id() -> str:
    return f"am_{uuid.uuid4().hex[:12]}"


def make_interim_extra(
    message_id: str,
    msg_kind: str,
    *,
    status: str = STATUS_RUNNING,
    task_id: Optional[int] = None,
    note: str = "",
    attachments: Optional[List[Dict[str, Any]]] = None,
    created_at: Optional[float] = None,
) -> Dict[str, Any]:
    """构造 thinking SSE 事件的顶层扩展字段。"""
    extra: Dict[str, Any] = {
        "kind": ASSISTANT_MESSAGE_KIND,
        "message_id": message_id,
        "msg_kind": msg_kind,
        "status": status,
        "task_id": task_id,
        "created_at": float(created_at or time.time()),
    }
    if note:
        extra["note"] = note
    if attachments:
        extra["attachments"] = copy.deepcopy(attachments)
    return extra


TASK_ID_KEY = "task_id"


def set_task_id(stop_signal: Any, task_id: Optional[int]) -> None:
    """把当前顶层大任务的会话内持久号写到 stop_signal（每轮主任务一个）。"""
    if isinstance(stop_signal, dict):
        stop_signal[TASK_ID_KEY] = int(task_id) if task_id is not None else None


def get_task_id(stop_signal: Any) -> Optional[int]:
    if not isinstance(stop_signal, dict):
        return None
    val = stop_signal.get(TASK_ID_KEY)
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


__all__ = [
    "THINKING_EVENT", "ASSISTANT_MESSAGE_KIND",
    "MSG_DELIVERABLE", "MSG_GUIDANCE_ACK", "MSG_GUIDANCE_ADOPTED",
    "MSG_GUIDANCE_QUEUED", "MSG_CHITCHAT",
    "STATUS_RUNNING", "STATUS_DONE",
    "gen_interim_id", "make_interim_extra",
    "TASK_ID_KEY", "set_task_id", "get_task_id",
]
