# -*- coding: utf-8 -*-
"""Agent 独立命令行交互模式（无 website / 无 UI / 纯文本）。

直接在本进程内驱动 LLMGateway 的会话流式接口，不启动 HTTP 服务，
不加载站点、静态页面、CORS / 访问策略等任何 website 组件。

多模态限制：
  - 命令行只接受纯文本输入；不能直接上传或粘贴图片/音频/文档附件（含 base64 data URL）；
  - 需要让 agent 查看本机文件时，直接在文字中给出文件路径（或 http(s) 地址），
    由 agent 在执行阶段自行调用 request_media 读取；
  - 命令行模式允许读取用户给出的任意本机路径（仍受 safety.restricted_path 与
    单文件大小/每轮数量上限限制）；HTTP/UI 侧保持原有允许目录策略不变。
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from typing import Any, Dict, List, Optional


# ============================================================
# 人工确认（safe_verify）桥接：executor 线程回调 ↔ 主线程终端提问
# ============================================================
class _VerifyBridge:
    """把 executor 线程里的 safe_verify_callback 与终端提示连接起来。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: Dict[str, tuple] = {}
        self._answers: Dict[str, tuple] = {}

    def callback(self, verify_id: str, timeout: int = 600) -> tuple[bool, str]:
        with self._lock:
            pre = self._answers.pop(verify_id, None)
            if pre is not None:
                return pre
            ev = threading.Event()
            result = [False, "未确认（超时或中断）"]
            self._waiters[verify_id] = (ev, result)
        ev.wait(timeout=timeout)
        with self._lock:
            self._waiters.pop(verify_id, None)
        return result[0], result[1]

    def resolve(self, verify_id: str, ok: bool, reason: str = "") -> None:
        with self._lock:
            w = self._waiters.get(verify_id)
            if w is None:
                self._answers[verify_id] = (bool(ok), reason)
                return
        ev, result = w
        result[0], result[1] = bool(ok), reason
        ev.set()


# ============================================================
# 多模态限制
# ============================================================
def direct_media_hint(text: str) -> Optional[str]:
    """检测用户是否直接粘贴了多模态数据（data URL / base64），返回提示文案。"""
    low = (text or "").lower()
    if "data:" in low and (
        ";base64," in low
        or "data:image/" in low
        or "data:application/" in low
        or "data:audio/" in low
        or "data:video/" in low
    ):
        return (
            "命令行模式不接受直接传入/粘贴多模态数据（base64 data URL）。"
            "请改为在文字中给出本机文件路径或 http(s) 地址，由 agent 自行读取。"
        )
    return None


# ============================================================
# 事件渲染
# ============================================================
def _iter_sse_events(stream):
    """把 session.chat_stream 产出的 SSE 字符串解析成事件 dict。"""
    for raw in stream:
        if not isinstance(raw, str):
            continue
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            try:
                evt = json.loads(payload)
            except Exception:
                continue
            if isinstance(evt, dict):
                yield evt


_MSG_KIND_TAGS = {
    "deliverable": "阶段消息",
    "guidance_ack": "指导回执",
    "chitchat": "回复",
}


def _print_interim(evt: Dict[str, Any]) -> None:
    data = str(evt.get("data") or "").strip()
    if not data:
        return
    tag = _MSG_KIND_TAGS.get(str(evt.get("msg_kind") or ""), "消息")
    sys.stdout.write(f"\n[{tag}] {data}\n")
    note = evt.get("note")
    if note:
        sys.stdout.write(f"  （{note}）\n")
    atts = evt.get("attachments")
    if isinstance(atts, list) and atts:
        names: List[str] = []
        for a in atts:
            if isinstance(a, dict):
                names.append(str(a.get("name") or a.get("attachment_id") or "附件"))
        if names:
            sys.stdout.write(f"  附件: {', '.join(names)}\n")
    sys.stdout.flush()


