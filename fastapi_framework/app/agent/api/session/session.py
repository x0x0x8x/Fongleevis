#!/usr/bin/env python3
"""会话管理模块 - 基于摘要的上下文过滤会话"""
import queue
import uuid
import json
import subprocess
import time
import shutil
import threading
import secrets
from pathlib import Path
from typing import Dict, Optional, List, Any, Union, Generator, Tuple, Set, Callable
import logging
from datetime import datetime, timezone
from ..agent_config import get_config
from ..memory_manager_src.memory_manager import get_memory_manager, MemorySpace
from .goal_orchestrator import GoalDrivenExecutor
from .guidance_queue import (
    ensure_guidance_queue,
    ensure_standby_queue,
    drain_guidance_to_standby,
    standby_snapshot,
    remove_standby_items,
    clear_standby,
)
from .queue_arbiter import arbitrate_standby_queue
from .interim_messages import (
    ensure_pending_interims,
    get_pending_interims,
    set_task_id,
    get_task_id,
    gen_interim_id,
    STATUS_DONE,
)
from .media_content import parse_agent_message, ParsedAgentMessage
from .human_notify import build_safe_verify_event

# ============================================================
# 🔥 所有配置通过 get_config 动态获取
# ============================================================

def get_default_model() -> str:
    """获取当前默认模型"""
    return get_config("agent.defaults.model") or "deepseek-v4-flash"


def get_default_temperature() -> float:
    """获取当前默认温度"""
    return get_config("agent.defaults.temperature") or 0.7


def get_default_top_p() -> float:
    """获取当前默认 top_p"""
    return get_config("agent.defaults.top_p") or 0.95


def get_default_max_tokens() -> int:
    """获取当前默认最大 token 数"""
    return get_config("agent.defaults.max_tokens") or 16384


def get_default_thinking() -> bool:
    """获取当前默认思考模式"""
    return get_config("agent.defaults.thinking") or True


DEFAULT_SAFE_VERIFY_TIMEOUT = 600  # 人类在环确认默认等待 10 分钟


def get_safe_verify_timeout() -> int:
    """获取人类在环确认等待时间（秒），缺失或非正数时回退默认 600 秒"""
    value = get_config("agent.defaults.safe_verify_timeout")
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SAFE_VERIFY_TIMEOUT
    return timeout if timeout > 0 else DEFAULT_SAFE_VERIFY_TIMEOUT


def get_root_dir() -> Path:
    """获取当前根目录"""
    return get_config("agent.root_dir") or Path(".")


def get_conversations_dir() -> Path:
    """获取当前会话目录"""
    return get_config("agent.conversations_dir") or (get_root_dir() / "conversations")


def get_is_windows() -> bool:
    """获取当前系统是否为 Windows"""
    return get_config("agent.is_windows") or (Path(".").resolve().drive != "")


def get_is_linux() -> bool:
    """获取当前系统是否为 Linux"""
    return get_config("agent.is_linux") or False


def get_is_macos() -> bool:
    """获取当前系统是否为 macOS"""
    return get_config("agent.is_macos") or False


# ============================================================
# 🔥 延迟导入
# ============================================================
def _get_goal_driven_executor():
    """延迟导入 GoalDrivenExecutor"""
    return GoalDrivenExecutor


def _get_memory_manager():
    """延迟导入 memory_manager"""
    return get_memory_manager, MemorySpace


# ============================================================
# 常量（只保留固定值）
# ============================================================
MAX_TOOL_ITERATIONS = 99
SUMMARY_MAX_CHARS = 2000
MAX_BATCH_CHARS = 1500


# ============================================================
# 🔥 动态获取 SESSIONS_ROOT（每次调用时获取最新路径）
# ============================================================
def get_sessions_root() -> Path:
    """获取当前会话根目录（动态获取）"""
    return get_config("agent.sessions_root") or (get_root_dir() / "sessions")


