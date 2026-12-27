"""
Agent 对话入口的多模态/文档附件适配（text + image_url + file）。

对外约定：
- /agent/chat 的 message 支持纯文本 str，或内容块数组：
  - {"type": "text", "text": "..."}
  - {"type": "image_url", "image_url": {"url": "https://..." | "data:image/..."}}
  - {"type": "file", "file": {"name": "报告.pdf", "data": "data:application/pdf;base64,..."}}
- 视频/音频块暂不开放

内部约定：
- 任务编排、日志、记忆原文只使用纯文本 task_text / display_text，不把 base64 原文拼进文本；
- 图片块提取为 media_blocks，由 orchestrator 在需要看图的 LLM 请求上透传；
  后台 request_media 索要到的图片/音频/视频原生块也追加到本轮 media_blocks（不落历史/记忆）
- 文档附件在本机解析成纯文本（documents），在本轮 user prompt 中注入；
  会话/记忆原文只保留 "[附带文件 N 个：文件名]" 说明
- 用户随消息上传的非文本附件另整理为 attachments（图片二进制 / 文档提取文本），
  供记忆系统按事件留存（ai_attachment）并按容量阈值压缩/丢弃；远程图片只存 URL 引用
"""
import base64
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple, Union

from .document_content import (
    MAX_DOC_FILES,
    MAX_DOC_TOTAL_BYTES,
    MAX_DOC_TOTAL_CHARS,
    ParsedDocument,
    format_documents_display_notice,
    parse_document_file,
)

MessageInput = Union[str, List[Dict[str, Any]]]

_SUPPORTED_IMAGE_PREFIXES = ("http://", "https://", "data:image/")
_UNSUPPORTED_MEDIA_TYPES = ("video_url", "audio_url", "input_audio")


@dataclass
class ParsedAgentMessage:
    task_text: str
    media_blocks: List[Dict[str, Any]] = field(default_factory=list)
    display_text: str = ""
    documents: List[ParsedDocument] = field(default_factory=list)
    # 供记忆系统留存的非文本附件：图片 {kind:image, name,mime,data|source_url}；
    # 文档 {kind:text, name, text, raw_size}
    attachments: List[Dict[str, Any]] = field(default_factory=list)


def _image_attachment_from_url(url: str, idx: int) -> Dict[str, Any] | None:
    """把 image_url 转成记忆附件输入：data URL 解出二进制；远程 URL 只留引用。"""
    if url.startswith("data:image/"):
        try:
            head, payload = url.split(",", 1)
            if ";base64" not in head.lower():
                return None
            raw = base64.b64decode("".join(payload.split()), validate=False)
            if not raw:
                return None
            mime = head[5:].split(";", 1)[0].strip().lower() or "image/png"
            ext_map = {
                "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
                "image/gif": "gif", "image/webp": "webp", "image/bmp": "bmp",
                "image/svg+xml": "svg", "image/tiff": "tiff",
            }
            ext = ext_map.get(mime, "img")
            return {
                "kind": "image",
                "name": f"图片_{idx}.{ext}",
                "mime": mime,
                "data": raw,
                "raw_size": len(raw),
            }
        except Exception:
            return None
    if url.startswith(("http://", "https://")):
        return {
            "kind": "image",
            "name": f"图片_{idx}",
            "mime": "",
            "source_url": url,
            "raw_size": len(url.encode("utf-8")),
        }
    return None


def _decode_doc_data_url(data: str) -> Tuple[str, bytes] | None:
    """解出文档 data URL 的 (mime, 原始字节)；失败返回 None。

    原件二进制用于记忆附件「一级淘汰前可下载原件」，提取文本另存 text_content。
    """
    try:
        if not isinstance(data, str) or not data.startswith("data:"):
            return None
        head, payload = data.split(",", 1)
        if ";base64" not in head.lower():
            return None
        mime = head[5:].split(";", 1)[0].strip().lower() or "application/octet-stream"
        raw = base64.b64decode("".join(payload.split()), validate=False)
        if not raw:
            return None
        return mime, raw
    except Exception:
        return None


