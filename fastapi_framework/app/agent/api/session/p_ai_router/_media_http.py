"""
_media_http.py
多媒体独立通路共用的 aiohttp 请求助手
统一处理：RPM 限流、重试退避、连接计数、错误封装、响应解析
【内部私有模块，禁止外部直接导入】
"""
import asyncio
from typing import Any, Callable, Dict, Optional

import aiohttp

from ._config import (
    AUTH,
    GATEWAY_CONFIG,
    decrement_connections,
    increment_connections,
    log,
    resolve_model,
)
from ._exceptions import UpstreamRequestError
from ._limiter import rate_limiter, wait_for_rate_limit

BASE_RETRY_DELAY = 1.0
MAX_RETRY_DELAY = 60.0
RETRY_MULTIPLIER = 2.0


def build_headers(route: Dict[str, Any], accept: str = "application/json") -> Dict[str, str]:
    """按模型路由配置构造基础请求头（含鉴权）"""
    headers: Dict[str, str] = {"Accept": accept}
    auth_key = route.get("auth")
    if auth_key:
        headers["Authorization"] = f"Bearer {AUTH[auth_key]}"
    return headers


async def media_request(
    model_alias: str,
    method: str,
    url: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
    form_builder: Optional[Callable[[], aiohttp.FormData]] = None,
    headers: Optional[Dict[str, str]] = None,
    parse: str = "json",
) -> Any:
    """
    发送一次多媒体上游请求（带 RPM 限流与重试退避）
    :param method: HTTP 方法（GET / POST）
    :param url: 完整上游地址
    :param json_body: JSON 请求体（与 form_builder 二选一）
    :param form_builder: multipart 表单构造器（每次重试重新构造，避免 body 被消费）
    :param parse: "json" → dict/list；"bytes" → (bytes, content_type)；"text" → (str, content_type)
    :return: 按 parse 指定的解析结果
    :raises UpstreamRequestError: 上游非 200 或网络失败（4xx 非 429 不重试）
    """
    route = resolve_model(model_alias)
    if headers is None:
        headers = build_headers(route)

    rpm_limit = route.get("rpm_limit", 0)
    max_retries = max(0, int(GATEWAY_CONFIG.get("max_retries", 0)))
    timeout = aiohttp.ClientTimeout(total=GATEWAY_CONFIG.get("timeout", 600))
    last_error: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        try:
            await wait_for_rate_limit(model_alias, rpm_limit)
            rate_limiter.mark_request(model_alias)
            increment_connections()
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    request_kwargs: Dict[str, Any] = {"headers": headers}
                    if json_body is not None:
                        request_kwargs["json"] = json_body
                    elif form_builder is not None:
                        request_kwargs["data"] = form_builder()
                    async with session.request(method, url, **request_kwargs) as response:
                        status = response.status
                        if status != 200:
                            error_text = await response.text()
                            err = UpstreamRequestError(
                                f"多媒体上游返回 HTTP {status}: {error_text[:300]}"
                            )
                            # 4xx（除 429 限流）属于请求问题，不重试
                            setattr(err, "retryable", status == 429 or status >= 500)
                            raise err
                        if parse == "json":
                            return await response.json(content_type=None)
                        if parse == "bytes":
                            return await response.read(), response.headers.get("Content-Type", "")
                        if parse == "text":
                            return await response.text(), response.headers.get("Content-Type", "")
                        raise ValueError(f"unknown parse mode: {parse}")
            finally:
                decrement_connections()
        except asyncio.CancelledError:
            raise
        except UpstreamRequestError as e:
            last_error = e
            if not getattr(e, "retryable", True) or attempt >= max_retries:
                raise
        except aiohttp.ClientError as e:
            last_error = e
            if attempt >= max_retries:
                raise UpstreamRequestError(f"多媒体上游请求失败: {e}")
        except ValueError:
            raise
        delay = min(BASE_RETRY_DELAY * (RETRY_MULTIPLIER ** attempt), MAX_RETRY_DELAY)
        log(
            f"[MEDIA] {model_alias} 请求失败，准备重试 {attempt + 1}/{max_retries} "
            f"delay={delay:.1f}s: {last_error}",
            "WARN",
        )
        await asyncio.sleep(delay)

    raise UpstreamRequestError(f"多媒体上游请求最终失败: {last_error}")