# ============================================================
# 🔥 Session 类 - 所有配置动态获取，不存储任何配置值
# ============================================================
class Session:
    def __init__(
        self,
        session_id: str,
        work_dir: Path,
        memory_space: Optional['MemorySpace'] = None,
    ):
        self.session_id = session_id
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)

        # 记忆空间：如果未传入，则从全局管理器获取
        if memory_space is None:
            try:
                from ..memory_manager_src import memory_bridge
                from ..memory_manager_src.memory_adapter import AIMemorySpaceAdapter
                _use_ai = memory_bridge.is_ai()
            except Exception:
                _use_ai = False
            if _use_ai:
                # AI 后端：旧 MemorySpace 协议走适配层（会话消息落 ai_message；
                # 记忆节点提炼仍由 orchestrator 的 _ai_write 钩子负责）
                memory_space = AIMemorySpaceAdapter(session_id)
            else:
                get_memory_manager, _ = _get_memory_manager()
                mgr = get_memory_manager()
                memory_space = mgr.get_space_handle(session_id)
        self._memory_space = memory_space

        # 日志
        self.logger = logging.getLogger(f"Session.{session_id}")
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
        self.logger.addHandler(handler)
        self.logger.setLevel(logging.INFO)

        # 统计（仅用于记录）
        self._last_stats = {}

    # ============================================================
    # 🔥 所有配置都是 property，每次从 get_config 读取最新值
    # ============================================================
    @property
    def model(self) -> str:
        """动态获取当前默认模型"""
        return get_default_model()

    @property
    def temperature(self) -> float:
        """动态获取当前默认温度"""
        return get_default_temperature()

    @property
    def top_p(self) -> float:
        """动态获取当前默认 top_p"""
        return get_default_top_p()

    @property
    def max_tokens(self) -> int:
        """动态获取当前默认最大 token 数"""
        max_tokens = get_default_max_tokens()
        return max_tokens

    @property
    def thinking(self) -> bool:
        """动态获取当前默认思考模式"""
        return get_default_thinking()

    # ============================================================
    # 方法
    # ============================================================
    def chat_sync(self, message, parsed_message: Optional[ParsedAgentMessage] = None) -> str:
        """同步对话（message 支持纯文本 str、图文内容块或文档附件数组）"""
        parsed = parsed_message or parse_agent_message(message)
        display_text = parsed.display_text

        def dummy_callback(typ: str, data: str, percent: Optional[float]) -> bool:
            return False

        # 🔥 每次调用时从 get_config 获取最新配置
        GoalDrivenExecutor = _get_goal_driven_executor()
        executor = GoalDrivenExecutor(
            session_id=self.session_id,
            model=self.model,
            temperature=self.temperature,
            top_p=self.top_p,
            max_tokens=self.max_tokens,
            thinking=self.thinking,
            stream=False,
            log_file=str(self.work_dir / "executor.log"),
            enable_thinking_log=False,
        )

        user_message_time = datetime.now(timezone.utc).isoformat()
        sync_signal: Dict[str, Any] = {}
        sync_task_id = self._alloc_task_id(sync_signal)

        success, history_item = executor.process_request(
            user_message=message,
            memory_space=self._memory_space,
            stream_callback=dummy_callback,
            stream=False,
            stop_signal=sync_signal,
            parsed_message=parsed,
        )
        print("**command completed**")

        self._last_stats = {
            "llm_call_count": executor.llm_call_count,
            "llm_total_tokens": executor.llm_total_tokens,
            "llm_total_time": executor.llm_total_time,
        }

        if success:
            reply = history_item.get("content", "")
            summary = history_item.get("summary", "")

            user_record = {
                "role": "user",
                "content": display_text,
                "summary": display_text,
                "created_at": user_message_time,
                "task_id": sync_task_id,
            }
            assistant_record = {
                "role": "assistant",
                "content": reply,
                "summary": summary or reply,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "task_id": sync_task_id,
            }

            self._memory_space.append_batch([user_record, assistant_record])
            return reply
        else:
            return history_item.get("content", "任务执行失败")

    def _new_task_id(self) -> Optional[int]:
        """从会话级持久计数器取下一个大任务号（1、2、3…；legacy 返回 None）。"""
        try:
            from ..memory_manager_src import memory_bridge
            if memory_bridge.is_ai():
                return memory_bridge.get_engine(self.session_id).next_task_id()
        except Exception:
            pass
        return None

    def _alloc_task_id(self, signal: Dict[str, Any]) -> Optional[int]:
        """为即将开始的顶层大任务设置任务号；仲裁预分配时复用。"""
        pre = signal.pop("_next_task_id", None)
        if pre is not None:
            try:
                tid = int(pre)
            except (TypeError, ValueError):
                tid = self._new_task_id()
        else:
            tid = self._new_task_id()
        set_task_id(signal, tid)
        return tid

    def _commit_standby_interims(self, signal: Dict[str, Any],
                                 items: List[Dict[str, Any]],
                                 task_id: Optional[int]) -> None:
        """后备队列仲裁选中的阶段正式回复：此刻才落记忆，挂收取它的任务号。"""
        try:
            from ..memory_manager_src import memory_bridge
        except Exception:
            return
        for it in items or []:
            content = str(it.get("content") or "").strip()
            if not content:
                continue
            material = (
                f"[中途正式回复/{it.get('msg_kind', '')}] {content}"
                + (f"\n[说明] {it.get('note')}" if it.get("note") else "")
            )
            res = memory_bridge.write_memory(
                self.session_id, "assistant_message", material,
                attachments=it.get("attachments") or None,
                task_id=task_id,
            )
            att_ids = [a.get("attachment_id") for a in (it.get("attachments") or [])
                       if isinstance(a, dict) and a.get("attachment_id") is not None]
            if att_ids and res is not None:
                eid = res.get("event_id") if isinstance(res, dict) else (
                    res[0] if isinstance(res, (tuple, list)) and res else None
                )
                if eid is not None:
                    memory_bridge.bind_attachments_to_event(self.session_id, eid, att_ids)

    def chat_stream(self, message, safe_verify_callback=None, parsed_message: Optional[ParsedAgentMessage] = None,
                    stop_signal: Optional[Dict[str, Any]] = None,
                    allow_any_local_media: bool = False,
                    queued_items: Optional[List[Dict[str, Any]]] = None,
                    previous_task: str = "",
                    previous_reply: str = ""):
        """流式对话（message 支持纯文本 str、图文内容块或文档附件数组）

        stop_signal: 由路由层登记的活动任务控制字典；用户通过 /agent/interrupt 写入
        interrupt_requested 后，编排器会在最近间隙软中断并逐级回传进度反馈。

        allow_any_local_media: 独立命令行模式使用——允许 request_media 读取用户给定的任意本机路径
        （默认 False，保持 HTTP/UI 的允许目录策略）。

        排队任务由前端持有：当前任务结束后前端把所有排队项作为一次新的 /agent/chat 提交
        （queued_items）。后端只在本次请求开头仲裁一次：选取/合并为 1 个独立新任务执行，
        未选中的条目通过 queued_plan 事件打回前端继续排队；同一条 SSE 流内不再续跑后续任务。
        """
        # 直接使用消息文本作为待执行任务（queued_items 非空时会在开头被仲裁结果覆盖）
        pending_message = message
        pending_parsed = parsed_message or parse_agent_message(message)
        pending_display = pending_parsed.display_text
        pending_time = datetime.now(timezone.utc).isoformat()
        signal = stop_signal if stop_signal is not None else {}
        ensure_guidance_queue(signal)
        ensure_standby_queue(signal)

        # 立即下发首帧（响应头 + 首包）。记忆召回/模型冷启动可能耗时 10s+，
        # 此前整条链路在首个事件前不发任何字节（GZip/Identity 中间件也要等首个 body
        # 才转发 response.start），经 frp 隧道/反向代理时会被读超时整段掐断，
        # 前端表现为"回复为空、像中途中断且没有执行过程"。
        yield (
            "data: "
            + json.dumps(
                {"type": "thinking", "data": "已收到消息，正在处理…\n", "percent": None},
                ensure_ascii=False,
            )
            + "\n\n"
        )

        # 前端持有的排队任务：本请求作为独立新任务执行。
        # 本请求开头只对提交的排队项做一次仲裁：选取并合并为 1 个任务（merged_instruction），
        # 未选中的条目通过 queued_plan 事件打回前端继续排队；后续不再由后端在同流内续跑。
        queued_items = queued_items or []
        norm_queued: List[Dict[str, Any]] = []
        for q_it in queued_items:
            if not isinstance(q_it, dict):
                continue
            qid = str(q_it.get("id") or q_it.get("guidance_id") or q_it.get("message_id") or "").strip()
            q_content = str(q_it.get("content") or "").strip()
            if not qid or not q_content:
                continue
            norm_queued.append({
                "id": qid,
                "content": q_content,
                "created_at": q_it.get("created_at") or time.time(),
                "origin": str(q_it.get("origin") or "guidance"),
            })
        if norm_queued:
            arb = arbitrate_standby_queue(
                norm_queued,
                model=self.model,
                previous_task=previous_task,
                previous_reply=previous_reply,
                temperature=self.temperature,
                top_p=self.top_p,
                max_tokens=self.max_tokens,
                thinking=self.thinking,
            )
            selected_ids = [str(x) for x in (arb.get("selected_ids") or [])]
            selected_set = set(selected_ids)
            remaining_items = [
                {
                    "id": it["id"],
                    "content": it["content"],
                    "created_at": it["created_at"],
                    "origin": it["origin"],
                }
                for it in norm_queued
                if it["id"] not in selected_set
            ]
            merged_instruction = str(arb.get("merged_instruction") or "").strip()
            plan_payload = {
                "selected_ids": selected_ids,
                "merged_instruction": merged_instruction,
                "remaining": remaining_items,
                "reason": arb.get("reason") or "",
                "fallback": bool(arb.get("fallback")),
            }
            print(
                f"[QUEUE] 排队任务仲裁: 提交={len(norm_queued)} 选中={len(selected_ids)} "
                f"剩余={len(remaining_items)} fallback={plan_payload['fallback']}",
                flush=True,
            )
            yield "data: " + json.dumps(
                {"type": "queued_plan", "data": plan_payload, "percent": None},
                ensure_ascii=False,
            ) + "\n\n"
            if not merged_instruction:
                # 没有可执行的任务指令（例如仅选中了阶段消息）：直接结束本轮，
                # 未选中的条目由 queued_plan 打回前端继续排队。
                yield "data: " + json.dumps(
                    {"type": "done", "success": True, "reply": ""}, ensure_ascii=False
                ) + "\n\n"
                return
            pending_message = merged_instruction
            pending_parsed = parse_agent_message(merged_instruction)
            pending_display = pending_parsed.display_text
            pending_time = datetime.now(timezone.utc).isoformat()

        while True:
            # 每个顶层 Master 大任务分配一个会话内持久自增短号（子任务不编号）；
            # 后备队列仲裁后的下一轮会再次进入本循环，自动拿到下一个任务号。
            ensure_pending_interims(signal)

            # 🔥 每次调用时从 get_config 获取最新配置
            GoalDrivenExecutor = _get_goal_driven_executor()
            executor = GoalDrivenExecutor(
                session_id=self.session_id,
                model=self.model,
                temperature=self.temperature,
                top_p=self.top_p,
                max_tokens=self.max_tokens,
                thinking=self.thinking,
                stream=True,
                log_file=str(self.work_dir / "executor.log"),
                enable_thinking_log=False,
                allow_any_local_media=allow_any_local_media,
            )

            event_queue = queue.Queue()
            full_reply = ""
            full_thinking = ""
            full_interim_replies: List[str] = []

            def stream_callback(typ: str, data: str, percent: Optional[float],
                                extra: Optional[Dict[str, Any]] = None) -> bool:
                nonlocal full_reply, full_thinking
                if typ == "thinking":
                    # 复用 thinking 通道的 assistant_message 是独立正式消息，
                    # 不能计入 full_thinking（否则污染 summary / [思考过程] 兜底）
                    if extra and extra.get("kind") == "assistant_message":
                        full_interim_replies.append(
                            f"[{extra.get('msg_kind', 'assistant_message')}] {data}"
                        )
                    else:
                        full_thinking += data
                elif typ == "content":
                    full_reply += data
                elif typ == "final":
                    full_reply = data
                elif typ == "usage":
                    pass
                elif typ == "tree":
                    pass
                elif typ == "tool_progress":
                    # 运行中实时输出进度（shell 等长耗时工具）：仅转发给前端，不计入最终回复/思考过程
                    pass
                elif typ == "safe_verify":
                    verify_id = secrets.token_urlsafe(32)
                    verify_timeout = get_safe_verify_timeout()
                    safe_data = build_safe_verify_event(
                        data,
                        verify_id=verify_id,
                        timeout=verify_timeout,
                    )
                    event_queue.put(("event", typ, json.dumps(safe_data, ensure_ascii=False), None, None))

                    if safe_verify_callback is not None:
                        # 后端等待比前端倒计时多 2s：前端超时自动拒绝后仍来得及 POST 回传结果
                        is_safe, suggestion = safe_verify_callback(verify_id, verify_timeout + 2)
                    else:
                        print("safe_verify_callback is none")
                        is_safe = False
                    return is_safe
                else:
                    return False

                event_queue.put(("event", typ, data, percent, extra))
                return False

            def run_executor():
                try:

                    success, history_item = executor.process_request(
                        user_message=pending_message,
                        memory_space=self._memory_space,
                        stream_callback=stream_callback,
                        stream=True,
                        stop_signal=signal,
                        parsed_message=pending_parsed,
                    )

                    event_queue.put(("done", success, history_item))
                except Exception as e:
                    event_queue.put(("error", str(e), None))

            self._alloc_task_id(signal)
            thread = threading.Thread(target=run_executor, daemon=True)
            thread.start()

            success = False
            history_item = None
            reply = ""
            should_continue = False

            while True:
                try:
                    item = event_queue.get(timeout=10)
                except queue.Empty:
                    # SSE 注释心跳帧：前端只解析 "data: " 行，会静默忽略注释行。
                    # 记忆召回 / 模型冷启动 / 深思期间可能十几秒无事件，持续发字节
                    # 避免 frp 隧道或反向代理的空闲读超时掐断整条流。
                    yield ": keepalive\n\n"
                    continue
                except KeyboardInterrupt:
                    yield f"data: {json.dumps({'type': 'error', 'error': 'Interrupted'})}\n\n"
                    thread.join(timeout=1)
                    return

                typ = item[0]

                if typ == "event":
                    _, typ_data, data, percent, extra = item
                    event = {"type": typ_data, "data": data, "percent": percent}
                    if extra:
                        event.update(extra)
                    if typ_data == "safe_verify":
                        print(f"send safe verify to client:{data}")
                        pass
                    elif typ_data == "tree":
                        print(f"tree state:{data}")
                        # 写入文件（安全降级：写失败只打印，绝不让异常冒泡炸断 SSE 流。
                        # 此前硬编码 H:/ 路径在无 H 盘机器上 FileNotFoundError，导致
                        # 拆解任务一发 tree 事件前端就秒断、后台线程却继续跑的割裂现象。）
                        try:
                            log_file = self.work_dir / "tree_state.log"
                            with open(log_file, "a", encoding="utf-8") as f:
                                f.write(f"{data}\n")
                        except Exception as tree_err:
                            print(f"tree state 写入失败(已忽略): {tree_err}")
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                elif typ == "done":
                    _, success, history_item = item
                    self._last_stats = {
                        "llm_call_count": executor.llm_call_count,
                        "llm_total_tokens": executor.llm_total_tokens,
                        "llm_total_time": executor.llm_total_time,
                    }

                    print("编排退出: ", success)
                    if history_item:
                        reply = history_item.get("content", "") or full_reply
                        summary = history_item.get("summary", "") or full_thinking or (reply[:50] if reply else "")
                    else:
                        reply = full_reply
                        summary = full_thinking or reply[:50] if reply else ""

                    if not reply:
                        if full_thinking:
                            reply = f"[思考过程]\n{full_thinking}"
                            summary = summary or "思考过程"
                        else:
                            reply = "(无回复内容)"
                            summary = summary or "无回复"

                    if reply and reply != "(无回复内容)":
                        round_task_id = get_task_id(signal)
                        user_record = {
                            "role": "user",
                            "content": pending_display,
                            "summary": pending_display,
                            "created_at": pending_time,
                            "task_id": round_task_id,
                        }
                        assistant_record = {
                            "role": "assistant",
                            "content": reply,
                            "summary": summary or reply,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                            "task_id": round_task_id,
                        }
                        try:
                            self._memory_space.append_batch([user_record, assistant_record])
                        except Exception as e:
                            yield f"data: {json.dumps({'type': 'error', 'error': f'Memory save failed: {e}'}, ensure_ascii=False)}\n\n"

                    print(f"最终回复: {reply}")

                    # 用户中断：后备队列一并停止（编排器已把进度与取消说明写入 reply）
                    interrupted = bool(
                        (isinstance(history_item, dict) and history_item.get("interrupted"))
                        or signal.get("interrupt_requested")
                    )
                    if interrupted:
                        clear_standby(signal)
                        yield f"data: {json.dumps({'type': 'done', 'success': success, 'reply': reply}, ensure_ascii=False)}\n\n"
                        thread.join(timeout=1)
                        return

                    # 排队任务交由前端持有：本流只执行当前任务，不再在同一条 SSE 流里续跑下一轮。
                    # 前端收到 done 后会把本地待排队项作为一次新的 /agent/chat 提交，
                    # 后端在那个请求开头仲裁合并为 1 个任务、其余打回前端继续排队。
                    # 这里只兜底把轮末残留未采纳的指导告知前端（前端据此标为待排队）。
                    drained = drain_guidance_to_standby(signal, note="轮次结束后到达") or []
                    for dit in drained:
                        try:
                            preview = str(dit.get("content") or "").replace("\n", " ").strip()[:60]
                            yield f"data: {json.dumps({'type': 'thinking', 'data': f'已排入消息队列，待当前任务结束后执行：{preview}', 'percent': None, 'kind': 'assistant_message', 'message_id': gen_interim_id(), 'msg_kind': 'guidance_queued', 'status': STATUS_DONE, 'task_id': None, 'created_at': time.time(), 'guidance_id': str(dit.get('id') or '')}, ensure_ascii=False)}\n\n"
                        except Exception as q_err:
                            print(f"[GUIDE] 补发排队信号失败(忽略): {q_err}", flush=True)
                    yield f"data: {json.dumps({'type': 'done', 'success': success, 'reply': reply}, ensure_ascii=False)}\n\n"
                    thread.join(timeout=1)
                    return
                elif typ == "error":
                    _, error_msg, _ = item
                    yield f"data: {json.dumps({'type': 'error', 'error': error_msg}, ensure_ascii=False)}\n\n"
                    thread.join(timeout=1)
                    return

            thread.join(timeout=1)
            if not should_continue:
                return

    # ============================================================
    # 其他方法
    # ============================================================
    def _make_sse_chunk(self, delta: dict) -> str:
        """构造 OpenAI SSE 格式数据块"""
        chunk = {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.model,
            "choices": [{
                "index": 0,
                "delta": delta,
                "finish_reason": None
            }]
        }
        return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    def _save_to_memory(self, reply: str, summary: str):
        if not reply:
            return
        if not summary:
            summary = reply[:50] + ("..." if len(reply) > 50 else "")
        self._memory_space.append(
            role="assistant",
            content=reply,
            summary=summary
        )
        self.logger.info(f"记忆已保存 (ID: {self.session_id})")

    def append_guidance_message(self, content: str, created_at: Optional[str] = None) -> Optional[str]:
        """把用户中途指导记入会话消息流（仅用于对话展示/历史；指导记忆由编排器另行写入）。"""
        text = str(content or "").strip()
        if not text or not self._memory_space:
            return None
        try:
            return self._memory_space.append(
                role="user",
                content=text,
                summary=f"[补充消息] {text}",
                created_at=created_at or datetime.now(timezone.utc).isoformat(),
            )
        except TypeError:
            try:
                return self._memory_space.append(
                    role="user",
                    content=text,
                    summary=f"[补充消息] {text}",
                )
            except Exception:
                return None
        except Exception:
            return None

    def delete_memory(self, memory_id: str) -> bool:
        if not self._memory_space:
            self.logger.warning(f"会话 {self.session_id} 没有记忆空间")
            return False
        try:
            result = self._memory_space.delete(memory_id)
            if result:
                self.logger.info(f"记忆已删除: {memory_id}")
            else:
                self.logger.warning(f"记忆不存在: {memory_id}")
            return result
        except Exception as e:
            self.logger.error(f"删除记忆失败 {memory_id}: {e}")
            return False

    def delete_message_round(self, memory_id: str) -> Dict[str, Any]:
        """删除单条上下文所属的整轮：成对消息 + 该轮后台记忆区段。

        AI 后端走 adapter.delete_round（按消息 task_id 定位同一轮事件并清理索引）；
        legacy 后端退化为只删该条消息。
        """
        if not self._memory_space:
            self.logger.warning(f"会话 {self.session_id} 没有记忆空间")
            return {"success": False, "deleted_message_ids": []}
        round_fn = getattr(self._memory_space, "delete_round", None)
        if callable(round_fn):
            try:
                res = round_fn(memory_id) or {}
                deleted_ids = [str(x) for x in (res.get("message_ids") or [])]
                if not deleted_ids:
                    return {"success": False, "deleted_message_ids": []}
                event_ids = res.get("event_ids") or []
                self.logger.info(
                    f"已删除整轮对话: message={memory_id}, "
                    f"messages={len(deleted_ids)}, events={len(event_ids)}, "
                    f"memories={int(res.get('memories') or 0)}"
                )
                return {
                    "success": True,
                    "deleted_message_ids": deleted_ids,
                    "deleted_events": len(event_ids),
                    "deleted_memories": int(res.get("memories") or 0),
                }
            except Exception as e:
                self.logger.error(f"删除整轮对话失败 {memory_id}: {e}")
                return {"success": False, "deleted_message_ids": []}
        ok = self.delete_memory(memory_id)
        return {
            "success": bool(ok),
            "deleted_message_ids": [str(memory_id)] if ok else [],
            "deleted_events": 0,
            "deleted_memories": 0,
        }

    def delete_memories(self, memory_ids: List[str]) -> int:
        if not self._memory_space:
            self.logger.warning(f"会话 {self.session_id} 没有记忆空间")
            return 0
        if not memory_ids:
            return 0
        deleted_count = 0
        for mid in memory_ids:
            try:
                if self._memory_space.delete(mid):
                    deleted_count += 1
            except Exception as e:
                self.logger.error(f"删除记忆失败 {mid}: {e}")
        self.logger.info(f"批量删除完成: {deleted_count}/{len(memory_ids)}")
        return deleted_count

    def clear_all_memories(self) -> int:
        if not self._memory_space:
            self.logger.warning(f"会话 {self.session_id} 没有记忆空间")
            return 0
        try:
            # AI 后端：清空该会话的 ai_event / ai_memory / ai_attachment（保留全局经验）
            # 以及 ai_message 消息流，并重建向量索引；legacy 分支仍按消息流删除。
            clear_all = getattr(self._memory_space, "clear_all", None)
            if callable(clear_all):
                result = clear_all()
                total = int(result.get("memories", 0)) + int(result.get("messages", 0))
                self.logger.info(
                    f"清空所有记忆(ai): 记忆/事件 {result.get('memories', 0)} 条, "
                    f"消息 {result.get('messages', 0)} 条"
                )
                return total
            summaries = self._memory_space.get_all_summaries()
            memory_ids = list(summaries.keys())
            if not memory_ids:
                return 0
            deleted_count = 0
            for mid in memory_ids:
                if self._memory_space.delete(mid):
                    deleted_count += 1
            self.logger.info(f"清空所有记忆: {deleted_count} 条")
            return deleted_count
        except Exception as e:
            self.logger.error(f"清空记忆失败: {e}")
            return 0

    def get_all_memory_ids(self) -> List[str]:
        if not self._memory_space:
            return []
        try:
            summaries = self._memory_space.get_all_summaries()
            return list(summaries.keys())
        except Exception as e:
            self.logger.error(f"获取记忆ID列表失败: {e}")
            return []

    def get_memory_count(self) -> int:
        if not self._memory_space:
            return 0
        try:
            summaries = self._memory_space.get_all_summaries()
            return len(summaries)
        except Exception as e:
            self.logger.error(f"获取记忆数量失败: {e}")
            return 0

    def get_last_stats(self) -> dict:
        return self._last_stats


