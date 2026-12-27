# fastapi_framework/app/agent/routes.py

import json
import os
import sys
import asyncio
import queue
import threading
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Union
from fastapi import APIRouter, HTTPException, Query, Body, Request
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from pydantic import BaseModel, Field

from .deps import get_agent
from .api import agent_config, config_guard
from .api.skill_manager import skill_manager, SkillManagerError
from .api.session.media_content import parse_agent_message
from .api.session.guidance_queue import (
    ensure_guidance_queue, enqueue_guidance,
    get_guidance_queue, get_standby_queue, remove_standby_items,
)
from .api.session.mock_stream import build_mock_stream, detect_mock_command
from .api.session.p_ai_router._config import get_multimodal_capabilities
from .api.memory_viz_routes import router as memory_viz_router

router = APIRouter(prefix="/agent", tags=['agent'])
# 记忆可视化/编辑/迁移接口（/agent/memory-*）
# registry 只展开 router.routes 一层，故直接把端点对象并入，避免 include_router 的嵌套包装
router.routes.extend(memory_viz_router.routes)
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    STATIC_DIR = os.path.join(sys._MEIPASS, "app", "static", "agent")
else:
    STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "agent")


# ========== 配置环境守卫（ConfigGuard） ==========
def _config_guard_block() -> Optional[JSONResponse]:
    """配置与当前运行环境不匹配时返回 503 阻断响应（禁止会话操作）；正常返回 None。

    配置接口（/config*）、健康检查（/health）、技能管理（/skills*）不受阻断影响，
    便于就地修复配置；修正 config.json 后按 mtime 自动重扫解除。
    """
    try:
        state = config_guard.get_state()
    except Exception as e:
        # 守卫自身异常不应把服务锁死：仅记录并放行
        print(f"[ConfigGuard] 状态检查异常（已忽略）: {e}", flush=True)
        return None
    if not state.blocked:
        return None
    message = "配置与当前运行环境不匹配，已禁止会话操作，请修正配置后重试"
    content: Dict[str, Any] = {
        "success": False,
        "code": "config_env_mismatch",
        "error": message,
        "detail": message,
        "config_guard": state.snapshot(),
    }
    return JSONResponse(status_code=503, content=content)


def _config_guard_snapshot() -> Dict[str, Any]:
    """供配置类接口返回最新校验状态，前端可据此提示哪些字段仍未修正。"""
    try:
        return config_guard.scan_now().snapshot()
    except Exception as e:
        print(f"[ConfigGuard] 重新扫描异常（已忽略）: {e}", flush=True)
        return {"ok": True, "blocked": False, "scanned_at": "", "issues": []}


# ========== Pydantic 请求模型 ==========
class CreateSessionRequest(BaseModel):
    session_id: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    model: Optional[str] = None
    temperature: Optional[float] = None


class UpdateSessionRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[List[str]] = None


class ChatRequest(BaseModel):
    # 兼容纯文本 str 与 OpenAI 风格图文内容块数组（当前仅 text + image_url）
    message: Union[str, List[Dict[str, Any]]]
    session_id: str
    model: Optional[str] = None
    stream: bool = True
    # 前端持有的排队任务批量提交（本次作为独立新任务）：后端仲裁合并为 1 个任务，其余打回前端继续排队
    queued_items: Optional[List[Dict[str, Any]]] = None
    previous_task: Optional[str] = ""
    previous_reply: Optional[str] = ""


class GetOrCreateSessionRequest(BaseModel):
    session_id: str
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    model: Optional[str] = None
    temperature: Optional[float] = None


class VerifyPasswordRequest(BaseModel):
    password: str


class UpdateConfigRequest(BaseModel):
    updates: Dict[str, Any]
    save_to_file: bool = True


class ResetConfigRequest(BaseModel):
    keep_other_modules: bool = True


class ReloadConfigRequest(BaseModel):
    config_path: Optional[str] = None


class VerifyToolRequest(BaseModel):
    verify_id: str
    is_safe: bool
    reason: str = ""


class RegisterSkillRequest(BaseModel):
    name: str
    path: Optional[str] = None


class InterruptTaskRequest(BaseModel):
    session_id: str
    reason: str = ""


