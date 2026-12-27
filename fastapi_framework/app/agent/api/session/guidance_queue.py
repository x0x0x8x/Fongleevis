# -*- coding: utf-8 -*-
"""非中断用户中途指导队列。

设计要点：
- 指导消息挂在活动轮次的 stop_signal 上（``_user_guidance_queue``），
  由 ``/agent/guide`` 入队，编排器各节点在最近的下一笔 LLM 请求前取出携带。
- 每条指导独立判断归属：某节点 LLM 判定“不属于本层”时调用 defer，
  记录当前节点路径；该节点自身及其所有后代节点都不再看到该指导，
  等该节点返回后，上级节点路径不是被延迟路径的后代，于是能重新看到。
- 某节点采纳指导后调用 adopt，从队列移除（“清除缓存”，不重复插入），
  后续依赖记忆系统召回。
- 顶层 Master 判定“不属于当前任务”的指导（forward_guidance=true），
  不再上交，而是转入后备队列（``_standby_guidance_queue``）；
  本轮结束时，指导队列中所有未被采纳的残留项也一并转入后备队列。
  后备队列在当前任务正常结束后作为“排队任务”由 Master 仲裁合并执行，
  用户中断当前任务时后备队列一并停止并在回复中说明。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

GUIDANCE_QUEUE_KEY = "_user_guidance_queue"
STANDBY_QUEUE_KEY = "_standby_guidance_queue"
GUIDANCE_SOURCE = "user_guidance"


def _is_same_or_descendant(node_path: str, deferred_path: str) -> bool:
    """node_path 是否等于 deferred_path 或位于其下级路径。"""
    if not deferred_path:
        return False
    path = str(node_path or "")
    base = str(deferred_path)
    return path == base or path.startswith(base + "/")


class GuidanceQueue:
    """线程安全的单轮用户指导队列。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: List[Dict[str, Any]] = []

    def enqueue(self, content: str, source: str = GUIDANCE_SOURCE,
                extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        text = str(content or "").strip()
        if not text:
            raise ValueError("指导消息不能为空")
        item: Dict[str, Any] = {
            "id": f"gd_{uuid.uuid4().hex[:12]}",
            "content": text,
            "source": source or GUIDANCE_SOURCE,
            "created_at": time.time(),
            "deferred_paths": [],
        }
        if isinstance(extra, dict):
            item.update(copy.deepcopy(extra))
        with self._lock:
            self._items.append(item)
        return copy.deepcopy(item)

    def peek_for_node(self, node_path: str) -> Optional[Dict[str, Any]]:
        """返回当前节点可见的最早一条待处理指导（FIFO）。"""
        with self._lock:
            for item in self._items:
                deferred = item.get("deferred_paths") or []
                if any(_is_same_or_descendant(node_path, dp) for dp in deferred):
                    continue
                return copy.deepcopy(item)
        return None

    def defer_for_node(self, guidance_id: str, node_path: str) -> Optional[Dict[str, Any]]:
        """某节点判定不属于本层：标记该节点（含后代）不再看到此指导。"""
        with self._lock:
            for item in self._items:
                if item.get("id") == guidance_id:
                    deferred = item.setdefault("deferred_paths", [])
                    if node_path not in deferred:
                        deferred.append(node_path)
                    return copy.deepcopy(item)
        return None

    def adopt(self, guidance_id: str) -> Optional[Dict[str, Any]]:
        """某节点采纳指导：从队列移除（后续不再重复插入）。"""
        with self._lock:
            for idx, item in enumerate(self._items):
                if item.get("id") == guidance_id:
                    return copy.deepcopy(self._items.pop(idx))
        return None

    def pending_count(self) -> int:
        with self._lock:
            return len(self._items)

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._items)

    def clear(self) -> List[Dict[str, Any]]:
        """移除并返回队列中的所有条目。"""
        with self._lock:
            items = copy.deepcopy(self._items)
            self._items = []
        return items


def ensure_guidance_queue(stop_signal: Any) -> Optional[GuidanceQueue]:
    """获取/初始化 stop_signal 上的指导队列（非 dict 返回 None）。"""
    if not isinstance(stop_signal, dict):
        return None
    queue = stop_signal.get(GUIDANCE_QUEUE_KEY)
    if isinstance(queue, GuidanceQueue):
        return queue
    queue = GuidanceQueue()
    stop_signal[GUIDANCE_QUEUE_KEY] = queue
    return queue


