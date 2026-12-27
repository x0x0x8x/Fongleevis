"""
_media_schema.py
多媒体通用常量、类型定义、校验工具
所有多媒体模块共享依赖

内容块类型：
- text        {"type": "text", "text": "..."}
- image_url   {"type": "image_url", "image_url": {"url": "https://..." | "data:image/png;base64,..."}}
- video_url   {"type": "video_url", "video_url": {"url": "..."}}
- audio_url   {"type": "audio_url", "audio_url": {"url": "..."}}
- input_audio {"type": "input_audio", "input_audio": {"data": "<base64>", "format": "wav"}}
"""
from typing import Dict, Any, List, Optional, Literal

MediaType = Literal["text", "image_url", "video_url", "audio_url", "input_audio"]
BASE64_PREFIX = "data:"
HTTP_PREFIXES = ("http://", "https://")

# 内容块类型 → config.json 中模型 multimodal 能力键
BLOCK_TO_CAPABILITY = {
    "image_url": "image",
    "video_url": "video",
    "audio_url": "audio",
    "input_audio": "audio",
}


def is_base64_media_url(url: str) -> bool:
    return url.startswith(BASE64_PREFIX)


def is_remote_http_url(url: str) -> bool:
    return url.startswith(HTTP_PREFIXES)


def validate_media_content_unit(unit: Dict[str, Any]) -> Optional[str]:
    """校验单个内容块；返回 None 表示合法，否则返回错误信息"""
    if not isinstance(unit, dict):
        return "content unit must be dict"
    utype = unit.get("type")
    if utype == "text":
        if not isinstance(unit.get("text"), str):
            return "text unit missing text field"
        return None
    if utype in ("image_url", "video_url", "audio_url"):
        info = unit.get(utype)
        if not isinstance(info, dict) or not isinstance(info.get("url"), str) or not info["url"]:
            return f"{utype} missing url"
        return None
    if utype == "input_audio":
        info = unit.get("input_audio")
        if not isinstance(info, dict) or not isinstance(info.get("data"), str) or not info["data"]:
            return "input_audio missing data"
        if not isinstance(info.get("format"), str) or not info["format"]:
            return "input_audio missing format"
        return None
    return f"unsupported media type: {utype}"


def validate_media_content_array(content: Any) -> Optional[str]:
    """校验一条消息的 content 数组；返回 None 表示合法，否则返回错误信息"""
    if not isinstance(content, list):
        return "content must be list"
    if not content:
        return "content list is empty"
    for idx, unit in enumerate(content):
        err = validate_media_content_unit(unit)
        if err:
            return f"content[{idx}]: {err}"
    return None


def collect_required_capabilities(content: List[Dict[str, Any]]) -> List[str]:
    """返回内容数组所需的模型能力键（去重，保持出现顺序）"""
    capabilities: List[str] = []
    for unit in content:
        if not isinstance(unit, dict):
            continue
        capability = BLOCK_TO_CAPABILITY.get(unit.get("type"))
        if capability and capability not in capabilities:
            capabilities.append(capability)
    return capabilities
