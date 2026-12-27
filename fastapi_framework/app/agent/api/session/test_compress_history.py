"""
压缩模块独立测试 —— 直接加载真实的 goal_orchestrator.py

要求：本文件与 goal_orchestrator.py 同级。
用法：python test_compress_history.py
"""
import sys
import types
import copy
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

# ============================================================
# 1. 构造虚拟包链，stub 掉全部外部依赖
# ============================================================

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "docstore"))

TOP_PKG = "_test_top"
SUB_PKG = f"{TOP_PKG}.sub"

top = types.ModuleType(TOP_PKG); top.__path__ = []
sys.modules[TOP_PKG] = top

sub = types.ModuleType(SUB_PKG)
sub.__path__ = [str(Path(__file__).resolve().parent)]
sys.modules[SUB_PKG] = sub

_TEST_CONFIG = {
    "agent.planner.max_depth": 5,
    "agent.executor.compress_review_enabled": False,
}
def _get_config(key, reload=False): return _TEST_CONFIG.get(key)
def _escape_path(s): return s

ac = types.ModuleType(f"{TOP_PKG}.agent_config")
ac.get_config = _get_config
ac.escape_path = _escape_path
ac.resolve_platform_path = lambda p, fallback="": (p or fallback)
ac.ROOT_DIR = "/tmp"; ac.CONVERSATIONS_DIR = "/tmp"
ac.IS_WINDOWS = False; ac.IS_LINUX = True; ac.IS_MACOS = False
ac.VERIFY_CNT_MAX = 3
ac.EXECUTOR_RETRY_CNT_MAX = 5
sys.modules[f"{TOP_PKG}.agent_config"] = ac

sm = types.ModuleType(f"{TOP_PKG}.skill_manager")
sm.skill_manager = MagicMock()
sys.modules[f"{TOP_PKG}.skill_manager"] = sm

mms = types.ModuleType(f"{TOP_PKG}.memory_manager_src")
mms.__path__ = [str(Path(__file__).resolve().parent.parent / "memory_manager_src")]
mms.memory_bridge = MagicMock(is_ai=MagicMock(return_value=False))
sys.modules[f"{TOP_PKG}.memory_manager_src"] = mms
sys.modules[f"{TOP_PKG}.memory_manager_src.memory_bridge"] = mms.memory_bridge

mm = types.ModuleType(f"{TOP_PKG}.memory_manager_src.memory_manager")
_cid = [0]
def _gen_memory_id():
    _cid[0] += 1
    return f"mem_{_cid[0]:04d}"
mm._gen_memory_id = _gen_memory_id
sys.modules[f"{TOP_PKG}.memory_manager_src.memory_manager"] = mm

par = types.ModuleType(f"{SUB_PKG}.p_ai_router")
par.chat_completions = MagicMock()
par.chat_completions_stream = MagicMock()
par.get_multimodal_capabilities = MagicMock(return_value={})
par.get_model_multimodal_prompt = MagicMock(return_value="")
sys.modules[f"{SUB_PKG}.p_ai_router"] = par

cl = types.ModuleType(f"{TOP_PKG}.common_logger")
class _FakeLogger:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def close(self): pass
cl.CommonLogger = _FakeLogger
cl.create_logger = lambda **k: _FakeLogger()
sys.modules[f"{TOP_PKG}.common_logger"] = cl


# ============================================================
# 2. 加载真实 goal_orchestrator.py
# ============================================================

GOAL_FILE = Path(__file__).parent / "goal_orchestrator.py"
assert GOAL_FILE.exists(), f"找不到 {GOAL_FILE}"

spec = importlib.util.spec_from_file_location(
    f"{SUB_PKG}.goal_orchestrator", str(GOAL_FILE),
)
mod = importlib.util.module_from_spec(spec)
sys.modules[f"{SUB_PKG}.goal_orchestrator"] = mod
spec.loader.exec_module(mod)

GoalDrivenExecutor = mod.GoalDrivenExecutor
TOOL_SCHEMAS       = mod.TOOL_SCHEMAS
PROMPTS_USER       = mod.PROMPTS_USER
render_with_refs   = GoalDrivenExecutor.render_with_refs


# ============================================================
# 3. 工具
# ============================================================

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f"  [OK] {name}")
    else:
        FAIL += 1; print(f"  [FAIL] {name}  {detail}")