class GuideTaskRequest(BaseModel):
    session_id: str
    message: str = ""


class GuideCancelRequest(BaseModel):
    session_id: str
    guidance_ids: List[str] = Field(default_factory=list)
    message_id: Optional[str] = None


# ========== 安全校验相关（全局） ==========
verify_queue = queue.Queue()
pending_verifies: Dict[str, Dict[str, Any]] = {}
pending_lock = threading.Lock()

# ========== 活动任务控制（用户主动软中断） ==========
# session_id -> 该会话正在进行的流式任务 stop_signal 列表（由 chat 路由登记，流结束移除）
active_turns: Dict[str, List[Dict[str, Any]]] = {}
active_turns_lock = threading.Lock()


def _register_active_turn(session_id: str, signal: Dict[str, Any]) -> None:
    with active_turns_lock:
        active_turns.setdefault(session_id, []).append(signal)


def _unregister_active_turn(session_id: str, signal: Dict[str, Any]) -> None:
    with active_turns_lock:
        signals = active_turns.get(session_id)
        if not signals:
            return
        try:
            signals.remove(signal)
        except ValueError:
            pass
        if not signals:
            active_turns.pop(session_id, None)


# ========== 会话管理 ==========
@router.get('/sessions')
async def list_sessions(include_metadata: bool = Query(True)):
    """列出所有会话"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    sessions = agent.list_sessions(include_metadata=include_metadata)
    return JSONResponse({"success": True, "data": sessions})


@router.post('/sessions')
async def create_session(payload: CreateSessionRequest):
    """创建新会话"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.create_session(
        session_id=payload.session_id,
        name=payload.name,
        description=payload.description,
        tags=payload.tags,
        model=payload.model,
        temperature=payload.temperature
    )
    metadata = agent.get_session_metadata(session.session_id) or {}
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session.session_id,
            "work_dir": str(session.work_dir),
            "name": metadata.get('name', ''),
            "description": metadata.get('description', ''),
            "tags": metadata.get('tags', []),
            "created_at": metadata.get('created_at'),
            "updated_at": metadata.get('updated_at'),
        }
    })


@router.get('/sessions/{session_id}')
async def get_session(session_id: str):
    """获取会话详情"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    metadata = agent.get_session_metadata(session_id) or {}
    messages = []
    try:
        if session._memory_space:
            messages = session._memory_space.get_messages_with_metadata(order_by="created_at ASC")
    except Exception as e:
        print(f"⚠️ 提取记忆消息失败: {e}")
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session.session_id,
            "work_dir": str(session.work_dir),
            "name": metadata.get('name', ''),
            "description": metadata.get('description', ''),
            "tags": metadata.get('tags', []),
            "created_at": metadata.get('created_at'),
            "updated_at": metadata.get('updated_at'),
            "memory_count": metadata.get('memory_count', 0),
            "messages": messages,
        }
    })


@router.put('/sessions/{session_id}')
async def update_session(session_id: str, payload: UpdateSessionRequest):
    """更新会话元数据"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    updated = False
    if payload.name is not None:
        if agent.update_session_name(session_id, payload.name):
            updated = True
    if payload.description is not None:
        if agent.update_session_description(session_id, payload.description):
            updated = True
    if payload.tags is not None:
        if agent.update_session_tags(session_id, payload.tags):
            updated = True
    if not updated and (payload.name is None and payload.description is None and payload.tags is None):
        raise HTTPException(status_code=400, detail="没有提供要更新的字段")
    metadata = agent.get_session_metadata(session_id) or {}
    return JSONResponse({
        "success": True,
        "message": "会话已更新",
        "data": {
            "session_id": session_id,
            "name": metadata.get('name', ''),
            "description": metadata.get('description', ''),
            "tags": metadata.get('tags', []),
            "updated_at": metadata.get('updated_at'),
        }
    })


@router.delete('/sessions/{session_id}')
async def delete_session(session_id: str):
    """删除会话"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    success = agent.delete_session(session_id)
    if not success:
        raise HTTPException(status_code=404, detail="会话不存在或删除失败")
    return JSONResponse({"success": True, "message": "会话已删除"})


@router.get('/sessions/by-name/{name}')
async def get_session_by_name(name: str):
    """根据名称查找会话"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_session_by_name(name)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 '{name}' 不存在")
    metadata = agent.get_session_metadata(session.session_id) or {}
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session.session_id,
            "work_dir": str(session.work_dir),
            "name": metadata.get('name', ''),
            "description": metadata.get('description', ''),
            "tags": metadata.get('tags', []),
            "created_at": metadata.get('created_at'),
            "updated_at": metadata.get('updated_at'),
        }
    })


