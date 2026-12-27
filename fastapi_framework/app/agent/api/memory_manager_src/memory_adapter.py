# -*- coding: utf-8 -*-
"""
旧 MemorySpace 协议适配层（backend=ai）
======================================
后端切到 ai_memory 后，调用方（session.py / routes.py / goal_orchestrator.py）
仍按旧 MemorySpace 接口访问 `_memory_space`。本适配层负责保持旧接口形状与语义：

  - 会话消息流：append / append_batch / get_messages_with_metadata /
    get_all_summaries / get_memory / delete / clear
    → 落 ai_memory.db 的 ai_message 表（独立于提炼后的记忆节点），
      保证前端刷新历史、删除/清空消息、编排层 top_history 全部恢复正常。
  - 记忆节点（ai_event / ai_memory / ai_experience）由 memory_bridge 与
    orchestrator 的 _ai_write 钩子、ai_memory.recall 独立维护，不用来冒充对话消息。

ID 形状与旧版一致：str message_id。写入语义（user/assistant/tool 校验、
summary、tool_calls、created_at 排序等）与旧 MemorySpace 对齐。
"""

from __future__ import annotations

from typing import List, Dict, Any, Optional

try:
    from .ai_memory import get_ai_memory
except ImportError:
    from ai_memory import get_ai_memory


class AIMemorySpaceAdapter:
    """把旧 MemorySpace 的会话消息协议映射到 ai_memory 的 ai_message 表。"""

    def __init__(self, space_id: str):
        self.space_id = space_id
        self._engine = get_ai_memory(space_id=space_id)

    # -------- 消息写入 --------
    def append(
        self,
        role: str,
        content: Optional[str] = None,
        summary: str = "",
        tool_calls: Optional[List[Dict]] = None,
        tool_call_id: Optional[str] = None,
        created_at: Optional[str] = None,
        task_id: Optional[int] = None,
    ) -> str:
        return self._engine.append_message(
            role=role,
            content=content,
            summary=summary,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            created_at=created_at,
            task_id=task_id,
        )

    def append_batch(self, memories: List[Dict[str, Any]]) -> List[str]:
        return self._engine.append_messages(memories)

    # -------- 消息读取（旧协议形状） --------
    def get_all_summaries(
        self,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, str]:
        return self._engine.get_message_summaries(order_by=order_by, limit=limit)

    def get_memory(self, memory_ids: List[str]) -> Dict[str, Dict]:
        return self._engine.get_messages_by_ids(memory_ids)

    def get_messages_with_metadata(self, order_by: str = "created_at ASC") -> List[Dict]:
        return self._engine.get_messages_with_metadata(order_by=order_by)

    # -------- 消息删除/清空 --------
    def delete(self, memory_id: str) -> bool:
        return self._engine.delete_message(memory_id)

    def delete_round(self, memory_id: str) -> Dict[str, Any]:
        """删除该消息所属整轮：成对消息 + 该轮事件/记忆/附件，并重建向量索引。"""
        return self._engine.delete_message_round(memory_id)

    def clear(self) -> int:
        return self._engine.clear_messages()

    def clear_all(self, include_global_experience: bool = False) -> Dict[str, int]:
        """清空当前会话的全部记忆：ai_event / ai_memory / ai_attachment + ai_message。

        与 legacy clear 的差别：不只删消息流，还清提炼出的记忆点与事件、附件句柄，
        并重建 FAISS 索引；默认保留跨会话共享的全局经验。
        """
        memories = int(self._engine.clear(include_global_experience=include_global_experience) or 0)
        messages = int(self._engine.clear_messages() or 0)
        return {"memories": memories, "messages": messages}

    # -------- 诊断 --------
    def stats(self) -> Dict[str, Any]:
        return self._engine.stats()


def get_adapter(space_id: str) -> AIMemorySpaceAdapter:
    return AIMemorySpaceAdapter(space_id)


__all__ = ["AIMemorySpaceAdapter", "get_adapter"]
