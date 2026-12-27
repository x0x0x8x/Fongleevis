"""
后台媒体索要（request_media）的读取/校验/转换辅助。

设计口径：
- 供编排层内置工具 request_media 使用：LLM 主动索取本机路径或 http(s) URL 上的媒体，
  运行时校验后转成原生多模态内容块（image_url / input_audio / video_url）或
  ParsedDocument（本地提取文本），由编排层注入本轮后续 LLM 请求。
- 本模块不持有会话状态、不负责注入；只做来源读取 + 白名单/魔数/体积校验 + 块构造。
- 模型能力门控（image/audio/video 是否开启）由调用方按当前模型能力判断。
- 文档（PDF/Word/PPT/Excel/文本）复用 document_content 的白名单与解析。
"""
from __future__ import annotations

import base64
import ipaddress
import os
import re
import socket
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .document_content import (
    SUPPORTED_EXTENSIONS,
    ParsedDocument,
    _UNSUPPORTED_SPECIAL,
    parse_document_file,
)

# ---- 限制 ----
MAX_REQUEST_MEDIA_PER_TURN = 5
MAX_REQUEST_MEDIA_BYTES = 10 * 1024 * 1024
MAX_REQUEST_MEDIA_TOTAL_BYTES = 30 * 1024 * 1024
MAX_URL_REDIRECTS = 3
MAX_SOURCE_LEN = 4096
DOWNLOAD_TIMEOUT = (10, 30)  # connect, read

# ---- 类型白名单 ----
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})
AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv"})

SUPPORTED_KINDS = ("image", "audio", "video", "document")

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
}

# Content-Type → 扩展名（用于 URL 无扩展名或扩展名不可辨识时）
_CONTENT_TYPE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/x-matroska": ".mkv",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
}

SUPPORTED_MEDIA_HINT = (
    "图片(.png/.jpg/.jpeg/.webp/.gif)、音频(.mp3/.wav/.m4a/.ogg/.flac/.aac)、"
    "视频(.mp4/.webm/.mov/.m4v/.avi/.mkv)、文档(.pdf/.docx/.pptx/.xlsx 及常见文本/代码文件)"
)


class MediaRequestError(ValueError):
    """媒体索要校验/读取失败（消息可直接作为工具结果反馈给 LLM）"""


@dataclass
class PreparedMedia:
    kind: str                       # image / audio / video / document
    name: str
    size: int
    origin: str                     # local / url
    block: Optional[Dict[str, Any]] = None
    document: Optional[ParsedDocument] = None


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes}B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f}KB"
    return f"{num_bytes / 1024 / 1024:.2f}MB"


# ============================================================
# 类型预判
# ============================================================

def _normalize_media_type(media_type: Any) -> str:
    if media_type is None:
        return "auto"
    if not isinstance(media_type, str):
        raise MediaRequestError("media_type 必须是字符串")
    mt = media_type.strip().lower()
    if mt in ("", "auto"):
        return "auto"
    if mt == "file":
        return "document"
    if mt not in SUPPORTED_KINDS:
        raise MediaRequestError("media_type 仅支持 auto / image / audio / video / document")
    return mt


def _ext_to_kind(ext: str) -> Optional[str]:
    ext = (ext or "").lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in SUPPORTED_EXTENSIONS or ext in _UNSUPPORTED_SPECIAL:
        return "document"
    # 白名单外一律按文本兜底解析（不建议），仍归为 document 交给 docpipe
    if ext:
        return "document"
    return None


def _source_ext(source: str) -> str:
    try:
        if source.startswith(("http://", "https://")):
            path_part = urllib.parse.urlparse(source).path
        else:
            path_part = source
        return Path(urllib.parse.unquote(path_part)).suffix.lower()
    except Exception:
        return ""


