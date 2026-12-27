# -*- coding: utf-8 -*-
"""命令中途反馈（阶段正式消息 / 指导回执 / 闲聊 / 任务号 / 仲裁落记忆）定向测试。

运行方式（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.session.test_interim_feedback -v
"""
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import numpy as np

from app.agent.api.memory_manager_src import memory_bridge
from app.agent.api.memory_manager_src.ai_memory import AIMemoryEngine
from app.agent.api.memory_manager_src import memory_viz
from app.agent.api.session import goal_orchestrator as goal_mod
from app.agent.api.session.goal_orchestrator import GoalDrivenExecutor
from app.agent.api.session.guidance_queue import (
    ensure_guidance_queue, ensure_standby_queue, enqueue_guidance,
    push_interim_to_standby, standby_snapshot, move_guidance_to_standby,
    drain_guidance_to_standby,
)
from app.agent.api.session.interim_messages import (
    PendingInterimStore, make_interim_extra, gen_interim_id,
    ensure_pending_interims, get_task_id, set_task_id,
    MSG_DELIVERABLE, MSG_CHITCHAT, STATUS_RUNNING, STATUS_DONE,
)
from app.agent.api.session import queue_arbiter


def _make_tool_resp(tool_name, args):
    return {
        "choices": [{
            "message": {
                "tool_calls": [{
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    }
                }]
            }
        }]
    }


class FakeLogger:
    def info(self, *a, **kw):
        pass
    def warning(self, *a, **kw):
        pass
    def error(self, *a, **kw):
        pass
    def debug(self, *a, **kw):
        pass
    def close(self):
        pass


def make_executor(session_id="interim_test"):
    ex = GoalDrivenExecutor.__new__(GoalDrivenExecutor)
    ex.session_id = session_id
    ex.logger = FakeLogger()
    ex._guidance_event_ids = set()
    ex._current_task_id = None
    return ex


class TaskIdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="interim_task_")
        self.db = os.path.join(self.tmp, "ai.db")
        self.idx = os.path.join(self.tmp, "faiss_index")
        self.engine = AIMemoryEngine(
            "s", db_path=self.db, faiss_dir=self.idx,
            encoder=lambda text: np.zeros(8, dtype=np.float32), dim=8,
            degrade_warning=False,
        )

    def tearDown(self):
        try:
            self.engine.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_persistent_seq_and_no_reuse_after_event_delete(self):
        self.assertEqual(self.engine.next_task_id(), 1)
        self.assertEqual(self.engine.next_task_id(), 2)
        e1, _, _ = self.engine.write("任务1", [], task_id=2)
        self.assertEqual(self.engine.get_entries([e1])[e1]["task_id"], 2)
        # 删除事件不应让任务号回退
        with sqlite3.connect(self.db) as conn:
            conn.execute("DELETE FROM ai_event WHERE event_id = ?", (e1,))
        self.assertEqual(self.engine.next_task_id(), 3)

    def test_write_memory_task_id_and_viz_node(self):
        with mock.patch.object(memory_bridge, "is_ai", return_value=True), \
             mock.patch.object(memory_bridge, "get_engine", return_value=self.engine), \
             mock.patch.object(memory_bridge.memory_llm, "extract_memories_for_write",
                               return_value={"memories": ["阶段完成"],
                                             "experiences": []}):
            memory_bridge.write_memory("s", "assistant_message", "阶段完成", task_id=1)
            memory_bridge.write_memory("s", "assistant_reply", "你好呀", task_id=None)
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute("SELECT raw_content, task_id FROM ai_event ORDER BY event_id").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], ("阶段完成", 1))
        self.assertEqual(rows[1], ("你好呀", None))
        viz = memory_viz.get_timeline("s", db_path=self.db)
        tasks = [n.get("task_id") for n in viz["nodes"] if n.get("kind") == "event"]
        self.assertEqual(tasks, [1, None])

    def test_recall_tag_task_vs_free(self):
        with mock.patch.object(memory_bridge, "is_ai", return_value=True), \
             mock.patch.object(memory_bridge, "get_engine", return_value=self.engine), \
             mock.patch.object(memory_bridge.memory_llm, "extract_memories_for_write",
                               return_value={"memories": ["阶段甲"], "experiences": []}), \
             mock.patch.object(memory_bridge.memory_llm, "extract_queries_for_recall",
                               return_value=["阶段甲"]):
            memory_bridge.write_memory("s", "assistant_message", "阶段甲", task_id=4)
            hits = memory_bridge.recall_memories("s", "阶段甲")
        self.assertTrue(any("[任务 4]" in h["content"] for h in hits))

    def test_attachment_refs_and_event_binding(self):
        aid = self.engine.add_attachments(None, [{
            "kind": "text", "name": "part.txt", "text": "已完成段落正文",
        }])[0]
        refs = self.engine.get_attachment_refs([aid])
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["attachment_id"], aid)
        self.assertTrue(refs[0]["has_text"])
        self.assertNotIn("text", refs[0])
        eid, _, _ = self.engine.write("阶段消息", [], task_id=3)
        self.assertEqual(self.engine.bind_attachments_to_event(eid, [aid]), 1)
        entries = self.engine.get_entries([eid])
        self.assertEqual(entries[eid]["attachments"][0]["attachment_id"], aid)
        self.assertEqual(entries[eid]["task_id"], 3)