@router.post('/sessions/get-or-create')
async def get_or_create_session(payload: GetOrCreateSessionRequest):
    """获取已有会话，若不存在则创建"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_or_create_session(
        session_id=payload.session_id,
        name=payload.name,
        description=payload.description,
        tags=payload.tags,
        model=payload.model,
        temperature=payload.temperature
    )
    metadata = agent.get_session_metadata(session.session_id) or {}
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session.session_id,
            "work_dir": str(session.work_dir),
            "name": metadata.get('name', ''),
            "description": metadata.get('description', ''),
            "tags": metadata.get('tags', []),
            "created_at": metadata.get('created_at'),
            "updated_at": metadata.get('updated_at'),
        }
    })


@router.delete('/sessions/{session_id}/memories/{memory_id}')
async def delete_memory(session_id: str, memory_id: str):
    """删除单条上下文所属的整轮对话（成对消息 + 对应后台记忆）。"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    try:
        result = session.delete_message_round(memory_id)
        if result.get("success"):
            return JSONResponse({
                "success": True,
                "message": "已删除该轮对话及对应记忆",
                "deleted_message_ids": result.get("deleted_message_ids", []),
                "deleted_events": int(result.get("deleted_events") or 0),
                "deleted_memories": int(result.get("deleted_memories") or 0),
            })
        else:
            raise HTTPException(status_code=404, detail="消息不存在或删除失败")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete('/sessions/{session_id}/memories')
