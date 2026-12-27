"""
_media_generate.py
媒体生成类独立协议接口：
- /v1/images/generations 文生图          JSON 请求 → JSON 响应
- /v1/audio/speech       文字转语音      JSON 请求 → 二进制音频
- /v1/videos/generations 视频生成        异步任务：提交 → 查询（支持后台轮询便捷版 / 前台主动轮询版）
独立通路，不复用 chat 转发逻辑
"""
import asyncio
import json
import time
from typing import Any, Dict, Optional, Tuple

from ._config import resolve_model
from ._exceptions import InvalidParamError, UpstreamRequestError
from ._media_http import build_headers, media_request


# =========================================================
# 文生图 /v1/images/generations
# =========================================================
async def image_generate_handler(body: Dict[str, Any]) -> Dict[str, Any]:
    """文生图：POST base_url（JSON），返回上游 OpenAI 兼容响应（url 或 b64_json）"""
    if not isinstance(body, dict):
        raise InvalidParamError("图片生成请求体必须是对象")
    model_alias = body.get("model")
    if not model_alias:
        raise InvalidParamError("图片生成缺少 model 字段")
    route = resolve_model(model_alias)
    if route.get("api_type") != "image_generations":
        raise InvalidParamError(f"模型 {model_alias} 不是文生图模型（api_type 应为 image_generations）")
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidParamError("图片生成 prompt 不能为空")

    payload = {k: v for k, v in body.items() if v is not None}
    payload["model"] = route.get("model", model_alias)
    headers = build_headers(route)
    headers["Content-Type"] = "application/json"

    result = await media_request(
        model_alias, "POST", route["base_url"], json_body=payload, headers=headers, parse="json"
    )
    if not isinstance(result, dict):
        raise UpstreamRequestError(f"图片生成上游返回非对象响应: {str(result)[:200]}")
    return result


# =========================================================
# 文字转语音 /v1/audio/speech
# =========================================================
async def tts_generate_handler(body: Dict[str, Any]) -> bytes:
    """文字转语音：POST base_url（JSON），响应体为二进制音频，返回音频 bytes"""
    if not isinstance(body, dict):
        raise InvalidParamError("TTS 请求体必须是对象")
    model_alias = body.get("model")
    if not model_alias:
        raise InvalidParamError("TTS 缺少 model 字段")
    route = resolve_model(model_alias)
    if route.get("api_type") != "audio_speech":
        raise InvalidParamError(f"模型 {model_alias} 不是语音合成模型（api_type 应为 audio_speech）")
    text = body.get("input")
    if not isinstance(text, str) or not text.strip():
        raise InvalidParamError("TTS input 不能为空")
    voice = body.get("voice")
    if not isinstance(voice, str) or not voice.strip():
        raise InvalidParamError("TTS voice 不能为空")

    payload = {k: v for k, v in body.items() if v is not None}
    payload["model"] = route.get("model", model_alias)
    headers = build_headers(route, accept="audio/*, application/json")
    headers["Content-Type"] = "application/json"

    audio_bytes, content_type = await media_request(
        model_alias, "POST", route["base_url"], json_body=payload, headers=headers, parse="bytes"
    )
    if not audio_bytes:
        raise UpstreamRequestError("TTS 上游返回空音频")
    if "json" in (content_type or "").lower() and audio_bytes.lstrip()[:1] in (b"{", b"["):
        raise UpstreamRequestError(f"TTS 上游返回 JSON 而非音频: {audio_bytes[:200]!r}")
    return audio_bytes


# =========================================================
# 视频生成 /v1/videos/generations（异步任务）
# =========================================================
_VIDEO_ID_PATHS = (
    "id", "task_id", "request_id",
    "data.id", "data.task_id", "output.task_id", "result.id", "data.0.id",
)
_VIDEO_STATUS_PATHS = (
    "task_status", "status", "state",
    "data.task_status", "data.status", "output.task_status", "result.status",
)
_VIDEO_URL_PATHS = (
    "video_result.0.url", "video_result.0.video_url", "video_url", "url",
    "output.video_url", "output.video_urls.0",
    "data.video_url", "data.video_urls.0", "data.0.url",
    "result.video_url", "result.url",
)
_VIDEO_ERROR_PATHS = (
    "error.message", "error", "message", "msg", "fail_reason", "data.fail_reason",
)
_DEFAULT_SUCCESS_VALUES = ("SUCCESS", "SUCCEEDED", "COMPLETED", "DONE", "FINISHED")
_DEFAULT_FAILURE_VALUES = ("FAILED", "FAILURE", "CANCELED", "CANCELLED", "ERROR", "ERRORED")