def preview_media_kind(source: str, media_type: Any = "auto") -> Optional[str]:
    """
    下载/读文件前的类型预判（用于提前做模型能力门控）：
    显式 media_type 优先；否则按来源扩展名推断；仍未知返回 None（后续由响应头/内容判定）。
    """
    if not isinstance(source, str) or not source.strip():
        raise MediaRequestError("source 不能为空")
    mt = _normalize_media_type(media_type)
    if mt != "auto":
        return mt
    return _ext_to_kind(_source_ext(source.strip()))


# ============================================================
# 对外主入口
# ============================================================

def prepare_media(
        source: str,
        media_type: Any = "auto",
        *,
        allowed_roots: Optional[Iterable[Any]] = (),
        restricted_root: Optional[str] = None,
        allow_private_network: bool = False,
) -> PreparedMedia:
    """读取并校验媒体来源，返回可注入的媒体块或 ParsedDocument；失败抛 MediaRequestError"""
    if not isinstance(source, str) or not source.strip():
        raise MediaRequestError("source 必须是非空字符串（本机路径或 http(s) URL）")
    source = source.strip()
    if len(source) > MAX_SOURCE_LEN:
        raise MediaRequestError(f"source 过长（上限 {MAX_SOURCE_LEN} 字符）")

    mt = _normalize_media_type(media_type)

    if source.startswith(("http://", "https://")):
        raw, name, content_type = _fetch_url(source, allow_private_network=allow_private_network)
        origin = "url"
    elif re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://", source):
        raise MediaRequestError("source 仅支持本机路径或 http(s) URL，不支持该协议")
    else:
        raw, name = _read_local_file(source, allowed_roots, restricted_root)
        content_type = ""
        origin = "local"

    return _build_prepared(raw, name, content_type, mt, origin)


def prepare_attachment_media(
        raw: Optional[bytes],
        name: str,
        mime: str = "",
        media_type: Any = "auto",
        text_content: Optional[str] = None,
) -> PreparedMedia:
    """从记忆附件（ai_attachment）的留存内容构造 PreparedMedia。

    供 read_memory_attachment 单独提取记忆附件时使用：
      - 有留存字节（图片原件/模糊图、文档原件）时按字节+名称/类型校验转换；
      - 无字节但有文本（文档模糊摘要、纯文本提取）时构造 document 文本资料。
    不做允许目录/URL 校验（数据来自记忆库内部，可信）。
    """
    mt = _normalize_media_type(media_type)
    display = str(name or "attachment").strip() or "attachment"
    if raw:
        sniffed_mime = ""
        if str(mime or "").lower() in _IMAGE_MIME.values():
            sniffed_mime = str(mime).lower()
            ext = _CONTENT_TYPE_EXT.get(sniffed_mime)
            if ext:
                suffix = Path(display).suffix.lower()
                same = (ext == ".jpg" and suffix in (".jpg", ".jpeg")) or suffix == ext
                if not same:
                    display = (Path(display).stem or "image") + ext
        return _build_prepared(raw, display, sniffed_mime, mt, "memory")
    if text_content:
        if mt not in ("auto", "document"):
            raise MediaRequestError("该记忆附件当前仅存文本内容，media_type 请用 auto 或 document")
        text = str(text_content)
        doc = ParsedDocument(
            name=display, kind="text", text=text, chars=len(text),
            truncated=False, size=len(text.encode("utf-8")),
        )
        return PreparedMedia(
            kind="document", name=doc.name, size=doc.size,
            origin="memory", document=doc,
        )
    raise MediaRequestError("记忆附件内容为空")


