# -*- coding: utf-8 -*-
"""非中断用户中途指导（user guidance）单元测试。

运行方式（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.session.test_user_guidance -v
"""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np
from fastapi import HTTPException

from app.agent.api.session import goal_orchestrator as goal_mod
from app.agent.api.session.goal_orchestrator import GoalDrivenExecutor
from app.agent.api.session.guidance_queue import (
    GuidanceQueue,
    enqueue_guidance,
    ensure_guidance_queue,
    peek_guidance_for_node,
    defer_guidance,
    adopt_guidance,
)


def _pass_verdict(summary="通过"):
    return {
        "pass": True, "summary": summary, "error": None,
        "items": [], "hard_items": [], "soft_items": [],
        "fail_items": [], "unverified_items": [], "claim_check": "",
    }


def _history_item(content="prev"):
    return {
        "id": "h1",
        "source": "runtime",
        "role": "assistant",
        "summary": content,
        "content": content,
        "is_deliverable": True,
        "tool_calls": None,
        "tool_call_id": None,
    }


def _tool_props(tools, name):
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        if fn.get("name") == name:
            return fn.get("parameters", {}).get("properties", {}) or {}
    return {}


def _is_router_request(kwargs):
    names = {
        ((t.get("function") or {}).get("name"))
        for t in (kwargs.get("tools") or [])
    }
    return {"reply_guidance", "adopt_guidance", "forward_guidance"}.issubset(names)


_WRITE_MEM_PATCHER = None


def setUpModule():
    """模块级兜底：隔离真实记忆写入与记忆提炼 LLM 调用。

    个别用例漏局部 mock 时，若本机 config.json 有真实 key，会静默请求真实 LLM 并污染记忆库；
    若使用占位 key，则会触发网关 401 长退避重试卡死。此处统一拦截（各用例内部的显式 patch 仍优先生效）。
    """
    global _WRITE_MEM_PATCHER
    _WRITE_MEM_PATCHER = mock.patch.object(
        goal_mod.memory_bridge, "write_memory", return_value=(0, [], [])
    )
    _WRITE_MEM_PATCHER.start()


def tearDownModule():
    global _WRITE_MEM_PATCHER
    if _WRITE_MEM_PATCHER is not None:
        _WRITE_MEM_PATCHER.stop()
        _WRITE_MEM_PATCHER = None


class GuidanceQueueTest(unittest.TestCase):
    def test_fifo_defer_blocks_self_and_children_but_not_parent(self):
        q = GuidanceQueue()
        g1 = q.enqueue("先不要改文件")
        g2 = q.enqueue("优先看配置")
        self.assertEqual(q.peek_for_node("master:m1")["id"], g1["id"])

        # 当前节点判定不属于本层：本节点及后代都跳过该条（看到下一条 g2），父级仍可见 g1
        q.defer_for_node(g1["id"], "master:m1/worker:w1")
        self.assertEqual(q.peek_for_node("master:m1/worker:w1")["id"], g2["id"])
        self.assertEqual(q.peek_for_node("master:m1/worker:w1/executor:e1")["id"], g2["id"])
        self.assertEqual(q.peek_for_node("master:m1")["id"], g1["id"])

        # 单独验证只有 g1 时：下级/自身不可见，上级可见
        q2 = GuidanceQueue()
        only = q2.enqueue("仅一条指导")
        q2.defer_for_node(only["id"], "master:m1/worker:w1")
        self.assertIsNone(q2.peek_for_node("master:m1/worker:w1"))
        self.assertIsNone(q2.peek_for_node("master:m1/worker:w1/executor:e1"))
        self.assertIsNotNone(q2.peek_for_node("master:m1"))
        # 采纳后清除，不再插入
        adopted = q2.adopt(only["id"])
        self.assertEqual(adopted["content"], "仅一条指导")
        self.assertIsNone(q2.peek_for_node("master:m1"))
        self.assertEqual(q2.pending_count(), 0)

    def test_helper_functions_lazy_init(self):
        signal = {}
        self.assertIsNone(peek_guidance_for_node(signal, "master:m1"))
        item = enqueue_guidance(signal, "改走只读路径")
        self.assertIsNotNone(item)
        self.assertEqual(peek_guidance_for_node(signal, "master:m1")["id"], item["id"])
        defer_guidance(signal, item["id"], "master:m1/worker:w1")
        self.assertIsNone(peek_guidance_for_node(signal, "master:m1/worker:w1"))
        self.assertIsNotNone(peek_guidance_for_node(signal, "master:m1"))
        adopt_guidance(signal, item["id"])
        self.assertIsNone(peek_guidance_for_node(signal, "master:m1"))