def _dig(data: Any, path: str) -> Any:
    """按点路径取值，支持字典键与列表下标（如 video_result.0.url）"""
    cur = data
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _dig_first(data: Any, paths: Tuple[str, ...]) -> Any:
    for path in paths:
        value = _dig(data, path)
        if value not in (None, "", [], {}):
            return value
    return None


def _polling_cfg(route: Dict[str, Any]) -> Dict[str, Any]:
    cfg = route.get("video_polling")
    return cfg if isinstance(cfg, dict) else {}


def _cfg_path(poll_cfg: Dict[str, Any], key: str) -> Optional[str]:
    value = poll_cfg.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _merge_poll_headers(route: Dict[str, Any], poll_cfg: Dict[str, Any]) -> Dict[str, str]:
    headers = build_headers(route)
    extra_headers = poll_cfg.get("headers")
    if isinstance(extra_headers, dict):
        for k, v in extra_headers.items():
            headers[str(k)] = str(v)
    return headers


def _video_status(raw: Any, poll_cfg: Dict[str, Any]) -> Tuple[str, Any]:
    """返回 (归一化状态 pending/succeeded/failed, 上游原始状态值)"""
    raw_status = None
    status_path = _cfg_path(poll_cfg, "status_path")
    if status_path:
        raw_status = _dig(raw, status_path)
    if raw_status is None:
        raw_status = _dig_first(raw, _VIDEO_STATUS_PATHS)
    status_str = str(raw_status).strip().upper() if raw_status is not None else ""
    success_values = poll_cfg.get("success_values") or _DEFAULT_SUCCESS_VALUES
    failure_values = poll_cfg.get("failure_values") or _DEFAULT_FAILURE_VALUES
    success_set = {str(v).strip().upper() for v in success_values}
    failure_set = {str(v).strip().upper() for v in failure_values}
    if status_str in success_set:
        return "succeeded", raw_status
    if status_str in failure_set:
        return "failed", raw_status
    return "pending", raw_status


def _normalize_video(raw: Any, task_id: Optional[str], poll_cfg: Dict[str, Any]) -> Dict[str, Any]:
    status, raw_status = _video_status(raw, poll_cfg)
    url_path = _cfg_path(poll_cfg, "video_url_path")
    url_value = _dig(raw, url_path) if url_path else None
    if url_value is None:
        url_value = _dig_first(raw, _VIDEO_URL_PATHS)
    video_url = url_value if isinstance(url_value, str) and url_value else None
    error_message = None
    if status == "failed":
        err_val = _dig_first(raw, _VIDEO_ERROR_PATHS)
        if isinstance(err_val, str):
            error_message = err_val
        elif err_val is not None:
            error_message = json.dumps(err_val, ensure_ascii=False)[:300]
    return {
        "task_id": task_id,
        "status": status,
        "raw_status": raw_status,
        "video_url": video_url,
        "error": error_message,
        "raw": raw,
    }


async def video_submit_handler(body: Dict[str, Any]) -> Dict[str, Any]:
    """视频生成异步任务提交（前台主动轮询第 1 步）"""
    if not isinstance(body, dict):
        raise InvalidParamError("视频生成请求体必须是对象")
    model_alias = body.get("model")
    if not model_alias:
        raise InvalidParamError("视频生成缺少 model 字段")
    route = resolve_model(model_alias)
    if route.get("api_type") != "video_generations":
        raise InvalidParamError(
            f"模型 {model_alias} 不是视频生成模型（api_type 应为 video_generations）"
        )
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidParamError("视频生成 prompt 不能为空")
    poll_cfg = _polling_cfg(route)
    submit_url = _cfg_path(poll_cfg, "submit_url") or route["base_url"]

    payload = {k: v for k, v in body.items() if v is not None}
    payload["model"] = route.get("model", model_alias)
    headers = _merge_poll_headers(route, poll_cfg)
    headers["Content-Type"] = "application/json"

    raw = await media_request(
        model_alias, "POST", submit_url, json_body=payload, headers=headers, parse="json"
    )
    if not isinstance(raw, dict):
        raise UpstreamRequestError(f"视频生成提交返回非对象响应: {str(raw)[:200]}")

    task_id = None
    id_path = _cfg_path(poll_cfg, "id_path")
    if id_path:
        task_id = _dig(raw, id_path)
    if task_id in (None, ""):
        task_id = _dig_first(raw, _VIDEO_ID_PATHS)
    task_id = str(task_id) if task_id not in (None, "") else None

    normalized = _normalize_video(raw, task_id, poll_cfg)
    if task_id is None and normalized["status"] != "succeeded":
        raise UpstreamRequestError(
            f"视频生成提交响应缺少任务 ID（可检查模型配置 video_polling.id_path）: {str(raw)[:200]}"
        )
    return normalized


