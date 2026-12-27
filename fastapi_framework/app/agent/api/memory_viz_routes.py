# -*- coding: utf-8 -*-
"""
记忆可视化 / 编辑 / 迁移 API
=============================
挂载在 agent router 下，前缀 /agent/memory-*。
所有数据操作委托 memory_manager_src/memory_viz.py 服务层。

注意：这些接口面向本地管理页面，涉及正文编辑与删除，属高权限操作；
当前与 agent 其它管理接口共用同一信任边界（同源访问）。
"""

from __future__ import annotations

import time
from typing import Any, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

try:
    from .memory_manager_src import memory_viz as mv
    from .memory_manager_src.ai_memory import DEFAULT_AI_DB_PATH, warmup_encoder
except ImportError:  # 兜底：扁平导入
    import memory_manager_src.memory_viz as mv  # type: ignore
    from memory_manager_src.ai_memory import DEFAULT_AI_DB_PATH, warmup_encoder  # type: ignore

router = APIRouter(prefix="/agent", tags=["memory-viz"])


# ========== 请求模型 ==========
class UpdateMemoryRequest(BaseModel):
    space_id: str
    kind: str                 # memory | event | experience
    id: int
    content: str


class DeleteMemoryRequest(BaseModel):
    space_id: str
    memory_ids: Optional[List[int]] = None
    event_ids: Optional[List[int]] = None
    exp_ids: Optional[List[int]] = None


# 上传整库大小上限（默认 256MB，足够覆盖本地记忆库）
MAX_DB_UPLOAD_BYTES = 256 * 1024 * 1024


def _ok(data: Any) -> JSONResponse:
    return JSONResponse({"success": True, "data": data})


def _fail(e: Exception) -> HTTPException:
    return HTTPException(status_code=500, detail=str(e))


# ========== 编码器预热（前端在线心跳） ==========
@router.post("/memory/warmup")
async def memory_warmup():
    """后台预热本地记忆向量模型并立即返回状态。

    非阻塞：首次调用只拉起后台加载线程；已加载时刷新空闲计时，供前端在线期间
    定时心跳保活。页面关闭后心跳停止，服务端按 encoder_idle_seconds 自动释放。
    """
    try:
        return _ok(warmup_encoder())
    except Exception as e:
        raise _fail(e)


# ========== 空间枚举（会话隔离） ==========
@router.get("/memory/spaces")
async def memory_spaces():
    """枚举所有记忆空间及各空间数据量；经验全局 scope 单独成组。"""
    try:
        return _ok(mv.list_spaces())
    except Exception as e:
        raise _fail(e)


# ========== 时间线 + 横向关联 ==========
@router.get("/memory/timeline")
async def memory_timeline(
    space_id: str = Query(..., description="记忆空间 ID"),
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
):
    """按 space 取时间线（event + memory）+ 横向关联 links + 全局经验。"""
    try:
        return _ok(mv.get_timeline(space_id, offset=offset, limit=limit))
    except Exception as e:
        raise _fail(e)


# ========== 编辑（篡改，重建索引） ==========
@router.post("/memory/update")
async def memory_update(payload: UpdateMemoryRequest):
    """编辑记忆/事件/经验正文。memory 类型会重新编码并重建该 space 索引。"""
    if payload.kind not in ("memory", "event", "experience"):
        raise HTTPException(status_code=400, detail="kind must be memory/event/experience")
    if not payload.content or not payload.content.strip():
        raise HTTPException(status_code=400, detail="content must not be empty")
    try:
        result = mv.update_item(
            payload.space_id, payload.kind, payload.id, payload.content
        )
        if not result.get("success"):
            raise HTTPException(status_code=404, detail="目标不存在或更新失败")
        return _ok(result)
    except HTTPException:
        raise
    except Exception as e:
        raise _fail(e)


# ========== 选择性删除 ==========
@router.post("/memory/delete")
async def memory_delete(payload: DeleteMemoryRequest):
    """按类型批量删除，级联清理关联边并重建索引。"""
    if not any([payload.memory_ids, payload.event_ids, payload.exp_ids]):
        raise HTTPException(status_code=400, detail="no ids provided")
    try:
        return _ok(mv.delete_items(
            payload.space_id,
            memory_ids=payload.memory_ids,
            event_ids=payload.event_ids,
            exp_ids=payload.exp_ids,
        ))
    except Exception as e:
        raise _fail(e)