def make_history(pure_lines):
    """两份历史，编号从 1 起（位置 == 编号）"""
    pure, numbered = [], []
    for i, content in enumerate(pure_lines, 1):
        pure.append({
            "id": f"id_{i}", "source": "runtime", "role": "assistant",
            "content": content, "summary": content[:50],
            "is_deliverable": True, "tool_calls": None, "tool_call_id": None,
        })
        numbered.append({
            "id": f"id_{i}", "source": "runtime", "role": "assistant",
            "content": render_with_refs(content, i),
            "summary": content[:50], "is_deliverable": True,
            "tool_calls": None, "tool_call_id": None,
        })
    return pure, numbered

def make_numbered(pure_lines, start_ref=1):
    """构造带编号的 numbered_history，编号从 start_ref 起（位置 != 编号 场景用）"""
    numbered = []
    for i, content in enumerate(pure_lines, start=start_ref):
        numbered.append({
            "role": "assistant",
            "content": render_with_refs(content, i),
            "summary": content[:50],
            "is_deliverable": True,
            "tool_calls": None,
            "tool_call_id": None,
        })
    return numbered

def make_executor_with_script(script, capture=None):
    ex = GoalDrivenExecutor(session_id="test")
    ex.stream = False
    ex._artifact_counter = 0
    state = {"idx": 0}
    def fake_request(**kwargs):
        if capture is not None:
            capture.append(kwargs.get("messages"))
        if state["idx"] >= len(script):
            return None, None, "脚本耗尽"
        e = script[state["idx"]]; state["idx"] += 1
        return e
    ex._request_first_tool_call = fake_request
    return ex, state

def run_compress(review, script, lines, base_messages=None, capture=None):
    _TEST_CONFIG["agent.executor.compress_review_enabled"] = review
    pure, numbered = make_history(lines)
    ex, st = make_executor_with_script(script, capture=capture)
    if base_messages is None:
        base_messages = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "TASK"},
        ]
    ok, np, adds, err = ex._compress_exec_history(
        pure_history=pure,
        numbered_history=numbered,
        base_messages=base_messages,
        stop_signal={},
        stream_callback=lambda *a, **k: False,
    )
    return ok, np, adds, err, st["idx"], ex


# ============================================================
# 4. _parse_ops
# ============================================================
print("\n=== 1. _parse_ops ===")
P = GoalDrivenExecutor._parse_ops

p, e = P([]);                              check("空列表", e is None and p == {"keep":{}, "discard":{}, "rewrite":{}, "save":{}})
p, e = P(["I1:keep"]);                     check("I1:keep", e is None and p["keep"] == {1: "ALL"})
p, e = P(["I3:discard"]);                  check("I3:discard", e is None and p["discard"] == {3: "ALL"})
p, e = P(["I2:L3-L5:keep"]);               check("L3-L5 keep", e is None and p["keep"] == {2: {3,4,5}})
p, e = P(["I2:L3-L5:discard"]);            check("L3-L5 discard", e is None and p["discard"] == {2: {3,4,5}})
p, e = P(["I2:L1-L2:keep", "I2:L5-L6:keep"]); check("多区间合并", e is None and p["keep"] == {2: {1,2,5,6}})
p, e = P(["I2:L1-L2:keep", "I2:keep"]);       check("行级 + ALL 覆盖", e is None and p["keep"] == {2: "ALL"})
p, e = P(["I4:rewrite=xxx"]);              check("rewrite", e is None and p["rewrite"] == {4: "xxx"})
p, e = P(["I4:rewrite=a\nb"]);             check("rewrite 换行", e is None and p["rewrite"][4] == "a\nb")
p, e = P(["I5:save=标签"]);                check("save", e is None and p["save"] == {5: "标签"})
p, e = P(["I1:keep", "I1:rewrite=x"]);     check("冲突 keep+rewrite", e is not None)
p, e = P(["I1:discard", "I1:save=x"]);     check("冲突 discard+save", e is not None)
p, e = P(["I2:L5-L3:keep"]);               check("区间反向", e is not None)
p, e = P(["garbage"]);                     check("无法解析", e is not None)
p, e = P(["", "  ", "I1:keep"]);           check("空白忽略", e is None and p["keep"] == {1: "ALL"})
p, e = P(["I1:keep", "I1:discard"]);       check("keep & discard 不拒绝（走 keep 优先）",
                                                  e is None and p["keep"] == {1:"ALL"} and p["discard"] == {1:"ALL"})


# ============================================================
# 5. _apply_ops
# ============================================================
print("\n=== 2. _apply_ops ===")
ex0 = GoalDrivenExecutor(session_id="t"); ex0._artifact_counter = 0
EMPTY = {"keep":{}, "discard":{}, "rewrite":{}, "save":{}}