async def video_query_handler(body: Dict[str, Any]) -> Dict[str, Any]:
    """视频生成任务查询（前台主动轮询第 N 步）：body={model, task_id}"""
    if not isinstance(body, dict):
        raise InvalidParamError("视频任务查询请求体必须是对象")
    model_alias = body.get("model")
    if not model_alias:
        raise InvalidParamError("视频任务查询缺少 model 字段")
    route = resolve_model(model_alias)
    if route.get("api_type") != "video_generations":
        raise InvalidParamError(
            f"模型 {model_alias} 不是视频生成模型（api_type 应为 video_generations）"
        )
    task_id = body.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise InvalidParamError("视频任务查询缺少 task_id")
    task_id = task_id.strip()

    poll_cfg = _polling_cfg(route)
    query_url = _cfg_path(poll_cfg, "query_url")
    if not query_url:
        raise InvalidParamError(
            f"模型 {model_alias} 缺少 video_polling.query_url 配置，无法查询视频任务"
            "（可写完整查询地址并用 {task_id} 占位，如 https://host/api/async-result/{task_id}）"
        )
    if "{task_id}" in query_url or "{id}" in query_url:
        url = query_url.replace("{task_id}", task_id).replace("{id}", task_id)
    else:
        url = f"{query_url.rstrip('/')}/{task_id}"

    headers = _merge_poll_headers(route, poll_cfg)
    raw = await media_request(model_alias, "GET", url, headers=headers, parse="json")
    if not isinstance(raw, dict):
        raise UpstreamRequestError(f"视频任务查询返回非对象响应: {str(raw)[:200]}")
    return _normalize_video(raw, task_id, poll_cfg)


async def video_generate_handler(body: Dict[str, Any]) -> Dict[str, Any]:
    """
    视频生成（后台轮询便捷版）：提交后服务端按间隔轮询直到成功/失败/超时
    body 可带 poll_interval / poll_timeout（秒），缺省读 video_polling.interval / timeout 或 5s / 600s
    """
    if not isinstance(body, dict):
        raise InvalidParamError("视频生成请求体必须是对象")
    model_alias = body.get("model")
    if not model_alias:
        raise InvalidParamError("视频生成缺少 model 字段")
    route = resolve_model(model_alias)
    if route.get("api_type") != "video_generations":
        raise InvalidParamError(
            f"模型 {model_alias} 不是视频生成模型（api_type 应为 video_generations）"
        )
    poll_cfg = _polling_cfg(route)

    interval = body.get("poll_interval")
    timeout_total = body.get("poll_timeout")
    if interval is None:
        interval = poll_cfg.get("interval", 5.0)
    if timeout_total is None:
        timeout_total = poll_cfg.get("timeout", 600.0)
    try:
        interval = float(interval)
        timeout_total = float(timeout_total)
    except (TypeError, ValueError):
        raise InvalidParamError("poll_interval / poll_timeout 必须是数字（秒）")
    interval = max(0.1, interval)
    timeout_total = max(interval, timeout_total)

    submit_body = {k: v for k, v in body.items() if k not in ("poll_interval", "poll_timeout")}
    first = await video_submit_handler(submit_body)
    if first["status"] in ("succeeded", "failed") or not first.get("task_id"):
        return first

    task_id = first["task_id"]
    start = time.time()
    polls = 0
    last = first
    while True:
        elapsed = time.time() - start
        if elapsed >= timeout_total:
            raise UpstreamRequestError(
                f"视频生成轮询超时（{timeout_total:.0f}s），task_id={task_id} 状态={last.get('status')}；"
                "可调用 query_video_generation 继续查询"
            )
        await asyncio.sleep(min(interval, max(0.0, timeout_total - elapsed)))
        polls += 1
        last = await video_query_handler({"model": model_alias, "task_id": task_id})
        if last["status"] in ("succeeded", "failed"):
            last["polls"] = polls
            return last