# ========== 记忆附件读取 ==========
_IMAGE_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _attachment_disposition(kind: str, name: str) -> str:
    return f"{kind}; filename*=UTF-8''{quote(name)}"


def _fitted_attachment_name(item: dict) -> str:
    """按当前留存内容修正下载文件名（原件保留原名；模糊版图片/文档改为实际格式）。"""
    name = item.get("name") or f"attachment-{item.get('attachment_id')}"
    if item.get("content") is not None:
        mime = (item.get("storage_mime") or item.get("mime") or "").lower()
        if item.get("kind") == "image" and mime in _IMAGE_EXT_BY_MIME:
            stem = name.rsplit(".", 1)[0] if "." in name else name
            return f"{stem or 'image'}{_IMAGE_EXT_BY_MIME[mime]}"
        return name
    if item.get("compressed"):
        stem = name.rsplit(".", 1)[0] if "." in name else name
        return f"{stem or 'attachment'}.txt"
    return name


@router.get("/memory/attachment/{attachment_id}")
async def memory_attachment(
    attachment_id: int,
    download: int = Query(0, ge=0, le=1, description="1=以附件形式下载当前留存文件"),
    mode: str = Query("file", pattern="^(file|text)$", description="file=取上传文件/当前留存文件；text=读取附件内文本"),
):
    """按附件 ID 单独提取附件内容（两路提取，对应两种取用语义）。

    mode=text：读取附件内留存的文本（文档提取正文或一级压缩后的模糊摘要），
      纯文本返回，任何模型/客户端可用，不依赖多模态；图片未做 OCR，无文本时 404。
    mode=file：取用上传文件本身（当前留存版本）：
      - exact：库内即原文件（图片原始字节 / 文档原文件），可 inline 预览或 download=1 下载原件；
      - fuzzy：一级容量淘汰触发后原件被模糊版替换（图片降分辨率 JPEG / 文档提炼摘要），
        响应头 X-Attachment-State=fuzzy 标注为模糊记忆。
    """
    try:
        item = mv.get_attachment(int(attachment_id))
        if not item:
            raise HTTPException(status_code=404, detail="附件不存在")
        state = str(item.get("state") or ("fuzzy" if item.get("compressed") else "exact"))
        base_headers = {
            "Cache-Control": "private, max-age=3600",
            "X-Attachment-State": state,
        }
        disp_kind = "attachment" if download else "inline"
        if mode == "text":
            text = item.get("text_content")
            if not text:
                raise HTTPException(
                    status_code=404,
                    detail="该附件没有可提取的文本内容（图片附件不提供文本提取，请用 mode=file）",
                )
            text_name = _fitted_attachment_name(dict(item, content=None, compressed=1))
            return Response(
                content=str(text).encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    **base_headers,
                    "X-Attachment-Mode": "text",
                    "Content-Disposition": _attachment_disposition(disp_kind, text_name),
                },
            )
        content = item.get("content")
        filename = _fitted_attachment_name(item)
        if content is not None:
            mime = item.get("storage_mime") or item.get("mime") or "application/octet-stream"
            return Response(
                content=content,
                media_type=mime,
                headers={
                    **base_headers,
                    "X-Attachment-Mode": "file",
                    "Content-Disposition": _attachment_disposition(disp_kind, filename),
                },
            )
        if item.get("kind") == "image" and item.get("source_url"):
            return RedirectResponse(item["source_url"], status_code=302)
        # 模糊版文档无原文件字节：以文本摘要兜底返回
        text = item.get("text_content") or ""
        return Response(
            content=text.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={
                **base_headers,
                "X-Attachment-Mode": "text-fallback",
                "Content-Disposition": _attachment_disposition(disp_kind, filename),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _fail(e)


# ========== 整库导出 / 替换（单文件迁移） ==========
@router.get("/memory/db/export")
async def memory_db_export():
    """下载当前记忆库的单个 SQLite 文件（ai_memory_*.db）。"""
    try:
        data = mv.export_db_bytes()
        if not data:
            raise HTTPException(status_code=404, detail="记忆库文件不存在")
        filename = f"ai_memory_{time.strftime('%Y%m%d_%H%M%S')}.db"
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _fail(e)


@router.post("/memory/db/import")
async def memory_db_import(request: Request):
    """上传单个 ai_memory.db 文件，整库替换当前记忆（不做合并、不区分会话）。"""
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="上传内容为空")
    if len(data) > MAX_DB_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件过大")
    try:
        return _ok(mv.replace_database(data))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise _fail(e)


__all__ = ["router"]