def _build_attachments(
    media_blocks: List[Dict[str, Any]],
    documents: List[ParsedDocument],
    doc_raws: List[Tuple[str, bytes] | None] | None = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    img_idx = 0
    for block in media_blocks:
        if not isinstance(block, dict) or block.get("type") != "image_url":
            continue
        info = block.get("image_url") or {}
        url = info.get("url") if isinstance(info, dict) else None
        if not isinstance(url, str) or not url:
            continue
        img_idx += 1
        att = _image_attachment_from_url(url, img_idx)
        if att is not None:
            items.append(att)
    for idx, doc in enumerate(documents):
        if not doc.text:
            continue
        item: Dict[str, Any] = {
            "kind": "text",
            "name": doc.name,
            "mime": "text/plain",
            "text": doc.text,
            "raw_size": int(doc.size or 0),
        }
        raw_pair = doc_raws[idx] if doc_raws and idx < len(doc_raws) else None
        if raw_pair:
            mime, raw = raw_pair
            item["data"] = raw
            item["mime"] = mime or item["mime"]
        items.append(item)
    return items


def parse_agent_message(message: MessageInput) -> ParsedAgentMessage:
    """
    解析并校验用户输入，完成文档附件的本地文本提取。

    - task_text: 用户文字（供任务编排使用；不含附件正文）
    - media_blocks: image_url 内容块（保持顺序）
    - display_text: 用于日志/记忆/会话展示的文本（仅文件名与数量标记，不含 base64/全文）
    - documents: 已解析的文档附件（正文已按单文件/总量上限截断）

    校验/解析失败抛 ValueError（含 DocumentError）。
    """
    if isinstance(message, str):
        if not message or not message.strip():
            raise ValueError("消息内容不能为空")
        return ParsedAgentMessage(
            task_text=message, media_blocks=[], display_text=message,
            documents=[], attachments=[],
        )

    if not isinstance(message, list):
        raise ValueError("message 必须是字符串或内容块数组")
    if not message:
        raise ValueError("消息内容不能为空")

    text_parts: List[str] = []
    media_blocks: List[Dict[str, Any]] = []
    documents: List[ParsedDocument] = []
    doc_raws: List[Tuple[str, bytes] | None] = []
    total_doc_bytes = 0

    for idx, block in enumerate(message):
        if not isinstance(block, dict):
            raise ValueError(f"message[{idx}] 必须是对象")
        btype = block.get("type")

        if btype == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError(f"message[{idx}] text 块缺少 text 字符串")
            if text.strip():
                text_parts.append(text)

        elif btype == "image_url":
            info = block.get("image_url")
            if not isinstance(info, dict) or not isinstance(info.get("url"), str) or not info["url"]:
                raise ValueError(f"message[{idx}] image_url 块缺少 url")
            url = info["url"]
            if not url.startswith(_SUPPORTED_IMAGE_PREFIXES):
                raise ValueError(
                    f"message[{idx}] image_url.url 仅支持 http(s):// 或 data:image/ 开头的地址"
                )
            media_blocks.append({"type": "image_url", "image_url": dict(info)})

        elif btype == "file":
            if len(documents) >= MAX_DOC_FILES:
                raise ValueError(f"最多附带 {MAX_DOC_FILES} 个文档文件")
            info = block.get("file")
            if not isinstance(info, dict):
                raise ValueError(f"message[{idx}] file 块缺少 file 对象")
            name = info.get("name")
            data = info.get("data")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"message[{idx}] file.name 必须是非空字符串")
            if not isinstance(data, str):
                raise ValueError(f"message[{idx}] file.data 必须是 base64 data URL 字符串")
            doc = parse_document_file(name, data)
            total_doc_bytes += doc.size
            if total_doc_bytes > MAX_DOC_TOTAL_BYTES:
                raise ValueError(
                    f"文档附件总大小超过上限（{MAX_DOC_TOTAL_BYTES // 1024 // 1024}MB）"
                )
            documents.append(doc)
            doc_raws.append(_decode_doc_data_url(data))

        elif btype in _UNSUPPORTED_MEDIA_TYPES:
            raise ValueError(
                f"当前 agent 仅支持文本、图片与文档附件（text/image_url/file），暂不支持 {btype} 内容块"
            )

        else:
            raise ValueError(f"message[{idx}] 不支持的内容块类型: {btype}")

    if not text_parts and not media_blocks and not documents:
        raise ValueError("消息内容不能为空")

    # 文档附件总量截断（单文件上限已在解析器中处理）
    if documents:
        remaining = MAX_DOC_TOTAL_CHARS
        for doc in documents:
            if remaining <= 0:
                doc.text = "（文档提取文字总量超出上限，余下内容未包含）"
                doc.chars = len(doc.text)
                doc.truncated = True
            elif len(doc.text) > remaining:
                doc.text = doc.text[:remaining]
                doc.chars = remaining
                doc.truncated = True
                remaining = 0
            else:
                remaining -= len(doc.text)

    if text_parts:
        task_text = "\n".join(text_parts)
    elif media_blocks and documents:
        task_text = "[用户发送了图片和文档]"
    elif documents:
        task_text = "[用户发送了文档附件]"
    else:
        task_text = "[用户发送了图片]"

    notices: List[str] = []
    if media_blocks:
        notices.append(f"[附带图片 {len(media_blocks)} 张]")
    if documents:
        notices.append(format_documents_display_notice(documents))
    display_text = task_text + ("\n" + "\n".join(notices) if notices else "")
    attachments = _build_attachments(media_blocks, documents, doc_raws)

    return ParsedAgentMessage(
        task_text=task_text,
        media_blocks=media_blocks,
        display_text=display_text,
        documents=documents,
        attachments=attachments,
    )


def normalize_agent_message(message: MessageInput) -> Tuple[str, List[Dict[str, Any]], str]:
    """
    向后兼容的归一化入口，返回 (task_text, media_blocks, display_text)。
    新代码请使用 parse_agent_message 以同时拿到 documents。
    """
    parsed = parse_agent_message(message)
    return parsed.task_text, parsed.media_blocks, parsed.display_text


def build_user_message_with_media(prompt: str, media_blocks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    构造带媒体块的 user 消息（OpenAI 兼容内容块数组格式）。
    无媒体时保持原纯文本消息不变。
    支持本模块用户输入的 image_url 块，以及后台 request_media 追加的
    input_audio / audio_url / video_url 块。
    """
    if not media_blocks:
        return {"role": "user", "content": prompt}
    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for block in media_blocks:
        btype = block.get("type") if isinstance(block, dict) else None
        if btype in ("image_url", "audio_url", "video_url"):
            info = block.get(btype) or {}
            content.append({"type": btype, btype: dict(info)})
        elif btype == "input_audio":
            info = block.get("input_audio") or {}
            content.append({"type": "input_audio", "input_audio": dict(info)})
    return {"role": "user", "content": content}
