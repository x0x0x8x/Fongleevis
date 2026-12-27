# -*- coding: utf-8 -*-
"""AI 记忆写入/召回顺序单元测试。

约定顺序：先召回（已有记忆）→ 带"已召回记忆 + 本次消息"发上下文 → 收到回复后写记忆：
  - master 决策召回时本轮 user_input 尚未入库，不会被当成历史记忆召回；
  - master 首笔回复返回后、下发 worker/executor 前写入 user_input，随后才写
    master_decision 与各执行总结，事件时序为 提问 → 规划 → 执行；
  - 本轮 master 未产出回复（异常/提前中断）时由 process_request finally 兜底写入；
  - 同轮节点返回时写入的记忆（规划/执行总结等）可被后续节点就近召回。

运行方式（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.session.test_memory_order -v
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np

from app.agent.api.session import goal_orchestrator as goal_mod
from app.agent.api.session.goal_orchestrator import GoalDrivenExecutor


class RecallThenWriteOrderTest(unittest.TestCase):
    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_memory_order", stream=False)
        self.ex.stream = False

    def test_user_input_fallback_written_when_master_not_reached(self):
        """process_request：master 未产出回复时（此处整体 mock execute_subtask）finally 兜底写 user_input。"""
        order = []

        def fake_execute_subtask(**kwargs):
            order.append("subtask_start")
            item = {
                "id": "r1", "source": "runtime", "role": "assistant",
                "summary": "ok", "content": "ok", "is_deliverable": True,
                "tool_calls": None, "tool_call_id": None,
            }
            order.append("subtask_end")
            return True, item

        def fake_write(source, material, **kw):
            order.append(f"write:{source}")
            return None

        with mock.patch.object(self.ex, "execute_subtask", side_effect=fake_execute_subtask), \
                mock.patch.object(self.ex, "_ai_write", side_effect=fake_write), \
                mock.patch.object(goal_mod.memory_bridge, "capture_recall_watermark") as cap_mock, \
                mock.patch.object(goal_mod.skill_manager, "get_all_tool_descriptions", return_value=[]):
            success, _ = self.ex.process_request(
                "你好", memory_space=None, stream=False,
                stream_callback=lambda *a, **k: False,
            )

        self.assertTrue(success)
        self.assertEqual(order, ["subtask_start", "subtask_end", "write:user_input"])
        self.assertIsNone(self.ex._memory_watermark)
        cap_mock.assert_not_called()

    def test_user_input_written_after_master_reply_before_worker(self):
        """master 回复返回后立即写 user_input，再写 master_decision、再进入 worker，且整轮只写一次。"""
        order = []
        plan_args = {
            "main_task": "整理数据",
            "indicators": "完成报告",
            "task_plan": [{"description": "第一步", "output_type": "text"}],
            "relevant_tools": [],
        }

        def fake_request(**kwargs):
            order.append("master_llm")
            return "plan_task", plan_args, None

        def fake_write(source, material, **kw):
            order.append(f"write:{source}")
            return None

        def fake_worker(**kwargs):
            order.append("worker_start")
            return True, {
                "id": "w1", "source": "runtime", "role": "assistant",
                "summary": "done", "content": "done", "is_deliverable": True,
                "tool_calls": None, "tool_call_id": None,
            }

        self.ex._pending_user_input_text = "分析项目"
        self.ex._user_input_written = False
        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_ai_write", side_effect=fake_write), \
                mock.patch.object(self.ex, "_worker_loop", side_effect=fake_worker), \
                mock.patch.object(self.ex, "_master_finalize_and_inspect",
                                  return_value=(True, {
                                      "id": "f1", "source": "runtime", "role": "assistant",
                                      "summary": "done", "content": "done", "is_deliverable": True,
                                      "tool_calls": None, "tool_call_id": None,
                                  })), \
                mock.patch.object(self.ex, "_ai_recall_for_node", return_value=[]):
            success, _ = self.ex.execute_subtask(
                task="分析项目", task_id=0, parent_uplevel=[], depth=0,
                stop_signal={}, uplevel_task_plan_num=0, tool_schema_list=[],
                stream_callback=lambda *a, **k: False, memory_space=None,
            )

        self.assertTrue(success)
        self.assertEqual(
            order[:3],
            ["master_llm", "write:user_input", "write:master_decision"],
        )
        self.assertLess(order.index("write:user_input"), order.index("worker_start"))
        self.assertEqual(order.count("write:user_input"), 1)
        self.assertTrue(self.ex._user_input_written)

    def test_direct_reply_writes_request_and_reply_pair(self):
        """tool_for_chat_resp 直接回复：user_input 与 assistant_reply 成对写入，且提问只写一次。"""
        writes = []

        def fake_request(**kwargs):
            return "tool_for_chat_resp", {"response": "你好"}, None

        self.ex._pending_user_input_text = "你好"
        self.ex._user_input_written = False
        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_ai_write", side_effect=lambda s, m, **kw: writes.append((s, m))), \
                mock.patch.object(self.ex, "_ai_recall_for_node", return_value=[]):
            success, item = self.ex.execute_subtask(
                task="你好", task_id=0, parent_uplevel=[], depth=0,
                stop_signal={}, uplevel_task_plan_num=0, tool_schema_list=[],
                stream_callback=lambda *a, **k: False, memory_space=None,
            )

        self.assertTrue(success)
        self.assertEqual(item.get("content"), "你好")
        self.assertEqual(writes, [("user_input", "你好"), ("assistant_reply", "你好")])

    def test_ai_recall_passes_no_watermark(self):
        """节点召回不传水位：本轮先前节点写入的记忆可被后续节点就近召回。"""
        captured = {}

        def fake_ctx(session_id, watermark=None, include_event_ids=None):
            captured["ctx_watermark"] = watermark
            return ""

        def fake_recall(session_id, task, recent_context="", watermark=None,
                        include_event_ids=None):
            captured["recall_watermark"] = watermark
            return []

        with mock.patch.object(goal_mod.memory_bridge, "is_ai", return_value=True), \
                mock.patch.object(goal_mod.memory_bridge, "get_recent_memory_context",
                                  side_effect=fake_ctx), \
                mock.patch.object(goal_mod.memory_bridge, "recall_memories",
                                  side_effect=fake_recall):
            self.ex._ai_recall_for_node("查询任务", [])

        self.assertIsNone(captured.get("ctx_watermark"))
        self.assertIsNone(captured.get("recall_watermark"))

    def test_same_turn_memory_recallable_without_watermark(self):
        """无水位时，同轮后写入的节点输出可被后续召回（距离=刚写入）。"""
        from app.agent.api.memory_manager_src.ai_memory import AIMemoryEngine

        tmpdir = tempfile.mkdtemp(prefix="memory_order_")
        try:
            dim = 8

            def enc(text: str):
                v = np.zeros(dim, dtype=np.float32)
                for i, ch in enumerate(str(text)):
                    v[i % dim] += (ord(ch) % 7) + 1
                n = float(np.linalg.norm(v))
                return v / n if n > 1e-9 else v

            engine = AIMemoryEngine(
                space_id="test_memory_order_space",
                db_path=os.path.join(tmpdir, "ai.db"),
                faiss_dir=os.path.join(tmpdir, "idx"),
                encoder=enc,
                dim=dim,
                degrade_warning=False,
            )
            engine.write("历史用户输入", [{"content": "历史任务记忆", "type": 0}])
            # 模拟同轮节点返回后写入的规划/执行总结（不传 before_event_id）
            e_same, _, _ = engine.write(
                "主任务+验收指标+拆解计划",
                [{"content": "拆解计划记忆", "type": 0}],
            )
            hits = engine.recall(query_text=["拆解计划"], include_recent=True, recent_n=5)
            self.assertTrue(any(int(h.get("event_id") or -1) == e_same for h in hits))
            ctx = engine.get_recent_memory_context(800)
            self.assertIn("拆解计划记忆", ctx)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class WorkerMemoryPairTest(unittest.TestCase):
    """worker 编排请求与验收失败须成对/留痕写入记忆。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_memory_order_worker", stream=False)
        self.ex.stream = False
        self.ex._artifact_counter = 0

    @staticmethod
    def _plan():
        return [{"id": 1, "description": "第一步：收集数据", "output_type": "交付"}]

    @staticmethod
    def _item(content="ok"):
        return {
            "id": "e1", "source": "runtime", "role": "assistant",
            "summary": content, "content": content, "is_deliverable": True,
            "tool_calls": None, "tool_call_id": None,
        }

    @staticmethod
    def _verdict(ok=True, reason="通过"):
        return {
            "pass": bool(ok), "summary": reason,
            "items": [], "hard_items": [], "soft_items": [],
            "fail_items": [] if ok else [{"id": "I1", "target": reason, "issue": reason, "verdict": "fail"}],
            "unverified_items": [],
        }

    def _run(self, fake_request, writes, validate=(True, "ok", "done"), exec_seq=None):
        seq = list(exec_seq or [])

        def fake_exec(**kwargs):
            if seq:
                return seq.pop(0)
            return True, self._item()

        def wrapped_request(**kwargs):
            tool_names = {
                (t.get("function") or {}).get("name") for t in (kwargs.get("tools") or [])
            }
            if "work_submit" in tool_names and "start_executor" not in tool_names:
                return "work_submit", {"finalResp": "最终交付"}, None
            return fake_request(**kwargs)

        self.ex._request_first_tool_call = wrapped_request
        with mock.patch.object(self.ex, "_ai_write",
                               side_effect=lambda s, m, **kw: writes.append((s, m))), \
                mock.patch.object(self.ex, "_executor_loop", side_effect=fake_exec), \
                mock.patch.object(self.ex, "_inspect_submission",
                                  return_value=self._verdict(validate[0], validate[1])):
            return self.ex._worker_loop(
                realtask="整理数据", main_task="整理数据", main_task_id=1,
                indicators="完成报告", task_plan=self._plan(), history=[],
                stop_signal={}, uplevel_task_plan_num=0, memory_space=None,
                depth=1, func_tools=[], stream_callback=lambda *a, **k: False,
            )

    def test_worker_start_executor_writes_trigger_and_decision(self):
        """worker 下发执行请求 = 诱因（计划项位置）+ 决策；与 executor 响应成对。"""
        writes = []
        success, _ = self._run(
            lambda **kwargs: ("start_executor", {"indicators": "输出数据清单"}, None),
            writes,
        )
        self.assertTrue(success)
        wd = [m for s, m in writes if s == "worker_decision"]
        self.assertEqual(len(wd), 1)
        self.assertIn("[worker下发执行]", wd[0])
        self.assertIn("[诱因] 任务流第 1/1 项：第一步：收集数据", wd[0])
        self.assertIn("[决策] 下发执行器", wd[0])
        self.assertIn("输出数据清单", wd[0])

    def test_worker_retry_request_carries_previous_failure(self):
        """执行器失败后再次下发：新请求的诱因带上前次失败摘要。"""
        writes = []
        exec_seq = [(False, self._item("执行失败: 权限不足")), (True, self._item("ok"))]
        success, _ = self._run(
            lambda **kwargs: ("start_executor", {"indicators": "输出数据清单"}, None),
            writes,
            exec_seq=exec_seq,
        )
        self.assertTrue(success)
        wd = [m for s, m in writes if s == "worker_decision"]
        self.assertEqual(len(wd), 2)
        self.assertIn("前次失败：执行失败: 权限不足", wd[1])

    def test_worker_replan_combines_cause_and_new_plan(self):
        """重规划事件 = 诱因（最近失败）+ 决策（重规划+新指标+新任务流），一条事件。"""
        writes = []
        calls = {"n": 0}

        def fake_request(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return "start_executor", {"indicators": "输出数据清单"}, None
            if calls["n"] == 2:
                return (
                    "replan_task",
                    {
                        "indicators": "新指标",
                        "task_plan": [{"id": 1, "description": "改走只读分析", "output_type": "交付"}],
                    },
                    None,
                )
            return "work_fail", {"reason": "停止"}, None

        exec_seq = [(False, self._item("执行失败: 权限不足"))]
        success, _ = self._run(fake_request, writes, exec_seq=exec_seq)
        self.assertFalse(success)
        wd = [m for s, m in writes if s == "worker_decision"]
        replans = [m for m in wd if "worker重规划" in m]
        self.assertEqual(len(replans), 1)
        msg = replans[0]
        self.assertIn("[诱因] 执行失败: 权限不足", msg)
        self.assertIn("[决策] 重规划任务流", msg)
        self.assertIn("[新验收指标] 新指标", msg)
        self.assertIn("改走只读分析", msg)
        self.assertNotIn("[原因]", msg)

    def test_worker_fail_cap_writes_error(self):
        """执行器连续失败达到上限：补失败响应事件（带最近失败摘要）。"""
        writes = []
        exec_seq = [(False, self._item("执行失败: 权限不足")) for _ in range(3)]
        success, _ = self._run(
            lambda **kwargs: ("start_executor", {"indicators": "输出数据清单"}, None),
            writes,
            exec_seq=exec_seq,
        )
        self.assertFalse(success)
        errs = [m for s, m in writes if s == "execution_error"]
        self.assertTrue(any("失败次数达到上限" in m and "权限不足" in m for m in errs))

    def test_worker_inner_retry_refreshes_error_context_for_worker_and_executor(self):
        """内层 while 重试（不重启外层 attempt）时，Worker 与新 Executor 都能收到上一遍失败原因。"""
        captured_msgs = []
        exec_histories = []

        def fake_request(**kwargs):
            captured_msgs.append(kwargs.get("messages") or [])
            tool_names = {(t.get("function") or {}).get("name") for t in (kwargs.get("tools") or [])}
            if "start_executor" not in tool_names:
                return "work_submit", {"finalResp": "终稿完成"}, None
            return "start_executor", {"indicators": "完成第一步"}, None

        seq = [
            (False, self._item("执行异常，超过最大迭代次数（工具调用达到上限 50）")),
            (True, self._item("ok")),
        ]

        def fake_exec(**kwargs):
            exec_histories.append(kwargs.get("full_history") or [])
            return seq.pop(0)

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_ai_write"), \
                mock.patch.object(self.ex, "_executor_loop", side_effect=fake_exec), \
                mock.patch.object(self.ex, "_inspect_submission", return_value=self._verdict(True)):
            success, _ = self.ex._worker_loop(
                realtask="整理数据", main_task="整理数据", main_task_id=1,
                indicators="完成报告", task_plan=self._plan(), history=[],
                stop_signal={}, uplevel_task_plan_num=0, memory_space=None,
                depth=1, func_tools=[], stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertEqual(len(captured_msgs), 3)  # 两次下发 + 终稿提交
        worker_retry_text = "\n".join(str(m.get("content") or "") for m in captured_msgs[1])
        self.assertIn("工具调用达到上限 50", worker_retry_text)
        exec_retry_text = "\n".join(str(it.get("content") or "") for it in exec_histories[1])
        self.assertIn("工具调用达到上限 50", exec_retry_text)

    def test_executor_history_no_fake_assistant_unfinished_tasks_message(self):
        exec_histories = []
        steps = ["exec", "submit"]

        def fake_request(**kwargs):
            tool_names = {(t.get("function") or {}).get("name") for t in (kwargs.get("tools") or [])}
            want = steps.pop(0) if steps else "submit"
            if want == "exec" and "start_executor" in tool_names:
                return "start_executor", {"indicators": "完成唯一子任务"}, None
            return "work_submit", {"finalResp": "终稿完成"}, None

        def fake_exec(**kwargs):
            exec_histories.append(kwargs.get("full_history") or [])
            return True, self._item("子任务完成")

        self.ex._request_first_tool_call = fake_request
        with mock.patch.object(self.ex, "_ai_write"), \
                mock.patch.object(self.ex, "_executor_loop", side_effect=fake_exec), \
                mock.patch.object(self.ex, "_inspect_submission", return_value=self._verdict(True)):
            success, _ = self.ex._worker_loop(
                realtask="整理数据", main_task="整理数据", main_task_id=1,
                indicators="完成报告", task_plan=self._plan(), history=[],
                stop_signal={}, uplevel_task_plan_num=0, memory_space=None,
                depth=1, func_tools=[], stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        self.assertEqual(len(exec_histories), 1)
        for it in exec_histories[0]:
            c = str(it.get("content") or "")
            self.assertNotIn("未完成的任务列表", c)
            self.assertFalse(it.get("role") == "assistant" and "无未完成任务" in c)

    def test_worker_need_break_down_writes_trigger_and_decision(self):
        """委派拆解请求 = 诱因（计划项位置）+ 决策（委派下级拆解）。"""
        writes = []
        def fake_nd(**kwargs):
            tool_names = {(t.get("function") or {}).get("name") for t in (kwargs.get("tools") or [])}
            if "work_submit" in tool_names and "start_executor" not in tool_names:
                return "work_submit", {"finalResp": "子任务完成"}, None
            return "need_break_down", {}, None

        self.ex._request_first_tool_call = fake_nd
        with mock.patch.object(self.ex, "_ai_write",
                               side_effect=lambda s, m, **kw: writes.append((s, m))), \
                mock.patch.object(self.ex, "execute_subtask",
                                  return_value=(True, self._item("子任务完成"))), \
                mock.patch.object(self.ex, "_inspect_submission",
                                  return_value=self._verdict(True)):
            success, _ = self.ex._worker_loop(
                realtask="整理数据", main_task="整理数据", main_task_id=1,
                indicators="完成报告", task_plan=self._plan(), history=[],
                stop_signal={}, uplevel_task_plan_num=0, memory_space=None,
                depth=1, func_tools=[], stream_callback=lambda *a, **k: False,
            )
        self.assertTrue(success)
        wd = [m for s, m in writes if s == "worker_decision"]
        self.assertEqual(len(wd), 1)
        self.assertIn("[worker委派拆解]", wd[0])
        self.assertIn("[诱因] 任务流第 1/1 项：第一步：收集数据", wd[0])
        self.assertIn("[决策] 委派下级拆解", wd[0])

    def test_worker_validation_failure_writes_error(self):
        writes = []
        success, _ = self._run(
            lambda **kwargs: ("start_executor", {"indicators": "输出数据清单"}, None),
            writes,
            validate=(False, "缺少关键指标", ""),
        )
        self.assertFalse(success)
        errs = [m for s, m in writes if s == "execution_error"]
        self.assertTrue(any("Worker验收失败" in m and "缺少关键指标" in m for m in errs))


class MasterMemoryPairTest(unittest.TestCase):
    """master 决策请求 = 诱因 + 决策；直接回复与失败兜底补响应事件。"""

    def setUp(self):
        self.ex = GoalDrivenExecutor(session_id="test_memory_order_master", stream=False)
        self.ex.stream = False
        self.ex._artifact_counter = 0

    @staticmethod
    def _item(content="ok"):
        return {
            "id": "m1", "source": "runtime", "role": "assistant",
            "summary": content, "content": content, "is_deliverable": True,
            "tool_calls": None, "tool_call_id": None,
        }

    def _call(self, fake_request, writes, task="分析项目", pending="分析项目",
              worker_seq=None, exec_seq=None, finalize_seq=None):
        from contextlib import ExitStack

        self.ex._pending_user_input_text = pending
        self.ex._user_input_written = False
        self.ex._request_first_tool_call = fake_request
        patches = [
            mock.patch.object(self.ex, "_ai_write",
                              side_effect=lambda s, m, **kw: writes.append((s, m))),
            mock.patch.object(self.ex, "_ai_recall_for_node", return_value=[]),
        ]
        if worker_seq is not None:
            patches.append(mock.patch.object(self.ex, "_worker_loop", side_effect=worker_seq))
        if exec_seq is not None:
            patches.append(mock.patch.object(self.ex, "_executor_loop", side_effect=exec_seq))
        if finalize_seq is not None:
            patches.append(mock.patch.object(self.ex, "_master_finalize_and_inspect", side_effect=finalize_seq))
        else:
            patches.append(mock.patch.object(self.ex, "_master_finalize_and_inspect",
                                              side_effect=lambda **kw: (True, self._item("done"))))
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return self.ex.execute_subtask(
                task=task, task_id=0, parent_uplevel=[], depth=0,
                stop_signal={}, uplevel_task_plan_num=0, tool_schema_list=[],
                stream_callback=lambda *a, **k: False, memory_space=None,
            )

    def test_master_plan_trigger_first_and_retry(self):
        """拆解决策：首轮诱因=用户请求，失败重试诱因=上次失败原因；随后写 worker_output 响应。"""
        writes = []
        plan_args = {
            "main_task": "整理数据", "indicators": "完成报告",
            "task_plan": [{"description": "第一步", "output_type": "text"}],
            "relevant_tools": [],
        }
        worker_seq = [
            (False, self._item("Worker失败: 环境异常")),
            (True, self._item("done")),
        ]
        success, _ = self._call(
            lambda **k: ("plan_task", plan_args, None),
            writes,
            worker_seq=worker_seq,
        )
        self.assertTrue(success)
        self.assertEqual(writes[0], ("user_input", "分析项目"))
        mds = [m for s, m in writes if s == "master_decision"]
        self.assertEqual(len(mds), 2)
        self.assertIn("[诱因] 用户请求：分析项目", mds[0])
        self.assertIn("[决策] 拆解任务", mds[0])
        self.assertIn("[诱因] 上次失败：Worker失败: 环境异常（第2次尝试）", mds[1])
        self.assertIn("[决策] 拆解任务", mds[1])
        self.assertTrue(any(s == "worker_output" for s, _ in writes))

    def test_master_final_inspect_failure_not_reported_as_success(self):
        """master 终稿独立验收未通过：如实返回失败且不伪装成功，user_input 只写一次。"""
        writes = []
        args = {"main_task": "整理数据", "indicators": "完成报告"}
        success, item = self._call(
            lambda **k: ("start_executor_simple", args, None),
            writes,
            exec_seq=[(True, self._item("done"))],
            finalize_seq=[
                (False, self._item("验收未通过（同一指标连续被驳回 2 次）：指标不符")),
            ],
        )
        self.assertFalse(success)
        self.assertIn("验收未通过", item.get("content", ""))
        mds = [m for s, m in writes if s == "master_decision"]
        self.assertEqual(len(mds), 1)
        self.assertIn("[诱因] 用户请求：分析项目", mds[0])
        self.assertEqual(sum(1 for s, _ in writes if s == "user_input"), 1)

    def test_master_retry_exhausted_writes_error(self):
        """master 重试耗尽：补失败响应事件。"""
        writes = []
        success, _ = self._call(lambda **k: ("bogus_tool", {}, None), writes)
        self.assertFalse(success)
        errs = [m for s, m in writes if s == "execution_error"]
        self.assertTrue(any("Master重试次数用尽" in m for m in errs))


class LocalRecallQueryTest(unittest.TestCase):
    """P0：召回检索词默认本地生成（零 LLM），召回范围参数不削减；保留配置开关可恢复旧逻辑。"""

    def test_default_local_queries_make_zero_llm_calls(self):
        from app.agent.api.memory_manager_src import memory_llm, memory_bridge

        task = "1. 撰写韩语高级课件大纲（含主题、目录、14页结构）\n2. 用 python-pptx 生成 .pptx 文件并保存到 E:/out。\n3. 回读校验页数。"
        with mock.patch.object(memory_llm, "_call_llm",
                               side_effect=AssertionError("默认本地检索词绝不应调用 LLM")):
            qs = memory_llm.extract_queries_for_recall(task)
        self.assertTrue(qs)
        self.assertEqual(qs[0], task.strip())
        self.assertLessEqual(len(qs), 4)
        self.assertTrue(any("韩语高级课件" in q for q in qs[1:]))

        # recall 调用范围保持不变：top_k、include_recent、水位过滤原样传给 engine.recall
        engine = mock.Mock()
        engine.recall.return_value = []
        with mock.patch.object(memory_bridge, "is_ai", return_value=True), \
                mock.patch.object(memory_bridge, "get_engine", return_value=engine), \
                mock.patch.object(memory_llm, "_call_llm",
                                  side_effect=AssertionError("不应调用检索词 LLM")):
            memory_bridge.recall_memories("s_local_q", task, top_k=7, watermark={"max_event_id": 12})
        self.assertTrue(engine.recall.called)
        kw = engine.recall.call_args.kwargs
        self.assertEqual(kw.get("top_k"), 7)
        self.assertTrue(kw.get("include_recent"))
        self.assertEqual(kw.get("query_text")[0], task.strip())

    def test_config_flag_can_restore_llm_query(self):
        from app.agent.api.memory_manager_src import memory_llm

        def fake_cfg(path, default=None):
            if path == "agent.memory.extract.llm_query_enabled":
                return True
            return default

        with mock.patch.object(memory_llm, "get_config", side_effect=fake_cfg), \
                mock.patch.object(memory_llm, "_call_llm", return_value='["韩语大纲", "pptx 页数"]') as llm_m:
            qs = memory_llm.extract_queries_for_recall("做个韩语 PPT")
        self.assertEqual(qs, ["韩语大纲", "pptx 页数"])
        self.assertEqual(llm_m.call_count, 1)


if __name__ == "__main__":
    unittest.main()