def _build_prepared(
        raw: bytes, name: str, content_type: str, mt: str, origin: str
) -> PreparedMedia:
    """按字节魔数/扩展名/Content-Type 校验并构造 PreparedMedia 或 ParsedDocument。"""
    if not name:
        name = "remote_media"
    # 无扩展名时按 Content-Type 补扩展名，供类型判断与文档解析使用
    if "." not in name:
        inferred_ext = _CONTENT_TYPE_EXT.get((content_type or "").lower())
        if inferred_ext:
            name = name + inferred_ext

    ext = Path(name).suffix.lower()
    ext_kind = _ext_to_kind(ext)

    explicit = None if mt == "auto" else mt
    if explicit and ext_kind and ext_kind != explicit:
        raise MediaRequestError(
            f"media_type={explicit} 与文件扩展名 {ext or '（无）'} 不符：{name}"
        )
    kind = explicit or ext_kind
    if not kind and content_type:
        ct_ext = _CONTENT_TYPE_EXT.get(content_type.lower())
        kind = _ext_to_kind(ct_ext) if ct_ext else None
        if kind and "." not in name:
            name += ct_ext
    if not kind:
        raise MediaRequestError(
            f"无法识别媒体类型：{name}；支持的类型：{SUPPORTED_MEDIA_HINT}"
        )

    if len(raw) > MAX_REQUEST_MEDIA_BYTES:
        raise MediaRequestError(
            f"文件过大（{format_size(len(raw))}，单文件上限 {format_size(MAX_REQUEST_MEDIA_BYTES)}）：{name}"
        )
    if not raw:
        raise MediaRequestError(f"文件内容为空：{name}")

    if kind == "image":
        sniffed = _sniff_image(raw)
        if not sniffed:
            raise MediaRequestError(f"{name}：文件内容不是有效的图片（仅支持 PNG/JPEG/WebP/GIF）")
        if ext in _IMAGE_MIME and _ext_family(ext) != _ext_family(sniffed):
            raise MediaRequestError(f"{name}：文件内容与扩展名不符（实际更像 {sniffed[1:]}）")
        mime = _IMAGE_MIME.get(ext) or _IMAGE_MIME.get(sniffed) or "image/png"
        data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        return PreparedMedia(
            kind="image", name=name, size=len(raw), origin=origin,
            block={"type": "image_url", "image_url": {"url": data_url}},
        )

    if kind == "audio":
        if not _sniff_audio(raw):
            raise MediaRequestError(f"{name}：文件内容不是有效的音频（魔数校验失败）")
        fmt = (ext.lstrip(".") or "mp3").lower()
        return PreparedMedia(
            kind="audio", name=name, size=len(raw), origin=origin,
            block={
                "type": "input_audio",
                "input_audio": {
                    "data": base64.b64encode(raw).decode("ascii"),
                    "format": fmt,
                },
            },
        )

    if kind == "video":
        if not _sniff_video(raw):
            raise MediaRequestError(f"{name}：文件内容不是有效的视频（魔数校验失败）")
        mime = _VIDEO_MIME.get(ext, "video/mp4")
        data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        return PreparedMedia(
            kind="video", name=name, size=len(raw), origin=origin,
            block={"type": "video_url", "video_url": {"url": data_url}},
        )

    # document：复用文档附件解析（白名单/魔数/加密/空文本检查）
    doc = parse_document_file(name, f"data:application/octet-stream;base64,{base64.b64encode(raw).decode('ascii')}")
    return PreparedMedia(
        kind="document", name=doc.name, size=len(raw), origin=origin, document=doc,
    )


# ============================================================
# 本机路径
# ============================================================

def _is_within(child: Path, root: Path) -> bool:
    try:
        child_n = os.path.normcase(str(child.resolve()))
        root_n = os.path.normcase(str(root.resolve()))
        return os.path.commonpath([child_n, root_n]) == root_n
    except Exception:
        return False


def _normalize_restricted_root(restricted_root: Optional[str]) -> str:
    """禁访目录也走跨平台解析，避免 Linux 上误把 Windows 盘符路径当相对目录。"""
    raw = (restricted_root or "").strip()
    if not raw:
        return ""
    try:
        from ..agent_config import resolve_platform_path
        return str(resolve_platform_path(raw, fallback="") or "")
    except Exception:
        return raw