async def clear_memories(session_id: str):
    """清空会话的所有记忆"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    try:
        deleted_count = session.clear_all_memories()
        return JSONResponse({
            "success": True,
            "message": f"已清空 {deleted_count} 条记忆",
            "deleted_count": deleted_count
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get('/sessions/{session_id}/memories')
async def list_memories(session_id: str):
    """获取会话的所有记忆摘要"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    agent = get_agent()
    session = agent.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")
    try:
        summaries = {}
        if session._memory_space:
            summaries = session._memory_space.get_all_summaries()
        return JSONResponse({
            "success": True,
            "data": {
                "session_id": session_id,
                "total": len(summaries),
                "memories": [
                    {"id": mid, "summary": summary}
                    for mid, summary in summaries.items()
                ]
            }
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ========== 认证 ==========
@router.post('/verify-password')
async def verify_password(payload: VerifyPasswordRequest):
    """验证管理密码"""
    if payload.password == os.environ.get("AGENT_ADMIN_PASSWORD", "123456"):
        return JSONResponse({'success': True})
    raise HTTPException(status_code=401, detail="密码错误")


# ========== 配置管理 ==========
@router.get('/config/default-model')
async def get_default_model():
    """获取默认模型"""
    agent = get_agent()
    return JSONResponse({"success": True, "data": {"default_model": agent.get_default_model()}})


@router.put('/config/default-model')
async def set_default_model(payload: dict = Body(...)):
    """设置默认模型"""
    model = payload.get('model')
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    agent = get_agent()
    agent.set_default_model(model)
    return JSONResponse({"success": True, "message": f"默认模型已设置为 {model}"})


@router.get('/config')
async def get_config(
        path: Optional[str] = Query(None),
        flatten: bool = Query(False),
        full: bool = Query(False)
):
    """
    获取 Agent 配置

    Query parameters:
        path: 可选，配置路径（如 "executor.max_retries"）
        flatten: 可选，是否扁平化返回
        full: 可选，是否返回完整配置（包含所有模块）
    """
    try:
        if full:
            config_data = agent_config.get_all_config()
            return JSONResponse({"success": True, "data": config_data})
        config_value = agent_config.get_config(path, flatten=flatten)
        return JSONResponse({"success": True, "data": config_value})
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.put('/config')
async def update_config(request: Request):
    """
    更新 Agent 配置

    Request body:
        updates: 更新字段字典（支持点号路径或嵌套字典）
        save_to_file: 是否保存到文件，默认 true
    """
    try:
        data = await request.json()

        if 'updates' in data:
            updates = data['updates']
            save_to_file = data.get('save_to_file', True)
        else:
            updates = data
            save_to_file = data.get('save_to_file', True)
            if 'save_to_file' in updates:
                del updates['save_to_file']

        if not updates:
            raise HTTPException(status_code=400, detail="没有提供要更新的配置")

        print("update config: ", updates)
        print("save to file: ", save_to_file)
        result = agent_config.update_config(updates, save_to_file=save_to_file)

        return JSONResponse({
            "success": result.get('success', True),
            "message": result.get('message', '配置已更新'),
            "updated_fields": result.get('updated_fields', []),
            "failed_fields": result.get('failed_fields', []),
            "config_guard": _config_guard_snapshot(),
        })
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.post('/config/reset')
async def reset_config(payload: ResetConfigRequest = Body(default_factory=lambda: ResetConfigRequest())):
    """重置配置为默认值"""
    try:
        result = agent_config.reset_config_to_default(keep_other_modules=payload.keep_other_modules)
        if isinstance(result, dict):
            result["config_guard"] = _config_guard_snapshot()
        return JSONResponse(result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post('/config/reload')
async def reload_config(payload: ReloadConfigRequest = Body(default_factory=lambda: ReloadConfigRequest())):
    """重新加载配置文件"""
    try:
        result = agent_config.reload_config(payload.config_path)
        if result.get("success"):
            return JSONResponse({
                "success": True,
                "message": result.get("message", "配置已重新加载"),
                "config_guard": _config_guard_snapshot(),
            })
        else:
            raise HTTPException(status_code=500, detail=result.get("message", "重新加载失败"))
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


# ========== 动态技能管理 ==========
def _skill_http_error(exc: SkillManagerError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.get('/skills')
def list_skills():
    """列出技能：动态（可插拔）/ 基础（只读）/ MCP（只读）"""
    try:
        data = skill_manager.describe_all_skills()
        return JSONResponse({"success": True, "data": data})
    except SkillManagerError as e:
        raise _skill_http_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post('/skills')
def register_skill(payload: RegisterSkillRequest):
    """在线加载/启用动态技能（持久化到 dynamic_skills.json，立即生效）"""
    try:
        entry = skill_manager.register_dynamic_skill(payload.name, payload.path)
        return JSONResponse({
            "success": True,
            "data": entry,
            "message": f"技能 {entry['name']} 已加载",
        })
    except SkillManagerError as e:
        raise _skill_http_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete('/skills/{name}')
def unregister_skill(name: str):
    """在线注销动态技能（物理清除：内存 + dynamic_skills.json + sys.modules 模块缓存；不删源码目录）"""
    try:
        result = skill_manager.unregister_dynamic_skill(name)
        return JSONResponse({
            "success": True,
            "data": result,
            "message": f"技能 {name} 已注销",
        })
    except SkillManagerError as e:
        raise _skill_http_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ========== 工具安全校验 ==========
@router.post('/verify')
async def verify_tool(payload: VerifyToolRequest):
    """客户端提交工具安全校验结果"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    verify_id = payload.verify_id
    is_safe = payload.is_safe
    reason = payload.reason

    if not verify_id:
        print(f"[VERIFY] 拒绝: 缺少 verify_id", flush=True)
        raise HTTPException(status_code=400, detail="缺少 verify_id")

    with pending_lock:
        pending = pending_verifies.get(verify_id)
        if not pending:
            print(f"[VERIFY] 拒绝: verify_id 不存在或已过期: {verify_id[:8]}...", flush=True)
            raise HTTPException(status_code=400, detail="verify_id 无效或已过期")

        pending["result"][0] = is_safe
        pending["result"][1] = reason
        pending["event"].set()
        pending_verifies.pop(verify_id, None)

    print(f"[VERIFY] 通过: verify_id={verify_id[:8]}..., is_safe={is_safe}", flush=True)
    return JSONResponse({"success": True})


# ========== 用户主动软中断 ==========
@router.post('/interrupt')
def interrupt_task(payload: InterruptTaskRequest):
    """登记用户主动中断请求（软中断）。

    仅设置活动轮次的 stop_signal 标记，不强行取消线程/连接；
    编排器在最近一个编排间隙识别后按层级逐级回传，并最终正常反馈当前进度。
    """
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    session_id = (payload.session_id or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="缺少 session_id")
    reason = (payload.reason or "").strip() or "用户主动请求中断"

    with active_turns_lock:
        signals = list(active_turns.get(session_id, []))
        if not signals:
            raise HTTPException(status_code=404, detail="当前会话没有正在运行的任务")
        for sig in signals:
            sig["interrupt_requested"] = True
            sig["interrupt_reason"] = reason

    print(
        f"[INTERRUPT] 已登记软中断: session={session_id[:8]}..., active_turns={len(signals)}",
        flush=True,
    )
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session_id,
            "active_turns": len(signals),
            "message": "中断请求已登记，将在最近一个编排间隙生效",
        },
    })


# ========== 用户非中断中途指导 ==========
@router.post('/guide')
def guide_task(payload: GuideTaskRequest):
    """登记一条非中断的用户中途指导消息。

    指导消息进入活动轮次的指导队列，不打断当前步骤；在最近下一笔 LLM 请求中携带，
    由当时节点（executor/worker/master）判断是否属于本层局部任务范畴：
    属于则写记忆并据此行动；不属于则上交上级判断（逐级向上）。
    """
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    session_id = (payload.session_id or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="缺少 session_id")
    message = (payload.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="缺少指导消息内容 message")

    with active_turns_lock:
        signals = list(active_turns.get(session_id, []))
        if not signals:
            raise HTTPException(status_code=404, detail="当前会话没有正在运行的任务")

    guidance_ids: List[str] = []
    for sig in signals:
        item = enqueue_guidance(sig, message)
        if item and item.get("id"):
            guidance_ids.append(str(item["id"]))

    # 中途指导属于后台操作：只有被排队为独立任务执行时才由新轮次落为正式 user 消息；
    # 采纳吸收/即时问答不写入会话消息流（避免最终历史里出现独立气泡与重复消息）。
    guidance_message_id = None

    print(
        f"[GUIDE] 已登记用户中途指导: session={session_id[:8]}..., "
        f"guidance_id={guidance_ids[0] if guidance_ids else ''}, active_turns={len(signals)}",
        flush=True,
    )
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session_id,
            "guidance_id": guidance_ids[0] if guidance_ids else None,
            "guidance_ids": guidance_ids,
            "message_id": guidance_message_id,
            "active_turns": len(signals),
            "message": "消息已登记，将在最近下一笔 LLM 请求中携带并由当时节点判断",
        },
    })


@router.post('/guide/cancel')
def cancel_guide_task(payload: GuideCancelRequest):
    """撤销一条尚未采纳/尚未执行的用户中途指导（等待判定或已排入待发送队列均可）。"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    session_id = (payload.session_id or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="缺少 session_id")
    ids = [str(x).strip() for x in (payload.guidance_ids or []) if str(x or "").strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="缺少 guidance_ids")

    with active_turns_lock:
        signals = list(active_turns.get(session_id, []))

    removed_ids: List[str] = []
    for sig in signals:
        gq = get_guidance_queue(sig)
        if gq is not None:
            for gid in ids:
                if gq.adopt(gid):
                    removed_ids.append(gid)
        removed_ids.extend(str(it.get("id")) for it in remove_standby_items(sig, ids) if it.get("id"))

    # 同步删除 /agent/guide 写入的会话消息，避免刷新后残留已撤销的指导
    deleted_message = False
    if payload.message_id:
        try:
            agent = get_agent()
            session = agent.get_session(session_id)
            if session is not None:
                deleted_message = bool(session.delete_memory(payload.message_id))
        except Exception as e:
            print(f"[GUIDE_CANCEL] 删除会话消息失败(忽略): {e}", flush=True)

    print(
        f"[GUIDE_CANCEL] 撤销指导: session={session_id[:8]}..., "
        f"ids={ids}, removed={removed_ids}, message_deleted={deleted_message}",
        flush=True,
    )
    return JSONResponse({
        "success": True,
        "data": {
            "session_id": session_id,
            "canceled": bool(removed_ids or deleted_message),
            "removed_ids": removed_ids,
            "message_deleted": deleted_message,
        },
    })


# ========== 聊天接口 ==========
@router.post('/chat')
async def chat(payload: ChatRequest):
    """聊天接口"""
    blocked = _config_guard_block()
    if blocked is not None:
        return blocked
    message = payload.message
    session_id = payload.session_id
    model = payload.model
    stream = payload.stream
    queued_items = payload.queued_items or []
    previous_task = payload.previous_task or ""
    previous_reply = payload.previous_reply or ""

    # 校验输入（纯文本/图文内容块/文档附件；文档在后端解析成文本），图文需当前模型开启 image 多模态能力。
    # 这里的 400 属于面向用户的入参/能力/附件格式提示，直接以 JSONResponse 返回 detail/error，
    # 避免被全局 HTTPException 处理器替换成笼统的 "Bad Request" 丢失原因。
    def chat_bad_request(detail: str) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"success": False, "detail": detail, "error": detail},
        )

    try:
        parsed_message = parse_agent_message(message)
    except ValueError as e:
        return chat_bad_request(str(e))

    if parsed_message.media_blocks:
        current_model = agent_config.get_config("agent.defaults.model") or "deepseek-v4-flash"
        capabilities = get_multimodal_capabilities(current_model)
        if not capabilities.get("image", False):
            return chat_bad_request(
                f"当前默认模型 {current_model} 未开启 image 多模态能力，无法接收图片；"
                f"请在界面模型下拉中切换支持图片的模型（如 gpt-4.1-mini），"
                f"或在 config.json 中将 ai_router.models.{current_model}.multimodal.image 设为 true"
            )

    if not session_id:
        return chat_bad_request("缺少 session_id 参数")

    # 定义安全校验回调
    def safe_verify_callback(verify_id: str, timeout: int = 600) -> tuple[bool, str]:
        event = threading.Event()
        result = [False, "安全校验超时"]

        with pending_lock:
            pending_verifies[verify_id] = {
                "event": event,
                "result": result
            }

        print(f"[SAFE_VERIFY] 等待确认: verify_id={verify_id[:8]}...", flush=True)
        event.wait(timeout=timeout)

        with pending_lock:
            pending_verifies.pop(verify_id, None)

        return result[0], result[1]

    agent = get_agent()
    session = agent.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")

    # 模拟模式（不走 LLM）：聊天框发送 /mock（单任务流）或 /mock-tree（树状拆解）触发硬编码流程，
    # 复用现有 SSE 事件协议验证前端展示，不调用 LLM、不写入记忆与历史。
    mock_kind = detect_mock_command(
        getattr(parsed_message, "display_text", None)
        or (message if isinstance(message, str) else "")
    )
    if mock_kind:
        mock_result = build_mock_stream(mock_kind)
        if mock_result is not None:
            mock_reply, mock_steps = mock_result
            print(
                f"[MOCK] session={session_id[:8]}... kind={mock_kind} steps={len(mock_steps)}",
                flush=True,
            )
            if not stream:
                return JSONResponse({
                    "success": True,
                    "content": mock_reply,
                    "stats": {},
                    "session_id": session_id,
                    "mock": True,
                })

            mock_signal: Dict[str, Any] = {}
            ensure_guidance_queue(mock_signal)
            _register_active_turn(session_id, mock_signal)

            async def mock_generate():
                try:
                    for delay, chunk in mock_steps:
                        if delay > 0:
                            await asyncio.sleep(delay)
                        if mock_signal.get("interrupt_requested"):
                            yield f"data: {json.dumps({'type': 'thinking', 'data': '已响应中断请求，任务已暂停\n', 'percent': None}, ensure_ascii=False)}\n\n"
                            yield f"data: {json.dumps({'type': 'done', 'success': False, 'reply': '已响应中断请求，任务已暂停'}, ensure_ascii=False)}\n\n"
                            return
                        yield chunk
                finally:
                    _unregister_active_turn(session_id, mock_signal)

            return StreamingResponse(
                mock_generate(),
                media_type="text/event-stream",
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no',
                }
            )

    if stream:
        turn_signal: Dict[str, Any] = {}
        ensure_guidance_queue(turn_signal)
        _register_active_turn(session_id, turn_signal)

        def generate():
            try:
                gen = agent.chat_stream(
                    message=message,
                    session_id=session_id,
                    model=model,
                    safe_verify_callback=safe_verify_callback,
                    parsed_message=parsed_message,
                    stop_signal=turn_signal,
                    queued_items=queued_items,
                    previous_task=previous_task,
                    previous_reply=previous_reply,
                )
                for chunk in gen:
                    yield chunk
            except Exception as e:
                import traceback
                traceback.print_exc()
                yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            finally:
                _unregister_active_turn(session_id, turn_signal)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                'Cache-Control': 'no-cache',
                'X-Accel-Buffering': 'no',
            }
        )
    else:
        try:
            result = agent.chat_sync(
                message=message,
                session_id=session_id,
                model=model,
                parsed_message=parsed_message
            )
            return JSONResponse({
                "success": True,
                "content": result.get('reply', ''),
                "stats": result.get('stats', {}),
                "session_id": session_id
            })
        except Exception as e:
            import traceback
            traceback.print_exc()
            raise HTTPException(status_code=500, detail=str(e))