class InterimProtocolTests(unittest.TestCase):
    def test_store_and_extra(self):
        store = PendingInterimStore()
        mid = gen_interim_id()
        extra = make_interim_extra(mid, MSG_DELIVERABLE, status=STATUS_RUNNING, task_id=2, note="仍在执行")
        self.assertEqual(extra["kind"], "assistant_message")
        self.assertEqual(extra["message_id"], mid)
        self.assertEqual(extra["task_id"], 2)
        self.assertEqual(extra["status"], STATUS_RUNNING)
        store.add({"message_id": mid, "content": "阶段1"})
        self.assertEqual(len(store.snapshot()), 1)
        self.assertEqual(len(store.remove([mid])), 1)
        self.assertEqual(len(store.snapshot()), 0)

    def test_guidance_ack_and_chitchat_off_task(self):
        ex = make_executor()
        events = []
        cb = lambda typ, data, percent=None, extra=None: events.append((typ, data, extra))
        written = []
        def fake_write(source, material, attachments=None, task_id="auto"):
            written.append((source, material, 7 if task_id == "auto" else task_id))
            return {"event_id": 999}
        ex._ai_write = fake_write
        stop = {}
        ensure_guidance_queue(stop)
        set_task_id(stop, 7)

        item = enqueue_guidance(stop, "你好呀")
        ex._apply_guidance_decision(stop, "master:x", item, False,
                                    reply_text="你好，有什么可以帮你？", stream_callback=cb)
        self.assertEqual([w[2] for w in written], [None, None])
        self.assertEqual(events[0][2]["msg_kind"], MSG_CHITCHAT)
        self.assertIsNone(events[0][2]["task_id"])
        self.assertEqual(events[0][2]["status"], STATUS_DONE)

        item2 = enqueue_guidance(stop, "把标题加粗")
        ex._apply_guidance_decision(stop, "master:x", item2, False, stream_callback=cb)
        self.assertEqual(written[-1][2], 7)
        self.assertEqual(events[1][2]["msg_kind"], "guidance_adopted")

        item3 = enqueue_guidance(stop, "顺便帮我查下天气")
        ex._apply_guidance_decision(stop, "master:x", item3, True,
                                    top_level=True, stream_callback=cb)
        self.assertEqual(len(standby_snapshot(stop)), 1)
        self.assertEqual(events[2][2]["msg_kind"], "guidance_queued")

    def test_emit_deliverable_and_node_accept_commits_memory(self):
        ex = make_executor()
        events = []
        cb = lambda typ, data, percent=None, extra=None: events.append((typ, data, extra))
        stop = {}
        set_task_id(stop, 5)
        ensure_pending_interims(stop)
        ex._ai_write = lambda source, material, attachments=None, task_id=None: (
            written.append((source, material, task_id)) or {"event_id": 100}
        )
        written = []
        ex._handle_emit_deliverable(
            {"content": "第一部分已完成", "note": "其余仍在执行"}, stop, cb
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "thinking")
        self.assertEqual(events[0][2]["kind"], "assistant_message")
        self.assertEqual(events[0][2]["task_id"], 5)
        self.assertEqual(len(written), 0)  # 发出时绝不落记忆
        self.assertEqual(len(ensure_pending_interims(stop).snapshot()), 1)

        mid = events[0][2]["message_id"]
        ex._apply_interim_decision(stop, {"accept_interim_ids": [mid]})
        self.assertEqual(len(written), 1)
        self.assertIn("第一部分已完成", written[0][1])
        self.assertEqual(ensure_pending_interims(stop).snapshot(), [])

    def test_interim_prompt_and_schema_variant(self):
        ex = make_executor()
        block = ex._build_interim_prompt_block([
            {"message_id": "am_1", "content": "阶段A"}
        ])
        self.assertIn("am_1", block)
        self.assertIn("accept_interim_ids", block)
        tools = [{"type": "function", "function": {"name": "x", "parameters": {"type": "object", "properties": {}}}}]
        variant = ex._attach_interim_tool_param(tools)
        self.assertIn("accept_interim_ids", variant[0]["function"]["parameters"]["properties"])