def _handle_safe_verify(evt: Dict[str, Any], bridge: _VerifyBridge) -> None:
    raw = evt.get("data")
    payload: Dict[str, Any] = {}
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str):
        try:
            obj = json.loads(raw)
            payload = obj if isinstance(obj, dict) else {"reason": raw}
        except Exception:
            payload = {"reason": raw}

    verify_id = str(payload.get("verify_id") or evt.get("verify_id") or "")
    title = str(payload.get("title") or "需要你的确认")
    subtitle = str(payload.get("subtitle") or "")
    reason = str(payload.get("reason") or "")
    sys.stdout.write(f"\n[安全确认] {title}")
    if subtitle:
        sys.stdout.write(f" —— {subtitle}")
    sys.stdout.write("\n")
    if reason:
        sys.stdout.write(f"  原因: {reason}\n")
    details = payload.get("details")
    if isinstance(details, list):
        for d in details:
            if isinstance(d, dict):
                label = str(d.get("label") or "")
                value = str(d.get("value") or "")
                if value:
                    sys.stdout.write(f"  {label}: {value}\n")
    sys.stdout.write("  允许执行? [y/N]: ")
    sys.stdout.flush()
    try:
        ans = input().strip().lower()
    except (EOFError, KeyboardInterrupt):
        ans = ""
    ok = ans in ("y", "yes", "是", "允许")
    bridge.resolve(verify_id, ok, "命令行用户允许" if ok else "命令行用户拒绝")
    sys.stdout.write("  -> 已允许\n" if ok else "  -> 已拒绝\n")
    sys.stdout.flush()


def run_turn(session, text: str, *, verbose: bool = False) -> None:
    """执行一轮命令行对话并渲染输出。输入仅允许纯文本 str。"""
    signal_dict: Dict[str, Any] = {}
    bridge = _VerifyBridge()

    prev_sigint = None
    try:
        prev_sigint = signal.getsignal(signal.SIGINT)
    except Exception:
        prev_sigint = None

    def _on_sigint(signum, frame):
        if not signal_dict.get("interrupt_requested"):
            signal_dict["interrupt_requested"] = True
            signal_dict["interrupt_reason"] = "用户按 Ctrl+C 请求中断"
            sys.stdout.write("\n[中断] 已请求暂停当前任务，等待当前步骤结束…\n")
            sys.stdout.flush()
        else:
            sys.stdout.write("\n[中断] 已在中断中，请稍候…\n")
            sys.stdout.flush()

    if prev_sigint is not None:
        try:
            signal.signal(signal.SIGINT, _on_sigint)
        except Exception:
            pass

    streamed: List[str] = []
    printed_content = False
    try:
        # 文本模式：只传 str（不接受列表/内容块，杜绝直接多模态传入）
        stream = session.chat_stream(
            str(text),
            safe_verify_callback=bridge.callback,
            stop_signal=signal_dict,
            allow_any_local_media=True,
        )
        for evt in _iter_sse_events(stream):
            typ = evt.get("type")
            if typ == "thinking":
                if evt.get("kind") == "assistant_message":
                    _print_interim(evt)
                elif verbose:
                    data = str(evt.get("data") or "")
                    if data:
                        sys.stdout.write(data if data.endswith("\n") else data + "\n")
                        sys.stdout.flush()
            elif typ == "content":
                data = str(evt.get("data") or "")
                if data:
                    sys.stdout.write(data)
                    sys.stdout.flush()
                    streamed.append(data)
                    printed_content = True
            elif typ == "safe_verify":
                _handle_safe_verify(evt, bridge)
            elif typ == "queued_task":
                data = evt.get("data") or {}
                task = data.get("task") if isinstance(data, dict) else ""
                if task:
                    sys.stdout.write(f"\n── 继续执行排队任务: {task} ──\n")
                    sys.stdout.flush()
            elif typ == "error":
                msg = evt.get("error") or evt.get("data") or "未知错误"
                sys.stdout.write(f"\n[错误] {msg}\n")
                sys.stdout.flush()
            elif typ == "done":
                reply = str(evt.get("reply") or "")
                if printed_content:
                    joined = "".join(streamed)
                    if reply and reply.strip() != joined.strip():
                        if reply.startswith(joined):
                            # content 流只吐了最终回复的前缀，补齐剩余部分
                            sys.stdout.write(reply[len(joined):])
                        else:
                            sys.stdout.write("\n[最终回复]\n" + reply)
                    if not reply or not reply.endswith("\n"):
                        sys.stdout.write("\n")
                elif reply:
                    sys.stdout.write(reply)
                    if not reply.endswith("\n"):
                        sys.stdout.write("\n")
                sys.stdout.flush()
            elif typ == "usage" and verbose:
                data = str(evt.get("data") or "")
                if data:
                    sys.stdout.write(f"[统计] {data}\n")
                    sys.stdout.flush()
            elif typ == "tree" and verbose:
                data = str(evt.get("data") or "")
                if data:
                    sys.stdout.write(f"[任务树] {data}\n")
                    sys.stdout.flush()
    except KeyboardInterrupt:
        sys.stdout.write("\n[已退出]\n")
        sys.stdout.flush()
    except Exception as e:
        sys.stdout.write(f"\n[错误] {e}\n")
        sys.stdout.flush()
    finally:
        if prev_sigint is not None:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
            except Exception:
                pass


