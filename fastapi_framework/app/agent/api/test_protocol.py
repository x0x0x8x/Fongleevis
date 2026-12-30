# -*- coding: utf-8 -*-
"""前端协议规范化层单测：统一信封、SSE 版本字段、跨域与可选 Bearer token。"""
from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from app.agent.api import protocol
from app.core.config import SecureDefaultConfig


class NormalizeJsonTest(unittest.TestCase):
    def test_success_with_explicit_data(self):
        out = protocol.normalize_json({"success": True, "data": {"session_id": "s1"}}, 200, "rid1")
        self.assertEqual(out["protocol"], protocol.PROTOCOL_VERSION)
        self.assertTrue(out["success"])
        self.assertIsNone(out["error_detail"])
        self.assertEqual(out["data"], {"session_id": "s1"})
        self.assertEqual(out["request_id"], "rid1")

    def test_success_with_flat_fields_packs_data_only(self):
        out = protocol.normalize_json(
            {"success": True, "message": "会话已删除", "deleted_count": 3}, 200, "rid2"
        )
        self.assertEqual(set(out), {"protocol", "success", "data", "error_detail", "request_id"})
        self.assertTrue(out["success"])
        self.assertEqual(out["data"], {"deleted_count": 3})
        self.assertNotIn("deleted_count", out)
        self.assertNotIn("message", out)

    def test_failure_returns_only_error_detail(self):
        out = protocol.normalize_json(
            {"success": False, "code": "config_env_mismatch", "error": "配置不匹配", "detail": "配置不匹配"},
            503, "rid3",
        )
        self.assertEqual(set(out), {"protocol", "success", "data", "error_detail", "request_id"})
        self.assertFalse(out["success"])
        self.assertIsNone(out["data"])
        for legacy in ("error", "detail", "message", "code"):
            self.assertNotIn(legacy, out)
        self.assertEqual(out["error_detail"]["code"], "config_env_mismatch")
        self.assertEqual(out["error_detail"]["message"], "配置不匹配")
        self.assertEqual(out["error_detail"]["request_id"], "rid3")

    def test_http_exception_body_normalized(self):
        out = protocol.normalize_json(
            {"code": 404, "message": "Not Found", "request_id": "rid4", "timestamp": 123},
            404, "rid4",
        )
        self.assertFalse(out["success"])
        self.assertEqual(out["error_detail"]["code"], "404")
        self.assertEqual(out["error_detail"]["message"], "Not Found")


class SseLineTest(unittest.TestCase):
    def test_inject_only_into_json_data_lines(self):
        self.assertEqual(
            protocol._inject_protocol_into_sse_line(': keepalive\n'),
            ': keepalive\n',
        )
        self.assertEqual(
            protocol._inject_protocol_into_sse_line('data: [DONE]\n'),
            'data: [DONE]\n',
        )
        line = protocol._normalize_sse_line('data: {"type":"content","data":"hi"}\n', "rid9")
        obj = json.loads(line[6:].strip())
        self.assertEqual(obj["protocol"], protocol.PROTOCOL_VERSION)
        self.assertEqual(obj["request_id"], "rid9")
        self.assertEqual(obj["data"], "hi")

    def test_structured_sse_data_decoded_to_object(self):
        cases = {
            "usage": '{"total_tokens": 12, "call_count": 1}',
            "tree": '{"depth": 1, "cur_id": 2}',
            "safe_verify": '{"verify_id": "v1", "kind": "approval"}',
            "queued_plan": '{"selected_ids": ["a"], "remaining": []}',
        }
        for typ, payload in cases.items():
            with self.subTest(type=typ):
                line = protocol._normalize_sse_line(
                    "data: " + json.dumps({"type": typ, "data": payload}) + "\n", "rid10"
                )
                obj = json.loads(line[6:].strip())
                self.assertIsInstance(obj["data"], dict)
                self.assertEqual(obj["protocol"], protocol.PROTOCOL_VERSION)
                self.assertEqual(obj["request_id"], "rid10")

    def test_text_sse_data_stays_string_and_error_gets_detail(self):
        line = protocol._normalize_sse_line(
            'data: {"type":"thinking","data":"{\\"not\\": \\"json\\"}"}\n', "rid11"
        )
        obj = json.loads(line[6:].strip())
        self.assertEqual(obj["type"], "thinking")
        self.assertIsInstance(obj["data"], str)

        err = protocol._normalize_sse_line(
            'data: {"type":"error","error":"boom"}\n', "rid12"
        )
        eobj = json.loads(err[6:].strip())
        self.assertEqual(eobj["error_detail"], {
            "code": "SSE_ERROR", "message": "boom", "request_id": "rid12",
        })


