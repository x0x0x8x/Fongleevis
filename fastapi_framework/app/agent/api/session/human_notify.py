"""
人类在环通知（HITL）载荷构造与归一化。

统一承载高风险操作确认（safe_verify，kind=approval）以及后续复用同一通道的
人类在环通知 / 向用户索要等场景。前端由统一的通知组件渲染。

载荷字段（JSON 可序列化）：
- verify_id: 本次通知/确认的唯一 ID（用户响应时回传 /agent/verify）
- kind: approval | notice | request_media ...（缺省 approval）
- severity: info | warning | danger | success（缺省 warning）
- title / subtitle: 头部文案
- reason: 纯文本说明（兼容旧格式：data 直接为字符串时自动归到 reason）
- blocks: 内容块数组，支持
    {"type": "text", "text": "..."}
    {"type": "image_url", "image_url": {"url": "https://... 或 data:image/..."}}
    {"type": "file", "file": {"name": "...", "url"?: "...", "size"?: 123, "mime"?: "..."}}
    {"type": "audio_url", "audio_url": {"url": "..."}}
    {"type": "video_url", "video_url": {"url": "..."}}
- details: [{"label": "...", "value": "...", "code": true?}] 结构化详情
- timeout: 自动拒绝秒数（由会话运行配置决定，不由载荷指定）
- actions: [{"id": "...", "label": "...", "result": true|false, "variant"?: "primary|secondary|danger"}]
  可选；缺省由前端按“拒绝 / 允许执行”生成。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List

DEFAULT_KIND = "approval"
DEFAULT_SEVERITY = "warning"
DEFAULT_TITLE = "需要你的确认"
DEFAULT_SUBTITLE = "高风险操作等待确认"
DEFAULT_REASON = "检测到需要确认的高风险操作"
MAX_DETAIL_VALUE_LEN = 4000

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie)",
    re.IGNORECASE,
)


def _is_sensitive_key(key: Any) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(str(key or "")))


def _sanitize_detail_value(key: Any, value: Any) -> Any:
    """脱敏敏感字段；嵌套结构递归处理。"""
    if _is_sensitive_key(key):
        return "***"
    if isinstance(value, dict):
        return {
            k: _sanitize_detail_value(k, v)
            for k, v in value.items()
            if k != "session_id"
        }
    if isinstance(value, list):
        return [_sanitize_detail_value(key, item) for item in value]
    return value


def _clip_text(text: str, limit: int = MAX_DETAIL_VALUE_LEN) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n...（已截断，共 {len(text)} 字符）"


def build_confirm_notification(
    reason: Any,
    tool_name: str = "",
    tool_args: Any = None,
) -> Dict[str, Any]:
    """构造高风险操作确认通知载荷（交给 stream_callback("safe_verify", ...)）。"""
    reason_text = str(reason).strip() if reason is not None else ""
    reason_text = reason_text or DEFAULT_REASON

    payload: Dict[str, Any] = {
        "kind": DEFAULT_KIND,
        "severity": DEFAULT_SEVERITY,
        "title": "安全审查",
        "subtitle": "高风险操作等待你的确认",
        "reason": reason_text,
        "blocks": [{"type": "text", "text": reason_text}],
    }

    details: List[Dict[str, Any]] = []
    if tool_name:
        details.append({"label": "工具", "value": str(tool_name), "code": True})

    clean_args = _sanitize_detail_value("", tool_args)
    if clean_args not in (None, {}, [], ""):
        try:
            args_text = json.dumps(clean_args, ensure_ascii=False, indent=2, default=str)
        except Exception:
            args_text = str(clean_args)
        details.append(
            {
                "label": "参数",
                "value": _clip_text(args_text),
                "code": True,
            }
        )

    if details:
        payload["details"] = details
    return payload


def normalize_safe_verify_payload(data: Any) -> Dict[str, Any]:
    """把 stream_callback 传入的 safe_verify 数据归一化为统一通知载荷。

    兼容三种输入：
    - dict：直接作为结构化载荷
    - JSON object 字符串：解析为结构化载荷
    - 普通字符串：作为 reason（旧格式）
    """
    raw: Dict[str, Any] = {}
    reason_text = ""

    if isinstance(data, dict):
        raw = dict(data)
        reason_text = str(raw.get("reason") or "")
    elif isinstance(data, str):
        text = data.strip()
        parsed = None
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                parsed = None
        if parsed is not None:
            raw = dict(parsed)
            reason_text = str(raw.get("reason") or "")
        else:
            reason_text = text
    elif data is not None:
        reason_text = str(data)

    payload: Dict[str, Any] = dict(raw)
    reason_text = (
        reason_text.strip()
        or str(payload.get("message") or payload.get("reason") or "").strip()
        or DEFAULT_REASON
    )
    payload["reason"] = reason_text
    payload.setdefault("kind", DEFAULT_KIND)
    payload.setdefault("severity", DEFAULT_SEVERITY)
    payload.setdefault("title", DEFAULT_TITLE)
    payload.setdefault("subtitle", DEFAULT_SUBTITLE)

    blocks = payload.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        payload["blocks"] = [{"type": "text", "text": reason_text}]

    return payload


def build_safe_verify_event(data: Any, verify_id: str, timeout: int) -> Dict[str, Any]:
    """构造发给前端 SSE 的安全确认事件（verify_id / timeout 由服务端强制写入）。"""
    event = normalize_safe_verify_payload(data)
    event["verify_id"] = verify_id
    event["timeout"] = timeout
    return event
