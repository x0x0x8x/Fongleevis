# -*- coding: utf-8 -*-
"""
本地截获注入测试（不真发 LLM）
================================
验证「写给 LLM 的上下文里到底注入了什么」这类确定性逻辑——它们不需要真实 KEY：

  1. 全局规则 / 全局经验是否被注入（经验跨会话可见）
  2. 普通记忆是否按会话隔离
  3. 时间线：同一主题的新旧两条是否都在、且各带 `[记录于 ...]` 时间标记
  4. legacy 模式下是否完全不注入

做法：桩掉 `memory_llm.extract_queries_for_recall`（不触发真实 LLM），
让真实 recall + bridge 装配链路跑完，直接检查 `recall_memories` 返回的注入项。

运行（项目 venv）：
  cd ./fastapi_framework
  PYTHONPATH=<根包> app/agent/api/.venv/Scripts/python.exe app/agent/api/memory_manager_src/test_memory_inject.py
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))            # .../api/memory_manager_src
_API_ROOT = os.path.dirname(_HERE)                             # .../api
sys.path.insert(0, _HERE)                                      # 找到 memory_bridge / ai_memory
sys.path.insert(0, _API_ROOT)                                  # 找到 agent_config

import memory_bridge as mb
from ai_memory import MEMORY_TYPE_NORMAL

PASS = FAIL = 0


def check(name: str, ok: bool) -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}")


def _seed() -> None:
    eng = mb.get_engine("_inject_test_A")
    eng.clear()  # 默认含全局经验，清掉旧的保证幂等
    base = 1_760_000_000.0
    eng._write_at("以后所有报告统一用中文。",
                  [{"content": "所有报告统一用中文", "type": MEMORY_TYPE_NORMAL}], timestamp=base)
    eng._write_at("报告一律控制在一页以内。",
                  [{"content": "报告控制一页", "type": MEMORY_TYPE_NORMAL}], timestamp=base + 10)
    eng._write_at("这次演示的产物放 D:\\out。",
                  [{"content": "本次产物放 D:\\out", "type": MEMORY_TYPE_NORMAL}], timestamp=base + 20)
    eng.add_experience("这类对比直接给结论，别一步步试。", timestamp=base + 30)
    eng._write_at("报告篇幅放宽到三页。",
                  [{"content": "报告篇幅放宽到三页", "type": MEMORY_TYPE_NORMAL}], timestamp=base + 40)
    # 不 close：get_ai_memory 有引擎缓存，close 后缓存里的实例已关闭会导致后续召回为空


def main() -> int:
    mb.is_ai = lambda: True
    # 桩掉 LLM：返回固定探索词，不发真实请求
    mb.memory_llm.extract_queries_for_recall = lambda task, recent_context="": \
        ["报告", "篇幅", "结论"]

    _seed()

    print("== 会话 A 注入项（不发 LLM 直接截获）==")
    items = mb.recall_memories("_inject_test_A", "报告篇幅怎么定？")
    for it in items:
        print("   ", it["id"], "|", it["content"])
    contents = "\n".join(it["content"] for it in items)

    check("全局规则被注入", "所有报告统一用中文" in contents)
    check("全局经验被注入", "别一步步试" in contents)
    check("时间线旧值在", "报告控制一页" in contents)
    check("时间线新值在", "报告篇幅放宽到三页" in contents)
    check("每条注入项带时间标记",
          bool(items) and all(it["content"].startswith("[记录于 ") for it in items))

    print("== 跨会话 B（经验应可见、普通记忆应隔离）==")
    mb.memory_llm.extract_queries_for_recall = lambda task, recent_context="": \
        ["对比", "给结论"]
    items_b = mb.recall_memories("_inject_test_B", "对比类任务怎么给结论？")
    cb = "\n".join(it["content"] for it in items_b)
    for it in items_b:
        print("   ", it["id"], "|", it["content"])
    check("经验跨会话可见", "别一步步试" in cb)
    check("普通记忆不跨会话", "本次产物放" not in cb)

    print("== legacy 模式（应完全不注入）==")
    mb.is_ai = lambda: False
    check("legacy 无注入", mb.recall_memories("_inject_test_A", "报告篇幅怎么定？") == [])

    print(f"\n结果: PASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