# ========== 健康检查 ==========
@router.get('/health')
async def health():
    agent = get_agent()
    try:
        guard = config_guard.get_state().snapshot()
    except Exception as e:
        guard = {"ok": True, "blocked": False, "scanned_at": "", "issues": [],
                 "error": f"config_guard 异常: {e}"}
    return JSONResponse({
        "success": True,
        "status": "healthy",
        "gateway": "LLMGateway",
        "total_requests": agent._stats.get("total_requests", 0),
        "config_ok": bool(guard.get("ok", True)),
        "config_guard": guard,
    })


# ========== 静态文件服务（放在最后） ==========
def _safe_static_resolve(rel_path: str) -> Optional[str]:
    """在本地 STATIC_DIR 内安全解析静态文件：拦截越界、点文件和敏感后缀。"""
    rel = str(rel_path or '').lstrip('/')
    if not rel:
        return None
    root_real = os.path.realpath(STATIC_DIR)
    cand = os.path.realpath(os.path.join(root_real, rel.replace('/', os.sep)))
    try:
        if os.path.commonpath([root_real, cand]) != root_real:
            return None
    except ValueError:
        return None
    parts = rel.replace('\\', '/').split('/')
    if any(p.startswith('.') or p in ('..',) for p in parts):
        return None
    if rel.lower().endswith(('.pem', '.key', '.db', '.env', '.py', '.pyc', '.log', '.sqlite3', '.ini', '.cfg', '.yaml', '.yml')):
        return None
    if os.path.isfile(cand):
        return cand
    return None


