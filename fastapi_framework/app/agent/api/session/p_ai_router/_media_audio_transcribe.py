"""
_media_audio_transcribe.py
/v1/audio/transcriptions
音频文件上传 → 文本（Whisper 类转写）
multipart/form-data 上传，独立协议
"""
from typing import Any, Dict

import aiohttp

from ._config import resolve_model
from ._exceptions import InvalidParamError
from ._media_http import build_headers, media_request


async def audio_transcribe_handler(body: Dict[str, Any]) -> Any:
    """
    语音转写：multipart/form-data 上传音频，转发上游并返回转写结果
    body:
      model (必填), audio (bytes, 必填), filename, content_type,
      language?, prompt?, response_format?, temperature?, extra_fields?
    response_format 为 text/srt/vtt 时返回字符串，否则返回 JSON
    """
    if not isinstance(body, dict):
        raise InvalidParamError("语音转写请求体必须是对象")
    model_alias = body.get("model")
    if not model_alias:
        raise InvalidParamError("语音转写缺少 model 字段")
    route = resolve_model(model_alias)
    if route.get("api_type") != "audio_transcriptions":
        raise InvalidParamError(
            f"模型 {model_alias} 不是语音转写模型（api_type 应为 audio_transcriptions）"
        )
    audio = body.get("audio")
    if not isinstance(audio, (bytes, bytearray, memoryview)) or len(audio) == 0:
        raise InvalidParamError("语音转写 audio 必须是非空 bytes")
    audio_bytes = bytes(audio)
    filename = body.get("filename") or "audio.wav"
    content_type = body.get("content_type") or "application/octet-stream"
    response_format = body.get("response_format") or "json"
    extra_fields = body.get("extra_fields") if isinstance(body.get("extra_fields"), dict) else {}

    def _build_form() -> aiohttp.FormData:
        form = aiohttp.FormData()
        form.add_field("file", audio_bytes, filename=filename, content_type=content_type)
        form.add_field("model", str(route.get("model", model_alias)))
        form.add_field("response_format", str(response_format))
        for key in ("language", "prompt", "temperature"):
            value = body.get(key)
            if value is not None:
                form.add_field(key, str(value))
        for key, value in extra_fields.items():
            if value is not None:
                form.add_field(str(key), str(value))
        return form

    headers = build_headers(route, accept="application/json, text/plain, */*")
    if str(response_format).lower() in ("text", "srt", "vtt"):
        text, _content_type = await media_request(
            model_alias, "POST", route["base_url"],
            form_builder=_build_form, headers=headers, parse="text"
        )
        return text
    return await media_request(
        model_alias, "POST", route["base_url"],
        form_builder=_build_form, headers=headers, parse="json"
    )