# ============================================================
# 会话与主循环
# ============================================================
def _print_help() -> None:
    print("命令：")
    print("  /new              新建会话")
    print("  /session <id>     切换到已有会话")
    print("  /help             显示本帮助")
    print("  /exit 或 /quit    退出")
    print("输入即纯文本；多模态请给出本机文件路径或 URL（例如 D:\\photos\\a.png），由 agent 自行读取。")


def _print_banner(session) -> None:
    print("Agent 命令行模式（独立运行 · 无 UI · 纯文本）")
    print(f"会话: {getattr(session, 'session_id', '')}")
    try:
        print(f"模型: {session.model}")
    except Exception:
        pass
    print("多模态: 不直接传入附件/图片数据；需要时请在文字中给出本机文件路径或 URL，由 agent 自行读取。")
    print("命令: /new 新会话  /session <id> 切换会话  /help 帮助  /exit 退出")


def _list_sessions(gateway) -> None:
    rows = gateway.list_sessions()
    if not rows:
        print("（暂无会话）")
        return
    for r in rows:
        sid = r.get("session_id", "")
        name = r.get("name", "")
        updated = r.get("updated_at") or ""
        print(f"{sid}  {name}  {updated}".rstrip())


def _open_session(gateway, session_id: Optional[str]):
    if session_id:
        session = gateway.get_session(session_id)
        if session is None:
            print(f"[提示] 会话 {session_id} 不存在，将新建该 ID 会话")
            session = gateway.get_or_create_session(session_id)
        return session
    return gateway.create_session()


def run_cli(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="main_agent.py",
        description="Agent 独立命令行交互（跳过 website，无 UI，纯文本；多模态改为给出文件路径由 agent 自行读取）",
    )
    parser.add_argument("--session", "-s", help="继续已有会话（会话 ID）；不传则新建会话")
    parser.add_argument("--list", action="store_true", help="列出已有会话后退出")
    parser.add_argument("--verbose", "-v", action="store_true", help="显示执行进度（thinking/tree/usage）")
    args = parser.parse_args(argv)

    # 延迟导入：--help / 参数错误时不必加载技能与网关
    from .api import config_guard
    from .api.core import LLMGateway

    # 启动期配置环境校验：与当前环境不匹配时禁止进入会话（退出码 2）
    guard_state = config_guard.get_state()
    if guard_state.blocked:
        print(config_guard.format_block_message(guard_state), flush=True)
        print(config_guard.format_report(guard_state), flush=True)
        return 2

    gateway = LLMGateway()
    try:
        if args.list:
            _list_sessions(gateway)
            return 0

        session = _open_session(gateway, args.session)
        _print_banner(session)
        while True:
            try:
                line = input("\n你> ").strip()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print("\n（已退出）")
                break
            if not line:
                continue
            if line in ("/exit", "/quit"):
                break
            if line == "/help":
                _print_help()
                continue
            if line == "/new":
                session = _open_session(gateway, None)
                print(f"[新会话] {session.session_id}")
                continue
            if line == "/session" or line.startswith("/session "):
                parts = line.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    print("用法: /session <会话ID>")
                    continue
                session = _open_session(gateway, parts[1].strip())
                _print_banner(session)
                continue
            hint = direct_media_hint(line)
            if hint:
                print(f"[提示] {hint}")
                continue
            run_turn(session, line, verbose=args.verbose)
    finally:
        try:
            gateway.shutdown()
        except Exception:
            pass
    return 0