@router.get("/", include_in_schema=False)
async def serve_index():
    """访问 /agent/ 时返回 index.html"""
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.isfile(index_path):
        return FileResponse(index_path, media_type="text/html", headers={"Cache-Control": "no-cache"})
    raise HTTPException(status_code=404, detail="index.html not found")


def _static_cache_headers(path: str) -> dict:
    """静态资源缓存策略：Vite 带内容哈希的 assets 永久缓存，其余短缓存。"""
    rel = "/" + str(path or "").lstrip("/")
    name = rel.rsplit("/", 1)[-1].lower()
    if name == "index.html":
        return {"Cache-Control": "no-cache"}
    if rel.startswith("/assets/"):
        return {"Cache-Control": "public, max-age=31536000, immutable"}
    if name == "logo.ico":
        return {"Cache-Control": "public, max-age=86400"}
    return {"Cache-Control": "public, max-age=3600"}


@router.get("/{path:path}", include_in_schema=False)
async def serve_static(path: str):
    """访问 /agent/xxx：命中本地静态文件则返回；仅无扩展名的前端路由回退 index.html。"""
    file_path = _safe_static_resolve(path)
    if file_path is not None:
        return FileResponse(file_path, headers=_static_cache_headers(path))

    if "." not in path.rsplit("/", 1)[-1]:
        index_path = os.path.join(STATIC_DIR, "index.html")
        if os.path.isfile(index_path):
            return FileResponse(
                index_path, media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )
    raise HTTPException(status_code=404, detail="Not Found")
