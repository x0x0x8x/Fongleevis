# -*- coding: utf-8 -*-
"""encoder 懒加载 / 空闲释放 单元测试。

运行（在 fastapi_framework 目录下）：
    python -m unittest app.agent.api.memory_manager_src.test_encoder_lifecycle -v
"""
import os
import shutil
import sys
import tempfile
import time
import unittest

import numpy as np

_MOD = os.path.dirname(os.path.abspath(__file__))
_API = os.path.dirname(_MOD)
if _API not in sys.path:
    sys.path.insert(0, _API)
if _MOD not in sys.path:
    sys.path.insert(0, _MOD)

import ai_memory as am  # noqa: E402


class EncoderLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="enc_life_")
        self.eng = am.get_ai_memory(
            space_id="life_" + str(time.time_ns()),
            db_path=os.path.join(self.tmp, "t.db"),
            faiss_dir=os.path.join(self.tmp, "idx"),
            encoder_prefer="hash",
            degrade_warning=False,
        )

    def tearDown(self):
        try:
            self.eng.unload_encoder()
        except Exception:
            pass
        try:
            self.eng.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lazy_init_does_not_load_encoder(self):
        self.assertEqual(am.get_encoder_cache_status(), {})
        self.eng.write("用户说你好", [{"content": "用户打招呼", "type": 0}])
        self.assertIn("hash", am.get_encoder_cache_status())

    def test_idle_release_and_reload(self):
        self.eng.write("用户说你好", [{"content": "用户打招呼", "type": 0}])
        self.assertIn("hash", am.get_encoder_cache_status())
        now = time.time()
        # 未超时：保留
        self.assertEqual(am.unload_idle_encoders(now=now + 10, idle_seconds=60), 0)
        self.assertIn("hash", am.get_encoder_cache_status())
        # 超时：释放，之后使用可自动重载
        self.assertEqual(am.unload_idle_encoders(now=now + 61, idle_seconds=60), 1)
        self.assertEqual(am.get_encoder_cache_status(), {})
        hits = self.eng.recall(query_text=["你好"], include_recent=False)
        self.assertEqual(hits, [])
        self.assertIn("hash", am.get_encoder_cache_status())

    def test_memory_command_touches_idle_timer(self):
        self.eng.write("用户说你好", [{"content": "用户打招呼", "type": 0}])
        now = time.time()
        # 期间来了一条消息写入命令（含后台命令）：刷新计时，不释放
        self.eng.append_message(role="user", content="hi")
        self.assertEqual(am.unload_idle_encoders(now=now + 31, idle_seconds=60), 0)
        # 之后确实无命令，再超时才释放
        now2 = time.time()
        self.assertEqual(am.unload_idle_encoders(now=now2 + 61, idle_seconds=60), 1)

    def test_custom_encoder_not_evicted(self):
        def enc(text):
            return np.ones(8, dtype=np.float32) / np.sqrt(8.0)

        eng = am.get_ai_memory(
            space_id="custom_" + str(time.time_ns()),
            db_path=os.path.join(self.tmp, "c.db"),
            faiss_dir=os.path.join(self.tmp, "cidx"),
            encoder=enc,
            dim=8,
            degrade_warning=False,
        )
        eng.write("x", [{"content": "y", "type": 0}])
        self.assertEqual(am.unload_idle_encoders(now=time.time() + 3600, idle_seconds=1), 0)
        self.assertIsNotNone(eng.encoder)
        eng.close()


if __name__ == "__main__":
    unittest.main()
