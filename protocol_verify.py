# -*- coding: utf-8 -*-
"""Fongleevis Agent 前端协议离线验证脚本（fongleevis-agent/1.0）。

零第三方依赖（仅 Python 标准库），不连接真实后端、不调用 LLM、不需要真实 API key、
不读写生产数据库。用途有两个：

1. 一键契约自检（默认）：在 127.0.0.1 临时启动协议参考实现，按 FRONTEND_PROTOCOL.md
   逐项验证 33 个 REST 端点、SSE 全部事件、严格响应信封、二进制例外、CORS 预检、
   独立域名跨域、Bearer 鉴权与错误路径，跑完自动关闭并输出 PASS/FAIL 统计。
2. 离线联调服务（--serve）：前台启动同一个参考实现，把第三方前端的 Base URL 指向
   http://127.0.0.1:<port> 即可离线开发/联调；Ctrl+C 退出。

可选锚定校验：若本机存在 fastapi/starlette，脚本会把典型原始响应喂给真实后端的
app.agent.api.protocol，确认参考实现与真实中间件的归一化结果一致。

用法：
    python protocol_verify.py
    python protocol_verify.py --serve [--port 5055] [--token demo-token]
    python protocol_verify.py --protocol-root ../website/fastapi_framework
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

PROTOCOL_VERSION = "fongleevis-agent/1.0"
ENVELOPE_KEYS = frozenset({"protocol", "success", "data", "error_detail", "request_id"})
STRUCTURED_SSE_TYPES = frozenset({"usage", "tree", "safe_verify", "queued_task", "queued_plan"})

# 协议 §3.2 的契约自检命令清单，也是前端输入 "/" 时指令提示的唯一权威来源。
# scope=protocol: 真实后端与离线验收服务均支持，必须出现在 "/" 提示中；
# scope=verify-service: 仅 protocol_verify.py --serve 支持，不得对普通用户展示为后端命令。
PROTOCOL_COMMANDS = [
    {
        "command": "/mock",
        "scope": "protocol",
        "summary": "单任务流契约自检：全场景压力回放，覆盖单任务流事件类型与 assistant_message 三种形态（树状拆解见 /mock-tree）",
        "prompt": "预览完整事件流（进度 / 中途产物 / 工具 / 用量 / 排队 / 终态）",
        "expect_events": ["thinking", "content", "tool_progress", "usage", "queued_plan", "final", "done"],
        "llm": False,
        "writes_memory": False,
    },
    {
        "command": "/mock-tree",
        "scope": "protocol",
        "summary": "任务树契约自检：回放深度 5、非对称分支的树状拆解序列与 2 条中途阶段产物",
        "prompt": "预览任务树拆解（深度 5 / 非对称分支）",
        "expect_events": ["thinking", "tree", "tool_progress", "done"],
        "llm": False,
        "writes_memory": False,
    },
    {
        "command": "__verify__",
        "scope": "verify-service",
        "summary": "触发 safe_verify 人在环往返，需回传 POST /agent/verify",
        "prompt": "",
        "expect_events": ["thinking", "safe_verify", "done"],
        "llm": False,
        "writes_memory": False,
    },
    {
        "command": "__stream_error__",
        "scope": "verify-service",
        "summary": "触发 SSE error 终态与 error_detail",
        "prompt": "",
        "expect_events": ["thinking", "error"],
        "llm": False,
        "writes_memory": False,
    },
]


def mock_full_events():
    """/mock 的单任务流完整回放：覆盖单任务流事件类型与 assistant_message 三种形态；不发射 tree（树由 /mock-tree 回放）。"""
    return [
        {"type": "thinking", "data": "开始离线回放"},
        {"type": "thinking", "data": "阶段性产物正文", "kind": "assistant_message",
         "message_id": "am_offline_1", "msg_kind": "deliverable", "status": "running",
         "task_id": 1, "created_at": 1767000012.0, "note": "其余部分仍在执行中", "attachments": []},
        {"type": "thinking", "data": "离线即时回复：单元测试已跑完，正在进入构建。",
         "kind": "assistant_message", "message_id": "am_offline_2", "msg_kind": "chitchat",
         "status": "done", "task_id": None, "created_at": 1767000028.0, "guidance_id": "g_offline_1"},
        {"type": "thinking", "data": "已排入消息队列，待当前任务结束后执行：补充产物体积对比",
         "kind": "assistant_message", "message_id": "am_offline_3", "msg_kind": "guidance_queued",
         "status": "done", "task_id": None, "created_at": 1767000031.0, "guidance_id": "g_offline_queue_1"},
        {"type": "content", "data": "离线"},
        {"type": "content", "data": "回复"},
        {"type": "tool_progress", "data": "", "tool": "shell", "tool_call_id": "tc_offline_1",
         "new_call": True, "cmd": "npm run build -- --mode production"},
        {"type": "tool_progress", "data": "✓ 168 modules transformed.\n", "tool": "shell",
         "tool_call_id": "tc_offline_1"},
        {"type": "usage", "data": {"total_tokens": 42, "total_time": 0.12, "call_count": 1}},
        {"type": "queued_plan", "data": {
            "selected_ids": ["q_1", "q_2"],
            "merged_instruction": "补充产物体积对比",
            "remaining": [],
            "reason": "合并 2 条排队指令为一次补充要求；无剩余排队项",
            "fallback": False,
        }},
        {"type": "final", "data": "离线回复"},
        {"type": "done", "success": True, "reply": "离线回复"},
    ]


def mock_tree_states():
    """/mock-tree 的树快照序列：深度 5、非对称分支（与真实后端 mock_stream.py 同构）。

    树形（括号内为 id）：1（叶）、2→5(叶)/6(叶)/7→9(叶)/10→11→13(叶)/14(叶)、12(叶)、
    3→8(叶)、4（叶），共 14 个节点。
    """
    lv1 = [
        {"id": 1, "description": "调研进度事件流与前端解析逻辑", "output_type": "中间"},
        {"id": 2, "description": "拆解并验证树节点详情弹窗", "output_type": "中间"},
        {"id": 3, "description": "验证长命令在左侧 THINKING 面板中的折叠与展开效果", "output_type": "中间"},
        {"id": 4, "description": "汇总结果并输出说明", "output_type": "交付"},
    ]
    lv2_under_2 = [
        {"id": 5, "description": "检查节点点击后详情弹窗的展示位置", "output_type": "中间"},
        {"id": 6, "description": "核对超长描述在节点卡片上的截断与省略", "output_type": "中间"},
        {"id": 7, "description": "验证详情弹窗内容可滚动查看全文", "output_type": "中间"},
    ]
    lv2_under_3 = [
        {"id": 8, "description": "折叠态下长参数省略与「展开」按钮点击回显", "output_type": "中间"},
    ]
    lv3_under_7 = [
        {"id": 9, "description": "构造超长描述与多层嵌套的测试数据", "output_type": "中间"},
        {"id": 10, "description": "验证深层层级链的回溯与高亮", "output_type": "中间"},
    ]
    lv4_under_10 = [
        {"id": 11, "description": "核对祖先链高亮在深层嵌套下的表现", "output_type": "中间"},
        {"id": 12, "description": "核对滚动区域高度与嵌套滚动条行为", "output_type": "中间"},
    ]
    lv5_under_11 = [
        {"id": 13, "description": "核对第 5 层缩进与父子连线是否越界", "output_type": "中间"},
        {"id": 14, "description": "核对最小缩放比例下 5 层节点的可读性", "output_type": "中间"},
    ]
    desc = {t["id"]: t["description"]
            for lv in (lv1, lv2_under_2, lv2_under_3, lv3_under_7, lv4_under_10, lv5_under_11)
            for t in lv}
    root_task = "演示：树状任务拆解（模拟，深度 5 / 非对称分支）"

    def snap(depth, cur, parent, tasks):
        return {
            "depth": depth,
            "cur_id": cur,
            "parent_id": parent,
            "cur_task": desc[cur],
            "parent_task": root_task if parent == 0 else desc[parent],
            "task_list": tasks,
            "task_list_id": [t["id"] for t in tasks],
            "subtasks_done": False,
            "plan_revision": 0,
            "msg_chunk": "",
        }

    return [
        snap(1, 1, 0, lv1), snap(1, 2, 0, lv1),
        snap(2, 5, 2, lv2_under_2), snap(2, 6, 2, lv2_under_2), snap(2, 7, 2, lv2_under_2),
        snap(3, 9, 7, lv3_under_7), snap(3, 10, 7, lv3_under_7),
        snap(4, 11, 10, lv4_under_10),
        snap(5, 13, 11, lv5_under_11), snap(5, 14, 11, lv5_under_11),
        snap(4, 12, 10, lv4_under_10),
        snap(1, 3, 0, lv1), snap(2, 8, 3, lv2_under_3),
        snap(1, 4, 0, lv1),
    ]

# 协议 §3 的全部 33 个端点，用于核对参考实现覆盖度
EXPECTED_ENDPOINTS = {
    ("GET", "/agent/sessions"),
    ("POST", "/agent/sessions"),
    ("GET", "/agent/sessions/{session_id}"),
    ("PUT", "/agent/sessions/{session_id}"),
    ("DELETE", "/agent/sessions/{session_id}"),
    ("GET", "/agent/sessions/by-name/{name}"),
    ("POST", "/agent/sessions/get-or-create"),
    ("GET", "/agent/sessions/{session_id}/memories"),
    ("DELETE", "/agent/sessions/{session_id}/memories/{memory_id}"),
    ("DELETE", "/agent/sessions/{session_id}/memories"),
    ("POST", "/agent/chat"),
    ("POST", "/agent/interrupt"),
    ("POST", "/agent/guide"),
    ("POST", "/agent/guide/cancel"),
    ("POST", "/agent/verify"),
    ("GET", "/agent/config"),
    ("PUT", "/agent/config"),
    ("POST", "/agent/config/reset"),
    ("POST", "/agent/config/reload"),
    ("GET", "/agent/config/default-model"),
    ("PUT", "/agent/config/default-model"),
    ("GET", "/agent/skills"),
    ("POST", "/agent/skills"),
    ("DELETE", "/agent/skills/{name}"),
    ("GET", "/agent/health"),
    ("POST", "/agent/memory/warmup"),
    ("GET", "/agent/memory/spaces"),
    ("GET", "/agent/memory/timeline"),
    ("POST", "/agent/memory/update"),
    ("POST", "/agent/memory/delete"),
    ("GET", "/agent/memory/attachment/{attachment_id}"),
    ("GET", "/agent/memory/db/export"),
    ("POST", "/agent/memory/db/import"),
}


def envelope(data=None, request_id=""):
    return {
        "protocol": PROTOCOL_VERSION,
        "success": True,
        "data": data,
        "error_detail": None,
        "request_id": request_id or uuid.uuid4().hex[:12],
    }


def error_envelope(status, message, request_id="", code=None):
    return {
        "protocol": PROTOCOL_VERSION,
        "success": False,
        "data": None,
        "error_detail": {
            "code": str(code or status),
            "message": message,
            "request_id": request_id or uuid.uuid4().hex[:12],
        },
        "request_id": request_id or uuid.uuid4().hex[:12],
    }


class ProtocolState:
    """纯内存状态，进程退出即消失。"""

    def __init__(self, token=""):
        self.token = token
        self.sessions = {}
        self.memories = {}       # session_id -> [ {id, summary, req_id} ]
        self.guidance = []       # {guidance_id, session_id, message}
        self.verifies = {}       # verify_id -> {status, is_safe, reason}
        self.skills = {
            "dynamic": [],
            "base": [{"name": "fileio", "readonly": True}],
            "mcp": [],
        }
        self.config = {
            "default_model": "demo-model",
            "temperature": 0.7,
            "multimodal": {"image": False},
        }
        self.attachments = {
            1: {"content": b"offline attachment bytes", "text": "离线附件正文", "state": "exact"}
        }
        self.db_bytes = b"SQLite format 3\0OFFLINE-DEMO-DB"
        self.warmup_count = 0

    def new_session(self, payload):
        sid = payload.get("session_id") or ("sess_" + uuid.uuid4().hex[:8])
        if sid in self.sessions:
            return self.sessions[sid]
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        session = {
            "session_id": sid,
            "name": payload.get("name") or sid,
            "description": payload.get("description") or "",
            "tags": payload.get("tags") or [],
            "work_dir": "./agentspace/" + sid,
            "created_at": now,
            "updated_at": now,
            "model": payload.get("model"),
            "temperature": payload.get("temperature"),
            "messages": [],
            "memory_count": 0,
        }
        self.sessions[sid] = session
        self.memories[sid] = []
        return session


class CaseEvaluator:
    """按 case 清单把实际请求证据映射到功能列表，并做必须/补充分级判定。"""

    def __init__(self, cases_path):
        with open(cases_path, encoding="utf-8") as f:
            data = json.load(f)
        self.cases = data.get("cases") or []
        self.hits = {c["id"]: [] for c in self.cases}
        self.sse_terminals = set()

    def catalog(self):
        return [{"id": c["id"], "name": c["name"], "tier": c["tier"],
                 "hint": c.get("hint", ""), "expect": c.get("expect", {})}
                for c in self.cases]

    def add_probe_streams(self, streams):
        for s in streams or []:
            if s.get("terminal") in ("done", "error"):
                self.sse_terminals.add(s.get("endpoint") or "")

    def feed(self, record):
        ep_key = "%s %s" % (record["method"], _template_path(record["path"]))
        body = re.sub(r"\s+", "", record.get("body_text") or "")
        for c in self.cases:
            exp = c.get("expect") or {}
            if ep_key not in (exp.get("any") or []):
                continue
            if exp.get("body_contains"):
                if not all(re.sub(r"\s+", "", s) in body for s in exp["body_contains"]):
                    continue
            if exp.get("sse_terminal"):
                if not (record.get("sse_completed") or self.sse_terminals):
                    continue
            evidence = ep_key + (" [SSE终态]" if exp.get("sse_terminal") else "")
            if evidence not in self.hits[c["id"]]:
                self.hits[c["id"]].append(evidence)

    def verdict(self):
        req = [c for c in self.cases if c["tier"] == "required"]
        opt = [c for c in self.cases if c["tier"] == "optional"]
        req_ok = [c for c in req if self.hits[c["id"]]]
        opt_ok = [c for c in opt if self.hits[c["id"]]]
        req_missing = [c for c in req if not self.hits[c["id"]]]
        opt_missing = [c for c in opt if not self.hits[c["id"]]]
        if req_missing:
            conclusion = "FAIL（缺少必须功能，前端不可用）"
        elif opt_missing:
            conclusion = "PASS WITH WARNINGS（可用，但缺少补充功能）"
        else:
            conclusion = "PASS（全部功能已对接）"
        lines = [
            "=== 插拔前端能力验收结论 ===",
            "结论: " + conclusion,
            "必须功能: %d/%d | 补充功能: %d/%d" % (
                len(req_ok), len(req), len(opt_ok), len(opt)),
            "已实现功能:",
        ]
        for c in req_ok + opt_ok:
            lines.append("  [%s] %s %s  <- %s" % (
                "必须" if c["tier"] == "required" else "补充",
                c["id"], c["name"], ", ".join(self.hits[c["id"]][:2])))
        lines.append("未提供的必须功能（判 FAIL）:")
        lines.extend("  - %s %s：%s" % (c["id"], c["name"], c.get("hint", "")) for c in req_missing)
        if not req_missing:
            lines.append("  无")
        lines.append("未提供的补充功能（仅警告）:")
        lines.extend("  - %s %s：%s" % (c["id"], c["name"], c.get("hint", "")) for c in opt_missing)
        if not opt_missing:
            lines.append("  无")
        return conclusion, lines


class AuditStore:
    """--serve 模式下记录第三方前端的实际请求、探针上报与能力验收结论。"""

    def __init__(self, evaluator=None):
        self.requests = []       # {method, path, status, violations, body_text, sse_completed}
        self.probe_reports = []  # 前端 protocol_probe.js 上报的解析层报告
        self.evaluator = evaluator

    def feed(self, record):
        self.requests.append(record)
        if self.evaluator is not None:
            self.evaluator.feed(record)

    def add_probe_streams(self, streams):
        if self.evaluator is not None:
            self.evaluator.add_probe_streams(streams)

    def summary(self):
        if self.evaluator is not None:
            # 探针可能晚于请求上报，重放历史请求做幂等补判
            for r in self.requests:
                self.evaluator.feed(r)
        normalized = set()
        for r in self.requests:
            normalized.add((r["method"], _template_path(r["path"])))
        missing = sorted(EXPECTED_ENDPOINTS - normalized)
        violations = [(r["method"], r["path"], v)
                      for r in self.requests for v in r["violations"]]
        probe_violations = [v for rep in self.probe_reports for v in rep.get("violations", [])]
        sse = [s for rep in self.probe_reports for s in rep.get("sse_streams", [])]
        lines = []
        if self.evaluator is not None:
            _, verdict_lines = self.evaluator.verdict()
            lines.extend(verdict_lines)
            lines.append("")
        lines.append("=== 协议面明细 ===")
        lines.append("请求数: %d | 覆盖端点: %d/%d" % (len(self.requests),
                                                  len(EXPECTED_ENDPOINTS) - len(missing),
                                                  len(EXPECTED_ENDPOINTS)))
        if missing:
            lines.append("未覆盖端点 (%d):" % len(missing))
            lines.extend("  - %s %s" % x for x in missing)
        else:
            lines.append("未覆盖端点: 无")
        lines.append("服务端请求违规: %d" % len(violations))
        lines.extend("  - %s %s: %s" % x for x in violations)
        lines.append("前端探针上报: %d 份 | 解析层违规: %d | SSE 流: %d（终态 %d）" % (
            len(self.probe_reports), len(probe_violations), len(sse),
            sum(1 for s in sse if s.get("terminal") in ("done", "error"))))
        lines.extend("  - [%s] %s: %s" % (v.get("category"), v.get("endpoint"), v.get("detail"))
                     for v in probe_violations)
        return "\n".join(lines)


def _template_path(path):
    if path == "/agent/sessions/get-or-create":
        return path
    p = re.sub(r"/agent/sessions/by-name/[^/]+$", "/agent/sessions/by-name/{name}", path)
    p = re.sub(r"/agent/sessions/[^/]+/memories/[^/]+$",
               "/agent/sessions/{session_id}/memories/{memory_id}", p)
    p = re.sub(r"/agent/sessions/[^/]+/memories$", "/agent/sessions/{session_id}/memories", p)
    p = re.sub(r"/agent/sessions/[^/]+$", "/agent/sessions/{session_id}", p)
    p = re.sub(r"/agent/skills/[^/]+$", "/agent/skills/{name}", p)
    p = re.sub(r"/agent/memory/attachment/\d+$", "/agent/memory/attachment/{attachment_id}", p)
    return p


class ProtocolHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: ProtocolState = None
    hit_log: list = None
    audit: AuditStore = None

    def log_message(self, fmt, *args):
        pass  # 自检期间不刷屏；--serve 下也保持安静

    # ---------- 基础工具 ----------
    def _rid(self):
        return uuid.uuid4().hex[:12]

    def _send(self, status, body, content_type="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, (dict, list)):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Protocol-Version", PROTOCOL_VERSION)
        self.send_header("X-Request-Id", self._rid())
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Request-Id")
        self.send_header("Access-Control-Expose-Headers", "X-Request-Id")
        self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(raw)
        self._last_status = status

    def _ok(self, data, status=200, extra_headers=None):
        self._send(status, envelope(data), extra_headers=extra_headers)

    def _err(self, status, message, code=None):
        self._send(status, error_envelope(status, message, code=code))

    def _body(self):
        cached = getattr(self, "_replay_body", None)
        if cached is not None:
            return cached
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _json_body(self):
        raw = self._body()
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {"_raw": obj}
        except (ValueError, UnicodeDecodeError):
            raise ValueError("请求体不是合法 UTF-8 JSON")

    def _check_auth(self, path):
        token = self.state.token
        if not token or path == "/agent/health":
            return True
        return self.headers.get("Authorization") == "Bearer " + token

    # ---------- SSE ----------
    def _sse(self, events, request_id):
        # 只发送纯 SSE 帧，不自动加 Content-Length（HTTP/1.1 结束靠 close_connection）
        self.send_response(200)
        self._last_status = 200
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Protocol-Version", PROTOCOL_VERSION)
        self.send_header("X-Request-Id", request_id)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Request-Id")
        self.send_header("Access-Control-Expose-Headers", "X-Request-Id")
        self.send_header("Vary", "Origin")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        last_type = None
        completed = False
        try:
            for event in events:
                frame = dict(event)
                frame.setdefault("protocol", PROTOCOL_VERSION)
                frame.setdefault("request_id", request_id)
                frame.setdefault("percent", None)
                last_type = frame.get("type")
                self.wfile.write(("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            completed = last_type in ("done", "error")
        except (BrokenPipeError, ConnectionResetError, OSError):
            completed = False  # 前端在终态前断开连接
        self._sse_completed = completed
        try:
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _chat_events(self, message, rid):
        # 特殊命令用于触发边界分支，均为纯离线硬编码回放
        if message == "__stream_error__":
            return [{"type": "thinking", "data": "即将触发流中错误"},
                    {"type": "error", "error": "离线模拟的流中失败",
                     "error_detail": {"code": "SSE_ERROR", "message": "离线模拟的流中失败", "request_id": rid}}]
        if message == "__verify__":
            vid = "verify_" + uuid.uuid4().hex[:8]
            payload = {
                "verify_id": vid, "timeout": 600, "kind": "approval", "severity": "warning",
                "title": "安全审查", "subtitle": "高风险操作等待你的确认",
                "reason": "离线验证 HITL 往返", "blocks": [{"type": "text", "text": "echo offline"}],
                "details": [{"label": "工具", "value": "shell", "code": True}],
                "actions": [],
            }
            self.state.verifies[vid] = {"status": "pending"}
            return [
                {"type": "thinking", "data": "准备执行受控操作"},
                {"type": "safe_verify", "data": payload},
                {"type": "done", "success": True, "reply": "离线确认流程完成"},
            ]
        if message == "/":
            # "/" 标准行为是前端本地提示；服务侧兜底返回可支持指令清单，避免当成普通业务消息
            tips = "\n".join(
                "- %s：%s" % (c["command"], c["prompt"])
                for c in PROTOCOL_COMMANDS if c["scope"] == "protocol"
            )
            return [{"type": "done", "success": True,
                     "reply": "可支持的指令：\n" + tips}]
        if message == "/mock":
            return mock_full_events()
        if message == "/mock-tree":
            events = [{"type": "thinking", "data": "拆解任务树（深度 5 / 非对称分支）"}]
            for st in mock_tree_states():
                events.append({"type": "tree", "data": st})
                if st.get("cur_id") == 1:
                    events.append({
                        "type": "thinking", "data": "阶段产物 · 进度事件流盘点（临时展示）",
                        "percent": None, "kind": "assistant_message",
                        "message_id": "am_tree_offline_1", "msg_kind": "deliverable",
                        "status": "running", "task_id": 1,
                        "created_at": 1767000112.0, "attachments": [],
                        "note": "其余部分仍在执行中",
                    })
            events.append({"type": "tool_progress", "data": "reading...", "tool": "fileio", "new_call": True})
            events.append({"type": "done", "success": True,
                           "reply": "任务树回放完成（深度 5、非对称分支，共 14 节点）"})
            return events
        return mock_full_events()

    # ---------- 路由分发 ----------
    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.send_header("X-Protocol-Version", PROTOCOL_VERSION)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Request-Id")
        self.send_header("Access-Control-Expose-Headers", "X-Request-Id")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def _request_violations(self, method, path, qs):
        """从服务端视角检查第三方前端请求是否符合协议约定。"""
        bad = []
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if method in ("POST", "PUT", "PATCH") and path != "/agent/memory/db/import":
            if ctype != "application/json":
                bad.append("缺少 Content-Type: application/json（实际: %s）" % (ctype or "空"))
        rid = self.headers.get("X-Request-Id")
        if rid and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid):
            bad.append("X-Request-Id 格式不合法")
        if method in ("POST", "PUT", "PATCH") and path != "/agent/memory/db/import":
            self._replay_body = self._body()  # _route 内 _body() 需重复读取
        return bad

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if self.hit_log is not None:
            self.hit_log.append((method, path))

        if not path.startswith("/agent/"):
            self._err(404, "Not Found")
            return

        violations = self._request_violations(method, path, qs)
        self._last_status = 200

        if not self._check_auth(path):
            violations.append("Bearer token 缺失或错误")
            self._err(401, "Unauthorized")
        else:
            try:
                self._route(method, path, qs)
            except ValueError as exc:
                violations.append("请求体或参数错误: " + str(exc))
                self._err(400, str(exc))
            except Exception as exc:  # noqa: BLE001
                violations.append("服务端异常: " + str(exc))
                self._err(500, "Offline server error: " + str(exc))

        if self.audit is not None:
            raw_body = getattr(self, "_replay_body", None) or b""
            self.audit.feed({
                "method": method, "path": path,
                "status": getattr(self, "_last_status", 200), "violations": violations,
                "body_text": raw_body.decode("utf-8", errors="replace"),
                "sse_completed": bool(getattr(self, "_sse_completed", False)),
            })

    def _route(self, method, path, qs):
        st = self.state
        # /agent/memory/db/import 请求体为原始 SQLite 字节流，不做 JSON 解析
        if method in ("POST", "PUT", "PATCH") and path != "/agent/memory/db/import":
            body = self._json_body()
        else:
            body = {}

        # 3.6 健康检查
        if method == "GET" and path == "/agent/health":
            self._ok({"status": "healthy", "gateway": "LLMGateway", "total_requests": 1,
                      "config_ok": True, "config_guard": None})
            return

        # 3.1 会话与会话记忆
        if path == "/agent/sessions":
            if method == "GET":
                self._ok([{"session_id": s["session_id"], "name": s["name"],
                           "exists": True, "in_memory": True} for s in st.sessions.values()])
                return
            if method == "POST":
                if body.get("session_id") and body["session_id"] in st.sessions:
                    self._err(400, "session_id 已存在")
                    return
                self._ok(st.new_session(body))
                return
        if method == "GET" and path == "/agent/sessions/by-name/{name}" or (
            method == "GET" and path.startswith("/agent/sessions/by-name/")
        ):
            name = path.split("/agent/sessions/by-name/", 1)[1]
            for s in st.sessions.values():
                if s["name"] == name:
                    self._ok(s)
                    return
            self._err(404, "会话不存在")
            return
        if method == "POST" and path == "/agent/sessions/get-or-create":
            sid = body.get("session_id")
            if not sid:
                self._err(400, "session_id 必填")
                return
            self._ok(st.new_session(body))
            return
        m = re.fullmatch(r"/agent/sessions/([^/]+)/memories/([^/]+)", path)
        if method == "DELETE" and m:
            sid, mem_id = m.group(1), m.group(2)
            if sid not in st.sessions:
                self._err(404, "会话不存在")
                return
            items = st.memories.get(sid, [])
            target = [x for x in items if x["id"] == mem_id]
            if not target:
                self._err(404, "记忆不存在")
                return
            req_id = target[0]["req_id"]
            paired = [x for x in items if x["req_id"] == req_id]
            st.memories[sid] = [x for x in items if x["req_id"] != req_id]
            st.sessions[sid]["memory_count"] = len(st.memories[sid])
            self._ok({"deleted_message_ids": ["msg_" + req_id, "msg_" + req_id + "_r"],
                      "deleted_events": ["evt_" + req_id],
                      "deleted_memories": [x["id"] for x in paired]})
            return
        m = re.fullmatch(r"/agent/sessions/([^/]+)/memories", path)
        if m:
            sid = m.group(1)
            if sid not in st.sessions:
                self._err(404, "会话不存在")
                return
            if method == "GET":
                self._ok({"session_id": sid, "total": len(st.memories[sid]),
                          "memories": [{"id": x["id"], "summary": x["summary"]} for x in st.memories[sid]]})
                return
            if method == "DELETE":
                count = len(st.memories[sid])
                st.memories[sid] = []
                st.sessions[sid]["memory_count"] = 0
                self._ok({"deleted_count": count})
                return
        m = re.fullmatch(r"/agent/sessions/([^/]+)", path)
        if m:
            sid = m.group(1)
            if sid not in st.sessions:
                self._err(404, "会话不存在")
                return
            s = st.sessions[sid]
            if method == "GET":
                detail = dict(s)
                detail["messages"] = [{"role": "user", "content": "离线消息"}]
                self._ok(detail)
                return
            if method == "PUT":
                for k in ("name", "description", "tags"):
                    if k in body:
                        s[k] = body[k]
                s["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self._ok(s)
                return
            if method == "DELETE":
                st.sessions.pop(sid, None)
                st.memories.pop(sid, None)
                self._ok({"deleted": True, "session_id": sid})
                return

        # 3.2 聊天
        if method == "POST" and path == "/agent/chat":
            if "message" not in body or not body.get("session_id"):
                self._err(400, "message 与 session_id 必填")
                return
            if body["session_id"] not in st.sessions:
                self._err(404, "会话不存在")
                return
            message = body["message"]
            text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
            rid = uuid.uuid4().hex[:12]
            self._sse(self._chat_events(text, rid), rid)
            return

        # 3.3 中途控制与人在环
        if method == "POST" and path == "/agent/interrupt":
            if not body.get("session_id") or body["session_id"] not in st.sessions:
                self._err(404, "无活动任务")
                return
            self._ok({"interrupted": True, "session_id": body["session_id"], "reason": body.get("reason")})
            return
        if method == "POST" and path == "/agent/guide":
            if not body.get("session_id") or not body.get("message"):
                self._err(400, "session_id 与 message 必填")
                return
            gid = "guide_" + uuid.uuid4().hex[:8]
            st.guidance.append({"guidance_id": gid, "session_id": body["session_id"], "message": body["message"]})
            self._ok({"guidance_id": gid, "guidance_ids": [gid]})
            return
        if method == "POST" and path == "/agent/guide/cancel":
            ids = body.get("guidance_ids") or []
            before = len(st.guidance)
            st.guidance = [g for g in st.guidance if g["guidance_id"] not in ids]
            removed = before - len(st.guidance)
            self._ok({"canceled": removed > 0, "removed_ids": ids[:removed],
                      "message_deleted": bool(body.get("message_id")) and removed > 0})
            return
        if method == "POST" and path == "/agent/verify":
            vid = body.get("verify_id")
            if vid not in st.verifies:
                self._err(400, "verify_id 无效或已过期")
                return
            st.verifies[vid] = {"status": "done", "is_safe": bool(body.get("is_safe")),
                                "reason": body.get("reason")}
            self._ok({"accepted": True, "verify_id": vid})
            return

        # 3.4 配置管理
        if path == "/agent/config":
            if method == "GET":
                if qs.get("full") == "true":
                    self._ok(st.config)
                else:
                    p = qs.get("path")
                    val = st.config.get(p) if p else st.config
                    self._ok({"value": val, "path": p})
                return
            if method == "PUT":
                updates = body.get("updates") if "updates" in body else body
                if not isinstance(updates, dict):
                    self._err(400, "updates 必须是对象")
                    return
                updated, failed = [], []
                for k, v in updates.items():
                    if k in st.config:
                        st.config[k] = v
                        updated.append(k)
                    else:
                        failed.append(k)
                self._ok({"updated_fields": updated, "failed_fields": failed, "config_guard": None})
                return
        if method == "POST" and path == "/agent/config/reset":
            st.config = {"default_model": "demo-model", "temperature": 0.7, "multimodal": {"image": False}}
            self._ok({"reset": True})
            return
        if method == "POST" and path == "/agent/config/reload":
            self._ok({"reloaded": True, "config_path": body.get("config_path")})
            return
        if path == "/agent/config/default-model":
            if method == "GET":
                self._ok({"default_model": st.config["default_model"]})
                return
            if method == "PUT":
                if not body.get("model"):
                    self._err(400, "model 必填")
                    return
                st.config["default_model"] = body["model"]
                self._ok({"default_model": body["model"]})
                return

        # 3.5 动态技能
        if path == "/agent/skills":
            if method == "GET":
                self._ok(st.skills)
                return
            if method == "POST":
                name = body.get("name")
                if not name:
                    self._err(400, "name 必填")
                    return
                if not any(x["name"] == name for x in st.skills["dynamic"]):
                    st.skills["dynamic"].append({"name": name, "path": body.get("path"), "enabled": True})
                self._ok({"loaded": True, "name": name})
                return
        m = re.fullmatch(r"/agent/skills/([^/]+)", path)
        if method == "DELETE" and m:
            name = m.group(1)
            before = len(st.skills["dynamic"])
            st.skills["dynamic"] = [x for x in st.skills["dynamic"] if x["name"] != name]
            if len(st.skills["dynamic"]) == before:
                self._err(404, "动态技能不存在")
                return
            self._ok({"unloaded": True, "name": name})
            return

        # 3.7 记忆可视化与管理
        if method == "POST" and path == "/agent/memory/warmup":
            st.warmup_count += 1
            self._ok({"warmed": True, "count": st.warmup_count})
            return
        if method == "GET" and path == "/agent/memory/spaces":
            spaces = []
            for sid_key, items in st.memories.items():
                sess = st.sessions.get(sid_key, {})
                spaces.append({
                    "space_id": sid_key,
                    "space_name": sess.get("name") or ("会话_" + str(sid_key)[:8]),
                    "event_count": 0,
                    "memory_count": len(items),
                    "message_count": 0,
                    "experience_count": 0,
                })
            spaces.append({
                "space_id": "__global_experience__",
                "space_name": "全局经验",
                "event_count": 0,
                "memory_count": 0,
                "message_count": 0,
                "experience_count": 0,
                "is_global_experience": True,
            })
            self._ok({"success": True, "total": len(spaces), "spaces": spaces})
            return
        if method == "GET" and path == "/agent/memory/timeline":
            sid = qs.get("space_id")
            if not sid:
                self._err(400, "space_id 必填")
                return
            if sid not in st.sessions:
                self._err(404, "记忆空间不存在")
                return
            try:
                offset = max(0, int(qs.get("offset") or 0))
                limit = min(max(1, int(qs.get("limit") or 200)), 1000)
            except ValueError:
                self._err(400, "offset/limit 非法")
                return
            items = st.memories.get(sid, [])
            page = items[offset:offset + limit]
            nodes = []
            for idx, x in enumerate(page, start=offset + 1):
                nodes.append({
                    "kind": "event",
                    "event_id": int(x["id"]) if str(x["id"]).isdigit() else idx,
                    "timestamp": 0.0,
                    "task_id": None,
                    "content": x.get("summary", ""),
                    "memories": [],
                    "attachments": [],
                })
            self._ok({
                "success": True,
                "space_id": sid,
                "total_events": len(items),
                "offset": offset,
                "limit": limit,
                "nodes": nodes,
                "experiences": [],
                "links": [],
            })
            return
        if method == "POST" and path == "/agent/memory/update":
            sid, kind, item_id = body.get("space_id"), body.get("kind"), body.get("id")
            if sid not in st.sessions or kind not in ("memory", "event", "experience") or not item_id:
                self._err(400, "space_id / kind / id 不合法")
                return
            if kind == "memory":
                for x in st.memories.get(sid, []):
                    if x["id"] == item_id:
                        x["summary"] = body.get("content", x["summary"])
            self._ok({"success": True, "kind": kind, "id": item_id})
            return
        if method == "POST" and path == "/agent/memory/delete":
            sid = body.get("space_id")
            if sid not in st.sessions:
                self._err(404, "记忆空间不存在")
                return
            mem_ids = set(body.get("memory_ids") or [])
            before = len(st.memories[sid])
            st.memories[sid] = [x for x in st.memories[sid] if x["id"] not in mem_ids]
            self._ok({"success": True, "deleted": {
                "memories": before - len(st.memories[sid]),
                "events": 0,
                "experiences": 0,
                "links": 0,
            }})
            return
        m = re.fullmatch(r"/agent/memory/attachment/(\d+)", path)
        if method == "GET" and m:
            item = st.attachments.get(int(m.group(1)))
            if not item:
                self._err(404, "附件不存在")
                return
            mode = qs.get("mode", "file")
            if mode == "text":
                self._send(200, item["text"], "text/plain; charset=utf-8",
                           {"X-Attachment-State": item["state"], "X-Attachment-Mode": "text"})
            else:
                self._send(200, item["content"], "application/octet-stream",
                           {"X-Attachment-State": item["state"], "X-Attachment-Mode": "file",
                            "Content-Disposition": "attachment; filename=offline.bin"})
            return
        if method == "GET" and path == "/agent/memory/db/export":
            # 二进制例外：不经 JSON 信封，只带 X-Protocol-Version 与下载头
            self._send(200, st.db_bytes, "application/octet-stream",
                       {"Content-Disposition": 'attachment; filename="ai_memory_offline.db"'})
            return
        if method == "POST" and path == "/agent/memory/db/import":
            raw = self._body()
            if not raw:
                self._err(400, "上传内容为空")
                return
            if len(raw) > 256 * 1024 * 1024:
                self._err(413, "文件过大")
                return
            st.db_bytes = raw
            self._ok({"replaced": True, "bytes": len(raw)})
            return

        self._err(404, "端点不存在")

    def do_GET(self):
        debug_path = unquote(urlparse(self.path).path)
        if debug_path == "/__protocol_commands":
            self._send(200, {
                "protocol": PROTOCOL_VERSION,
                "slash_prompt_scope": "protocol",
                "commands": PROTOCOL_COMMANDS,
            })
            return
        if debug_path == "/__protocol_audit" and self.audit is not None:
            self._send(200, self.audit.summary().encode("utf-8"), "text/plain; charset=utf-8")
            return
        if debug_path == "/__protocol_cases" and self.audit is not None and self.audit.evaluator:
            self._send(200, self.audit.evaluator.catalog())
            return
        self._dispatch("GET")

    def do_POST(self):
        if unquote(urlparse(self.path).path) == "/__protocol_probe" and self.audit is not None:
            try:
                report = json.loads(self._body().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._err(400, "无效的探针报告 JSON")
                return
            self.audit.probe_reports.append(report)
            self.audit.add_probe_streams(report.get("sse_streams"))
            self._ok({"accepted": True, "reports": len(self.audit.probe_reports)})
            return
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")


class ContractChecker:
    """按 FRONTEND_PROTOCOL.md 逐项断言，纯标准库 HTTP 客户端。"""

    def __init__(self, base_url, token="", state=None, hit_log=None, protocol_root=""):
        self.base = base_url.rstrip("/")
        self.token = token
        self.state = state
        self.hit_log = hit_log
        self.protocol_root = protocol_root
        self.passed = 0
        self.failed = 0
        self.skipped = 0

    def _request(self, method, path, payload=None, headers=None, raw=None):
        hdrs = {"Origin": "https://third-party-frontend.example"}
        if self.token:
            hdrs["Authorization"] = "Bearer " + self.token
        if headers:
            hdrs.update(headers)
        data = None
        if raw is not None:
            data = raw
            hdrs.setdefault("Content-Type", "application/octet-stream")
        elif payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = Request(self.base + quote(path, safe="/?=&%+:,.-_~"),
                      data=data, headers=hdrs, method=method)
        try:
            with urlopen(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def check(self, name, cond, detail=""):
        if cond:
            self.passed += 1
            print("[PASS] " + name)
        else:
            self.failed += 1
            print("[FAIL] " + name + ((" -> " + detail) if detail else ""))

    @staticmethod
    def _envelope_ok(status, headers, raw, expect_status=200):
        if status != expect_status:
            return False, "status=" + str(status), None
        if headers.get("X-Protocol-Version") != PROTOCOL_VERSION:
            return False, "missing X-Protocol-Version", None
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            return False, "invalid json: " + str(exc), None
        if not isinstance(body, dict) or set(body) != ENVELOPE_KEYS:
            return False, "envelope keys=" + str(sorted(body) if isinstance(body, dict) else type(body)), None
        return True, "", body

    def json_call(self, name, method, path, payload=None, expect_status=200, raw_body=None):
        status, headers, raw = self._request(method, path, payload=payload, raw=raw_body)
        ok, why, body = self._envelope_ok(status, headers, raw, expect_status)
        self.check(name, ok and body["protocol"] == PROTOCOL_VERSION
                   and body["request_id"], why)
        return body if ok else {"data": {}, "error_detail": {"code": "", "message": why, "request_id": ""}}

    def run_all(self):
        print("=== Fongleevis Agent 协议离线自检 (" + PROTOCOL_VERSION + ") ===")
        print("目标: " + self.base + (" | Bearer 鉴权已开启" if self.token else " | 开放模式"))
        print("")

        # ---- 1. 跨域预检与响应头 ----
        st, hd, _ = self._request("OPTIONS", "/agent/chat")
        self.check("OPTIONS 跨域预检 200 + 任意独立 Origin 回显",
                   st == 200 and hd.get("Access-Control-Allow-Origin") == "https://third-party-frontend.example"
                   and "Authorization" in (hd.get("Access-Control-Allow-Headers") or ""),
                   "status=" + str(st) + " headers=" + str(hd))

        # ---- 2. 健康检查（免鉴权）----
        saved = self.token
        self.token = ""
        st, hd, raw = self._request("GET", "/agent/health")
        ok, why, body = self._envelope_ok(st, hd, raw)
        self.check("GET /agent/health 免鉴权 + 严格信封", ok and body["data"]["status"] == "healthy", why)
        self.token = saved

        # ---- 3. 会话与会话记忆（10 端点）----
        self.json_call("GET /agent/sessions", "GET", "/agent/sessions")
        sess = self.json_call("POST /agent/sessions", "POST", "/agent/sessions",
                              {"name": "离线验证会话"})["data"]
        sid = sess["session_id"]
        self.json_call("GET /agent/sessions/{session_id}", "GET", "/agent/sessions/" + sid)
        self.json_call("GET /agent/sessions/by-name/{name}", "GET", "/agent/sessions/by-name/离线验证会话")
        self.json_call("POST /agent/sessions/get-or-create", "POST", "/agent/sessions/get-or-create",
                       {"session_id": "sess_fixed_offline"})
        upd = self.json_call("PUT /agent/sessions/{session_id}", "PUT", "/agent/sessions/" + sid,
                             {"name": "改名后的会话", "tags": ["offline"]})["data"]
        self.check("PUT 会话元数据生效", upd.get("name") == "改名后的会话", str(upd))

        # 造两条记忆，验证最小成对区间原子删除
        if self.state is not None:
            self.state.memories[sid] = [
                {"id": "m1", "summary": "第一轮记忆", "req_id": "reqA"},
                {"id": "m2", "summary": "第二轮记忆", "req_id": "reqB"},
            ]
            self.state.sessions[sid]["memory_count"] = 2
        mem = self.json_call("GET /agent/sessions/{session_id}/memories", "GET",
                             "/agent/sessions/" + sid + "/memories")["data"]
        self.check("GET 会话记忆列表", mem.get("total") == 2, str(mem))
        dm = self.json_call("DELETE /agent/sessions/{session_id}/memories/{memory_id}", "DELETE",
                            "/agent/sessions/" + sid + "/memories/m1")["data"]
        self.check("DELETE 单条记忆按 req_id 成对原子删除",
                   "m1" in (dm.get("deleted_memories") or []) and len(dm.get("deleted_message_ids") or []) == 2,
                   str(dm))
        dc = self.json_call("DELETE /agent/sessions/{session_id}/memories", "DELETE",
                            "/agent/sessions/" + sid + "/memories")["data"]
        self.check("DELETE 清空会话记忆返回 deleted_count", dc.get("deleted_count") == 1, str(dc))
        self.json_call("POST /agent/sessions 临时删除目标", "POST", "/agent/sessions",
                       {"session_id": "sess_del_offline"})
        self.json_call("DELETE /agent/sessions/{session_id}", "DELETE",
                       "/agent/sessions/sess_del_offline")

        # ---- 4. 聊天与 SSE（1 端点，全事件）----
        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "离线你好"})
        self.check("POST /agent/chat SSE 200 + text/event-stream + X-Protocol-Version",
                   st == 200 and "text/event-stream" in (hd.get("Content-Type") or "")
                   and hd.get("X-Protocol-Version") == PROTOCOL_VERSION, "status=" + str(st))
        events = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines()
                  if line.startswith("data: ") and line[6:].strip() != "[DONE]"]
        by_type = {}
        for ev in events:
            by_type.setdefault(ev.get("type"), []).append(ev)
        self.check("SSE 回放事件类型覆盖 (thinking/content/usage/done/final/tool_progress/queued_plan)",
                   all(k in by_type for k in ("thinking", "content", "usage", "done",
                                              "final", "tool_progress", "queued_plan")),
                   str(sorted(by_type)))
        self.check("SSE 全部帧带 protocol 与同源 request_id",
                   all(e.get("protocol") == PROTOCOL_VERSION and e.get("request_id")
                       for e in events) and len({e.get("request_id") for e in events}) == 1)
        self.check("SSE 结构化事件 data 恒为对象 (usage/queued_plan)",
                   all(isinstance(by_type[t][0].get("data"), dict)
                       for t in ("usage", "queued_plan")))
        self.check("SSE 文本事件 data 恒为字符串 (thinking/content/final/tool_progress)",
                   all(isinstance(by_type[t][0].get("data"), str)
                       for t in ("thinking", "content", "final", "tool_progress")))
        self.check("SSE thinking.kind=assistant_message 中途插话字段完整",
                   any(e.get("kind") == "assistant_message" and e.get("message_id")
                       for e in by_type.get("thinking", [])))
        self.check("SSE done.reply 为字符串终态", isinstance(by_type["done"][0].get("reply"), str))
        self.check("SSE : keepalive 注释行存在", ": keepalive" in raw.decode("utf-8"))

        st, hd, raw = self._request("GET", "/__protocol_commands")
        cmds = json.loads(raw.decode("utf-8")) if st == 200 else {}
        proto_cmds = [c["command"] for c in cmds.get("commands", []) if c.get("scope") == "protocol"]
        self.check("指令清单提供 \"/\" 提示标准且含 /mock、/mock-tree",
                   st == 200 and cmds.get("slash_prompt_scope") == "protocol"
                   and "/mock" in proto_cmds and "/mock-tree" in proto_cmds)

        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "/"})
        slash_events = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines()
                        if line.startswith("data: ")]
        slash_reply = slash_events[-1].get("reply", "") if slash_events else ""
        self.check("\"/\" 兜底回传可支持指令提示",
                   st == 200 and slash_events[-1].get("type") == "done"
                   and "/mock" in slash_reply and "/mock-tree" in slash_reply)

        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "/mock"})
        mock_events = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines()
                       if line.startswith("data: ")]
        self.check("内置 /mock 回放覆盖单任务流事件类型（不含 tree，树由 /mock-tree 回放）",
                   st == 200 and {"thinking", "content", "tool_progress", "usage",
                                  "queued_plan", "final", "done"}.issubset(
                                      {e.get("type") for e in mock_events})
                   and not any(e.get("type") == "tree" for e in mock_events))

        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "/mock-tree"})
        tree_events = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines()
                       if line.startswith("data: ")]
        tree_states = [e.get("data") or {} for e in tree_events if e.get("type") == "tree"]
        tree_depths = sorted({int(s.get("depth") or 0) for s in tree_states})
        self.check("内置 /mock-tree 契约命令回放且树深达 5 层",
                   st == 200 and any(e.get("type") == "tree" for e in tree_events)
                   and max(tree_depths or [0]) >= 5, "depths=" + str(tree_depths))
        widths_by_parent = {}
        tree_task_ids = set()
        for s in tree_states:
            widths_by_parent[str(s.get("parent_id"))] = len(s.get("task_list") or [])
            for t in (s.get("task_list") or []):
                tree_task_ids.add(t.get("id"))
        self.check("/mock-tree 为非对称分支且父子挂接有效",
                   len({v for k, v in widths_by_parent.items() if k != "0"}) > 1
                   and all(str(s.get("parent_id")) == "0" or s.get("parent_id") in tree_task_ids
                           for s in tree_states), "widths=" + str(widths_by_parent))

        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "__stream_error__"})
        err_events = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines()
                      if line.startswith("data: ")]
        last = err_events[-1] if err_events else {}
        self.check("SSE 流中错误终态带 type=error + error_detail",
                   st == 200 and last.get("type") == "error"
                   and isinstance(last.get("error_detail"), dict)
                   and last["error_detail"].get("code") == "SSE_ERROR", str(last))

        # 协议不提供流式/非流式开关：/agent/chat 恒返回 SSE，正式回复由 done.reply 完整给出
        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "离线", "stream": False})
        self.check("/agent/chat 忽略遗留 stream=false，仍恒返回 SSE",
                   st == 200 and "text/event-stream" in (hd.get("Content-Type") or ""),
                   "status=" + str(st) + " ctype=" + (hd.get("Content-Type") or ""))

        # ---- 5. 中途控制与人在环（4 端点）----
        self.json_call("POST /agent/interrupt", "POST", "/agent/interrupt", {"session_id": sid})
        gd = self.json_call("POST /agent/guide", "POST", "/agent/guide",
                            {"session_id": sid, "message": "补充要求"})["data"]
        gid = gd.get("guidance_id")
        self.check("POST /agent/guide 返回 guidance_id", bool(gid), str(gd))
        cg = self.json_call("POST /agent/guide/cancel", "POST", "/agent/guide/cancel",
                            {"session_id": sid, "guidance_ids": [gid]})["data"]
        self.check("POST /agent/guide/cancel 撤销生效", cg.get("canceled") is True, str(cg))

        st, hd, raw = self._request("POST", "/agent/chat",
                                    {"session_id": sid, "message": "__verify__"})
        sv = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines()
              if line.startswith("data: ")]
        sv_frames = [e for e in sv if e.get("type") == "safe_verify"]
        self.check("SSE safe_verify 事件 data 为对象",
                   bool(sv_frames) and isinstance(sv_frames[0].get("data"), dict), str(sv_frames))
        vid = sv_frames[0]["data"]["verify_id"] if sv_frames else ""
        self.json_call("POST /agent/verify 回传确认", "POST", "/agent/verify",
                       {"verify_id": vid, "is_safe": True})["data"]
        if self.state is not None:
            self.check("HITL 确认状态落库", self.state.verifies.get(vid, {}).get("is_safe") is True)

        # ---- 6. 配置管理（6 端点）----
        self.json_call("GET /agent/config", "GET", "/agent/config?full=true")
        cfg_upd = self.json_call("PUT /agent/config", "PUT", "/agent/config",
                                 {"updates": {"temperature": 0.5}})["data"]
        self.check("PUT /agent/config 规范化 updates 生效", "temperature" in cfg_upd.get("updated_fields", []),
                   str(cfg_upd))
        self.json_call("POST /agent/config/reset", "POST", "/agent/config/reset", {})
        self.json_call("POST /agent/config/reload", "POST", "/agent/config/reload", {})
        self.json_call("GET /agent/config/default-model", "GET", "/agent/config/default-model")
        self.json_call("PUT /agent/config/default-model", "PUT", "/agent/config/default-model",
                       {"model": "demo-model-v2"})

        # ---- 7. 动态技能（3 端点）----
        sk = self.json_call("GET /agent/skills", "GET", "/agent/skills")["data"]
        self.check("GET /agent/skills 返回 dynamic/base/mcp 三组",
                   all(k in sk for k in ("dynamic", "base", "mcp")), str(sk))
        self.json_call("POST /agent/skills", "POST", "/agent/skills", {"name": "demo_skill"})
        self.json_call("DELETE /agent/skills/{name}", "DELETE", "/agent/skills/demo_skill")

        # ---- 8. 记忆可视化与管理（8 端点）----
        self.json_call("POST /agent/memory/warmup", "POST", "/agent/memory/warmup", {})
        sp = self.json_call("GET /agent/memory/spaces", "GET", "/agent/memory/spaces")["data"]
        self.check("GET /agent/memory/spaces 结构 (total/spaces[] 计数字段)",
                   isinstance(sp.get("total"), int) and isinstance(sp.get("spaces"), list)
                   and all(k in sp["spaces"][0] for k in (
                       "space_id", "space_name", "event_count", "memory_count",
                       "message_count", "experience_count")) if sp.get("spaces") else False,
                   str(sp)[:300])
        tl = self.json_call("GET /agent/memory/timeline", "GET",
                            "/agent/memory/timeline?space_id=" + sid)["data"]
        self.check("GET /agent/memory/timeline 结构 (nodes/experiences/links/分页)",
                   all(k in tl for k in ("space_id", "total_events", "offset", "limit",
                                         "nodes", "experiences", "links")),
                   str(tl)[:300])
        upd = self.json_call("POST /agent/memory/update", "POST", "/agent/memory/update",
                             {"space_id": sid, "kind": "memory", "id": 1, "content": "新正文"})["data"]
        self.check("POST /agent/memory/update 返回 {kind, id}",
                   upd.get("kind") == "memory" and upd.get("id") == 1, str(upd))
        dl = self.json_call("POST /agent/memory/delete", "POST", "/agent/memory/delete",
                            {"space_id": sid, "memory_ids": [1]})["data"]
        self.check("POST /agent/memory/delete 返回 deleted 分类计数",
                   all(k in (dl.get("deleted") or {}) for k in ("memories", "events", "experiences", "links")),
                   str(dl))
        for mode, ctype in (("file", "application/octet-stream"), ("text", "text/plain")):
            st, hd, raw = self._request("GET", "/agent/memory/attachment/1?mode=" + mode)
            self.check("GET /agent/memory/attachment?mode=" + mode + " 二进制/文本例外 + 状态头",
                       st == 200 and ctype in (hd.get("Content-Type") or "")
                       and hd.get("X-Attachment-State") in ("exact", "fuzzy")
                       and hd.get("X-Protocol-Version") == PROTOCOL_VERSION)
        st, hd, raw = self._request("GET", "/agent/memory/db/export")
        self.check("GET /agent/memory/db/export 二进制例外（非 JSON 信封）",
                   st == 200 and "application/octet-stream" in (hd.get("Content-Type") or "")
                   and hd.get("X-Protocol-Version") == PROTOCOL_VERSION
                   and raw.startswith(b"SQLite format 3"))
        self.json_call("POST /agent/memory/db/import", "POST", "/agent/memory/db/import",
                       raw_body=b"SQLite format 3\0REFINED")

        # ---- 9. 负例：错误信封一致性 ----
        err = self.json_call("未知会话 404 错误信封", "GET", "/agent/sessions/not_exist", expect_status=404)
        self.check("404 错误只含 error_detail，无顶层 detail/error/message",
                   err["error_detail"]["code"] == "404" and err["data"] is None)
        err = self.json_call("verify_id 无效 400 错误信封", "POST", "/agent/verify",
                             {"verify_id": "nope", "is_safe": True}, expect_status=400)
        self.check("400 错误信封一致", err["error_detail"]["code"] == "400")

        # ---- 10. 端点覆盖度 & 鉴权 ----
        if self.hit_log is not None:
            # 把具体 id 归一成路径参数模板
            def tpl(path):
                for fixed in ("/agent/sessions/get-or-create", "/agent/sessions/by-name/{name}"):
                    if path == fixed or path.startswith(fixed.replace("{name}", "") + "%"):
                        return fixed
                if path.startswith("/agent/sessions/by-name/"):
                    return "/agent/sessions/by-name/{name}"
                path = re.sub(r"/agent/sessions/[^/]+$", "/agent/sessions/{session_id}", path)
                path = re.sub(r"/agent/sessions/[^/]+/memories/[^/]+$",
                              "/agent/sessions/{session_id}/memories/{memory_id}", path)
                path = re.sub(r"/agent/sessions/[^/]+/memories$",
                              "/agent/sessions/{session_id}/memories", path)
                path = re.sub(r"/agent/skills/[^/]+$", "/agent/skills/{name}", path)
                path = re.sub(r"/agent/memory/attachment/\d+$", "/agent/memory/attachment/{attachment_id}", path)
                path = re.sub(r"/agent/sessions/by-name/[^/]+$", "/agent/sessions/by-name/{name}", path)
                return path
            normalized = {(m, tpl(p)) for m, p in self.hit_log}
            missing = EXPECTED_ENDPOINTS - normalized
            self.check("33 个 REST 端点全部覆盖", not missing, "missing=" + str(sorted(missing)))

        if self.state is not None and self.state.token:
            st, hd, raw = self._request("GET", "/agent/sessions", headers={"Authorization": "Bearer wrong"})
            ok, why, body = self._envelope_ok(st, hd, raw, 401)
            self.check("Bearer token 错误返回 401 统一错误信封", ok and body["error_detail"]["code"] == "401", why)
            st, hd, raw = self._request("GET", "/agent/sessions", headers={"Authorization": ""})
            # 空字符串 header 会被默认 token 覆盖，这里显式去掉鉴权单独测
            hdrs = {"Origin": "https://third-party-frontend.example"}
            req = Request(self.base + "/agent/sessions", headers=hdrs, method="GET")
            try:
                with urlopen(req, timeout=10) as resp:
                    missing_auth_status = resp.status
            except HTTPError as exc:
                missing_auth_status = exc.code
            self.check("缺少 Bearer token 返回 401", missing_auth_status == 401, str(missing_auth_status))

        # ---- 11. 锚定真实后端协议中间件（可选）----
        self._check_real_middleware()

        print("")
        print("结果: PASS=" + str(self.passed) + " FAIL=" + str(self.failed) + " SKIP=" + str(self.skipped))
        return self.failed == 0

    def _check_real_middleware(self):
        root = self.protocol_root
        if not root:
            candidates = [
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "fastapi_framework"),
                os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                             "..", "website", "fastapi_framework")),
            ]
            root = next((p for p in candidates
                         if os.path.isfile(os.path.join(p, "app", "agent", "api", "protocol.py"))), "")
        if not root or not os.path.isfile(os.path.join(root, "app", "agent", "api", "protocol.py")):
            print("[SKIP] 未找到真实后端 protocol.py，跳过中间件锚定校验")
            self.skipped += 1
            return
        try:
            spec = importlib.util.spec_from_file_location(
                "fongleevis_real_protocol",
                os.path.join(root, "app", "agent", "api", "protocol.py"),
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception as exc:  # noqa: BLE001
            print("[SKIP] 无法导入真实后端 protocol.py（缺少 fastapi/starlette）: " + str(exc))
            self.skipped += 1
            return
        self.check("锚定真实中间件: 版本常量一致", mod.PROTOCOL_VERSION == PROTOCOL_VERSION)
        self.check("锚定真实中间件: 显式 data 信封一致",
                   mod.normalize_json({"success": True, "data": {"session_id": "s1"}}, 200, "ridX")
                   == envelope({"session_id": "s1"}, "ridX"))
        self.check("锚定真实中间件: 平铺业务字段打包且无旧顶层键",
                   mod.normalize_json({"success": True, "deleted_count": 3, "message": "ok"}, 200, "ridX")
                   == envelope({"deleted_count": 3}, "ridX"))
        self.check("锚定真实中间件: 业务失败信封一致",
                   mod.normalize_json({"success": False, "code": "config_env_mismatch", "error": "bad"},
                                      503, "ridX")
                   == error_envelope(503, "bad", "ridX", code="config_env_mismatch"))
        self.check("锚定真实中间件: HTTP 异常信封一致",
                   mod.normalize_json({"code": 404, "message": "Not Found"}, 404, "ridX")
                   == error_envelope(404, "Not Found", "ridX", code="404"))
        for typ, payload in (("usage", '{"total_tokens": 9}'),
                             ("tree", '{"depth": 1}'),
                             ("safe_verify", '{"verify_id": "v1"}'),
                             ("queued_plan", '{"selected_ids": []}')):
            line = mod._normalize_sse_line(
                "data: " + json.dumps({"type": typ, "data": payload}) + "\n", "ridX")
            obj = json.loads(line[6:].strip())
            self.check("锚定真实中间件: SSE %s.data 解码为对象" % typ,
                       isinstance(obj["data"], dict) and obj["protocol"] == PROTOCOL_VERSION
                       and obj["request_id"] == "ridX")
        tline = mod._normalize_sse_line('data: {"type":"content","data":"hi"}\n', "ridX")
        tobj = json.loads(tline[6:].strip())
        self.check("锚定真实中间件: SSE 文本事件保持字符串",
                   tobj["data"] == "hi" and tobj["protocol"] == PROTOCOL_VERSION)
        eline = mod._normalize_sse_line('data: {"type":"error","error":"boom"}\n', "ridX")
        eobj = json.loads(eline[6:].strip())
        self.check("锚定真实中间件: SSE error 补 error_detail",
                   eobj.get("error_detail") == {"code": "SSE_ERROR", "message": "boom", "request_id": "ridX"})
        self.check("锚定真实中间件: keepalive / [DONE] 原样透传",
                   mod._normalize_sse_line(": keepalive\n", "ridX") == ": keepalive\n"
                   and mod._normalize_sse_line("data: [DONE]\n", "ridX") == "data: [DONE]\n")


def start_server(port=0, token=""):
    state = ProtocolState(token=token)
    hit_log = []
    ProtocolHandler.state = state
    ProtocolHandler.hit_log = hit_log
    server = ThreadingHTTPServer(("127.0.0.1", port), ProtocolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, hit_log


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fongleevis Agent 插拔前端协议离线验证")
    ap.add_argument("--serve", action="store_true", help="前台启动离线 mock 服务供第三方前端联调")
    ap.add_argument("--port", type=int, default=0, help="--serve 监听端口（默认自动分配）")
    ap.add_argument("--token", default="", help="可选 Bearer token；设置后除 /agent/health 外均需鉴权")
    ap.add_argument("--protocol-root", default="", help="真实后端 fastapi_framework 目录（用于锚定校验）")
    ap.add_argument("--cases", default="", help="能力验收 case 清单 JSON（默认同目录 protocol_cases.json）")
    args = ap.parse_args(argv)

    cases_path = args.cases or os.path.join(os.path.dirname(os.path.abspath(__file__)), "protocol_cases.json")
    evaluator = CaseEvaluator(cases_path) if args.serve else None
    state = ProtocolState(token=args.token)
    audit = AuditStore(evaluator) if args.serve else None
    ProtocolHandler.state = state
    ProtocolHandler.hit_log = [] if not args.serve else None
    ProtocolHandler.audit = audit
    server = ThreadingHTTPServer(("127.0.0.1", args.port), ProtocolHandler)
    host, actual_port = server.server_address[:2]
    base_url = "http://%s:%d" % (host, actual_port)

    if args.serve:
        print("Fongleevis 离线协议服务已启动: " + base_url)
        print("协议版本: " + PROTOCOL_VERSION + " | Bearer: " + ("ON" if args.token else "OFF"))
        print("第三方前端接入: Base URL = " + base_url)
        print("验收 case 清单: GET " + base_url + "/__protocol_cases（共 %d 项）" % len(evaluator.cases))
        print("指令清单（含 \"/\" 提示标准）: GET " + base_url + "/__protocol_commands")
        print("验收结论: GET " + base_url + "/__protocol_audit（或 Ctrl+C 退出时自动打印）")
        print("可选深度校验: 前端引入 protocol_probe.js 并 flush() 上报解析层违规")
        print("不连接真实后端 / 不调用 LLM / 不写磁盘。Ctrl+C 退出。")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止。")
        finally:
            print(audit.summary())
            server.server_close()
        conclusion = evaluator.verdict()[0]
        return 0 if conclusion.startswith("PASS") else 2

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        checker = ContractChecker(
            base_url, token=args.token, state=state,
            hit_log=ProtocolHandler.hit_log, protocol_root=args.protocol_root,
        )
        ok = checker.run_all()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
