# -*- coding: utf-8 -*-
"""安全响应头注入：X-Content-Type-Options / X-Frame-Options / CSP / Referrer-Policy / HSTS 等。"""
from starlette.middleware.base import BaseHTTPMiddleware


_CSP = "default-src 'self'; frame-ancestors 'none'"
# /agent 单文件自包含 UI 需放行内联 style/script 与 data: 图片（favicon / 附件预览）；仅对该路径生效
_CSP_AGENT = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
              "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-XSS-Protection"] = "0"
        path = "/" + (request.url.path or "").lstrip("/")
        is_agent = path == "/agent" or path.startswith("/agent/")
        response.headers["Content-Security-Policy"] = _CSP_AGENT if is_agent else _CSP
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Cache-Control"] = "no-store"
        return response
