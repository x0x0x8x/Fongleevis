"""用户主动软中断（soft interrupt）编排传播与路由登记单元测试。

运行方式（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.session.test_soft_interrupt -v
"""
import json
import unittest
from unittest import mock

from fastapi import HTTPException

from app.agent.api.session import goal_orchestrator as goal_mod
from app.agent.api.session.goal_orchestrator import GoalDrivenExecutor

_WRITE_MEM_PATCHER = None


def setUpModule():
    """模块级兜底：拦截记忆提炼写入，避免漏局部 mock 时真发 LLM 请求（占位 key 401 重试卡死/真 key 写脏数据）。"""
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


class SoftInterruptExecutorTest(unittest.TestCase):
    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_soft_interrupt", stream=False)
        self.ex._artifact_counter = 0
        self.ex.stream = False
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])

    def test_executor_detects_interrupt_before_llm(self):
        stop_signal = {"interrupt_requested": True, "interrupt_reason": "用户点击中断"}
        called = {"request": 0}

        def fake_request(**kwargs):
            called["request"] += 1
            return None, None, "should not be called"

        self.ex._request_first_tool_call = fake_request
        success, item = self.ex._executor_loop(
            cur_task="整理季度数据",
            indicators="输出汇总",
            depth=1,
            func_tools=[],
            full_history=[_history_item()],
            memory_space=None,
            stop_signal=stop_signal,
            stream_callback=lambda *a, **k: False,
        )
        self.assertFalse(success)
        self.assertEqual(called["request"], 0)
        self.assertTrue(item.get("interrupted"))
        self.assertIn("已响应你的中断请求", item["content"])
        self.assertIn("整理季度数据", item["content"])
        meta = item["interrupt_meta"]
        self.assertEqual(meta["stage"], "executor")
        self.assertEqual(meta["executor_progress"]["tool_steps"], 0)

    def test_executor_gap_after_llm_does_not_execute_tool(self):
        stop_signal = {}
        request_count = {"n": 0}

        def fake_request(**kwargs):
            request_count["n"] += 1
            # 模拟用户在 LLM 返回工具调用时点了中断
            stop_signal["interrupt_requested"] = True
            return "fileio", {"operation": "read"}, None

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(goal_mod.skill_manager, "execute") as exec_mock:
            success, item = self.ex._executor_loop(
                cur_task="读取配置",
                indicators="",
                depth=1,
                func_tools=[],
                full_history=[_history_item()],
                memory_space=None,
                stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        self.assertEqual(request_count["n"], 1)
        exec_mock.assert_not_called()
        self.assertTrue(item.get("interrupted"))
        self.assertIn("after_llm", item["interrupt_meta"]["executor_progress"]["phase"])

    def test_executor_interrupt_after_tool_records_progress(self):
        stop_signal = {}
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return "fileio", {"operation": "read"}, None
            return "fileio", {"operation": "read"}, None

        self.ex._request_first_tool_call = fake_request

        def fake_execute(**kwargs):
            # 模拟工具执行期间用户点了中断
            stop_signal["interrupt_requested"] = True
            return {"success": True, "data": "ok", "error_message": None}

        with mock.patch.object(goal_mod.skill_manager, "execute", side_effect=fake_execute):
            success, item = self.ex._executor_loop(
                cur_task="读取配置",
                indicators="",
                depth=1,
                func_tools=[],
                full_history=[_history_item()],
                memory_space=None,
                stop_signal=stop_signal,
                stream_callback=lambda *a, **k: False,
            )
        self.assertFalse(success)
        self.assertEqual(calls["n"], 1)
        self.assertTrue(item.get("interrupted"))
        ep = item["interrupt_meta"]["executor_progress"]
        self.assertEqual(ep["tool_steps"], 1)
        self.assertEqual(ep["recent_tools"], ["fileio"])
        self.assertEqual(ep["phase"], "after_tool")
        self.assertIn("最近动作：fileio", item["content"])


class SoftInterruptPropagationTest(unittest.TestCase):
    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_soft_interrupt_prop", stream=False)
        self.ex._artifact_counter = 0
        self.ex.stream = False
        self.ex._ai_recall_for_node = mock.Mock(return_value=[])

    def test_worker_propagates_executor_interrupt_with_progress(self):
        stop_signal = {}
        task_plan = [
            {"id": 1, "description": "第一步：收集数据", "output_type": "text"},
            {"id": 2, "description": "第二步：生成报告", "output_type": "交付物"},
        ]

        def fake_request(**kwargs):
            return "start_executor", {"indicators": "完成第一步"}, None

        def fake_executor(**kwargs):
            stop_signal["interrupt_requested"] = True
            return False, self.ex._make_interrupt_item({
                "stage": "executor",
                "executor_progress": {
                    "current_task": "第一步：收集数据",
                    "tool_steps": 2,
                    "recent_tools": ["fileio", "shell"],
                    "phase": "after_tool",
                },
            })

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_executor_loop", side_effect=fake_executor), \
                mock.patch.object(self.ex, "_inspect_submission") as inspect_mock:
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
        inspect_mock.assert_not_called()
        self.assertFalse(success)
        self.assertTrue(item.get("interrupted"))
        meta = item["interrupt_meta"]
        self.assertEqual(meta["stage"], "worker")
        self.assertEqual(meta["main_task"], "整理数据")
        self.assertEqual(meta["worker_progress"]["completed"], 0)
        self.assertEqual(meta["worker_progress"]["total"], 2)
        self.assertEqual(meta["worker_progress"]["current_task"], "第一步：收集数据")
        self.assertEqual(len(meta["worker_progress"]["remaining"]), 2)
        self.assertIn("任务清单进度：已完成 0/2 项", item["content"])
        self.assertIn("当前执行任务：第一步：收集数据", item["content"])

    def test_master_propagates_worker_interrupt_without_retry(self):
        stop_signal = {}
        plan_args = {
            "main_task": "整理数据",
            "indicators": "完成报告",
            "task_plan": [{"description": "第一步", "output_type": "text"}],
            "relevant_tools": [],
        }
        request_calls = {"n": 0}

        def fake_request(**kwargs):
            request_calls["n"] += 1
            return "plan_task", plan_args, None

        child_item = self.ex._make_interrupt_item({
            "stage": "worker",
            "main_task": "整理数据",
            "worker_progress": {
                "completed": 1,
                "total": 2,
                "current_task": "第二步",
                "remaining": ["第二步"],
            },
        })

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_worker_loop", return_value=(False, child_item)) as worker_mock:
            success, item = self.ex.execute_subtask(
                task="整理数据",
                task_id=0,
                parent_uplevel=[],
                depth=0,
                stop_signal=stop_signal,
                uplevel_task_plan_num=0,
                tool_schema_list=[],
                stream_callback=lambda *a, **k: False,
                memory_space=None,
            )
        self.assertFalse(success)
        self.assertEqual(request_calls["n"], 1)
        self.assertTrue(item.get("interrupted"))
        meta = item["interrupt_meta"]
        self.assertEqual(meta["stage"], "master")
        self.assertEqual(meta["master_task"], "整理数据")
        self.assertEqual(meta["worker_progress"]["completed"], 1)
        self.assertIn("已完成 1/2 项", item["content"])
        worker_mock.assert_called_once()

    def test_master_detects_interrupt_before_decision(self):
        stop_signal = {"interrupt_requested": True}
        called = {"n": 0}

        def fake_request(**kwargs):
            called["n"] += 1
            return None, None, "should not be called"

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_worker_loop") as worker_mock:
            success, item = self.ex.execute_subtask(
                task="生成周报",
                task_id=0,
                parent_uplevel=[],
                depth=0,
                stop_signal=stop_signal,
                uplevel_task_plan_num=0,
                tool_schema_list=[],
                stream_callback=lambda *a, **k: False,
                memory_space=None,
            )
        self.assertFalse(success)
        self.assertEqual(called["n"], 0)
        worker_mock.assert_not_called()
        self.assertTrue(item.get("interrupted"))
        self.assertIn("生成周报", item["content"])


class SoftInterruptRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.agent import routes as agent_routes
        cls.routes = agent_routes

    def setUp(self):
        # 路由中断逻辑本身与模型 key 无关；隔离 ConfigGuard 因占位 key 触发的 503 以便单测路由行为
        self._guard_patcher = mock.patch.object(self.routes, "_config_guard_block", return_value=None)
        self._guard_patcher.start()

    def tearDown(self):
        self._guard_patcher.stop()
        with self.routes.active_turns_lock:
            self.routes.active_turns.clear()

    def test_interrupt_sets_signal_for_active_turn(self):
        signal = {}
        self.routes._register_active_turn("sess-1", signal)
        resp = self.routes.interrupt_task(
            self.routes.InterruptTaskRequest(session_id="sess-1", reason="测试中断")
        )
        payload = json.loads(resp.body)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["active_turns"], 1)
        self.assertTrue(signal.get("interrupt_requested"))
        self.assertEqual(signal.get("interrupt_reason"), "测试中断")

        # 重复请求幂等
        resp2 = self.routes.interrupt_task(self.routes.InterruptTaskRequest(session_id="sess-1"))
        self.assertTrue(json.loads(resp2.body)["success"])
        self.assertEqual(signal.get("interrupt_reason"), "用户主动请求中断")

    def test_interrupt_without_active_turn_returns_404(self):
        with self.assertRaises(HTTPException) as ctx:
            self.routes.interrupt_task(
                self.routes.InterruptTaskRequest(session_id="no-such-session")
            )
        self.assertEqual(ctx.exception.status_code, 404)

        with self.assertRaises(HTTPException) as ctx:
            self.routes.interrupt_task(self.routes.InterruptTaskRequest(session_id=" ", reason="x"))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_unregister_removes_only_target_signal(self):
        s1, s2 = {}, {}
        self.routes._register_active_turn("sess-2", s1)
        self.routes._register_active_turn("sess-2", s2)
        self.routes._unregister_active_turn("sess-2", s1)
        with self.routes.active_turns_lock:
            remains = list(self.routes.active_turns.get("sess-2", []))
        self.assertEqual(remains, [s2])
        self.routes._unregister_active_turn("sess-2", s2)
        with self.routes.active_turns_lock:
            self.assertNotIn("sess-2", self.routes.active_turns)


if __name__ == "__main__":
    unittest.main()
