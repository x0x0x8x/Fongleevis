# -*- coding: utf-8 -*-
"""中途正式助手消息（协议 + 待裁决缓冲）。

SSE 复用现有 thinking 通道，通过事件顶层 ``kind="assistant_message"`` 与
可折叠的执行进度日志区分：
  - 普通 thinking：进度日志，前端进折叠面板；
  - assistant_message：独立、常显的助手正式消息，带 message_id / msg_kind / status。

落记忆时机严格延后到「被收取」：
  1. 执行中由某节点 LLM 明确收取进当前任务；
  2. 轮末仍未裁决者转入后备队列，待 queue_arbiter 仲裁选中。
两者之外只发前端、不写 ai_event / ai_memory，避免 LLM 提前召回看到未裁决内容。
"""

from __future__ import annotations

import copy
import threading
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


class PendingInterimStore:
    """线程安全的本轮待裁决中途正式消息缓冲（仅内存，不落库）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: List[Dict[str, Any]] = []

    def add(self, item: Dict[str, Any]) -> Dict[str, Any]:
        copied = copy.deepcopy(item)
        with self._lock:
            self._items.append(copied)
        return copy.deepcopy(copied)

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._items)

    def remove(self, message_ids: List[str]) -> List[Dict[str, Any]]:
        ids = {str(x) for x in (message_ids or [])}
        removed: List[Dict[str, Any]] = []
        with self._lock:
            kept: List[Dict[str, Any]] = []
            for it in self._items:
                if str(it.get("message_id")) in ids:
                    removed.append(copy.deepcopy(it))
                else:
                    kept.append(it)
            self._items = kept
        return removed

    def clear(self) -> List[Dict[str, Any]]:
        with self._lock:
            items = copy.deepcopy(self._items)
            self._items = []
        return items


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


def ensure_pending_interims(stop_signal: Any) -> Optional[PendingInterimStore]:
    if not isinstance(stop_signal, dict):
        return None
    store = stop_signal.get("_pending_interim_messages")
    if isinstance(store, PendingInterimStore):
        return store
    store = PendingInterimStore()
    stop_signal["_pending_interim_messages"] = store
    return store


def get_pending_interims(stop_signal: Any) -> Optional[PendingInterimStore]:
    if not isinstance(stop_signal, dict):
        return None
    store = stop_signal.get("_pending_interim_messages")
    return store if isinstance(store, PendingInterimStore) else None


__all__ = [
    "THINKING_EVENT", "ASSISTANT_MESSAGE_KIND",
    "MSG_DELIVERABLE", "MSG_GUIDANCE_ACK", "MSG_GUIDANCE_ADOPTED",
    "MSG_GUIDANCE_QUEUED", "MSG_CHITCHAT",
    "STATUS_RUNNING", "STATUS_DONE",
    "gen_interim_id", "make_interim_extra",
    "PendingInterimStore", "ensure_pending_interims", "get_pending_interims",
    "TASK_ID_KEY", "set_task_id", "get_task_id",
]