pure, numbered = make_history(["AAA", "BBB"])
np, nn, tp = ex0._apply_ops(pure, numbered, EMPTY, True)
check("未声明默认保留", len(np) == 2 and len(nn) == 2 and tp == [])

parsed = {"keep":{}, "discard":{1:"ALL", 2:"ALL"}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("整条 discard → 空", np == [] and nn == [])

parsed = {"keep":{}, "discard":{2:"ALL"}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("丢 I2 剩 I1", len(np) == 1 and np[0]["content"] == "AAA")
check("numbered 保留原 I1 头", "[I1]" in nn[0]["content"])

pure, numbered = make_history(["L1\nL2\nL3\nL4\nL5"])
parsed = {"keep":{}, "discard":{1:{2,4}}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("行级 discard L2/L4", np[0]["content"] == "L1\nL3\nL5")
check("numbered 行号跳号",
      "L3:" in nn[0]["content"] and "L5:" in nn[0]["content"]
      and "L2:" not in nn[0]["content"] and "L4:" not in nn[0]["content"])

pure, numbered = make_history(["L1\nL2\nL3\nL4\nL5"])
parsed = {"keep":{1:{2,4}}, "discard":{}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("行级 keep L2/L4 白名单", np[0]["content"] == "L2\nL4")
check("numbered 行号保留原值", "L2:" in nn[0]["content"] and "L4:" in nn[0]["content"])

# --- keep & discard 冲突 ---
pure, numbered = make_history(["L1\nL2\nL3\nL4\nL5"])
parsed = {"keep":{1:{2,3}}, "discard":{1:{3}}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("keep 行级优先 discard 行级", np[0]["content"] == "L2\nL3")

pure, numbered = make_history(["L1\nL2\nL3\nL4\nL5"])
parsed = {"keep":{1:{2,3}}, "discard":{1:"ALL"}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("keep 行级优先 discard 整条", np[0]["content"] == "L2\nL3")

pure, numbered = make_history(["L1\nL2\nL3"])
parsed = {"keep":{1:"ALL"}, "discard":{1:"ALL"}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("keep 整条优先 discard 整条", np[0]["content"] == "L1\nL2\nL3")

pure, numbered = make_history(["L1\nL2\nL3"])
parsed = {"keep":{1:"ALL"}, "discard":{1:{2}}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("keep 整条优先 discard 行级", np[0]["content"] == "L1\nL2\nL3")

# --- rewrite / save ---
pure, numbered = make_history(["原始"])
parsed = {"keep":{}, "discard":{}, "rewrite":{1:"重写后"}, "save":{}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("rewrite 替换", np[0]["content"] == "重写后")
check("numbered rewrite 格式", nn[0]["content"] == "[I1]\nL1: 重写后")

parsed = {"keep":{}, "discard":{}, "rewrite":{}, "save":{1:"标签"}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("save temp_artifacts", len(tp) == 1 and tp[0]["content"] == "原始")
check("save 占位符 pure", np[0]["content"] == "[已转存 #0]: 标签")
check("save 占位符 numbered", nn[0]["content"] == "[I1]\nL1: [已转存 #0]: 标签")

# --- 控制参数 / 边界 ---
pure, numbered = make_history(["AAA"])
np, nn, tp = ex0._apply_ops(pure, numbered, EMPTY, False)
check("build_numbered=False", len(np) == 1 and nn == [])

try:
    ex0._apply_ops([{"content":"a"}], [{"content":"b"},{"content":"c"}], EMPTY, True)
    check("长度不一致断言", False, "未触发")
except AssertionError:
    check("长度不一致断言", True)

pure, numbered = make_history(["AAA", "BBB", "CCC"])
parsed = {"keep":{}, "discard":{}, "rewrite":{}, "save":{1:"S1", 3:"S3"}}
np, nn, tp = ex0._apply_ops(pure, numbered, parsed, True)
check("多 save slot 递增", tp[0]["slot"] == 0 and tp[1]["slot"] == 1)

pure, numbered = make_history(["A\nB"])
parsed = {"keep":{}, "discard":{1:{1,2}}, "rewrite":{}, "save":{}}
np, _, _ = ex0._apply_ops(pure, numbered, parsed, True)
check("行级 discard 全部 → 丢弃", np == [])

# --- 不可变性 ---
pure, numbered = make_history(["AAA", "BBB"])
pure_before = copy.deepcopy(pure)
numbered_before = copy.deepcopy(numbered)
ex0._apply_ops(pure, numbered, EMPTY, True)
check("_apply_ops 不改 pure 入参", pure == pure_before)
check("_apply_ops 不改 numbered 入参", numbered == numbered_before)

# --- 跳号：位置 != 编号 ---
pure3 = [
    {"content": "line-a", "summary": "line-a"},
    {"content": "line-b\nline-b2", "summary": "line-b\nline-b2"},
]
numbered3 = make_numbered(["line-a", "line-b\nline-b2"], start_ref=5)
# 编号：I5, I6
parsed = {"keep":{}, "discard":{6:"ALL"}, "rewrite":{}, "save":{}}
np, nn, tp = ex0._apply_ops(pure3, numbered3, parsed, True)
check("跳号：I6 整条 discard 生效", len(np) == 1 and np[0]["content"] == "line-a")
check("跳号：numbered 剩 [I5]", len(nn) == 1 and "[I5]" in nn[0]["content"])

parsed = {"keep":{}, "discard":{}, "rewrite":{6:"重写"}, "save":{}}
np, nn, tp = ex0._apply_ops(pure3, numbered3, parsed, True)
check("跳号：I6 rewrite 生效", np[1]["content"] == "重写")
check("跳号：rewrite numbered 保留 I6",
      nn[1]["content"] == "[I6]\nL1: 重写")


# ============================================================
# 6. _check_ops_bounds
# ============================================================
print("\n=== 3. _check_ops_bounds ===")
CB = GoalDrivenExecutor._check_ops_bounds

# ---- 场景 1：编号从 1 起（位置 == 编号） ----
pure = [
    {"content": "L1\nL2\nL3", "summary": "L1\nL2\nL3"},
    {"content": "只有一行", "summary": "只有一行"},
]
numbered = make_numbered(["L1\nL2\nL3", "只有一行"], start_ref=1)

err = CB(pure, numbered, {"keep": {1: {1, 3}}, "discard": {}, "rewrite": {}, "save": {}})
check("合法行级 keep 通过", err is None)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {2: "短文本"}, "save": {}})
check("合法 rewrite 通过", err is None)

err = CB(pure, numbered, {"keep": {}, "discard": {3: "ALL"}, "rewrite": {}, "save": {}})
check("I3 越界（仅 2 条）", err is not None and "I3" in err)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {}, "save": {0: "x"}})
check("I0 越界", err is not None and "I0" in err)

err = CB(pure, numbered, {"keep": {1: {4}}, "discard": {}, "rewrite": {}, "save": {}})
check("L4 越界（item1 仅 3 行）", err is not None and "L4" in err)

err = CB(pure, numbered, {"keep": {}, "discard": {1: {0}}, "rewrite": {}, "save": {}})
check("L0 越界", err is not None)

err = CB(pure, numbered, {"keep": {2: {2}}, "discard": {}, "rewrite": {}, "save": {}})
check("item2 L2 越界（仅 1 行）", err is not None)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {1: "[I1] 摘要"}, "save": {}})
check("rewrite 含 [I1] 拒绝", err is not None and "rewrite" in err)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {}, "save": {1: "[I2] 标签"}})
check("save 含 [I2] 拒绝", err is not None and "save" in err)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {1: "[I99] 摘要"}, "save": {}})
check("rewrite 含 [I99] 拒绝", err is not None)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {1: "[Ia] 摘要"}, "save": {}})
check("rewrite 含 [Ia]（非数字）通过", err is None)