def _read_local_file(source: str, allowed_roots: Optional[Iterable[Any]], restricted_root: Optional[str]) -> Tuple[bytes, str]:
    try:
        path = Path(source).expanduser()
    except Exception:
        raise MediaRequestError(f"本机路径无效：{source}")
    if not path.exists():
        raise MediaRequestError(f"本机文件不存在：{source}")
    if not path.is_file():
        raise MediaRequestError(f"不是普通文件：{source}")
    try:
        real = path.resolve(strict=True)
    except Exception as e:
        raise MediaRequestError(f"本机路径解析失败：{source}（{e}）")

    # 禁止访问目录
    restricted = _normalize_restricted_root(restricted_root)
    if restricted:
        try:
            if _is_within(real, Path(restricted).expanduser()):
                raise MediaRequestError(f"路径位于禁止访问目录内，已拒绝：{real}")
        except MediaRequestError:
            raise
        except Exception:
            pass

    # allowed_roots=None 表示不限目录（仅独立命令行模式启用）；否则必须位于允许目录内
    if allowed_roots is not None:
        roots: List[Path] = []
        for r in allowed_roots or ():
            try:
                if isinstance(r, Path):
                    roots.append(r.resolve())
                elif isinstance(r, str) and r.strip():
                    roots.append(Path(r).expanduser().resolve())
            except Exception:
                continue
        if not roots or not any(_is_within(real, root) for root in roots):
            root_text = "、".join(str(r) for r in roots) if roots else "（未配置允许目录）"
            raise MediaRequestError(
                f"本机路径不在允许目录内：{real}；允许目录：{root_text}。"
                "可先将文件移动到工作目录/只读目录，或改用 http(s) URL。"
            )

    try:
        size = real.stat().st_size
    except OSError as e:
        raise MediaRequestError(f"读取文件信息失败：{source}（{e}）")
    if size > MAX_REQUEST_MEDIA_BYTES:
        raise MediaRequestError(
            f"文件过大（{format_size(size)}，单文件上限 {format_size(MAX_REQUEST_MEDIA_BYTES)}）：{real.name}"
        )
    if size <= 0:
        raise MediaRequestError(f"文件内容为空：{real.name}")
    try:
        raw = real.read_bytes()
    except OSError as e:
        raise MediaRequestError(f"读取文件失败：{source}（{e}）")
    return raw, real.name


# ============================================================
# URL 下载
# ============================================================

def _assert_url_allowed(parsed: urllib.parse.ParseResult, allow_private_network: bool) -> None:
    if parsed.scheme not in ("http", "https"):
        raise MediaRequestError("URL 仅支持 http:// 或 https://")
    if parsed.username or parsed.password:
        raise MediaRequestError("URL 不允许包含认证信息（user:pass@host）")
    host = parsed.hostname
    if not host:
        raise MediaRequestError("URL 缺少主机名")
    if allow_private_network:
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise MediaRequestError(f"URL 主机解析失败：{host}")
    for info in infos:
        ip_str = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if not ip.is_global:
            raise MediaRequestError(
                f"不允许访问内网/回环/保留地址（{host} → {ip_str}）；"
                "如确需访问内网地址，请在 config.json 设置 "
                "agent.media_request.allow_private_network=true"
            )