# ============================================================
# 🔥 SessionManager - 使用动态路径
# ============================================================
class SessionManager:
    def __init__(self, sessions_root: Optional[Path] = None):
        """
        Args:
            sessions_root: 会话工作目录根路径，如果不传则使用全局配置
        """
        if sessions_root is None:
            sessions_root = get_sessions_root()
        self._sessions_root = sessions_root
        self._sessions_root.mkdir(parents=True, exist_ok=True)

        self._sessions: Dict[str, Session] = {}
        self._session_ids: Set[str] = set()
        self._index_file = self._sessions_root / "sessions_index.json"
        self._load_index()

    # -------------------- 索引持久化 --------------------
    def _load_index(self) -> None:
        """加载会话 ID 列表"""
        if self._index_file.exists():
            try:
                with open(self._index_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._session_ids = set(data.get("session_ids", []))
            except Exception as e:
                print(f"⚠️ 加载会话索引失败: {e}")
                self._session_ids = set()

    def _save_index(self) -> None:
        """保存会话 ID 列表"""
        try:
            with open(self._index_file, "w", encoding="utf-8") as f:
                json.dump({
                    "session_ids": list(self._session_ids)
                }, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"⚠️ 保存会话索引失败: {e}")

    # -------------------- 会话工厂 --------------------
    def create(
            self,
            session_id: Optional[str] = None,
            name: Optional[str] = None,
            description: Optional[str] = None,
            tags: Optional[List[str]] = None,
    ) -> Session:
        """创建新会话"""
        if session_id is None:
            session_id = str(uuid.uuid4())

        if session_id in self._session_ids:
            raise ValueError(f"会话 {session_id} 已存在")

        work_dir = self._sessions_root / session_id

        # 1. 先在记忆模块中创建空间
        try:
            get_memory_manager, _ = _get_memory_manager()
            mgr = get_memory_manager()
            space = mgr.create_space(
                space_id=session_id,
                name=name or f"会话_{session_id[:8]}",
                description=description or "",
                tags=tags or []
            )
            print(f"✅ 记忆空间已创建: {session_id}")
        except ValueError as e:
            print(f"⚠️ 记忆空间已存在: {e}")
            get_memory_manager, _ = _get_memory_manager()
            mgr = get_memory_manager()
            space = mgr.get_space_handle(session_id)
            if name or description or tags:
                space.update_metadata(
                    name=name,
                    description=description,
                    tags=tags
                )
        except Exception as e:
            print(f"❌ 创建记忆空间失败: {e}")
            raise RuntimeError(f"创建会话失败: {e}")

        # 2. 创建 Session 对象
        session = Session(
            session_id=session_id,
            work_dir=work_dir,
        )

        # 3. 注册
        self._session_ids.add(session_id)
        self._sessions[session_id] = session
        self._save_index()

        return session

    # -------------------- 获取会话 --------------------
    def get(self, session_id: str) -> Optional[Session]:
        """获取已存在的会话"""
        if session_id in self._sessions:
            return self._sessions[session_id]

        if session_id not in self._session_ids:
            return None

        try:
            work_dir = self._sessions_root / session_id
            if not work_dir.exists():
                self._session_ids.discard(session_id)
                self._save_index()
                return None

            get_memory_manager, _ = _get_memory_manager()
            mgr = get_memory_manager()
            if not mgr.space_exists(session_id):
                mgr.create_space(
                    space_id=session_id,
                    name=f"会话_{session_id[:8]}"
                )
                print(f"✅ 为已存在会话创建记忆空间: {session_id}")

            session = Session(
                session_id=session_id,
                work_dir=work_dir,
            )
            self._sessions[session_id] = session
            return session
        except Exception as e:
            print(f"❌ 加载会话 {session_id} 失败: {e}")
            return None

    def get_or_create(
        self,
        session_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> Session:
        """获取已有会话，若不存在则创建"""
        session = self.get(session_id)
        if session is None:
            session = self.create(
                session_id=session_id,
                name=name,
                description=description,
                tags=tags,
            )
        return session

    # -------------------- 元数据管理 --------------------
    def _get_memory_space(self, session_id: str, create_if_missing: bool = True) -> Optional['MemorySpace']:
        """获取会话对应的记忆空间"""
        try:
            get_memory_manager, MemorySpace = _get_memory_manager()
            mgr = get_memory_manager()
            if create_if_missing:
                return mgr.get_or_create_space(session_id)
            else:
                if mgr.space_exists(session_id):
                    return mgr.get_space_handle(session_id)
                return None
        except Exception as e:
            print(f"⚠️ 获取记忆空间失败 ({session_id}): {e}")
            return None

    def _update_session_metadata(
        self,
        session_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        **extra
    ) -> bool:
        """更新会话元数据"""
        try:
            get_memory_manager, _ = _get_memory_manager()
            mgr = get_memory_manager()
            space = mgr.get_or_create_space(session_id)

            update_kwargs = {}
            if name is not None:
                update_kwargs['name'] = name
            if description is not None:
                update_kwargs['description'] = description
            if tags is not None:
                update_kwargs['tags'] = tags
            if extra:
                update_kwargs.update(extra)

            if update_kwargs:
                return space.update_metadata(**update_kwargs)
            return True
        except Exception as e:
            print(f"⚠️ 更新元数据失败 ({session_id}): {e}")
            return False

    def get_session_metadata(self, session_id: str) -> Optional[Dict[str, Any]]:
        """获取会话元数据"""
        space = self._get_memory_space(session_id)
        if not space:
            return None

        try:
            metadata = space.get_metadata()
            all_infos = space.get_all_infos(limit=None)
            metadata['memory_count'] = len(all_infos)
            return metadata
        except Exception as e:
            print(f"⚠️ 获取元数据失败 ({session_id}): {e}")
            return None

    def update_session_name(self, session_id: str, name: str) -> bool:
        """更新会话名称"""
        if not name or not name.strip():
            return False
        return self._update_session_metadata(session_id, name=name.strip())

    def get_session_name(self, session_id: str) -> Optional[str]:
        """获取会话名称"""
        metadata = self.get_session_metadata(session_id)
        if metadata:
            return metadata.get('name', '')
        return None

    def update_session_description(self, session_id: str, description: str) -> bool:
        """更新会话描述"""
        return self._update_session_metadata(session_id, description=description)

    def update_session_tags(self, session_id: str, tags: List[str]) -> bool:
        """更新会话标签"""
        return self._update_session_metadata(session_id, tags=tags)

    # -------------------- 删除会话 --------------------
    def delete(self, session_id: str) -> bool:
        """删除会话"""
        if session_id not in self._session_ids:
            return False

        self._sessions.pop(session_id, None)

        work_dir = self._sessions_root / session_id
        if work_dir.exists():
            self._delete_directory(work_dir)

        self._session_ids.discard(session_id)
        self._save_index()
        return True

    def _delete_directory(self, path: Path) -> None:
        """跨平台强力删除目录"""
        if not path.exists():
            return

        print(f"🗑️ 删除会话目录: {path}")

        import platform
        if platform.system() == "Windows":
            try:
                subprocess.run(
                    f'attrib -r -s -h /s /d "{path}"',
                    shell=True,
                    capture_output=True,
                    timeout=5
                )
                time.sleep(0.2)
                result = subprocess.run(
                    f'rmdir /s /q "{path}"',
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=10
                )
                if result.returncode == 0:
                    print(f"✅ rmdir 删除成功: {path}")
                    return
            except Exception as e:
                print(f"⚠️ rmdir 异常: {e}")

        try:
            shutil.rmtree(path, ignore_errors=True)
            if not path.exists():
                print(f"✅ shutil 删除成功: {path}")
                return
        except Exception as e:
            print(f"⚠️ shutil 删除失败: {e}")

        if platform.system() == "Windows":
            try:
                ps_cmd = f'Remove-Item -Path "{path}" -Force -Recurse -ErrorAction SilentlyContinue'
                subprocess.run(
                    ["powershell", "-Command", ps_cmd],
                    capture_output=True,
                    timeout=10
                )
                if not path.exists():
                    print(f"✅ PowerShell 删除成功: {path}")
                    return
            except Exception as e:
                print(f"⚠️ PowerShell 删除异常: {e}")

        try:
            temp_name = f"__deleting_{uuid.uuid4().hex[:8]}"
            temp_path = path.parent / temp_name
            path.rename(temp_path)
            print(f"↪️ 重命名: {path} -> {temp_path}")
            time.sleep(0.5)
            shutil.rmtree(temp_path, ignore_errors=True)
        except Exception as e:
            print(f"⚠️ 重命名删除失败: {e}")

    # -------------------- 列出会话 --------------------
    def list_sessions(self, include_metadata: bool = True) -> List[Dict]:
        """列出所有会话"""
        result = []
        for sid in self._session_ids:
            work_dir = self._sessions_root / sid
            exists = work_dir.exists()

            item = {
                "session_id": sid,
                "work_dir": str(work_dir),
                "exists": exists,
                "in_memory": sid in self._sessions,
            }

            if include_metadata:
                metadata = self.get_session_metadata(sid)
                if metadata:
                    item.update({
                        "name": metadata.get("name", ""),
                        "description": metadata.get("description", ""),
                        "tags": metadata.get("tags", []),
                        "created_at": metadata.get("created_at"),
                        "updated_at": metadata.get("updated_at"),
                        "memory_count": metadata.get("memory_count", 0),
                    })
                else:
                    item.update({
                        "name": f"会话_{sid[:8]}",
                        "description": "",
                        "tags": [],
                        "created_at": None,
                        "updated_at": None,
                        "memory_count": 0,
                    })

            result.append(item)
        return result

    def get_session_by_name(self, name: str) -> Optional[Session]:
        """根据名称查找会话"""
        for session in self._sessions.values():
            metadata = self.get_session_metadata(session.session_id)
            if metadata and metadata.get("name") == name:
                return session

        for sid in self._session_ids:
            if sid in self._sessions:
                continue
            metadata = self.get_session_metadata(sid)
            if metadata and metadata.get("name") == name:
                return self.get(sid)

        return None

    def get_active_sessions(self) -> List[Session]:
        """获取当前内存中加载的会话对象"""
        return list(self._sessions.values())

    def shutdown(self) -> None:
        """关闭所有会话"""
        for session in self._sessions.values():
            pass
        self._sessions.clear()


# ========== 辅助清理 ==========
def _clean_index():
    """删除索引文件"""
    index_file = get_sessions_root() / "sessions_index.json"
    if index_file.exists():
        index_file.unlink()


# ==================== 测试函数 ====================
def test_session_creation():
    """测试会话创建"""
    print("\n=== 测试1: 会话创建 ===")
    _clean_index()
    mgr = SessionManager(sessions_root=get_sessions_root())
    session = mgr.create()
    assert session.session_id is not None
    assert session.work_dir.exists()
    assert session.work_dir.parent == get_sessions_root()
    assert session._memory_space is not None
    print(f"✅ 会话创建测试通过 (工作目录: {session.work_dir})")


def test_session_manager_basic():
    """测试会话管理器基本功能"""
    print("\n=== 测试2: 会话管理器 ===")
    _clean_index()
    mgr = SessionManager(sessions_root=get_sessions_root())

    s1 = mgr.create()
    s2 = mgr.create()
    assert len(mgr._sessions) == 2
    assert s1.work_dir.parent == get_sessions_root()
    assert s2.work_dir.parent == get_sessions_root()

    assert mgr.get(s1.session_id).session_id == s1.session_id

    s3 = mgr.get_or_create("fixed-id")
    assert s3.session_id == "fixed-id"
    s3a = mgr.get_or_create("fixed-id")
    assert s3a.session_id == s3.session_id
    assert len(mgr._sessions) == 3

    sessions_list = mgr.list_sessions()
    assert len(sessions_list) == 3

    assert mgr.delete(s1.session_id) is True
    assert len(mgr._sessions) == 2

    mgr.delete(s2.session_id)
    mgr.delete(s3.session_id)
    print("✅ 会话管理器测试通过")


def test_memory_space_integration():
    """测试 memory_space 集成"""
    print("\n=== 测试3: memory_space 集成测试 ===")
    _clean_index()
    mgr = SessionManager(sessions_root=get_sessions_root())
    session = mgr.create()

    test_id = session._memory_space.append(
        role="user",
        content="你好，这是测试消息",
        summary="用户打招呼"
    )
    assert test_id is not None

    summaries = session._memory_space.get_all_summaries()
    assert len(summaries) == 1
    assert "用户打招呼" in list(summaries.values())[0]

    memory = session._memory_space.get_memory([test_id])
    assert test_id in memory
    assert memory[test_id]["content"] == "你好，这是测试消息"
    assert memory[test_id]["role"] == "user"

    session._memory_space.delete(test_id)
    print("✅ memory_space 集成测试通过")


def test_chat_sync_basic():
    """测试 chat_sync 基本功能"""
    print("\n=== 测试4: chat_sync 基本功能 ===")
    _clean_index()
    mgr = SessionManager(sessions_root=get_sessions_root())
    session = mgr.create()

    summaries = session._memory_space.get_all_summaries()
    assert len(summaries) == 0

    print("⚠️ chat_sync 测试跳过（需要真实 LLM 调用）")
    print("✅ chat_sync 基本功能测试通过（跳过 LLM 调用）")


def run_all_tests():
    """运行所有测试"""
    print("=" * 60)
    print("会话模块单元测试（基于 memory 模块）")
    print("=" * 60)
    print(f"会话根目录: {get_sessions_root()}")

    test_session_creation()
    test_session_manager_basic()
    test_memory_space_integration()
    test_chat_sync_basic()

    print("\n" + "=" * 60)
    print("🎉 所有测试通过")
    print("=" * 60)


# ==================== 交互式会话 ====================
def run_interactive_session(
    session: Session,
    initial_stream_mode: bool = False,
    show_thinking: bool = False,
    manager: Optional[SessionManager] = None
):
    """交互式运行会话"""
    stream_mode = initial_stream_mode

    print(f"会话 ID: {session.session_id}")
    print(f"当前输出模式: {'流式' if stream_mode else '非流式'}")
    print("输入消息开始对话，输入 ':q' 退出，':stream' / ':nostream' 切换模式")
    if manager:
        print("  :list   - 显示所有会话")
    print("  :history - 显示当前会话的历史记忆")

    while True:
        try:
            text = input(">: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n退出。")
            break

        if not text:
            continue

        if text == "/q":
            break
        elif text == "/stream":
            stream_mode = True
            print("已切换为流式输出")
            continue
        elif text == "/nostream":
            stream_mode = False
            print("已切换为非流式输出")
            continue

        if text == "/list" and manager:
            sessions_info = manager.list_sessions()
            if not sessions_info:
                print("暂无会话。")
            else:
                print("所有会话：")
                for info in sessions_info:
                    sid = info.get("session_id", "")
                    work_dir = info.get("work_dir", "")
                    in_memory = "活跃" if info.get("in_memory") else "已卸载"
                    print(f"  - {sid}  (目录: {work_dir}, 状态: {in_memory})")
            continue

        if text == "/history":
            if not session._memory_space:
                print("当前会话没有记忆空间。")
                continue

            summaries = session._memory_space.get_all_summaries()
            if not summaries:
                print("暂无历史记忆。")
            else:
                print(f"历史记忆（共 {len(summaries)} 条）：")
                for mid, summary in summaries.items():
                    mem = session._memory_space.get_memory([mid])
                    if mid in mem:
                        content = mem[mid].get("content", "")
                        role = mem[mid].get("role", "unknown")
                        print(f"  [{role}] {mid}: {summary}")
                        if content:
                            if len(content) > 200:
                                content = content[:200] + "..."
                            print(f"      内容: {content}")
                    else:
                        print(f"  {mid}: {summary}")
            continue

        if stream_mode:
            gen = session.chat_stream(text, None)
            print("🤖 [流式] ", end="", flush=True)
            full_reply = ""
            for chunk in gen:
                if chunk.startswith("data: "):
                    if chunk == "data: [DONE]\n\n":
                        break
                    try:
                        data = json.loads(chunk[6:].strip())
                        delta = data.get("choices", [{}])[0].get("delta", {})
                        if "content" in delta:
                            print(delta["content"], end="", flush=True)
                            full_reply += delta["content"]
                        elif show_thinking and "reasoning_content" in delta:
                            print(f"\n[思考] {delta['reasoning_content']}")
                    except Exception:
                        pass
            print("\n")
        else:
            result = session.chat_sync(text)
            print(f"🤖 [非流式] {result}")


# ==================== 主入口 ====================
if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        run_all_tests()
    else:
        mgr = SessionManager(sessions_root=get_sessions_root())
        sessions = mgr.list_sessions()
        if sessions:
            session_id = sessions[0]["session_id"]
            session = mgr.get(session_id)
            if session is None:
                session = mgr.create()
        else:
            session = mgr.create()

        run_interactive_session(session, initial_stream_mode=True, show_thinking=True, manager=mgr)