class AppProtocolIntegrationTest(unittest.TestCase):
    @staticmethod
    def _make_app(cfg):
        app = FastAPI()
        app.state.config = cfg
        app.state.auth_hook = protocol.make_auth_hook(cfg, None)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.CORS_ALLOWED_ORIGINS,
            allow_credentials=False,
            allow_methods=cfg.CORS_ALLOW_METHODS,
            allow_headers=cfg.CORS_ALLOW_HEADERS,
            expose_headers=["X-Request-Id"],
            allow_origin_regex=r"^https?://.+$" if cfg.CORS_ALLOW_ALL_ORIGINS else None,
        )

        @app.get("/agent/health")
        def agent_health():
            return JSONResponse({"success": True, "status": "healthy", "config_ok": True})

        @app.get("/agent/flat")
        def agent_flat():
            return JSONResponse({"success": True, "deleted_count": 7})

        @app.get("/agent/stream")
        async def agent_stream():
            async def gen():
                # 故意把一条 SSE 帧拆成两段，验证中间件行缓冲
                yield b'data: {"type": "thi'
                yield b'nking", "data": "x"}\n\n: keepalive\n\n'
                yield b'data: {"type": "usage", "data": "{\\"total_tokens\\": 9}"}\n\n'
                yield b'data: {"type": "done", "success": true, "reply": "ok"}\n\n'
            return StreamingResponse(gen(), media_type="text/event-stream")

        @app.get("/api/other")
        def other():
            return JSONResponse({"ok": True})

        # 模拟 AccessPolicy 的 Origin 判定（真实服务在 core/access_policy.py）
        @app.middleware("http")
        async def origin_guard(request, call_next):
            origin = request.headers.get("origin")
            if not cfg.allows_origin(origin, request.url.path):
                return JSONResponse(status_code=403, content={"code": 403, "message": "Forbidden"})
            hook = getattr(request.app.state, "auth_hook", None)
            if hook is not None:
                denied = hook(request)
                if denied is not None:
                    return JSONResponse(status_code=denied[0], content={"code": denied[0], "message": denied[1]})
            return await call_next(request)

        app.add_middleware(protocol.AgentProtocolMiddleware)
        return app

    def test_arbitrary_origin_allowed_for_agent_only(self):
        cfg = SecureDefaultConfig
        with TestClient(self._make_app(cfg)) as client:
            r = client.get("/agent/health", headers={"Origin": "https://third-party.example"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers.get("access-control-allow-origin"), "https://third-party.example")
            self.assertEqual(r.headers.get("x-protocol-version"), protocol.PROTOCOL_VERSION)
            body = r.json()
            self.assertTrue(body["success"])
            self.assertEqual(body["data"]["status"], "healthy")
            self.assertNotIn("status", body)  # 严格信封：无旧平铺字段

            r2 = client.get("/api/other", headers={"Origin": "https://third-party.example"})
            self.assertEqual(r2.status_code, 403)  # 非协议面路径仍按原白名单拒绝

    def test_opt_out_disables_arbitrary_origin(self):
        cfg = type("Cfg", (SecureDefaultConfig,), {"CORS_ALLOW_ALL_ORIGINS": False})
        with TestClient(self._make_app(cfg)) as client:
            r = client.get("/agent/health", headers={"Origin": "https://third-party.example"})
            self.assertEqual(r.status_code, 403)

    def test_sse_frames_get_protocol_without_breaking_keepalive(self):
        with TestClient(self._make_app(SecureDefaultConfig)) as client:
            r = client.get("/agent/stream", headers={"Origin": "https://ui.example.org"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers.get("x-protocol-version"), protocol.PROTOCOL_VERSION)
            frames = [line for line in r.text.splitlines() if line]
            self.assertIn(": keepalive", frames)
            data_lines = [line for line in frames if line.startswith("data: ")]
            self.assertEqual(len(data_lines), 3)
            first, usage, done = [json.loads(x[6:]) for x in data_lines]
            self.assertEqual(first["type"], "thinking")
            self.assertEqual(first["protocol"], protocol.PROTOCOL_VERSION)
            self.assertEqual(first["request_id"], done["request_id"])
            self.assertEqual(usage["type"], "usage")
            self.assertEqual(usage["data"], {"total_tokens": 9})
            self.assertEqual(done["type"], "done")
            self.assertEqual(done["protocol"], protocol.PROTOCOL_VERSION)

    def test_bearer_token_optional(self):
        cfg = type("Cfg", (SecureDefaultConfig,), {"AGENT_API_TOKEN": "secret-xyz"})
        with TestClient(self._make_app(cfg)) as client:
            self.assertEqual(client.get("/agent/health").status_code, 200)
            self.assertEqual(client.get("/agent/flat").status_code, 401)
            r = client.get("/agent/flat", headers={"Authorization": "Bearer secret-xyz"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["data"], {"deleted_count": 7})


if __name__ == "__main__":
    unittest.main()