class ExecutorGuidanceTest(unittest.TestCase):
    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_user_guidance", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._artifact_counter = 0
        self.ex.stream = False

    def test_executor_adopts_guidance_writes_memory_and_acts(self):
        stop_signal = {}
        guidance_text = "改用只读方式核对配置，不要修改文件"
        guidance = enqueue_guidance(stop_signal, guidance_text)
        plan_ctx = {
            "root_task": "检查项目配置",
            "plans": [{
                "main_task": "检查项目配置",
                "indicators": "输出核对结果",
                "items": [
                    {"id": "T1", "description": "读取配置文件", "output_type": "中间"},
                    {"id": "T2", "description": "汇总差异", "output_type": "交付"},
                ],
                "current_index": 0,
            }],
        }
        captured = []
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            captured.append(kwargs)
            if _is_router_request(kwargs):
                return "adopt_guidance", {"reason": "局部只读方式调整", "escalate_to_planner": False}, None
            business = [c for c in captured if not _is_router_request(c)]
            if len(business) == 1:
                return "fileio", {"operation": "read"}, None
            return "execution_submit", {"result": "已完成只读核对"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}) as exec_mock, \
                mock.patch.object(goal_mod.memory_bridge, "write_memory",
                                  return_value=(777, [1], [])) as write_mock:
            success, item = self.ex._executor_loop(
                cur_task="读取配置文件",
                indicators="输出核对结果",
                depth=1,
                func_tools=[],
                full_history=[_history_item()],
                memory_space=None,
                stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False,
                plan_context=plan_ctx,
                guidance_path="master:m1/worker:w1",
            )

        self.assertTrue(success)
        self.assertEqual(len(captured), 3)

        # 第一笔为前置分流请求：只携带这一条指导 + 全局规划与当前位置，且仅给 3 个分流工具
        router_req = captured[0]
        self.assertTrue(_is_router_request(router_req))
        first_text = str(router_req["messages"][-1]["content"])
        self.assertIn("当前唯一待分流的用户中途消息", first_text)
        self.assertIn(guidance_text, first_text)
        self.assertIn("检查项目配置", first_text)
        self.assertIn("第1层规划", first_text)
        self.assertIn("▶ 当前所在", first_text)
        self.assertIn("Executor 执行层", first_text)
        self.assertEqual(
            {((t.get("function") or {}).get("name")) for t in router_req["tools"]},
            {"reply_guidance", "adopt_guidance", "forward_guidance"},
        )

        # 后续业务请求：指导已出队，工具 schema 不携带指导参数
        for biz in [c for c in captured if not _is_router_request(c)]:
            self.assertNotIn("【当前唯一待分流的用户中途消息】", str(biz["messages"][-1]["content"]))
            for t in biz["tools"]:
                props = (t.get("function") or {}).get("parameters", {}).get("properties", {})
                self.assertNotIn("forward_guidance", props)

        # 参数已剥离，不会传给业务工具
        passed = exec_mock.call_args.kwargs
        self.assertNotIn("forward_guidance", passed)
        self.assertEqual(passed.get("operation"), "read")

        # 采纳：写入记忆（与普通用户消息相同 source=user_input），登记水位豁免事件
        guidance_calls = [c for c in write_mock.call_args_list
                          if len(c.args) >= 3 and c.args[1] == "user_input"]
        self.assertEqual(len(guidance_calls), 1)
        self.assertEqual(guidance_calls[0].args[2], guidance_text)
        self.assertIn(777, self.ex._guidance_event_ids)

        # 清除缓存：队列已空
        self.assertEqual(stop_signal["_user_guidance_queue"].pending_count(), 0)
        self.assertTrue(guidance["id"])

    def test_executor_forwards_out_of_scope_guidance_without_memory(self):
        stop_signal = {}
        guidance_text = "把发布分支合并到 master"
        enqueue_guidance(stop_signal, guidance_text)
        captured = []
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            captured.append(kwargs)
            if _is_router_request(kwargs):
                return "forward_guidance", {"reason": "合并分支不属于读取配置本层范畴"}, None
            return "execution_submit", {"result": "不应执行旧业务"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}) as exec_mock, \
                mock.patch.object(goal_mod.memory_bridge, "write_memory") as write_mock:
            success, item = self.ex._executor_loop(
                cur_task="读取配置文件",
                indicators="",
                depth=1,
                func_tools=[],
                full_history=[_history_item()],
                memory_space=None,
                stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False,
            )

        # 执行层判定非本层范畴 → 立即挂起上交父规划层（不继续空转旧计划、不执行旧业务工具）
        self.assertFalse(success)
        self.assertTrue(self.ex._is_top_review_yield_history(item))
        self.assertEqual(calls["n"], 1)
        exec_mock.assert_not_called()
        guidance_calls = [c for c in write_mock.call_args_list
                          if len(c.args) >= 2 and c.args[1] == "user_input"]
        self.assertEqual(guidance_calls, [])
        queue = stop_signal["_user_guidance_queue"]
        self.assertEqual(queue.pending_count(), 1)
        q_item = queue.snapshot()[0]
        self.assertTrue(any(p.startswith("executor:") for p in q_item["deferred_paths"]))

    def test_no_guidance_uses_plain_tool_schema(self):
        captured = []

        def fake_request(**kwargs):
            captured.append(kwargs)
            return "execution_submit", {"result": "完成"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.memory_bridge, "write_memory") as write_mock:
            success, _ = self.ex._executor_loop(
                cur_task="读取配置文件",
                indicators="",
                depth=1,
                func_tools=[],
                full_history=[_history_item()],
                memory_space=None,
                stop_signal={},
                stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        for t in captured[0]["tools"]:
            props = (t.get("function") or {}).get("parameters", {}).get("properties", {})
            self.assertNotIn("forward_guidance", props)
        self.assertNotIn("用户中途指导", str(captured[0]["messages"][-1]["content"]))


class WorkerGuidanceTest(unittest.TestCase):
    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_user_guidance_worker", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._artifact_counter = 0
        self.ex.stream = False

    def test_worker_adopts_guidance_with_global_plan_context(self):
        stop_signal = {}
        guidance_text = "第二步不要做报告，改为输出校验清单"
        enqueue_guidance(stop_signal, guidance_text)
        task_plan = [
            {"id": 1, "description": "第一步：收集数据", "output_type": "中间"},
            {"id": 2, "description": "第二步：生成报告", "output_type": "交付"},
        ]
        captured = []
        router_calls = []

        def fake_request(**kwargs):
            if _is_router_request(kwargs):
                router_calls.append(kwargs)
                return "adopt_guidance", {"reason": "调整第二步产出内容"}, None
            captured.append(kwargs)
            return "work_fail", {"reason": "按用户指导终止并输出校验清单"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.memory_bridge, "write_memory",
                               return_value=(888, [2], [])) as write_mock:
            success, item = self.ex._worker_loop(
                realtask="整理数据",
                main_task="整理数据",
                main_task_id=1,
                indicators="完成报告",
                task_plan=task_plan,
                history=[_history_item()],
                stop_signal=stop_signal,
                uplevel_task_plan_num=0,
                memory_space=None,
                depth=1,
                func_tools=[],
                stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        self.assertIn("按用户指导终止", item["content"])
        self.assertEqual(len(router_calls), 1)
        self.assertIn(guidance_text, str(router_calls[0]["messages"][-1]["content"]))
        # 采纳后同一轮业务规划请求立即携带顶层复核块与全局规划上下文
        first_text = str(captured[0]["messages"][-1]["content"])
        self.assertIn("顶层复核", first_text)
        self.assertIn(guidance_text, first_text)
        self.assertIn("第1层规划", first_text)
        self.assertIn("▶ 当前所在", first_text)
        self.assertIn("Worker 任务规划/推进层", first_text)
        self.assertIn("当前所在子任务是:第一步：收集数据", first_text)
        self.assertIn("top_review_note", _tool_props(captured[0]["tools"], "work_fail"))
        guidance_calls = [c for c in write_mock.call_args_list
                          if len(c.args) >= 3 and c.args[1] == "user_input"]
        self.assertEqual(len(guidance_calls), 1)
        self.assertEqual(guidance_calls[0].args[2], guidance_text)
        self.assertEqual(stop_signal["_user_guidance_queue"].pending_count(), 0)


class GuidanceRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.agent import routes as agent_routes
        cls.routes = agent_routes

    def tearDown(self):
        with self.routes.active_turns_lock:
            self.routes.active_turns.clear()

    def test_guide_enqueues_message_for_active_turn(self):
        signal = {}
        ensure_guidance_queue(signal)
        self.routes._register_active_turn("sess-g1", signal)
        fake_agent = mock.Mock()
        fake_agent.get_session.return_value = None
        with mock.patch.object(self.routes, "get_agent", return_value=fake_agent), \
                mock.patch.object(self.routes, "_config_guard_block", return_value=None):
            resp = self.routes.guide_task(
                self.routes.GuideTaskRequest(session_id="sess-g1", message="优先保证只读")
            )
        payload = json.loads(resp.body)
        self.assertTrue(payload["success"])
        self.assertTrue(payload["data"]["guidance_id"])
        self.assertEqual(payload["data"]["active_turns"], 1)
        q = signal["_user_guidance_queue"]
        self.assertEqual(q.pending_count(), 1)
        self.assertEqual(q.peek_for_node("master:m1")["content"], "优先保证只读")

    def test_guide_validation_and_no_active_turn(self):
        with mock.patch.object(self.routes, "_config_guard_block", return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                self.routes.guide_task(self.routes.GuideTaskRequest(session_id="", message="x"))
            self.assertEqual(ctx.exception.status_code, 400)

            with self.assertRaises(HTTPException) as ctx:
                self.routes.guide_task(self.routes.GuideTaskRequest(session_id="sess-x", message=" "))
            self.assertEqual(ctx.exception.status_code, 400)

            with self.assertRaises(HTTPException) as ctx:
                self.routes.guide_task(self.routes.GuideTaskRequest(session_id="no-such", message="指导"))
            self.assertEqual(ctx.exception.status_code, 404)


class GuidanceMemoryRecallTest(unittest.TestCase):
    """验证指导事件作为水位豁免事件在本轮即时召回、且不污染普通水位隔离。"""

    def test_include_event_ids_exempts_watermark(self):
        from app.agent.api.memory_manager_src.ai_memory import AIMemoryEngine, MEMORY_TYPE_NORMAL
        tmpdir = tempfile.mkdtemp(prefix="guidance_recall_")
        try:
            dim = 8
            def enc(text: str):
                v = np.zeros(dim, dtype=np.float32)
                for i, ch in enumerate(str(text)):
                    v[i % dim] += (ord(ch) % 7) + 1
                n = float(np.linalg.norm(v))
                return v / n if n > 1e-9 else v

            engine = AIMemoryEngine(
                space_id="test_guidance_recall",
                db_path=os.path.join(tmpdir, "ai.db"),
                faiss_dir=os.path.join(tmpdir, "idx"),
                encoder=enc,
                dim=dim,
                degrade_warning=False,
            )
            e1, _, _ = engine.write("历史事件", [{"content": "历史任务记忆", "type": 0}])
            watermark = e1
            e2, _, _ = engine.write("用户中途指导：优先使用只读方式", [{"content": "优先使用只读方式", "type": 0}])

            # 不带豁免：水位过滤掉本轮新写入
            without = engine.recall(query_text=["只读方式"], before_event_id=watermark,
                                    include_recent=True, recent_n=5)
            self.assertFalse(any(int(h.get("event_id") or -1) == e2 for h in without))

            # 带豁免：指导事件即使晚于水位也可见
            with_ext = engine.recall(query_text=["只读方式"], before_event_id=watermark,
                                     include_recent=True, recent_n=5, include_event_ids=[e2])
            self.assertTrue(any(int(h.get("event_id") or -1) == e2 for h in with_ext))
            # 普通水位内记忆仍可见
            self.assertTrue(any(int(h.get("event_id") or -1) == e1 for h in with_ext))

            # 最近记忆点短上下文也包含指导记忆点
            ctx = engine.get_recent_memory_context(800, before_event_id=watermark,
                                                   include_event_ids=[e2])
            self.assertIn("优先使用只读方式", ctx)
            engine.close() if hasattr(engine, "close") else None
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class AdoptedGuidancePropagationTest(unittest.TestCase):
    """已采纳的用户中途变更：随后续请求显式携带，并随节点结果/最终交付回传上层。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_adopted_guidance", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._artifact_counter = 0
        self.ex.stream = False

    def test_adopted_change_persists_in_loop_and_upward_result(self):
        stop_signal = {}
        change = "改成韩语吧，不要英语了"
        enqueue_guidance(stop_signal, change)
        captured = []
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            captured.append(kwargs)
            if _is_router_request(kwargs):
                return "adopt_guidance", {"reason": "先记录待复核", "escalate_to_planner": False}, None
            biz_n = sum(1 for c in captured if not _is_router_request(c))
            if biz_n == 1:
                return "fileio", {"operation": "read"}, None
            return "execution_submit", {"result": "仅按原英语任务完成"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory",
                                  return_value=(778, [1], [])) as write_mock:
            success, item = self.ex._executor_loop(
                cur_task="生成课件", indicators="", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None,
                stop_signal=stop_signal, stream_callback=lambda *a, **k: False,
            )

        self.assertTrue(success)
        self.assertEqual(calls["n"], 3)
        # 采纳后同一节点后续业务请求仍显式携带该变更，且不复用一次性分流块
        biz_reqs = [c for c in captured if not _is_router_request(c)]
        second_text = str(biz_reqs[-1]["messages"][-1]["content"])
        self.assertIn("【本轮已采纳的用户中途变更", second_text)
        self.assertIn(change, second_text)
        self.assertNotIn("【当前唯一待分流的用户中途消息】", second_text)
        self.assertNotIn("forward_guidance", _tool_props(biz_reqs[-1]["tools"], "fileio"))
        # 节点返回值与 executor_summary 记忆都带「中途变化」说明
        self.assertIn("[中途变化]", item["content"])
        self.assertIn(change, item["content"])
        summaries = [c for c in write_mock.call_args_list
                     if len(c.args) >= 3 and c.args[1] == "executor_summary"]
        self.assertEqual(len(summaries), 1)
        self.assertIn("[中途变化]", summaries[0].args[2])
        self.assertIn(change, summaries[0].args[2])

    def test_forwarded_guidance_not_recorded_as_adopted(self):
        stop_signal = {}
        enqueue_guidance(stop_signal, "另开一个无关新任务")
        captured = []
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            captured.append(kwargs)
            if _is_router_request(kwargs):
                return "forward_guidance", {"reason": "无关新任务上交"}, None
            return "execution_submit", {"result": "不应执行"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            self.ex._executor_loop(
                cur_task="生成课件", indicators="", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None,
                stop_signal=stop_signal, stream_callback=lambda *a, **k: False,
            )
        self.assertEqual(self.ex._adopted_guidances, [])
        self.assertEqual(self.ex._build_adopted_guidance_block(), "")
        self.assertEqual(self.ex._adopted_guidance_suffix(), "")

    def test_worker_loop_injects_adopted_change(self):
        change = "改成韩语吧，不要英语了"
        self.ex._record_adopted_guidance({"id": "gd_test", "content": change}, "executor:e1")
        captured = {}

        def fake_request(**kwargs):
            captured["messages"] = kwargs["messages"]
            return "work_fail", {"reason": "停止"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            self.ex._worker_loop(
                realtask="制作课件", main_task="制作课件", main_task_id=1,
                indicators="交付课件", task_plan=[{"id": 1, "description": "生成课件", "output_type": "交付"}],
                history=[_history_item()], stop_signal={}, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
            )
        self.assertIn("【本轮已采纳的用户中途变更", str(captured["messages"][-1]["content"]))
        self.assertIn(change, str(captured["messages"][-1]["content"]))

    def test_executor_submit_appends_change_suffix_without_text_path_parsing(self):
        change = "改成韩语吧，不要英语了"
        self.ex._adopted_guidances.append({"id": "gd_test", "content": change})
        self.ex._turn_output_docs = []
        path_with_wrapper = "`E:\\MoveDisk\\WorkSpace\\temp\\korean.pptx`（16:9，12页）"
        self.ex._request_first_tool_call = lambda **kw: (
            "execution_submit", {"result": f"课件已交付：{path_with_wrapper}"}, None
        )
        with mock.patch.object(
            self.ex, "_extract_refs_from_text",
            side_effect=AssertionError("execution_submit 不应再从散文反解路径"),
        ), mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._executor_loop(
                cur_task="核验课件", indicators=[{"id": "I1", "text": "课件生成", "hardness": "hard"}],
                depth=1, func_tools=[], full_history=[_history_item()], memory_space=None,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertIn("[中途变化]", item["content"])
        self.assertIn(change, item["content"])
        self.assertEqual(self.ex._ctx()["artifacts"], [])
        self.assertEqual(self.ex._inspect_submission.call_count, 1)


def _logged_messages(log_mock):
    out = []
    for c in log_mock.call_args_list:
        if c.args:
            out.append(str(c.args[0]))
        elif "msg" in c.kwargs:
            out.append(str(c.kwargs["msg"]))
    return out


class TopReviewTest(unittest.TestCase):
    """方案2：采纳即挂起顶层待复核，规划层强制比对并打印 [顶层复核] 日志。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_top_review", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._artifact_counter = 0
        self.ex.stream = False

    def test_adopt_queues_top_review_and_builds_block(self):
        change = "改成韩语吧，不要英语了"
        with mock.patch.object(self.ex.logger, "info") as log_info:
            self.ex._record_adopted_guidance({"id": "gd_1", "content": change}, "master:m/worker:w/executor:e")
        self.assertEqual(len(self.ex._top_review_pending), 1)
        msgs = _logged_messages(log_info)
        self.assertTrue(any("[顶层复核]" in m and "挂起待顶层复核" in m for m in msgs))
        plan_ctx = {
            "root_task": "制作英语PPT",
            "plans": [{
                "main_task": "制作英语PPT", "indicators": "核验英语PPT",
                "items": [{"id": "T1", "description": "英语大纲"}, {"id": "T2", "description": "英语生成"}],
                "current_index": 1,
            }],
        }
        block = self.ex._build_top_review_block(plan_ctx, stage="worker", task="制作英语PPT", indicators="核验英语PPT")
        self.assertIn("【顶层复核", block)
        self.assertIn(change, block)
        self.assertIn("核验英语PPT", block)
        self.assertIn("replan_task", block)
        self.assertIn("plan_task", block)

    def test_param_attach_extract_and_consume(self):
        change = "改成韩语吧，不要英语了"
        self.ex._record_adopted_guidance({"id": "gd_1", "content": change}, "executor:e1")
        tools = [{"type": "function", "function": {
            "name": "replan_task",
            "parameters": {"type": "object", "properties": {"indicators": {"type": "string"}}},
        }}]
        decorated = self.ex._attach_top_review_param(tools)
        self.assertIn("top_review_note", _tool_props(decorated, "replan_task"))
        args = {"indicators": "韩语", "top_review_note": "目标语言已变，重编排废弃英语大纲"}
        with mock.patch.object(self.ex.logger, "info") as log_info:
            self.ex._consume_top_review(args, "master:m/worker:w", "replan_task")
        self.assertEqual(self.ex._top_review_pending, [])
        self.assertNotIn("top_review_note", args)
        msgs = _logged_messages(log_info)
        self.assertTrue(any("[顶层复核]" in m and "触发重编排=是" in m and "目标语言已变" in m for m in msgs))

    def test_requeue_guidance_moves_adopted_to_standby(self):
        """顶层复核可把“新增独立任务”类已采纳指导改判排队，且移出本轮已采纳变更。"""
        from app.agent.api.session.guidance_queue import (
            ensure_guidance_queue, ensure_standby_queue, standby_snapshot,
        )
        sig = {}
        ensure_guidance_queue(sig)
        ensure_standby_queue(sig)
        item = {"id": "gd_queue_1", "content": "再弄个法语的", "created_at": 123.0, "origin": "guidance"}
        self.ex._record_adopted_guidance(item, "master:m/worker:w")
        self.assertTrue(self.ex._adopted_guidances)
        args = {"requeue_guidance": [item["id"]], "top_review_note": "新增独立交付物，转排队"}
        with mock.patch.object(self.ex.logger, "info") as log_info:
            self.ex._consume_top_review(
                args, "master:m/worker:w", "replan_task",
                stop_signal=sig, stream_callback=lambda *a, **k: False,
            )
        self.assertEqual(self.ex._top_review_pending, [])
        self.assertEqual(self.ex._adopted_guidances, [])
        snap = standby_snapshot(sig)
        self.assertTrue(any(x.get("id") == item["id"] and "法语" in x.get("content", "") for x in snap))
        self.assertNotIn("requeue_guidance", args)
        self.assertNotIn("top_review_note", args)
        msgs = _logged_messages(log_info)
        self.assertTrue(any("改判为独立新任务排队" in m for m in msgs))

    def test_worker_loop_injects_top_review_block_and_param(self):
        change = "改成韩语吧，不要英语了"
        self.ex._record_adopted_guidance({"id": "gd_1", "content": change}, "executor:e1")
        calls = []

        def fake_request(**kwargs):
            calls.append((kwargs["messages"], kwargs["tools"]))
            if len(calls) == 1:
                return "replan_task", {
                    "indicators": "核验韩语PPT",
                    "task_plan": [{"id": "T1", "description": "韩语课件", "output_type": "交付"}],
                    "top_review_note": "变更与主任务英语目标冲突，触发重编排",
                }, None
            return "work_fail", {"reason": "测试结束"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            self.ex._worker_loop(
                realtask="制作英语PPT", main_task="制作英语PPT", main_task_id=1,
                indicators="核验英语PPT",
                task_plan=[{"id": "T1", "description": "英语大纲", "output_type": "中间"},
                           {"id": "T2", "description": "英语生成", "output_type": "交付"}],
                history=[_history_item()], stop_signal={}, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
            )
        first_msgs, first_tools = calls[0]
        self.assertIn("【顶层复核", str(first_msgs[-1]["content"]))
        self.assertIn(change, str(first_msgs[-1]["content"]))
        self.assertIn("top_review_note", _tool_props(first_tools, "replan_task"))
        # 重编排后进入下一轮：计划已更新为韩语，复核状态已消费
        self.assertEqual(len(calls), 2)
        self.assertIn("韩语课件", str(calls[1][0][-1]["content"]))
        self.assertEqual(self.ex._top_review_pending, [])


class GuidanceStatusAndCancelTest(unittest.TestCase):
    """指导状态信号（采纳/排队）与可撤销机制。"""

    def setUp(self):
        self.ex = object.__new__(GoalDrivenExecutor)
        self.ex.logger = mock.Mock()

    def test_adopt_emits_status_signal_without_chat_bubble(self):
        signal = {}
        item = enqueue_guidance(signal, "改成韩语吧")
        gid = item["id"]
        events = []
        cb = lambda typ, data, percent, extra=None: events.append((typ, data, extra or {}))
        with mock.patch.object(self.ex, "_record_guidance_memory"), \
             mock.patch.object(self.ex, "_record_adopted_guidance"):
            self.ex._apply_guidance_decision(
                signal, "executor:e1", item, False, top_level=False, stream_callback=cb
            )
        self.assertEqual(len(events), 1)
        typ, _, extra = events[0]
        self.assertEqual(typ, "thinking")
        self.assertEqual(extra.get("msg_kind"), "guidance_adopted")
        self.assertEqual(extra.get("guidance_id"), gid)
        self.assertNotIn("已收到，已纳入", events[0][1])
        self.assertIsNone(peek_guidance_for_node(signal, "master:m1"))

    def test_queued_emits_status_signal_and_moves_to_standby(self):
        from app.agent.api.session.guidance_queue import standby_snapshot, remove_standby_items
        signal = {}
        item = enqueue_guidance(signal, "顺便做个日程表")
        gid = item["id"]
        events = []
        cb = lambda typ, data, percent, extra=None: events.append((typ, data, extra or {}))
        self.ex._apply_guidance_decision(
            signal, "master:m1", item, True, top_level=True, stream_callback=cb
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][2].get("msg_kind"), "guidance_queued")
        self.assertEqual(events[0][2].get("guidance_id"), gid)
        self.assertEqual([x["id"] for x in standby_snapshot(signal)], [gid])
        self.assertEqual([x["id"] for x in remove_standby_items(signal, [gid])], [gid])
        self.assertEqual(standby_snapshot(signal), [])

    def test_cancel_one_of_multiple_guidances(self):
        from app.agent.api.session.guidance_queue import (
            move_guidance_to_standby, standby_snapshot, remove_standby_items,
        )
        signal = {}
        g1 = enqueue_guidance(signal, "排队消息一")
        g2 = enqueue_guidance(signal, "排队消息二")
        g3 = enqueue_guidance(signal, "排队消息三")
        move_guidance_to_standby(signal, g1["id"], note="顶层判定不属于当前任务")
        # g2 仍在活动指导队列（可撤销），g3 留作后续
        self.assertEqual(adopt_guidance(signal, g2["id"])["id"], g2["id"])
        # 已排队的 g1 也可按 id 单独撤销，不影响 g3
        self.assertEqual([x["id"] for x in remove_standby_items(signal, [g1["id"]])], [g1["id"]])
        self.assertEqual(standby_snapshot(signal), [])
        self.assertEqual(peek_guidance_for_node(signal, "master:m1")["id"], g3["id"])


class TopLevelFinalReplyTest(unittest.TestCase):
    """顶层最终回复必须以原始 user msg + 已采纳变更为依据，而非转义任务/自定指标。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_top_level_final_reply", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex.stream = False
        self.ex.logger = mock.Mock()

    def test_top_level_master_finalize_uses_original_user_msg_and_change(self):
        raw_msg = "给我做一个韩语初级教学课件"
        self.ex._original_user_msg = raw_msg
        self.ex._adopted_guidances.append({"id": "gd_ko", "content": "改成韩语吧，不要英语了"})
        captured = {}

        def fake_request(**kwargs):
            captured["messages"] = kwargs["messages"]
            captured["tools"] = kwargs["tools"]
            return "work_submit", {"finalResp": "韩语课件已生成，共 12 页"}, None

        self.ex._request_first_tool_call = fake_request
        inds = [{"id": "I1", "text": "生成韩语课件", "hardness": "hard"}]
        success, item = self.ex._master_finalize_and_inspect(
            task="【内部转义】制作不少于8页的教学PPT",
            indicators=inds,
            deliverable_text="内部结果：已生成12页课件",
            user_msg=raw_msg,
            depth=0,
            stop_signal={},
            stream_callback=lambda *a, **k: False,
        )
        self.assertTrue(success)
        self.assertEqual(item["content"], "韩语课件已生成，共 12 页")
        prompt = str(captured["messages"][-1]["content"])
        self.assertIn(raw_msg, prompt)
        self.assertIn("生成韩语课件", prompt)
        self.assertIn("【本轮已采纳的用户中途变更", prompt)
        self.assertIn("改成韩语吧，不要英语了", prompt)
        names = {((t.get("function") or {}).get("name")) for t in captured["tools"]}
        self.assertEqual(names, {"work_submit"})
        # 本层文本原样交给检察官核对（claim 不被改写）
        self.assertEqual(self.ex._inspect_submission.call_args.kwargs["claim"], "韩语课件已生成，共 12 页")
        self.assertEqual(self.ex._inspect_submission.call_args.kwargs["user_msg"], raw_msg)

    def test_worker_loop_finalizes_own_text_and_passes_inspection(self):
        captured = {}

        def fake_request(**kwargs):
            captured["messages"] = kwargs["messages"]
            return "work_submit", {"finalResp": "这是本层自己写的汇总"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._worker_loop(
                realtask="整理资料", main_task="整理资料",
                main_task_id=1, indicators=[{"id": "I1", "text": "内部指标", "hardness": "hard"}],
                task_plan=[], history=[_history_item()], stop_signal={}, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertEqual(item["content"], "这是本层自己写的汇总")
        prompt = str(captured["messages"][-1]["content"])
        self.assertIn("【终稿提交阶段】", prompt)
        self.assertEqual(self.ex._inspect_submission.call_args.kwargs["stage"], "worker")
        self.assertEqual(self.ex._inspect_submission.call_args.kwargs["claim"], "这是本层自己写的汇总")

    def test_worker_finalize_feedback_stays_in_layer_until_pass(self):
        """worker 终稿被驳回后滞留在当前层修订重交，不直接返回上层。"""
        seq = [
            ("work_submit", {"finalResp": "第一版（缺项）"}, None),
            ("work_submit", {"finalResp": "第二版（已补齐）"}, None),
        ]
        self.ex._request_first_tool_call = lambda **kw: seq.pop(0)
        fail_verdict = {
            "pass": False, "summary": "缺少必要内容",
            "items": [], "hard_items": [], "soft_items": [],
            "fail_items": [{"id": "I1", "target": "必要内容", "issue": "缺少必要内容", "verdict": "fail"}],
            "unverified_items": [],
        }
        self.ex._inspect_submission = mock.Mock(side_effect=[fail_verdict, _pass_verdict()])
        with mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._worker_loop(
                realtask="整理资料", main_task="整理资料",
                main_task_id=1, indicators=[{"id": "I1", "text": "必要内容", "hardness": "hard"}],
                task_plan=[], history=[_history_item()], stop_signal={}, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertEqual(item["content"], "第二版（已补齐）")
        self.assertEqual(self.ex._inspect_submission.call_count, 2)


class GlobalContextAndExecutionSafetyTest(unittest.TestCase):
    """通用信息组织与执行安全机制（不针对任何业务场景硬编码）。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_global_context", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._artifact_counter = 0
        self.ex.stream = False
        self.ex._turn_context = self.ex._new_turn_context()

    def test_instant_qa_priority_and_global_view(self):
        stop_signal = {}
        guidance = enqueue_guidance(stop_signal, "为什么重做呢？")
        block = self.ex._build_guidance_prompt_block(
            guidance, {"root_task": "原始需求", "plans": []},
            stage="executor", task="子任务A",
        )
        self.assertIn("第一优先·即时问答", block)
        self.assertIn("【全局事实视图", block)
        self.assertIn("原始需求", block)
        props = _tool_props(self.ex._attach_guidance_tool_param([{
            "type": "function", "function": {"name": "fileio", "parameters": {"type": "object", "properties": {}}}
        }]), "fileio")
        self.assertIn("guidance_reply", props)
        self.assertIn("escalate_to_planner", props)

        self.ex._apply_guidance_decision(
            stop_signal, "executor:e1", guidance, False,
            reply_text="因为收到了新的变更要求", stream_callback=lambda *a, **k: False,
        )
        self.assertEqual(self.ex._adopted_guidances, [])
        self.assertEqual(self.ex._top_review_pending, [])
        self.assertEqual(len(self.ex._ctx()["qa"]), 1)
        self.assertIn("为什么重做呢？", self.ex._ctx()["qa"][0]["question"])

    def test_artifact_record_merges_same_doc_id_path_update(self):
        self.ex._ctx()["artifacts"] = []
        doc_id = "a" * 32
        self.ex._ctx_record_artifact("大纲.md", doc_id=doc_id)
        self.ex._ctx_record_artifact("大纲.md", doc_id=doc_id, path="E:/ws/大纲.md")
        arts = self.ex._ctx()["artifacts"]
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0]["path"], "E:/ws/大纲.md")

    def test_runtime_task_start_time_not_marked_superseded(self):
        self.ex._turn_documents = []
        prompt = goal_mod.PROMPTS_USER["executor_loop"].format(
            cur_task="生成韩语课件",
            indicators="I1 本轮新建",
            task_start_time="2026-12-27 01:06:46",
        )
        self.ex._build_turn_user_message(prompt)
        # 只登记当前任务与验收指标，运行时钟时间不作为 prompt_field 需求登记
        self.assertEqual(len(self.ex._ctx()["turn_inputs"]), 2)
        self.ex._record_adopted_guidance(
            {"id": "gd_t", "content": "改成另一种语言"}, "executor:e1", escalate=True,
        )
        validity = self.ex._build_validity_block()
        self.assertIn("当前任务: 生成韩语课件", validity)
        self.assertNotIn("本轮任务开始时间", validity)
        # 时间基准仍完整保留在当前轮 prompt 本体中
        self.assertIn("本轮任务开始时间: 2026-12-27 01:06:46", prompt)

    def test_adoption_marks_prior_inputs_superseded_and_records_decision(self):
        self.ex._turn_documents = []
        self.ex._build_turn_user_message("当前任务: 制作课件\n验收指标: 按旧大纲")
        self.assertEqual(len(self.ex._ctx()["turn_inputs"]), 2)
        guidance = {"id": "gd_1", "content": "改成另一种语言，不要旧版本"}
        self.ex._record_adopted_guidance(guidance, "executor:e1", escalate=True)
        self.assertTrue(self.ex._top_review_pending[0]["escalate"])
        validity = self.ex._build_validity_block()
        self.assertIn("已失效", validity)
        self.assertIn("当前任务: 制作课件", validity)
        self.assertIn("验收指标: 按旧大纲", validity)

        doc_id = "0123456789abcdef0123456789abcdef"
        self.ex._consume_top_review(
            {"top_review_note": f"废弃旧产物 doc_id={doc_id}，重新编排"},
            "worker:w1", "replan_task",
        )
        self.assertTrue(self.ex._ctx()["decisions"][0]["replanned"])
        self.assertTrue(any(doc_id in it.get("ref", "") for it in self.ex._ctx()["superseded"]))

    def test_artifact_state_feedback_missing_artifact(self):
        doc_id = "abcdef0123456789abcdef0123456789"
        path = "E:/MoveDisk/WorkSpace/temp/报告.md"
        self.ex._ctx_record_artifact("报告.md", kind="document", doc_id=doc_id, path=path)
        block = self.ex._build_artifact_state_block()
        self.assertIn(doc_id, block)
        self.assertIn(path, block)

        stop_signal = {}
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            return "fileio", {"operation": "read", "path": path}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}):
            self.ex._executor_loop(
                cur_task="核对成果", indicators="", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None,
                stop_signal=stop_signal, stream_callback=lambda *a, **k: False,
            )
        arts = self.ex._ctx()["artifacts"]
        self.assertEqual(arts[0]["status"], "touched")
        # 下一轮注入的成果状态块包含被操作过的成果引用，避免遗忘与重复创建
        self.assertIn(path, self.ex._build_artifact_state_block())

    def test_escalated_adoption_yields_to_planner_immediately(self):
        stop_signal = {}
        enqueue_guidance(stop_signal, "与现有计划相悖的变更")
        call_n = {"n": 0}

        def fake_request(**kwargs):
            call_n["n"] += 1
            if _is_router_request(kwargs):
                return "adopt_guidance", {
                    "reason": "变更使现有计划失效",
                    "escalate_to_planner": True,
                }, None
            return "fileio", {"operation": "read"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._executor_loop(
                cur_task="读取配置", indicators="", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None,
                stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False,
                guidance_path="master:m1/worker:w1",
            )
        self.assertFalse(success)
        self.assertEqual(call_n["n"], 1)
        self.assertTrue(self.ex._is_top_review_yield_history(item))
        self.assertTrue(self.ex._top_review_pending[0]["escalate"])
        self.assertNotIn("escalate_to_planner", self.ex._ctx()["artifacts"])

    def test_repeated_tool_output_shortcuts_before_iteration_limit(self):
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            return "fileio", {"operation": "list"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "same output", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._executor_loop(
                cur_task="列目录", indicators="", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        self.assertIn("执行短路", item["content"])
        self.assertLessEqual(calls["n"], 5)

    def test_same_output_prefix_but_different_suffix_not_shortcut(self):
        # 前 200 字符完全相同、尾部不同的不同命令输出，不得触发“连续相同工具输出”短路
        calls = {"req": 0, "exec": 0}
        prefix = "D" * 200

        def fake_request(**kwargs):
            calls["req"] += 1
            if calls["req"] <= 5:
                return "shell", {"command": f"diag --case {calls['req']}"}, None
            return "execution_submit", {"result": "诊断完成"}, None

        def fake_execute(*args, **kwargs):
            calls["exec"] += 1
            return {"success": True, "data": prefix + f"\n差异尾部第{calls['exec']}行", "error_message": None}

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute", side_effect=fake_execute), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._executor_loop(
                cur_task="执行多组诊断", indicators="", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertEqual(calls["exec"], 5)
        self.assertNotIn("执行短路", str(item.get("content") or ""))


class FrontendQueuedBatchTest(unittest.TestCase):
    """排队任务由前端持有：任务结束后作为独立新 /agent/chat 提交，
    后端在请求开头仲裁合并为 1 个任务，剩余条目不执行、通过 queued_plan 打回前端继续排队。"""

    class _FakeSpace:
        def __init__(self):
            self.saved = []

        def append_batch(self, records):
            self.saved.extend(records or [])

        def append(self, **kwargs):
            self.saved.append(kwargs)

    def _make_session(self):
        from pathlib import Path
        from app.agent.api.session import session as session_mod

        tmp_dir = tempfile.mkdtemp(prefix="queued_batch_")
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))
        s = session_mod.Session("test_queued_batch", Path(tmp_dir), memory_space=self._FakeSpace())
        s._new_task_id = lambda: 1
        return session_mod, s

    @staticmethod
    def _parse_events(chunks):
        events = []
        for chunk in chunks:
            for line in str(chunk).splitlines():
                line = line.strip()
                if line.startswith("data: "):
                    try:
                        events.append(json.loads(line[6:]))
                    except Exception:
                        pass
        return events

    def test_queued_batch_runs_one_task_and_returns_remaining(self):
        session_mod, s = self._make_session()
        state = {"calls": 0, "messages": []}

        class FakeExecutor:
            def __init__(self, **kwargs):
                self.llm_call_count = 1
                self.llm_total_tokens = 2
                self.llm_total_time = 0.01

            def process_request(self, user_message=None, **kwargs):
                state["calls"] += 1
                state["messages"].append(user_message)
                return True, {"content": "交付完成", "summary": "交付完成", "role": "assistant"}

        queued = [
            {"id": "g1", "content": "先写大纲", "created_at": 1.0, "origin": "guidance"},
            {"id": "g2", "content": "再做另一版本", "created_at": 2.0, "origin": "guidance"},
        ]
        arb = {"selected_ids": ["g1"], "merged_instruction": "先写大纲", "reason": "ok", "fallback": False}
        with mock.patch.object(session_mod, "arbitrate_standby_queue", return_value=arb) as m_arb, \
                mock.patch.object(session_mod, "_get_goal_driven_executor", lambda: FakeExecutor):
            events = self._parse_events(s.chat_stream(
                message="先写大纲",
                queued_items=queued,
                previous_task="旧任务",
                previous_reply="旧回复",
            ))

        m_arb.assert_called_once()
        self.assertEqual(m_arb.call_args.kwargs.get("previous_task"), "旧任务")
        self.assertEqual(m_arb.call_args.kwargs.get("previous_reply"), "旧回复")
        # 只执行 1 个任务（本轮合并后的任务），不在同一条 SSE 流里续跑剩余排队项
        self.assertEqual(state["calls"], 1)
        self.assertEqual(state["messages"], ["先写大纲"])

        plan = next(e for e in events if e.get("type") == "queued_plan")["data"]
        self.assertEqual(plan["selected_ids"], ["g1"])
        self.assertEqual(plan["merged_instruction"], "先写大纲")
        self.assertEqual([r["id"] for r in plan["remaining"]], ["g2"])
        self.assertFalse(any(e.get("type") == "queued_task" for e in events))
        self.assertEqual(events[-1].get("type"), "done")
        self.assertEqual(events[-1].get("reply"), "交付完成")

    def test_queued_batch_empty_merge_returns_done_without_running(self):
        session_mod, s = self._make_session()
        state = {"calls": 0}

        class FakeExecutor:
            def __init__(self, **kwargs):
                self.llm_call_count = 0
                self.llm_total_tokens = 0
                self.llm_total_time = 0.0

            def process_request(self, user_message=None, **kwargs):
                state["calls"] += 1
                return True, {"content": "不应该执行", "summary": "", "role": "assistant"}

        queued = [
            {"id": "g1", "content": "被选中的阶段消息", "created_at": 1.0, "origin": "guidance"},
        ]
        arb = {"selected_ids": ["g1"], "merged_instruction": "", "reason": "仅阶段消息", "fallback": False}
        with mock.patch.object(session_mod, "arbitrate_standby_queue", return_value=arb), \
                mock.patch.object(session_mod, "_get_goal_driven_executor", lambda: FakeExecutor):
            events = self._parse_events(s.chat_stream(message="排队任务", queued_items=queued))

        self.assertEqual(state["calls"], 0)
        plan = next(e for e in events if e.get("type") == "queued_plan")["data"]
        self.assertEqual(plan["merged_instruction"], "")
        self.assertEqual(plan["remaining"], [])
        self.assertEqual(events[-1].get("type"), "done")


class EvidenceAndReviewGatesTest(unittest.TestCase):
    """证据绑定与未复核门禁（通用机制，不针对具体业务关键词）。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_evidence_gates", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._artifact_counter = 0
        self.ex.stream = False
        self.ex._turn_context = self.ex._new_turn_context()
        self.ex._adopted_guidances = []
        self.ex._top_review_pending = []
        self.ex._guidance_event_ids = set()
        self.ex._guidance_event_by_id = {}

    def test_artifact_state_block_has_no_freshness_verdict(self):
        self.ex._ctx_record_artifact("报告.md", kind="exported_file", path="E:/a/报告.md", doc_id="abc")
        block = self.ex._build_artifact_state_block()
        self.assertIn("报告.md", block)
        self.assertNotIn("本轮新增或更新", block)
        self.assertNotIn("唯一交付依据", block)
        self.assertFalse(hasattr(self.ex, "_artifact_is_fresh"))
        self.assertFalse(hasattr(self.ex, "_build_evidence_block"))
        self.assertFalse(hasattr(self.ex, "_validate_task"))

    def test_inspect_submission_adapter_is_isolated_and_runs_independent_context(self):
        # 去掉 setUp 中替换的 mock，调用真实的 _inspect_submission，仅截获底层 run_inspection
        self.ex.__dict__.pop("_inspect_submission", None)
        self.ex._adopted_guidances.append({"id": "g1", "content": "改成韩语"})
        captured = {}

        def fake_run_inspection(**kwargs):
            captured.update(kwargs)
            return _pass_verdict("独立核对通过")

        with mock.patch.object(goal_mod, "run_inspection", side_effect=fake_run_inspection), \
                mock.patch.object(goal_mod, "get_multimodal_capabilities", return_value={"image": False}):
            verdict = self.ex._inspect_submission(
                stage="executor", task="生成课件",
                indicators=[{"id": "I1", "text": "课件存在", "hardness": "hard"}],
                claim="已生成课件", user_msg="", action_digest="线索",
                depth=1, stop_signal={},
            )
        self.assertTrue(verdict["pass"])
        self.assertEqual(captured["stage"], "executor")
        self.assertIn("改成韩语", captured["adopted_guidance"])
        # 传给 run_inspection 的 call_llm 发起隔离 LLM 请求时只带检察官工具 schema
        seen_tools = {}

        def fake_req(messages=None, tools=None, **kw):
            seen_tools["names"] = {(t.get("function") or {}).get("name") for t in tools}
            return "inspect_submit", {"pass": True, "summary": "ok", "items": []}, None

        from app.agent.api.session import inspector as insp_mod
        self.ex._request_first_tool_call = fake_req
        captured["call_llm"]([{"role": "user", "content": "x"}], insp_mod.INSPECTOR_TOOL_SCHEMAS)
        self.assertTrue({"inspect_submit", "inspect_files", "doc_probe"}.issubset(seen_tools["names"]))
        self.assertNotIn("shell", seen_tools["names"])
        self.assertNotIn("fileio", seen_tools["names"])

    def test_worker_forced_review_phase_and_replan_updates_main_task(self):
        stop_signal = {}
        self.ex._tree_plan_revision = 1
        exec_results = []

        def fake_exec(**kwargs):
            exec_results.append(kwargs)
            if len(exec_results) == 1:
                self.ex._record_adopted_guidance(
                    {"id": "gd_1", "content": "改成韩语吧"}, "master:m/worker:w/executor:e"
                )
            return True, _history_item("生成完成")

        captured_calls = []

        def fake_request(**kwargs):
            captured_calls.append(kwargs)
            n = len(captured_calls)
            if n == 1:
                return "start_executor", {"indicators": "生成英语课件"}, None
            if n == 2:
                return "replan_task", {
                    "indicators": "生成韩语课件",
                    "task_plan": [{"id": "T1", "description": "生成韩语课件", "output_type": "交付"}],
                    "main_task": "用韩语制作教学课件",
                    "top_review_note": "语言变更，重编排并废弃旧英语课件",
                }, None
            if n == 3:
                return "start_executor", {"indicators": "生成韩语课件"}, None
            if n == 4:
                return "work_submit", {"finalResp": "最终交付"}, None
            return "work_fail", {"reason": "不应再请求"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_executor_loop", side_effect=fake_exec), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._worker_loop(
                realtask="制作教学课件", main_task="制作英语课件", main_task_id=1,
                indicators="英语课件存在",
                task_plan=[{"id": "T1", "description": "生成英语课件", "output_type": "交付"}],
                history=[_history_item()], stop_signal=stop_signal, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
            )

        self.assertTrue(success)
        self.assertEqual(len(captured_calls), 4)
        # 第二次请求为强制复核阶段：只提供复核可用工具，且带【顶层复核】提示
        review_tools = {((t.get("function") or {}).get("name")) for t in captured_calls[1]["tools"]}
        self.assertEqual(review_tools, {"replan_task", "work_fail", "emit_deliverable"})
        review_text = " ".join(str(m.get("content", "")) for m in captured_calls[1]["messages"])
        self.assertIn("【顶层复核", review_text)
        # 重规划同步更新了主任务与验收指标；终稿由 work_submit 提交后送独立验收
        final_tools = {((t.get("function") or {}).get("name")) for t in captured_calls[3]["tools"]}
        self.assertEqual(final_tools, {"work_submit", "replan_task", "work_fail"})
        self.assertEqual(self.ex._inspect_submission.call_count, 1)
        vkwargs = self.ex._inspect_submission.call_args.kwargs
        self.assertEqual(vkwargs.get("task"), "用韩语制作教学课件")
        self.assertEqual(vkwargs.get("indicators"), "生成韩语课件")
        self.assertEqual(self.ex._top_review_pending, [])

    def test_worker_blocks_validation_when_review_pending_never_resolved(self):
        stop_signal = {}
        call_n = {"n": 0}
        self.ex._record_adopted_guidance(
            {"id": "gd_stuck", "content": "改成韩语吧"}, "master:m/worker:w/executor:e"
        )

        def fake_request(**kwargs):
            call_n["n"] += 1
            return "emit_deliverable", {"content": "阶段消息", "note": "仍在执行"}, None

        inspect_mock = self.ex._inspect_submission
        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.memory_bridge, "write_memory"):
            success, item = self.ex._worker_loop(
                realtask="制作教学课件", main_task="制作英语课件", main_task_id=1,
                indicators="英语课件存在",
                task_plan=[],
                history=[_history_item()], stop_signal=stop_signal, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        inspect_mock.assert_not_called()
        self.assertTrue(self.ex._top_review_pending)
        # 每次 attempt 最多 2 轮复核；3 次 attempt 后终止，非复核工具不会消费 pending
        self.assertLessEqual(call_n["n"], 6)

    def test_review_prompts_require_requeue_for_similar_new_deliverable(self):
        plan_ctx = {
            "root_task": "制作韩语教学课件",
            "plans": [{
                "main_task": "制作韩语教学课件", "indicators": "韩语课件",
                "items": [{"id": "T1", "description": "生成韩语课件"}], "current_index": 0,
            }],
        }
        self.ex._record_adopted_guidance({"id": "gd_2", "content": "再来一个日语的"}, "worker:w1")
        block = self.ex._build_top_review_block(plan_ctx, stage="worker", task="制作韩语教学课件", indicators="韩语课件")
        self.assertIn("即使新增交付物与原任务同类", block)
        self.assertIn("main_task 参数", block)

        stop_signal = {}
        g = enqueue_guidance(stop_signal, "再来一个日语的")
        gb = self.ex._build_guidance_prompt_block(g, plan_ctx, stage="worker", task="生成韩语课件")
        self.assertIn("即使与原任务同类", gb)


class GuidanceRegressionAa01e525Test(unittest.TestCase):
    """复现 aa01e525 会话暴露的三类故障：闲聊入任务、法语被 guidance_reply 吞掉、终稿旧指标误杀新变更。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_aa01e525_regression", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])
        self.ex._ai_write = mock.Mock()
        self.ex.logger = mock.Mock()

    def test_executor_reply_guidance_tool_answers_chitchat_without_running_tool(self):
        stop_signal = {}
        enqueue_guidance(stop_signal, "你都使用了什么工具呢？")
        emitted = []
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                names = [((t.get("function") or {}).get("name")) for t in kwargs["tools"]]
                self.assertIn("reply_guidance", names)
                # 即使分流器仍按旧习惯夹带分类话术 reply，也只作路由信号、绝不对用户展示
                return "reply_guidance", {"reply": "这属于闲聊问题，与当前任务无关，不影响后续动作。"}, None
            return "execution_submit", {"result": "任务完成"}, None

        self.ex._request_first_tool_call = fake_request
        chat_resp = {
            "choices": [{"message": {"content": "我用了文件读写和 shell 工具来核对配置。"}}],
            "usage": {"total_tokens": 42},
        }
        with mock.patch.object(goal_mod.skill_manager, "execute") as exec_mock, \
                mock.patch.object(goal_mod, "chat_completions", return_value=chat_resp) as chat_mock, \
                mock.patch.object(goal_mod.memory_bridge, "write_memory", return_value=(901, [1], [])), \
                mock.patch.object(self.ex, "_emit_assistant_message",
                                  side_effect=lambda *a, **k: emitted.append((a, k)) or None):
            success, _ = self.ex._executor_loop(
                cur_task="读取配置文件", indicators="输出配置内容", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None, stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False, guidance_path="master:m/worker:w",
            )

        self.assertTrue(success)
        exec_mock.assert_not_called()
        # user_chat 纯文本单次完成：不挂任何业务工具、tool_choice 不为强制工具
        chat_mock.assert_called_once()
        self.assertIsNone(chat_mock.call_args.kwargs.get("tools"))
        self.assertIsNone(chat_mock.call_args.kwargs.get("tool_choice"))
        # 复用完整记忆召回机制（parent_uplevel 为空，不按父节点去重丢失召回）
        self.ex._ai_recall_for_node.assert_called_with("你都使用了什么工具呢？", [])
        self.assertEqual(self.ex._adopted_guidances, [])
        self.assertEqual(self.ex._top_review_pending, [])
        self.assertEqual(stop_signal["_user_guidance_queue"].pending_count(), 0)
        # _emit_assistant_message(stream_callback, content, msg_kind, ...)，msg_kind 在 args[2]
        msg_kinds = [args[2] for args, _ in emitted if len(args) >= 3]
        self.assertIn(goal_mod.MSG_CHITCHAT, msg_kinds)
        chitchat = [args for args, _ in emitted if len(args) >= 3 and args[2] == goal_mod.MSG_CHITCHAT][0]
        self.assertEqual(chitchat[1], "我用了文件读写和 shell 工具来核对配置。")
        self.assertNotIn("闲聊问题", chitchat[1])

    def test_router_failure_fallback_never_adopts_chitchat(self):
        stop_signal = {}
        enqueue_guidance(stop_signal, "现在进行到哪一步了？")
        calls = {"router": 0, "biz": 0}

        def fake_request(**kwargs):
            if _is_router_request(kwargs):
                calls["router"] += 1
                return None, None, "模型未返回工具调用"
            calls["biz"] += 1
            return "execution_submit", {"result": "ok"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute") as exec_mock, \
                mock.patch.object(goal_mod.memory_bridge, "write_memory", return_value=(902, [1], [])):
            success, item = self.ex._executor_loop(
                cur_task="生成脚本", indicators="脚本生成", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None, stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False, guidance_path="master:m/worker:w",
            )
        # 分流模型连续失败时安全兜底为上交（挂起交规划层排队），绝不默认采纳进任务
        self.assertFalse(success)
        self.assertTrue(self.ex._is_top_review_yield_history(item))
        self.assertEqual(calls["router"], 2)
        self.assertEqual(calls["biz"], 0)
        exec_mock.assert_not_called()
        self.assertEqual(self.ex._adopted_guidances, [])
        self.assertEqual(self.ex._top_review_pending, [])

    def test_executor_forwards_french_then_worker_queues_immediately(self):
        """端到端复刻 aa01e525：法语被 executor 上交后由 worker 立即转 standby，绝不丢失或被 chitchat 吞掉。"""
        from app.agent.api.session.guidance_queue import standby_snapshot
        stop_signal = {}
        french = enqueue_guidance(stop_signal, "在弄一个法语的吧")
        emitted = []
        seen_router_stages = []

        def fake_request(**kwargs):
            if _is_router_request(kwargs):
                user_text = str(kwargs["messages"][-1]["content"])
                self.assertIn("在弄一个法语的吧", user_text)
                node_line = [l for l in user_text.splitlines() if "当前节点：" in l][0]
                seen_router_stages.append(node_line)
                return "forward_guidance", {"reason": "当前任务之外新增法语交付物"}, None
            return "work_fail", {"reason": "测试收尾停止"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory", return_value=(903, [1], [])), \
                mock.patch.object(self.ex, "_emit_assistant_message",
                                  side_effect=lambda *a, **k: emitted.append((a, k)) or {"message_id": "m1"}):
            # 模拟 worker 调用 executor：executor 先 defer 并挂起，随后 worker 下一轮立即领取转 standby
            success, exec_item = self.ex._executor_loop(
                cur_task="生成英语PPT", indicators="英语主题", depth=1, func_tools=[],
                full_history=[_history_item()], memory_space=None, stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False, guidance_path="master:m/worker:w",
            )
            self.assertFalse(success)
            self.assertTrue(self.ex._is_top_review_yield_history(exec_item))
            # 法语仍保留在指导队列（defer 给执行器节点），worker 可立即领取
            self.assertIsNotNone(peek_guidance_for_node(stop_signal, "master:m/worker:w"))

            w_success, _ = self.ex._worker_loop(
                realtask="制作英语高级教学PPT", main_task="制作英语高级教学PPT", main_task_id=1,
                indicators="英语高级教学主题",
                task_plan=[{"id": "T1", "description": "生成英语PPT", "output_type": "交付"}],
                history=[_history_item()], stop_signal=stop_signal, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
                guidance_path="master:m",
            )
            self.assertFalse(w_success)  # work_fail 收尾

        self.assertTrue(any("Executor 执行层" in s for s in seen_router_stages))
        self.assertTrue(any("Worker 任务规划/推进层" in s for s in seen_router_stages))
        snap = standby_snapshot(stop_signal)
        self.assertEqual([(x.get("id"), x.get("content")) for x in snap], [(french["id"], "在弄一个法语的吧")])
        self.assertIsNone(peek_guidance_for_node(stop_signal, "master:m"))
        self.assertEqual(self.ex._adopted_guidances, [])
        self.assertEqual(self.ex._top_review_pending, [])
        fr_signals = [(args, kw) for args, kw in emitted if kw.get("guidance_id") == french["id"]]
        kinds = [args[2] for args, _ in fr_signals]
        self.assertIn(goal_mod.MSG_GUIDANCE_QUEUED, kinds)
        self.assertNotIn(goal_mod.MSG_CHITCHAT, kinds)

    def test_worker_replan_and_stale_requeue_keys_do_not_touch_queued_french(self):
        from app.agent.api.session.guidance_queue import move_guidance_to_standby, standby_snapshot
        stop_signal = {}
        french = enqueue_guidance(stop_signal, "在弄一个法语的吧")
        # 法语已转入后备队列，不在 _top_review_pending 中；韩语采纳变更仍在待复核中
        move_guidance_to_standby(stop_signal, french["id"])
        self.ex._record_adopted_guidance(
            {"id": "gd_ko", "content": "改成韩语吧，不要英语了"}, "master:m/worker:w/executor:e1"
        )
        emitted = []
        step = {"biz": 0}

        def request_seq(**kwargs):
            if _is_router_request(kwargs):
                return "reply_guidance", {"reply": "无需处理"}, None
            step["biz"] += 1
            if step["biz"] == 1:
                # 模拟模型幻觉把已排队法语 id 又填进 requeue_guidance，并夹带 guidance_reply
                return "replan_task", {
                    "main_task": "制作韩语高级教学PPT",
                    "indicators": [{"id": "I1", "text": "韩语高级教学主题", "hardness": "hard"}],
                    "task_plan": [{"id": "1", "description": "生成韩语PPT", "output_type": "交付"}],
                    "top_review_note": "韩语替换英语。",
                    "requeue_guidance": [french["id"]],
                    "guidance_reply": "错误夹带的回复，不应消费任何指导。",
                }, None
            return "work_fail", {"reason": "测试结束"}, None

        self.ex._request_first_tool_call = request_seq
        with mock.patch.object(goal_mod.skill_manager, "execute",
                               return_value={"success": True, "data": "ok", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory", return_value=(904, [1], [])), \
                mock.patch.object(self.ex, "_run_user_chat", return_value="当前正在处理韩语任务。"), \
                mock.patch.object(self.ex, "_emit_assistant_message",
                                  side_effect=lambda *a, **k: emitted.append((a, k)) or {"message_id": "m1"}):
            success, _ = self.ex._worker_loop(
                realtask="制作英语高级教学PPT", main_task="制作英语高级教学PPT", main_task_id=1,
                indicators="英语高级教学主题",
                task_plan=[{"id": "T1", "description": "生成英语PPT", "output_type": "交付"}],
                history=[_history_item()], stop_signal=stop_signal, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[],
                stream_callback=lambda *a, **k: False,
                guidance_path="master:m",
            )

        self.assertFalse(success)
        snap = standby_snapshot(stop_signal)
        self.assertEqual([(x.get("id"), x.get("content")) for x in snap], [(french["id"], "在弄一个法语的吧")])
        # 法语绝不能收到 chitchat 信号，也不应因未匹配的 requeue 再发一次 queued
        fr_signals = [(args, kw) for args, kw in emitted if kw.get("guidance_id") == french["id"]]
        self.assertEqual(fr_signals, [])
        self.assertFalse(any(x.get("id") == french["id"] for x in self.ex._adopted_guidances))
        self.assertEqual(self.ex._top_review_pending, [])
        self.assertEqual(self.ex._worker_replan_result["main_task"], "制作韩语高级教学PPT")

    def test_master_finalize_uses_worker_replanned_task_and_indicators(self):
        ko_inds = [{"id": "I2", "text": "PPT 内容为韩语高级教学主题", "hardness": "hard"}]

        def fake_worker(**kwargs):
            # 模拟 worker 内部 replan_task 后更新了局部 main_task / indicators
            self.ex._worker_replan_result = {"main_task": "用 python-pptx 制作韩语高级教学PPT", "indicators": ko_inds}
            return True, _history_item("韩语高级教学PPT已生成并通过校验")

        self.ex._request_first_tool_call = mock.Mock(return_value=(
            "plan_task", {
                "main_task": "用 python-pptx 制作英语高级教学PPT",
                "indicators": [{"id": "I2", "text": "PPT 内容为英语高级教学主题", "hardness": "hard"}],
                "task_plan": [{"id": "T1", "description": "生成英语PPT", "output_type": "交付"}],
            }, None
        ))
        self.ex._master_finalize_and_inspect = mock.Mock(return_value=(True, _history_item("韩语终稿")))
        with mock.patch.object(goal_mod.skill_manager, "get_all_tool_info", return_value=[]), \
                mock.patch.object(self.ex, "_worker_loop", side_effect=fake_worker):
            success, _ = self.ex.execute_subtask(
                task="制作一个英语高级教学PPT", task_id=1, parent_uplevel=[_history_item()],
                depth=0, stop_signal={}, uplevel_task_plan_num=0, tool_schema_list=[],
                stream_callback=lambda *a, **k: False,
            )

        self.assertTrue(success)
        kw = self.ex._master_finalize_and_inspect.call_args.kwargs
        self.assertEqual(kw["task"], "用 python-pptx 制作韩语高级教学PPT")
        self.assertEqual(kw["indicators"], ko_inds)


class UserChatAndHardcodedLeakTest(unittest.TestCase):
    """user_chat 独立通路（不进任何 task）与硬编码 thinking / tree 不外泄验证。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_user_chat_leak", stream=False)
        self.ex._inspect_submission = mock.Mock(return_value=_pass_verdict())
        self.ex._ai_recall_for_node = mock.Mock(return_value=[
            {"content": "[原文]\n用户之前问过香蕉颜色", "id": "mem-1-x"}
        ])
        self.ex._ai_write = mock.Mock()
        self.ex.logger = mock.Mock()

    def test_user_chat_fallback_never_becomes_task_or_queue(self):
        from app.agent.api.session.guidance_queue import standby_snapshot
        stop_signal = {}
        enqueue_guidance(stop_signal, "香蕉是什么颜色的？")
        emitted = []
        self.ex._request_first_tool_call = mock.Mock(return_value=("reply_guidance", {}, None))

        with mock.patch.object(goal_mod, "chat_completions", side_effect=RuntimeError("llm down")), \
                mock.patch.object(goal_mod.skill_manager, "execute") as exec_mock, \
                mock.patch.object(self.ex, "_emit_assistant_message",
                                  side_effect=lambda *a, **k: emitted.append((a, k)) or None):
            res = self.ex._process_guidance_pre_step(
                stage="executor", node_path="m/w/e1", plan_context={"root_task": "做韩语课件", "plans": []},
                task="写脚本", indicators="I1", stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False, depth=1,
            )

        self.assertIsNone(res)
        exec_mock.assert_not_called()
        self.assertEqual(stop_signal["_user_guidance_queue"].pending_count(), 0)
        self.assertEqual(standby_snapshot(stop_signal), [])
        self.assertEqual(self.ex._adopted_guidances, [])
        self.assertEqual(self.ex._top_review_pending, [])
        chitchat = [args for args, _ in emitted if len(args) >= 3 and args[2] == goal_mod.MSG_CHITCHAT]
        self.assertEqual(len(chitchat), 1)
        self.assertEqual(chitchat[0][1], self.ex._USER_CHAT_FALLBACK_REPLY)

    def test_user_chat_context_has_recall_and_snapshot_and_pure_prompt(self):
        self.ex._original_user_msg = "制作韩语高级教学PPT"
        captured_prompts = []

        def fake_chat(**kwargs):
            captured_prompts.append(kwargs)
            return {"choices": [{"message": {"content": "香蕉是黄色的。"}}], "usage": {}}

        with mock.patch.object(goal_mod, "chat_completions", side_effect=fake_chat):
            ans = self.ex._run_user_chat(
                "香蕉是什么颜色的？",
                stop_signal={},
                plan_context={
                    "root_task": "制作韩语高级教学PPT",
                    "plans": [{"main_task": "制作韩语高级教学PPT", "items": [{"id": "1"}], "current_index": 0}],
                },
            )
        self.assertEqual(ans, "香蕉是黄色的。")
        kw = captured_prompts[0]
        self.assertIsNone(kw.get("tools"))
        sys_text = kw["messages"][0]["content"]
        user_text = kw["messages"][1]["content"]
        self.assertIn("直接面向用户本人", sys_text)
        self.assertIn("用户之前问过香蕉颜色", user_text)  # 完整记忆召回内容进入上下文
        self.assertIn("当前总目标：制作韩语高级教学PPT", user_text)  # 极短实时快照进入上下文
        self.assertIn("香蕉是什么颜色的？", user_text)

    def test_worker_finalize_tree_and_thinking_clean(self):
        events = []

        def capture_stream(kind, data, percent=None, extra=None):
            events.append((kind, data))
            return False

        steps = {"n": 0}

        def fake_worker_decision(**kwargs):
            steps["n"] += 1
            if steps["n"] == 1:
                return "start_executor", {
                    "task_description": "生成文件", "indicators": "生成",
                }, None
            return "work_submit", {"finalResp": "已完成交付"}, None

        self.ex._request_first_tool_call = fake_worker_decision
        with mock.patch.object(self.ex, "_executor_loop", return_value=(True, _history_item("生成成功"))), \
                mock.patch.object(goal_mod.skill_manager, "execute",
                                  return_value={"success": True, "data": "ok"}), \
                mock.patch.object(goal_mod.skill_manager, "get_all_tool_info", return_value=[]):
            success, _ = self.ex._worker_loop(
                realtask="做一个课件", main_task="制作韩语教学PPT", main_task_id=1,
                indicators="生成PPT",
                task_plan=[{"id": "T1", "description": "生成韩语PPT", "output_type": "交付"}],
                history=[_history_item()], stop_signal={}, uplevel_task_plan_num=0,
                memory_space=None, depth=1, func_tools=[], stream_callback=capture_stream,
            )
        # 无论 worker 分支细节如何退出，先断言全程未向用户发出内部阶段指令原文
        thinking_texts = [str(d) for k, d in events if k == "thinking"]
        joined_thinking = "\n".join(thinking_texts)
        self.assertNotIn("【终稿提交】", joined_thinking)
        self.assertNotIn("【待规划层复核】", joined_thinking)
        self.assertTrue(success, "worker 应正常完成并返回 success=True")
        tree_payloads = [json.loads(d) for k, d in events if k == "tree"]
        self.assertTrue(tree_payloads, "应至少发出一次 tree 事件")
        last_tree = tree_payloads[-1]
        self.assertTrue(last_tree["subtasks_done"])
        self.assertEqual(last_tree["cur_task"], "")
        self.assertIsNone(last_tree["cur_id"])

    def test_active_node_detail_by_stage(self):
        ex_detail = self.ex._build_active_node_detail(
            stage="executor", task="生成韩语PPT脚本", indicators="文件可打开",
            exec_pure=[
                {"role": "assistant", "content": "准备写脚本",
                 "tool_calls": [{"function": {"name": "myshell", "arguments": '{"command": "python build_ko.py"}'}}]},
                {"role": "tool", "content": "created build_ko.py\nline2"},
            ],
            executed_tool_steps=1, loop_cnt=1, recent_tool_names=["myshell"],
        )
        self.assertIn("python build_ko.py", ex_detail)
        self.assertIn("created build_ko.py line2", ex_detail)
        self.assertIn("已执行工具步数：1", ex_detail)
        self.assertIn("myshell", ex_detail)

        wk_detail = self.ex._build_active_node_detail(
            stage="worker", task="制作课件", indicators="3页以上",
            task_plan=[
                {"id": "T1", "description": "已完成大纲细节XYZ", "output_type": "文档"},
                {"id": "T2", "description": "制作韩语页面", "output_type": "交付"},
                {"id": "T3", "description": "整体校对"},
            ],
            task_ptr=1, error_history=[{"content": "字体回退失败报错"}],
        )
        self.assertIn("第 2/3 项", wk_detail)
        self.assertIn("正在推进的当前子任务：制作韩语页面", wk_detail)
        self.assertIn("整体校对", wk_detail)  # 仅接下来 1~2 项
        self.assertNotIn("已完成大纲细节XYZ", wk_detail)  # 已完成历史子任务细节不倾倒
        self.assertIn("字体回退失败报错", wk_detail)

        ms_detail = self.ex._build_active_node_detail(
            stage="master", task="总目标", indicators="", failure_reasons=["素材缺失"], attempt=1,
        )
        self.assertIn("第 2 轮", ms_detail)
        self.assertIn("素材缺失", ms_detail)

    def test_user_chat_receives_live_executor_trace_via_guidance(self):
        stop_signal = {}
        captured_prompts = []
        state = {"router_or_main": 0}

        def fake_request(**kwargs):
            tools = [((t.get("function") or {}).get("name")) for t in (kwargs.get("tools") or [])]
            if "reply_guidance" in tools:  # 前置分流路由请求
                return "reply_guidance", {}, None
            state["router_or_main"] += 1
            if state["router_or_main"] == 1:
                return "myshell", {"command": "python live_demo.py"}, None
            return "execution_submit", {"result": "任务完成"}, None

        def fake_exec(**kw):
            # 第一条工具执行后，用户才发来提问；下一轮循环顶部分流时已有真实轨迹
            enqueue_guidance(stop_signal, "你刚才在跑什么命令？")
            return {"success": True, "data": "live_demo.py written", "error_message": None}

        def fake_chat(**kwargs):
            captured_prompts.append(kwargs)
            return {"choices": [{"message": {"content": "我刚才在运行生成脚本。"}}], "usage": {}}

        self.ex._request_first_tool_call = fake_request
        self.ex._verify_tool_call_safety = mock.Mock(return_value=True)
        with mock.patch.object(goal_mod.skill_manager, "execute", side_effect=fake_exec), \
                mock.patch.object(self.ex, "_ai_recall_for_node", return_value=[]), \
                mock.patch.object(goal_mod, "chat_completions", side_effect=fake_chat), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory", return_value=(902, [1], [])), \
                mock.patch.object(self.ex, "_emit_assistant_message", return_value=None):
            success, _ = self.ex._executor_loop(
                cur_task="生成演示脚本", indicators="生成py文件", depth=1, func_tools=[],
                full_history=[], memory_space=None, stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False,
            )

        self.assertTrue(success)
        self.assertEqual(len(captured_prompts), 1)
        user_text = captured_prompts[0]["messages"][1]["content"]
        self.assertIn("python live_demo.py", user_text)
        self.assertIn("live_demo.py written", user_text)
        self.assertIn("已执行工具步数：1", user_text)
        self.assertIn("具体执行操作环节", user_text)

    def test_executor_over_limit_returns_scene_digest_for_retry(self):
        self.ex.max_retry_cnt = 50
        self.ex._verify_tool_call_safety = mock.Mock(return_value=True)
        self.ex._request_first_tool_call = mock.Mock(
            side_effect=[("fileio", {"path": f"E:/work/script_{i}.py"}, None) for i in range(10)]
        )
        real_get_config = goal_mod.get_config

        def fake_get_config(key, *a, **kw):
            if key == "agent.executor.max_tool_iterations":
                return 3
            if key == "agent.executor.repeat_shortcut_count":
                return 999  # 本测试专测超限现场回传，屏蔽既有重复短路提前退出
            if key == "agent.executor.history_compression_threshold_token":
                return 10_000_000
            return real_get_config(key, *a, **kw)

        with mock.patch.object(goal_mod, "get_config", side_effect=fake_get_config), \
                mock.patch.object(self.ex, "_ai_recall_for_node", return_value=[]), \
                mock.patch.object(goal_mod.skill_manager, "execute",
                                  return_value={"success": True, "data": "written ok", "error_message": None}), \
                mock.patch.object(goal_mod.memory_bridge, "write_memory", return_value=(905, [1], [])):
            success, item = self.ex._executor_loop(
                cur_task="生成日语PPT", indicators="输出PPT", depth=1, func_tools=[],
                full_history=[], memory_space=None, stop_signal={},
                stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        content = item["content"]
        self.assertIn("超过最大迭代次数", content)
        self.assertIn("本轮已执行现场", content)
        self.assertIn("script_0.py", content)
        self.assertIn("已执行工具步数", content)


class TokenStatsAndDigestTest(unittest.TestCase):
    """token / 调用次数统计不受消费方提前 break 影响，动作摘要保留后续指标自检线索。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_token_stats", stream=False)
        self.ex.logger = mock.Mock()
        self.tools = [{"type": "function", "function": {"name": "shell", "parameters": {"type": "object"}}}]
        self.msgs = [{"role": "user", "content": "hi"}]

    @staticmethod
    def _tool_resp(total_tokens, usage_override=None):
        usage = {"total_tokens": total_tokens} if usage_override is None else usage_override
        return {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "shell", "arguments": '{"command": "echo ok"}'},
                    }],
                }
            }],
            "usage": usage,
        }

    @staticmethod
    def _text_resp(total_tokens):
        return {
            "choices": [{"message": {"content": "plain text answer", "tool_calls": None}}],
            "usage": {"total_tokens": total_tokens},
        }

    def test_nonstream_tool_call_break_still_counts_tokens_and_call(self):
        with mock.patch.object(goal_mod, "chat_completions", return_value=self._tool_resp(1234)):
            name, args, err = self.ex._request_first_tool_call(
                messages=self.msgs, tools=self.tools, stream=False,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertIsNone(err)
        self.assertEqual(name, "shell")
        self.assertEqual(args, {"command": "echo ok"})
        self.assertEqual(self.ex.llm_call_count, 1)
        self.assertEqual(self.ex.llm_total_tokens, 1234)
        self.assertGreater(self.ex.llm_total_time, 0)

    def test_nonstream_tool_break_and_text_completion_count_each_once(self):
        with mock.patch.object(
            goal_mod, "chat_completions",
            side_effect=[self._tool_resp(1000), self._text_resp(500)],
        ):
            self.ex._request_first_tool_call(
                messages=self.msgs, tools=self.tools, stream=False,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
            name, _, err = self.ex._request_first_tool_call(
                messages=self.msgs, tools=self.tools, stream=False,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertIsNone(name)
        self.assertIn("文本内容而非工具调用", err or "")
        self.assertEqual(self.ex.llm_call_count, 2)
        self.assertEqual(self.ex.llm_total_tokens, 1500)

    def test_nonstream_none_usage_never_crashes_or_blocks_tool_call(self):
        with mock.patch.object(
            goal_mod, "chat_completions", return_value=self._tool_resp(0, usage_override=None)
        ):
            name, _, err = self.ex._request_first_tool_call(
                messages=self.msgs, tools=self.tools, stream=False,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertIsNone(err)
        self.assertEqual(name, "shell")
        self.assertEqual(self.ex.llm_call_count, 1)
        self.assertEqual(self.ex.llm_total_tokens, 0)

    def test_stream_tool_break_and_midstream_error_settle_once(self):
        sse_chunks = [
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"t1","function":{"name":"shell","arguments":"{\\"command\\":\\"echo ok\\"}"}}]}}]}\n\n',
            'data: {"choices":[{"delta":{}}],"usage":{"total_tokens":777}}\n\n',
            "data: [DONE]\n\n",
        ]
        with mock.patch.object(goal_mod, "get_config", return_value={"enable_thinking": True}), \
                mock.patch.object(goal_mod, "chat_completions_stream", return_value=iter(sse_chunks)):
            name, _, err = self.ex._request_first_tool_call(
                messages=self.msgs, tools=self.tools, stream=True,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertIsNone(err)
        self.assertEqual(name, "shell")
        self.assertEqual(self.ex.llm_call_count, 1)
        self.assertEqual(self.ex.llm_total_tokens, 777)
        time_after_ok = self.ex.llm_total_time
        self.assertGreater(time_after_ok, 0)

        def broken_stream():
            yield 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise RuntimeError("stream connection cut")

        with mock.patch.object(goal_mod, "get_config", return_value={"enable_thinking": True}), \
                mock.patch.object(goal_mod, "chat_completions_stream", return_value=broken_stream()):
            self.ex._request_first_tool_call(
                messages=self.msgs, tools=self.tools, stream=True,
                stop_signal={}, stream_callback=lambda *a, **k: False,
            )
        self.assertEqual(self.ex.llm_call_count, 2)
        self.assertEqual(self.ex.llm_total_tokens, 777)
        self.assertGreater(self.ex.llm_total_time, time_after_ok)

    def test_digest_actions_keeps_later_indicator_evidence_and_total_cap(self):
        result_text = (
            "已生成目标文件，路径为 /tmp/demo.pptx。"
            + "前置说明与I1/I2核验细节占位。" * 22
            + "\nI6：回读检测 overlaps=0 out=0 ea_missing=0（东亚字体已设置）。"
        )
        self.assertGreater(len(result_text), 300)
        digest = self.ex._digest_actions([{"role": "assistant", "content": result_text}])
        self.assertIn("overlaps=0", digest)
        self.assertIn("ea_missing=0", digest)

        many_items = [{"role": "assistant", "content": "x" * 2000} for _ in range(36)]
        self.assertLessEqual(len(self.ex._digest_actions(many_items)), 6000)


if __name__ == "__main__":
    unittest.main()