err = CB(pure, numbered, {"keep": {}, "discard": {}, "rewrite": {}, "save": {}})
check("空 parsed 通过", err is None)


# ---- 场景 2：编号从 5 起（位置 != 编号） ----
pure2 = [
    {"content": "aaa\nbbb", "summary": "aaa\nbbb"},
    {"content": "ccc", "summary": "ccc"},
    {"content": "ddd\neee\nfff", "summary": "ddd\neee\nfff"},
]
numbered2 = make_numbered(["aaa\nbbb", "ccc", "ddd\neee\nfff"], start_ref=5)
# 编号：I5, I6, I7

err = CB(pure2, numbered2, {"keep": {5: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("编号 5 有效（对应位置 0）", err is None)

err = CB(pure2, numbered2, {"keep": {7: {1, 2}}, "discard": {}, "rewrite": {}, "save": {}})
check("编号 7 行级 keep L1-L2 有效", err is None)

err = CB(pure2, numbered2, {"keep": {4: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("编号 4 越界（起始 5）", err is not None and "I4" in err)

err = CB(pure2, numbered2, {"keep": {8: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("编号 8 越界（结束 7）", err is not None and "I8" in err)

err = CB(pure2, numbered2, {"keep": {5: {1, 3}}, "discard": {}, "rewrite": {}, "save": {}})
check("编号 5 的 L3 越界（仅 2 行）", err is not None and "L3" in err)

err = CB(pure2, numbered2, {"keep": {7: {1, 3}}, "discard": {}, "rewrite": {}, "save": {}})
check("编号 7 的 L3 有效", err is None)


# ---- 场景 3：编号跳号（I2, I5, I9） ----
pure3 = [
    {"content": "line-a", "summary": "line-a"},
    {"content": "line-b", "summary": "line-b"},
    {"content": "line-c", "summary": "line-c"},
]
numbered3 = []
for ref, content in zip([2, 5, 9], ["line-a", "line-b", "line-c"]):
    numbered3.append({
        "role": "assistant",
        "content": render_with_refs(content, ref),
        "summary": content,
        "is_deliverable": True,
        "tool_calls": None,
        "tool_call_id": None,
    })

err = CB(pure3, numbered3, {"keep": {2: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("跳号：I2 有效", err is None)

err = CB(pure3, numbered3, {"keep": {9: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("跳号：I9 有效", err is None)

err = CB(pure3, numbered3, {"keep": {3: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("跳号：I3 不存在（跳号中间）", err is not None)

err = CB(pure3, numbered3, {"keep": {1: "ALL"}, "discard": {}, "rewrite": {}, "save": {}})
check("跳号：I1 不存在", err is not None)


# ============================================================
# 7. strip_refs
# ============================================================
print("\n=== 4. strip_refs ===")
SR = GoalDrivenExecutor.strip_refs

check("剥 [In] 头", SR("[I1]\nL1: 内容") == "内容")
check("剥多行 Lm:", SR("[I1]\nL1: aa\nL2: bb\nL3: cc") == "aa\nbb\ncc")
check("无前缀文本原样", SR("普通文本") == "普通文本")
check("含冒号但非 Lm: 前缀原样", SR("http://example.com") == "http://example.com")
check("空串", SR("") == "")
check("含 [I1] 在中间不剥", SR("前面 [I1] 后面") == "前面 [I1] 后面")


# ============================================================
# 8. _finalize_artifacts
# ============================================================
print("\n=== 5. _finalize_artifacts ===")

ex1 = GoalDrivenExecutor(session_id="t"); ex1._artifact_counter = 0
_, adds = ex1._finalize_artifacts([{"content":"无占位符"}], [])
check("空 temp", adds == [])

ex1._artifact_counter = 0
pure = [{"content":"[已转存 #0]: 标签"}]
pure2, adds = ex1._finalize_artifacts(pure, [{"slot":0, "content":"原文"}])
check("单 slot → T1", adds == [{"id":"T1","content":"原文"}])
check("占位符替换", pure2[0]["content"] == "[已转存 T1]: 标签")

ex1._artifact_counter = 0
pure = [{"content":"[已转存 #0]: A"}, {"content":"[已转存 #1]: B"}]
pure2, adds = ex1._finalize_artifacts(pure, [
    {"slot":0,"content":"va"}, {"slot":1,"content":"vb"},
])
check("多 slot T1/T2", [a["id"] for a in adds] == ["T1","T2"])
check("占位符分别替换",
      pure2[0]["content"] == "[已转存 T1]: A" and pure2[1]["content"] == "[已转存 T2]: B")

ex1._artifact_counter = 100
_, adds = ex1._finalize_artifacts([{"content":"[已转存 #0]: X"}], [{"slot":0,"content":"v"}])
check("计数器起点非 0", adds[0]["id"] == "T101")


# ============================================================
# 9. _compress_exec_history
# ============================================================
print("\n=== 6. _compress_exec_history ===")

lines3 = ["a"*50, "b"*50, "c"*50]

# --- 首压 ---
ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:keep","I2:discard"]}, None)], lines3)
check("非回检成功", ok and len(np) == 2 and c == 1)
check("非回检丢弃生效", np[0]["content"].startswith("a") and np[1]["content"].startswith("c"))

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":[]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("空 ops 重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["garbage"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("解析失败重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:keep"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("压缩无效重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:discard","I2:discard","I3:discard"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("压缩后空重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("other_tool", {}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("非预期工具重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    (None, None, "net err"),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("LLM 异常重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [(None, None, "err")]*10, lines3)
check("重试耗尽失败", not ok and np is None and "重试次数用尽" in err)

# --- save ---
ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:save=测试","I2:discard","I3:keep"]}, None)], lines3)
check("save 场景成功", ok)
check("save artifacts_to_add",
      len(adds) == 1 and adds[0]["id"] == "T1" and adds[0]["content"] == "a"*50)
check("save 占位符替换", np[0]["content"] == "[已转存 T1]: 测试")

# --- 越界检测 ---
ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I99:discard"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("越界 I99 重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:L999:discard"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("行号越界 L999 重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:L0:keep"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("行号 L0 越界重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I4:rewrite=xxx"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("item I4 越界重试", ok and c == 2)

# --- 格式标记检测 ---
ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I2:rewrite=[I1] 已读"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("rewrite 含 [In] 重试", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(False, [
    ("compress_history", {"ops":["I1:save=[I2] 标签"]}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)], lines3)
check("save 含 [In] 重试", ok and c == 2)

# --- 回检 ---
ok, np, adds, err, c, _ = run_compress(True, [
    ("compress_history", {"ops":["I1:keep","I2:discard"]}, None),
    ("compress_verdict", {"accept":True}, None)], lines3)
check("回检 accept=true 结束", ok and c == 2)

ok, np, adds, err, c, _ = run_compress(True, [
    ("compress_history", {"ops":["I1:keep","I2:discard"]}, None),
    ("compress_verdict", {"accept":False}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None),
    ("compress_verdict", {"accept":True}, None)], lines3)
check("回检 reject → 重压 → accept", ok and c == 4)

ok, np, adds, err, c, _ = run_compress(True, [
    ("compress_history", {"ops":["I1:keep","I2:discard"]}, None),
    ("compress_verdict", {"accept":"true"}, None)], lines3)
check("accept 字符串兼容", ok)

ok, np, adds, err, c, _ = run_compress(True, [
    ("compress_history", {"ops":["I1:keep","I2:discard"]}, None),
    ("compress_verdict", {"accept":False}, None)]*10, lines3)
check("反复 reject 耗尽", not ok and c <= 5)

# --- messages 结构（缓存前缀性质） ---
cap = []
_TEST_CONFIG["agent.executor.compress_review_enabled"] = True
pure, numbered = make_history(["AAA","BBB"])
ex2, _ = make_executor_with_script([
    ("compress_history", {"ops":["I1:keep","I2:discard"]}, None),
    ("compress_verdict", {"accept":False}, None),
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None),
    ("compress_verdict", {"accept":True}, None)], capture=cap)

ex2._compress_exec_history(
    pure, numbered,
    [{"role":"system","content":"SYS"}],
    {}, None,
)

check("捕获到 messages 调用记录", len(cap) >= 3)

if len(cap) >= 3:
    check("首压 messages[0] 逐字一致",
          cap[0][0] == {"role":"system","content":"SYS"})
    check("首压追加压缩指令",
          cap[0][-1]["role"] == "user"
          and cap[0][-1]["content"] == PROMPTS_USER["compress_history_initial"])
    check("回检 messages 长度 = 首压 + 1",
          len(cap[1]) == len(cap[0]) + 1)
    check("回检 review 前缀",
          "压缩后:" in cap[1][-1]["content"]
          and "[I1]" in cap[1][-1]["content"])
    check("重压 messages 完全重置 = 首压长度",
          len(cap[2]) == len(cap[0]))
    check("重压 messages[0..-1] 与首压同构",
          cap[2][0] == cap[0][0]
          and cap[2][-1]["content"] == PROMPTS_USER["compress_history_initial"])

# --- base_messages 不可变 ---
base = [{"role":"system","content":"SYS"}, {"role":"user","content":"TASK"}]
base_before = copy.deepcopy(base)
_TEST_CONFIG["agent.executor.compress_review_enabled"] = False
pure, numbered = make_history(["AAA","BBB"])
ex3, _ = make_executor_with_script([
    ("compress_history", {"ops":["I1:discard","I2:discard"]}, None)])
ex3._compress_exec_history(pure, numbered, base, {}, None)
check("base_messages 元素未被修改", base == base_before)


# ============================================================
print(f"\n===== PASS: {PASS}   FAIL: {FAIL} =====")
print("全部通过 ✅" if FAIL == 0 else f"{FAIL} 个失败 ❌")