class StandbyArbitrationTests(unittest.TestCase):
    def test_mixed_queue_arbitration(self):
        stop = {}
        ensure_standby_queue(stop)
        gid = enqueue_guidance(stop, "查天气")["id"]
        move_guidance_to_standby(stop, gid)
        push_interim_to_standby(stop, {
            "message_id": "am_1", "content": "已完成章节一",
            "msg_kind": MSG_DELIVERABLE, "created_at": 100.1,
            "origin": "assistant_message",
        })
        items = standby_snapshot(stop)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["id"], "am_1")
        resp = _make_tool_resp("queue_arbitrate", {
            "selected_ids": [gid, "am_1"],
            "merged_instruction": "查天气",
            "reason": "一并处理",
        })
        with mock.patch.object(queue_arbiter, "chat_completions", return_value=resp):
            arb = queue_arbiter.arbitrate_standby_queue(
                items, model="m", previous_task="写报告", previous_reply="已完成"
            )
        self.assertEqual(set(arb["selected_ids"]), {gid, "am_1"})
        self.assertEqual(arb["merged_instruction"], "查天气")  # 阶段回复不并入任务指令
        self.assertFalse(arb["fallback"])

    def test_interim_only_single_item_merged_empty(self):
        stop = {}
        ensure_standby_queue(stop)
        push_interim_to_standby(stop, {
            "message_id": "am_2", "content": "已完成章节二",
            "msg_kind": MSG_DELIVERABLE, "created_at": 100.2,
        })
        arb = queue_arbiter.arbitrate_standby_queue(standby_snapshot(stop), model="m")
        self.assertEqual(arb["selected_ids"], ["am_2"])
        self.assertEqual(arb["merged_instruction"], "")

    def test_fallback_for_interim_head_does_not_force_select(self):
        stop = {}
        ensure_standby_queue(stop)
        push_interim_to_standby(stop, {
            "message_id": "am_3", "content": "阶段三", "created_at": 100.3,
        })
        gid = enqueue_guidance(stop, "新任务")["id"]
        move_guidance_to_standby(stop, gid)
        items = standby_snapshot(stop)
        with mock.patch.object(queue_arbiter, "chat_completions", return_value={}):
            arb = queue_arbiter.arbitrate_standby_queue(items, model="m")
        self.assertTrue(arb["fallback"])
        self.assertIn("am_3", arb["selected_ids"])
        self.assertEqual(arb["merged_instruction"], "新任务")


if __name__ == "__main__":
    unittest.main(verbosity=2)