def get_guidance_queue(stop_signal: Any) -> Optional[GuidanceQueue]:
    if not isinstance(stop_signal, dict):
        return None
    queue = stop_signal.get(GUIDANCE_QUEUE_KEY)
    return queue if isinstance(queue, GuidanceQueue) else None


def ensure_standby_queue(stop_signal: Any) -> Optional[GuidanceQueue]:
    """获取/初始化 stop_signal 上的后备队列（跨多轮排队任务，非 dict 返回 None）。"""
    if not isinstance(stop_signal, dict):
        return None
    queue = stop_signal.get(STANDBY_QUEUE_KEY)
    if isinstance(queue, GuidanceQueue):
        return queue
    queue = GuidanceQueue()
    stop_signal[STANDBY_QUEUE_KEY] = queue
    return queue


def get_standby_queue(stop_signal: Any) -> Optional[GuidanceQueue]:
    if not isinstance(stop_signal, dict):
        return None
    queue = stop_signal.get(STANDBY_QUEUE_KEY)
    return queue if isinstance(queue, GuidanceQueue) else None


def enqueue_guidance(stop_signal: Any, content: str,
                     source: str = GUIDANCE_SOURCE,
                     extra: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    queue = ensure_guidance_queue(stop_signal)
    if queue is None:
        return None
    return queue.enqueue(content, source=source, extra=extra)


def peek_guidance_for_node(stop_signal: Any, node_path: str) -> Optional[Dict[str, Any]]:
    queue = get_guidance_queue(stop_signal)
    if queue is None:
        return None
    return queue.peek_for_node(node_path)


def defer_guidance(stop_signal: Any, guidance_id: str,
                   node_path: str) -> Optional[Dict[str, Any]]:
    queue = get_guidance_queue(stop_signal)
    if queue is None:
        return None
    return queue.defer_for_node(guidance_id, node_path)


def adopt_guidance(stop_signal: Any, guidance_id: str) -> Optional[Dict[str, Any]]:
    queue = get_guidance_queue(stop_signal)
    if queue is None:
        return None
    return queue.adopt(guidance_id)


def _push_standby_item(standby: GuidanceQueue, item: Dict[str, Any], note: str = "") -> Optional[Dict[str, Any]]:
    """把一条已有条目原样放入后备队列（保留原 id / created_at / origin 以便去重与 FIFO）。"""
    content = str(item.get("content") or "").strip()
    if not content:
        return None
    item_id = (
        (item.get("message_id") or item.get("id"))
        if str(item.get("origin") or "") == "assistant_message"
        else (item.get("id") or item.get("message_id"))
    )
    extra: Dict[str, Any] = {
        "id": item_id or f"gd_{uuid.uuid4().hex[:12]}",
        "created_at": item.get("created_at") or time.time(),
        "origin": item.get("origin") or "guidance",
    }
    for key in ("message_id", "msg_kind", "note", "attachments", "task_id", "produced_at"):
        if item.get(key) is not None:
            extra[key] = copy.deepcopy(item[key])
    if note:
        extra["note"] = note
    default_source = "assistant_message" if extra["origin"] == "assistant_message" else GUIDANCE_SOURCE
    return standby.enqueue(
        content,
        source=item.get("source") or default_source,
        extra=extra,
    )


def push_interim_to_standby(stop_signal: Any, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """把一条未被节点收取的中途正式消息转入后备队列，等待仲裁选取时再落记忆。"""
    standby = ensure_standby_queue(stop_signal)
    if standby is None:
        return None
    payload = dict(item)
    payload.setdefault("origin", "assistant_message")
    payload.setdefault("source", "assistant_message")
    payload.setdefault("created_at", time.time())
    existing_ids = {str(x.get("message_id") or x.get("id")) for x in standby.snapshot()}
    if str(payload.get("message_id") or payload.get("id")) in existing_ids:
        return None
    return _push_standby_item(standby, payload, note=payload.get("note") or "轮末未被节点收取")


def move_guidance_to_standby(stop_signal: Any, guidance_id: str,
                             note: str = "") -> Optional[Dict[str, Any]]:
    """把指导队列中的一条移入后备队列（顶层 Master 判定不属于当前任务时调用）。"""
    gq = get_guidance_queue(stop_signal)
    standby = ensure_standby_queue(stop_signal)
    if gq is None or standby is None:
        return None
    item = gq.adopt(guidance_id)
    if not item:
        return None
    moved = _push_standby_item(standby, item, note=note)
    sorted_items = sorted(standby.snapshot(), key=lambda x: float(x.get("created_at") or 0))
    standby.clear()
    for it in sorted_items:
        standby.enqueue(it.get("content", ""), source=it.get("source") or GUIDANCE_SOURCE, extra=it)
    return moved


def requeue_adopted_to_standby(stop_signal: Any, item: Optional[Dict[str, Any]],
                               note: str = "") -> Optional[Dict[str, Any]]:
    """把「已被某节点采纳、随后被顶层复核改判为独立新任务」的指导放回后备队列。

    与 move_guidance_to_standby 不同：此时指导已从指导队列移除（已 adopt），
    直接以原 id/内容/创建时间写入后备队列，保持前端胶囊与后续队列条目 id 一致。
    """
    standby = ensure_standby_queue(stop_signal)
    if standby is None or not isinstance(item, dict):
        return None
    content = str(item.get("content") or "").strip()
    if not content:
        return None
    gid = str(item.get("id") or "").strip()
    existing = standby.snapshot()
    if gid and any(str(x.get("id")) == gid for x in existing):
        return None
    extra = {
        "id": gid or f"gd_{uuid.uuid4().hex[:12]}",
        "created_at": item.get("created_at") or time.time(),
        "origin": item.get("origin") or "guidance",
    }
    for key in ("message_id", "msg_kind", "attachments", "task_id", "produced_at"):
        if item.get(key) is not None:
            extra[key] = copy.deepcopy(item[key])
    pushed = _push_standby_item(standby, {"content": content, "source": item.get("source") or GUIDANCE_SOURCE, **extra}, note=note)
    if pushed is None:
        return None
    sorted_items = sorted(standby.snapshot(), key=lambda x: float(x.get("created_at") or 0))
    standby.clear()
    for it in sorted_items:
        standby.enqueue(it.get("content", ""), source=it.get("source") or GUIDANCE_SOURCE, extra=it)
    return pushed


def drain_guidance_to_standby(stop_signal: Any, note: str = "") -> List[Dict[str, Any]]:
    """将指导队列中所有未被采纳的残留项转入后备队列，返回转入的条目列表。"""
    gq = get_guidance_queue(stop_signal)
    standby = ensure_standby_queue(stop_signal)
    if gq is None or standby is None:
        return []
    moved: List[Dict[str, Any]] = []
    existing_ids = {str(x.get("id")) for x in standby.snapshot()}
    for item in gq.clear():
        if str(item.get("id")) in existing_ids:
            continue
        pushed = _push_standby_item(standby, item, note=note)
        if pushed is not None:
            moved.append(pushed)
            existing_ids.add(str(item.get("id")))
    if moved:
        # 按用户原消息时间排序，保证 FIFO（席位上先发出的消息在前）
        sorted_items = sorted(standby.snapshot(), key=lambda x: float(x.get("created_at") or 0))
        standby.clear()
        for it in sorted_items:
            standby.enqueue(it.get("content", ""), source=it.get("source") or GUIDANCE_SOURCE, extra=it)
    return moved


def standby_snapshot(stop_signal: Any) -> List[Dict[str, Any]]:
    queue = get_standby_queue(stop_signal)
    if queue is None:
        return []
    items = queue.snapshot()
    return sorted(items, key=lambda x: float(x.get("created_at") or 0))


def remove_standby_items(stop_signal: Any, item_ids: List[str]) -> List[Dict[str, Any]]:
    """按 id 从后备队列移除已选中的条目，返回实际移除的条目列表。"""
    queue = get_standby_queue(stop_signal)
    if queue is None:
        return []
    removed: List[Dict[str, Any]] = []
    for gid in item_ids or []:
        got = queue.adopt(str(gid))
        if got:
            removed.append(got)
    return removed


def clear_standby(stop_signal: Any) -> List[Dict[str, Any]]:
    """清空后备队列并返回被清除的条目列表。"""
    queue = get_standby_queue(stop_signal)
    if queue is None:
        return []
    return queue.clear()


__all__ = [
    "GUIDANCE_QUEUE_KEY",
    "STANDBY_QUEUE_KEY",
    "GUIDANCE_SOURCE",
    "GuidanceQueue",
    "ensure_guidance_queue",
    "get_guidance_queue",
    "ensure_standby_queue",
    "get_standby_queue",
    "enqueue_guidance",
    "peek_guidance_for_node",
    "defer_guidance",
    "adopt_guidance",
    "move_guidance_to_standby",
    "requeue_adopted_to_standby",
    "drain_guidance_to_standby",
    "push_interim_to_standby",
    "standby_snapshot",
    "remove_standby_items",
    "clear_standby",
]