def _fetch_url(source: str, *, allow_private_network: bool) -> Tuple[bytes, str, str]:
    try:
        import requests
    except Exception as e:
        raise MediaRequestError(f"URL 下载组件不可用（requests 未安装）：{e}")

    current = source
    last_error: Optional[Exception] = None
    for hop in range(MAX_URL_REDIRECTS + 1):
        parsed = urllib.parse.urlparse(current)
        _assert_url_allowed(parsed, allow_private_network)
        try:
            resp = requests.get(
                current,
                stream=True,
                timeout=DOWNLOAD_TIMEOUT,
                allow_redirects=False,
                headers={"User-Agent": "myagent-media-request/1.0"},
            )
        except Exception as e:
            raise MediaRequestError(f"URL 下载失败：{source}（{e}）")
        try:
            status = resp.status_code
            if status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    raise MediaRequestError(f"URL 重定向缺少 Location：{current}")
                if hop >= MAX_URL_REDIRECTS:
                    raise MediaRequestError(f"URL 重定向次数超过 {MAX_URL_REDIRECTS} 次：{source}")
                current = urllib.parse.urljoin(current, location)
                continue
            if status != 200:
                raise MediaRequestError(f"URL 下载失败：HTTP {status}（{source}）")

            content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            length_header = resp.headers.get("Content-Length")
            if length_header and length_header.strip().isdigit():
                if int(length_header) > MAX_REQUEST_MEDIA_BYTES:
                    raise MediaRequestError(
                        f"远程文件过大（{format_size(int(length_header))}，单文件上限 "
                        f"{format_size(MAX_REQUEST_MEDIA_BYTES)}）"
                    )
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > MAX_REQUEST_MEDIA_BYTES:
                    raise MediaRequestError(
                        f"远程文件过大（超过单文件上限 {format_size(MAX_REQUEST_MEDIA_BYTES)}）：{source}"
                    )
            raw = bytes(buf)
            if not raw:
                raise MediaRequestError(f"远程文件内容为空：{source}")
            final_path = urllib.parse.urlparse(current).path
            name = _safe_remote_name(urllib.parse.unquote(final_path))
            return raw, name, content_type
        except MediaRequestError:
            raise
        except Exception as e:
            last_error = e
            raise MediaRequestError(f"URL 读取失败：{source}（{e}）")
        finally:
            try:
                resp.close()
            except Exception:
                pass

    raise MediaRequestError(f"URL 下载失败：{last_error or source}")


def _safe_remote_name(path_part: str) -> str:
    raw_name = path_part.replace("\\", "/").rsplit("/", 1)[-1].strip()
    raw_name = re.sub(r"[\x00-\x1f\x7f]", "", raw_name)
    if not raw_name:
        return "remote_media"
    if len(raw_name) > 120:
        stem, dot, suffix = raw_name.rpartition(".")
        if dot and len(suffix) <= 12:
            raw_name = stem[: 120 - len(suffix) - 2] + "…." + suffix
        else:
            raw_name = raw_name[:120]
    return raw_name


# ============================================================
# 魔数校验
# ============================================================

def _ext_family(ext: str) -> str:
    ext = ext.lower()
    if ext in (".jpg", ".jpeg"):
        return "jpg"
    return ext.lstrip(".")


def _sniff_image(raw: bytes) -> Optional[str]:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return ".gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    return None


def _sniff_audio(raw: bytes) -> bool:
    if len(raw) < 4:
        return False
    if raw[:4] == b"RIFF" and len(raw) >= 12 and raw[8:12] == b"WAVE":
        return True
    if raw[:4] == b"OggS" or raw[:4] == b"fLaC":
        return True
    if raw[:3] == b"ID3":
        return True
    # MPEG / AAC ADTS 帧同步
    if raw[0] == 0xFF and len(raw) >= 2 and (raw[1] & 0xE0) == 0xE0:
        return True
    # MP4 容器（m4a）
    if len(raw) >= 8 and raw[4:8] == b"ftyp":
        return True
    return False


def _sniff_video(raw: bytes) -> bool:
    if len(raw) < 4:
        return False
    if len(raw) >= 8 and raw[4:8] == b"ftyp":
        return True  # mp4 / mov / m4v
    if raw[:4] == b"\x1aE\xdf\xa3":
        return True  # webm / mkv
    if raw[:4] == b"RIFF" and len(raw) >= 12 and raw[8:12] == b"AVI ":
        return True
    if raw[:4] == b"FLV\x01":
        return True
    return False
