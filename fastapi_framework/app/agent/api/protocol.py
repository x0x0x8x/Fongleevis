# -*- coding: utf-8 -*-
"""Agent 前端协议规范化层（fongleevis-agent/1.0）。

现状：``/agent/*`` 端点随功能逐步长出，响应信封有三种形态
（``{success,data}`` / 顶层平铺 / ``{code,message}``），错误有三种字段
（``detail`` / ``error`` / ``message``）。第三方前端要能独立插拔对接，必须有
唯一、可预测的读取路径，因此在本层**不改业务代码、不删任何旧字段**地收敛：

    成功: {"protocol": ..., "success": true,  "data": <业务载荷>,
           "error_detail": null, "request_id": ...}
    失败: {"protocol": ..., "success": false, "data": null,
           "error_detail": {"code": ..., "message": ..., "request_id": ...},
           "request_id": ...}

- 严格信封：顶层只含上述 5 个字段，不再复制旧平铺字段（deleted_count /
  updated_fields / message / error / detail 等一律收进 data 或 error_detail）。
- 原响应有 ``data`` 时原样保留；没有 ``data`` 时把除信封保留字段外的顶层业务
  字段整体打包进 ``data``。
- SSE 帧追加 ``protocol``/``request_id``；结构化事件（usage/tree/safe_verify/
  queued_task/queued_plan）的 ``data`` 统一归一化为 JSON 对象（不再双重编码成
  JSON 字符串）；``error`` 终态补 ``error_detail``，与 REST 错误信封对齐。
  ``: keepalive`` 注释行与 ``[DONE]`` 哨兵原样透传。
- 所有 ``/agent/*`` 响应带 ``X-Protocol-Version`` 头。
- 配置 ``SFA_AGENT_API_TOKEN`` 后，``/agent/*``（除 ``/agent/health``）要求
  ``Authorization: Bearer <token>``；未配置则维持原有开放行为。
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, StreamingResponse

PROTOCOL_VERSION = "fongleevis-agent/1.0"

# 信封自身占用的顶层键；其余顶层键一律归入 data（同时保留顶层原值以兼容旧前端）
_ENVELOPE_KEYS = frozenset({
    "protocol", "success", "data", "error_detail",
    "error", "detail", "message", "code", "request_id", "timestamp",
})

_STATUS_TEXT = {
    400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
    404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large",
    422: "Validation Error", 429: "Too Many Requests", 500: "Internal Server Error",
    503: "Service Unavailable",
}


def _is_agent_path(path: str) -> bool:
    p = "/" + (path or "").lstrip("/")
    return p == "/agent" or p.startswith("/agent/")


def _request_id(request, response=None) -> str:
    rid = ""
    if response is not None:
        rid = response.headers.get("x-request-id") or ""
    if not rid:
        rid = getattr(request.state, "request_id", "") or ""
    return rid or uuid.uuid4().hex[:12]


def _first_str(*values) -> str:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def normalize_json(body: Any, status: int, request_id: str) -> dict:
    """把任意 /agent/* JSON 响应收敛为严格信封（顶层仅 5 个规范字段）。"""
    if not isinstance(body, dict):
        body = {"data": body}

    explicit_failure = body.get("success") is False
    ok = 200 <= status < 300 and not explicit_failure
    envelope = {
        "protocol": PROTOCOL_VERSION,
        "success": ok,
        "data": None,
        "error_detail": None,
        "request_id": request_id,
    }
    if ok:
        data = body.get("data")
        if data is None:
            data = {k: v for k, v in body.items()
                    if k not in _ENVELOPE_KEYS and k != "request_id"}
        envelope["data"] = data
    else:
        code = body.get("code") if isinstance(body.get("code"), str) else str(status)
        msg = _first_str(body.get("detail"), body.get("message"), body.get("error"))
        envelope["error_detail"] = {
            "code": code,
            "message": msg or _STATUS_TEXT.get(status, "Request Error"),
            "request_id": request_id,
        }
    return envelope


# 结构化 SSE 事件：data 恒为 JSON 对象；其余事件 data 恒为文本字符串
_STRUCTURED_SSE_TYPES = frozenset({
    "usage", "tree", "safe_verify", "queued_task", "queued_plan",
})


def _decode_structured_data(raw: Any) -> Any:
    """把双重编码的结构化 SSE data（JSON 字符串）解码为对象；其余原样返回。"""
    if not isinstance(raw, str):
        return raw
    stripped = raw.strip()
    if not ((stripped.startswith("{") and stripped.endswith("}"))
            or (stripped.startswith("[") and stripped.endswith("]"))):
        return raw
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        return raw
    return parsed if isinstance(parsed, (dict, list)) else raw


def _normalize_sse_line(line: str, request_id: str = "") -> str:
    """统一 SSE ``data: {...}`` 帧的协议字段、结构化 data 与错误信封，保持行尾。"""
    if not line.startswith("data: "):
        return line
    raw_payload = line[6:]
    eol = "\r" if raw_payload.endswith("\r") else ""
    payload = raw_payload.rstrip("\r")
    if payload.strip() == "[DONE]":
        return line
    try:
        obj = json.loads(payload)
    except (ValueError, TypeError):
        return line
    if not isinstance(obj, dict):
        return line
    changed = False
    if obj.get("protocol") != PROTOCOL_VERSION:
        obj["protocol"] = PROTOCOL_VERSION
        changed = True
    if request_id and not obj.get("request_id"):
        obj["request_id"] = request_id
        changed = True
    if obj.get("type") in _STRUCTURED_SSE_TYPES and "data" in obj:
        decoded = _decode_structured_data(obj["data"])
        if decoded is not obj["data"]:
            obj["data"] = decoded
            changed = True
    if obj.get("type") == "error" and not obj.get("error_detail"):
        obj["error_detail"] = {
            "code": "SSE_ERROR",
            "message": _first_str(obj.get("error"), obj.get("message")) or "Stream Error",
            "request_id": request_id,
        }
        changed = True
    if not changed:
        return line
    return "data: " + json.dumps(obj, ensure_ascii=False) + eol


# 兼容旧调用名
_inject_protocol_into_sse_line = _normalize_sse_line


class AgentProtocolMiddleware(BaseHTTPMiddleware):
    """统一 /agent/* 的 JSON 信封、SSE 版本字段与协议响应头。"""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if not _is_agent_path(request.url.path):
            return response

        rid = _request_id(request, response)
        response.headers["X-Protocol-Version"] = PROTOCOL_VERSION
        content_type = response.headers.get("content-type", "")

        if content_type.startswith("text/event-stream"):
            headers = {k: v for k, v in response.headers.items()
                       if k.lower() != "content-length"}
            # 流式响应按行缓冲，避免 data: {...} 被 TCP 分块截断时注入失败。
            iterator = response.body_iterator

            async def _stream():
                buf = ""
                async for raw in iterator:
                    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                    buf += text
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        yield (_normalize_sse_line(line, rid) + "\n").encode("utf-8")
                if buf:
                    yield _normalize_sse_line(buf, rid).encode("utf-8")

            return StreamingResponse(
                _stream(),
                status_code=response.status_code,
                headers=headers,
                media_type="text/event-stream",
            )

        if "application/json" not in content_type:
            return response

        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8"))
        raw = b"".join(chunks)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return response

        normalized = normalize_json(body, response.status_code, rid)
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() != "content-length"}
        return JSONResponse(
            status_code=response.status_code,
            content=normalized,
            headers=headers,
        )


def make_auth_hook(cfg, previous=None):
    """可选 Bearer token 鉴权钩子；与既有 auth_hook 组合，不改未配置 token 的部署。"""
    token = (getattr(cfg, "AGENT_API_TOKEN", "") or "").strip()
    if not token:
        return previous

    def _hook(request):
        path = request.url.path
        if not _is_agent_path(path) or path == "/agent/health":
            return previous(request) if previous else None
        auth = request.headers.get("authorization") or ""
        expected = "Bearer " + token
        if auth != expected:
            return (401, "Unauthorized")
        return previous(request) if previous else None

    return _hook
