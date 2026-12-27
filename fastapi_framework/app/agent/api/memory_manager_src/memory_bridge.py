# -*- coding: utf-8 -*-
"""
记忆桥接层（薄）
================
只做三件事，刻意保持轻量（区别于被回退的旧版 memory_gateway）：
  1. backend 开关判断：agent.memory.backend = legacy | ai
  2. write_memory(source, material) —— 5 类节点统一入口，内部走 memory_llm 提炼 + ai_memory 落库
  3. recall_memories(task) —— 就近 + 映射召回，返回 HistoryItem 形状供注入只读背景区

约束：
  - legacy 模式下所有操作是 no-op，生产行为零变化；
  - write 素材是节点**返回输出**（已简化），不传执行期历史；
  - 召回项包装成 HistoryItem（role=user、无 tool_calls），不参与 master 的整数编号契约、
    也不参与 worker 的 [ID:xxx] 编号契约——插入只读背景区，进入节点前装配完成。
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple

try:
    from ..agent_config import get_config
except ImportError:
    try:
        from agent_config import get_config
    except ImportError:
        def get_config(path, default=None):
            return default

try:
    from . import memory_llm
    from .ai_memory import get_ai_memory
except ImportError:
    import memory_llm
    from ai_memory import get_ai_memory


def _cfg(path: str, default=None):
    try:
        v = get_config(path)
    except Exception:
        v = None
    return default if v is None else v


def is_ai() -> bool:
    """是否启用 AI 记忆后端。默认 legacy（关闭），生产行为零变化。"""
    return str(_cfg("agent.memory.backend", "legacy")).strip().lower() == "ai"


def _time_tag(ts: Any) -> str:
    """把召回项的时间戳格式化成简短可读前缀，让 LLM 能识别新旧规则/经验。

    时间语义：普通记忆=事件发生/记录时间，经验=总结沉淀时间；两者都带 timestamp。
    异常值返回空串，不破坏注入内容。
    """
    try:
        value = float(ts)
        if value <= 0:
            return ""
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def get_engine(space_id: str):
    return get_ai_memory(space_id=space_id)


# 附件引用预算（字符）：召回上下文只列附件引用（ID/名称/类型/状态），不携带正文。
_ATTACH_WRITE_PER_DOC_CHARS = 1500
_ATTACH_WRITE_TOTAL_CHARS = 3000
_ATTACH_RECALL_REF_CHARS_DEFAULT = 2000


def _attachment_write_material(text: str, attachments: Optional[List[Dict[str, Any]]]) -> str:
    """把文本附件内容拼进写侧提炼材料，让记忆点覆盖附件主题（否则文档内容不可检索）。"""
    if not attachments:
        return text
    docs: List[str] = []
    notes: List[str] = []
    budget = _ATTACH_WRITE_TOTAL_CHARS
    for att in attachments:
        if not isinstance(att, dict):
            continue
        kind = str(att.get("kind") or "")
        name = str(att.get("name") or "未命名附件")
        if kind == "text":
            body = str(att.get("text") or "")
            if not body:
                continue
            take = min(_ATTACH_WRITE_PER_DOC_CHARS, budget, len(body))
            if take <= 0:
                continue
            budget -= take
            docs.append(f"[附件 {name}]\n{body[:take]}")
        elif kind == "image":
            notes.append(f"[图片附件 {name}]")
    parts: List[str] = []
    if text:
        parts.append(text)
    if notes:
        parts.append(" ".join(notes))
    if docs:
        parts.append("[附件内容]\n" + "\n\n".join(docs))
    return "\n\n".join(parts)


def _recall_attachment_chars() -> int:
    try:
        value = _cfg("agent.memory.attachments.recall_ref_chars", None)
        if value is None:
            # 兼容旧配置键（语义已改为引用段字符预算）
            value = _cfg("agent.memory.attachments.recall_text_chars", _ATTACH_RECALL_REF_CHARS_DEFAULT)
        value = int(value)
    except (TypeError, ValueError):
        value = _ATTACH_RECALL_REF_CHARS_DEFAULT
    return max(0, value)


_KIND_LABEL = {"image": "图片", "text": "文档"}


def _fmt_attach_size(n: Any) -> str:
    try:
        size = int(n or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return ""
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f}MB"
    if size >= 1024:
        return f"{size / 1024:.0f}KB"
    return f"{size}B"


def _format_event_attachments(
    attachments: List[Dict[str, Any]], budget: int
) -> Tuple[str, int]:
    """把事件附件格式化为「仅引用」的 [事件附件] 段，并扣减字符预算。

    召回上下文**不携带附件正文/摘要/二进制**，只给地址与元信息（ID、类型、名称、
    原件/模糊状态），由模型按需调用 read_memory_attachment(attachment_id, mode) 单独提取：
      - text：读取附件内留存的文本（文档提取正文或模糊摘要），任何模型可用；
      - file：取用上传的原始文件（图片/音频/视频作为原生块，需要对应多模态能力）。
    """
    lines: List[str] = []
    for att in attachments or []:
        if not isinstance(att, dict) or budget <= 0:
            continue
        kind = str(att.get("kind") or "")
        label = _KIND_LABEL.get(kind, "附件")
        name = str(att.get("name") or "附件")
        aid = att.get("attachment_id")
        compressed = bool(att.get("compressed"))
        state = "模糊记忆" if compressed else "原件"

        meta_parts: List[str] = []
        size_txt = _fmt_attach_size(att.get("size_bytes"))
        if size_txt:
            meta_parts.append(size_txt)
        w, h = att.get("width"), att.get("height")
        if w and h:
            meta_parts.append(f"{w}×{h}")
        if compressed:
            pw, ph = att.get("preview_width"), att.get("preview_height")
            if pw and ph:
                meta_parts.append(f"模糊版 {pw}×{ph}")
        if att.get("has_text"):
            meta_parts.append("含文本")
        meta = (" " + " ".join(meta_parts)) if meta_parts else ""

        has_text = bool(att.get("has_text")) or (kind != "image" and not compressed)
        has_content = bool(att.get("has_content"))
        if kind == "image":
            if not has_content and att.get("source_url"):
                hint = f"mode=\"file\"（远程引用，需 image 能力或直接索要 {att.get('source_url')}）"
            else:
                hint = "mode=\"file\"（需 image 能力）"
        else:
            parts = []
            if has_text:
                parts.append("mode=\"text\" 读文本")
            if has_content:
                parts.append("mode=\"file\" 取上传文件" + ("（模糊版）" if compressed else ""))
            hint = "；".join(parts) if parts else "无可用内容"

        line = f"- [{aid}] {label}「{name}」{meta} · {state} · {hint}"
        if len(line) > budget:
            break
        budget -= len(line) + 1
        lines.append(line)
    if not lines:
        return "", budget
    header = "[事件附件]（仅引用、未加载内容；需要时调用 read_memory_attachment 单独提取）"
    budget = max(0, budget - len(header) - 1)
    return header + "\n" + "\n".join(lines), budget


def write_memory(
    space_id: str,
    source: str,
    material: Any,
    attachments: Optional[List[Dict[str, Any]]] = None,
    task_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """4 类节点统一写入入口。legacy 模式 no-op。

    Args:
        space_id: 记忆空间（会话 ID）
        source: user_input / assistant_reply / master_decision / worker_decision /
                worker_output / executor_summary / execution_error / assistant_message ...
        material: 节点返回输出（已简化的文本/可序列化对象）
        attachments: 可选的非文本记忆附件（用户随消息上传的图片/文档提取文本）。
                随事件一起落入 ai_attachment，由引擎按两级容量阈值压缩/丢弃。
                不传时行为与旧版完全一致。
        task_id: 顶层大任务的会话内持久号（1、2、3…）；None 表示游离内容
                （如任务中插入的闲聊回复），不挂任何当前任务。

    Returns:
        写入结果 {"event_id":int, "memory_ids":list, "exp_ids":list}；legacy 返回 None。
        任何异常都吞掉并降级，绝不阻断主流程。
    """
    if not is_ai() or (material is None and not attachments):
        return None
    try:
        text = material if isinstance(material, str) else (
            "" if material is None else str(material)
        )
        if not text.strip() and not attachments:
            return None
        engine = get_engine(space_id)
        # 已有经验作为去重/冲突提示喂给写侧（全局经验、最近在前，长度由 memory_llm 侧封顶）。
        # 带 exp_id，供 LLM 判断新经验与旧经验冲突时用 replaces 标记覆盖。
        # 这是轻量只读查询，不额外发 LLM 请求，也不需要编排层传参。
        try:
            exp_rows = engine.get_experiences(order_desc=True)
            existing = [{
                "exp_id": r.get("exp_id"),
                "content": (r.get("exp_content") or r.get("memory_content") or ""),
            } for r in exp_rows]
        except Exception:
            existing = []
        extract_material = _attachment_write_material(text, attachments)
        extracted = memory_llm.extract_memories_for_write(
            extract_material, source, existing
        ) if extract_material.strip() else {
            "memories": [], "experiences": []
        }
        # 两类内容来自不同 JSON 字段，在此各自转成存储层入参：
        # memories 带原文 event_id 存 ai_memory；experiences 为全局独立经验存 ai_experience。
        memories = [{"content": c, "type": 0} for c in extracted.get("memories", [])]
        experiences = []
        for exp in extracted.get("experiences", []):
            if isinstance(exp, dict):
                experiences.append({
                    "content": exp.get("content", ""),
                    "type": 1,
                    "replaces": exp.get("replaces", []),
                })
            else:
                experiences.append({"content": str(exp), "type": 1, "replaces": []})
        entries = memories + experiences
        if not entries and not attachments:
            return None
        # 纯附件（无记忆点）仍写事件，保证附件可留存；原文用附件名标注便于识别
        if not text.strip():
            names = [
                str(a.get("name") or "").strip()
                for a in (attachments or [])
                if isinstance(a, dict) and str(a.get("name") or "").strip()
            ]
            text = ("[附件] " + "、".join(names)) if names else "[非文本附件]"
        return engine.write(text, entries, attachments=attachments, task_id=task_id)
    except Exception:
        # 后台记忆写入绝不影响主任务
        return None


def capture_recall_watermark(space_id: str) -> Optional[Dict[str, int]]:
    """在请求开始时抓取记忆写入水位（本空间当前最大 event_id）。

    之后本轮写入的事件（用户输入、规划决策、节点输出）event_id 大于该水位，
    传给 recall_memories / get_recent_memory_context 时不参与本轮召回，
    避免"本轮刚写入的内容被自己当成历史记忆注入"。legacy 返回 None。
    """
    if not is_ai():
        return None
    try:
        return get_engine(space_id).get_recall_watermark()
    except Exception:
        return None


def _wm_before_event(watermark: Any) -> Optional[int]:
    if isinstance(watermark, dict) and watermark.get("max_event_id") is not None:
        try:
            return int(watermark["max_event_id"])
        except (TypeError, ValueError):
            return None
    return None


def get_recent_memory_context(space_id: str, max_chars: Optional[int] = None,
                              watermark: Optional[Dict[str, int]] = None,
                              include_event_ids: Optional[List[int]] = None) -> str:
    """召回侧短就近上下文：取本空间最近记忆点拼串（legacy 返回空串）。

    用于喂给 LLM 提炼探索 query 的"背景"，不是注入正式上下文的原文。
    max_chars 默认读 agent.memory.extract.max_context_chars。
    watermark 非空时只取水位及之前事件的记忆点（本轮新写入不参与）。
    include_event_ids：水位豁免事件（本轮用户中途指导事件，实时可召回）。
    """
    if not is_ai():
        return ""
    if max_chars is None:
        max_chars = int(_cfg("agent.memory.extract.max_context_chars", 800) or 0)
    if max_chars <= 0:
        return ""
    try:
        return get_engine(space_id).get_recent_memory_context(
            max_chars,
            before_event_id=_wm_before_event(watermark),
            include_event_ids=include_event_ids,
        )
    except Exception:
        return ""


def recall_memories(space_id: str, task: str, top_k: int = 10,
                    recent_context: str = "",
                    watermark: Optional[Dict[str, int]] = None,
                    include_event_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    """就近 + 映射召回，按 `{原文 + [记忆点]*N}` 条目返回 HistoryItem（只读背景项）。

    流程：
      1. 从「本节点 task + 短就近上下文（记忆点）」提炼探索 query（LLM 轻量）；
      2. ai_memory.recall(query_text=数组, include_recent=True) 命中记忆点；
      3. 以记忆点所属事件条目为单位聚合：命中任一记忆点 → 通过 get_entries()
         带回该条目的原文 evidence + 该条目下全部记忆点（关联召回），
         同一条目只注入一次；经验(type=1)保持独立全量项。
      4. 每条内容带 `[记录于 YYYY-MM-DD HH:MM]` 时间前缀，供 LLM 在同一主题的
         新旧规则/经验之间取最新（时间戳异常时省略前缀）。
    watermark：本轮开始前抓取的水位；非空时 event_id 大于水位的本轮写入不参与召回。
    include_event_ids：水位豁免事件（本轮已采纳的用户中途指导事件）。

    任何异常都吞掉并降级为空，绝不阻断主流程。
    """
    if not is_ai() or not task:
        return []
    try:
        engine = get_engine(space_id)
        queries = memory_llm.extract_queries_for_recall(task, recent_context)
        hits = engine.recall(
            query_text=queries,
            top_k=top_k,
            include_recent=True,  # 显式打开；具体 N/token/size 由配置控制
            before_event_id=_wm_before_event(watermark),
            include_event_ids=include_event_ids,
        )

        # 条目聚合：同一 event_id 下多个记忆点只保留一个条目项；
        # 优先级 bullseye > recent > radiation，保证关联召回信息最全的命中不被弱命中覆盖。
        _KIND_RANK = {"bullseye": 3, "recent": 2, "radiation": 1}
        event_hits: Dict[int, Dict[str, Any]] = {}
        exp_items: List[tuple] = []

        def _exp_item(h: Dict[str, Any], content: str, stamp: str) -> Dict[str, Any]:
            tagged = f"[记录于 {stamp}] {content}" if stamp else content
            return {
                "id": f"mem-{h.get('memory_id')}-{h.get('hit_kind')}",
                "source": "memory",
                "role": "user",
                "summary": tagged,
                "content": tagged,
                "is_deliverable": False,
                "tool_calls": None,
                "tool_call_id": None,
            }

        for h in hits:
            if h.get("is_warning"):
                continue  # 降级提醒不进上下文
            if h.get("hit_kind") == "experience" or int(h.get("memory_type", 0)) == 1:
                content = h.get("memory_content") or ""
                if not content:
                    continue
                stamp = _time_tag(h.get("timestamp"))
                exp_items.append((float(h.get("timestamp") or 0.0), _exp_item(h, content, stamp)))
                continue
            eid = h.get("event_id")
            if eid is None:
                # 兜底：异常数据没有事件归属时仍按记忆点注入
                content = h.get("memory_content") or ""
                if content:
                    stamp = _time_tag(h.get("timestamp"))
                    tagged = f"[记录于 {stamp}] {content}" if stamp else content
                    exp_items.append((float(h.get("timestamp") or 0.0), {
                        "id": f"mem-{h.get('memory_id')}-{h.get('hit_kind')}",
                        "source": "memory",
                        "role": "user",
                        "summary": tagged,
                        "content": tagged,
                        "is_deliverable": False,
                        "tool_calls": None,
                        "tool_call_id": None,
                    }))
                continue
            eid = int(eid)
            rank = _KIND_RANK.get(str(h.get("hit_kind")), 0)
            cur = event_hits.get(eid)
            if cur is None or rank > cur["rank"]:
                event_hits[eid] = {
                    "rank": rank,
                    "hit_kind": h.get("hit_kind"),
                    "timestamp": float(h.get("timestamp") or 0.0),
                }

        entries = engine.get_entries(list(event_hits.keys())) if event_hits else {}
        items_with_ts: List[tuple] = list(exp_items)
        attach_budget = _recall_attachment_chars()

        for eid, meta in event_hits.items():
            entry = entries.get(eid)
            if not entry:
                continue
            raw = str(entry.get("raw_content") or "")
            points = [str(m.get("content") or "") for m in entry.get("memories") or []]
            points = [p for p in points if p]
            attachments = entry.get("attachments") or []
            if not raw and not points and not attachments:
                continue
            ts = float(entry.get("timestamp") or meta["timestamp"] or 0.0)
            stamp = _time_tag(ts)
            parts: List[str] = []
            if raw:
                parts.append(f"[原文]\n{raw}")
            if points:
                parts.append("[记忆点]\n" + "\n".join(f"- {p}" for p in points))
            if attachments and attach_budget > 0:
                att_section, attach_budget = _format_event_attachments(
                    attachments, attach_budget
                )
                if att_section:
                    parts.append(att_section)
            body = "\n".join(parts)
            task_id = entry.get("task_id")
            task_tag = f"[任务 {int(task_id)}]" if task_id is not None else "[游离]"
            time_tag = f"[记录于 {stamp}]" if stamp else ""
            tagged = f"{task_tag} {time_tag}\n{body}".strip() if time_tag else f"{task_tag}\n{body}"
            items_with_ts.append((ts, {
                "id": f"mem-e{eid}-{meta['hit_kind']}",
                "source": "memory",
                "role": "user",
                "summary": tagged,
                "content": tagged,
                "is_deliverable": False,
                "tool_calls": None,
                "tool_call_id": None,
            }))

        items_with_ts.sort(key=lambda pair: pair[0])
        return [it for _, it in items_with_ts]
    except Exception:
        return []


def get_attachment_refs(space_id: str, attachment_ids: Optional[List[Any]]) -> List[Dict[str, Any]]:
    """仅取附件引用元信息（不含二进制/正文），供阶段消息共用同一 ai_attachment 映射。"""
    if not is_ai() or not attachment_ids:
        return []
    try:
        return get_engine(space_id).get_attachment_refs(attachment_ids)
    except Exception:
        return []


def bind_attachments_to_event(space_id: str, event_id: Any,
                              attachment_ids: Optional[List[Any]]) -> int:
    """把已先行落库的附件绑定到落定事件（随事件参与召回与容量淘汰）。"""
    if not is_ai() or event_id is None or not attachment_ids:
        return 0
    try:
        return get_engine(space_id).bind_attachments_to_event(int(event_id), attachment_ids)
    except Exception:
        return 0


__all__ = ["is_ai", "get_engine", "write_memory", "capture_recall_watermark",
           "get_recent_memory_context", "recall_memories",
           "get_attachment_refs", "bind_attachments_to_event"]
