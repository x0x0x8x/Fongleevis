# -*- coding: utf-8 -*-
"""
AI 记忆系统 —— 全面测试套件（合格语料版 · 经验解耦）
====================================================
经验记忆独立存储、独立淘汰、不随 Event 删除。
72 → 77 个用例。
"""

from __future__ import annotations

import os
import sys
import re
import time
import hashlib
import sqlite3
import tempfile
import traceback
from typing import List, Dict, Tuple, Any

import numpy as np

# ==================================================================
# 环境
# ==================================================================
_TMP_ROOT = tempfile.gettempdir()
os.makedirs(_TMP_ROOT, exist_ok=True)
TMP_DIR = tempfile.mkdtemp(prefix="ai_test_", dir=_TMP_ROOT)
DB_PATH = os.path.join(TMP_DIR, "ai.db")
IDX_DIR = os.path.join(TMP_DIR, "faiss_index")

USE_REAL_EMBEDDING = True

# 允许从 src 目录直接运行：让 ai_memory 顶层导入模式能找到 agent_config
_API_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _API_DIR not in sys.path:
    sys.path.insert(0, _API_DIR)

from ai_memory import (
    AIMemoryEngine,
    get_ai_memory,
    MEMORY_TYPE_NORMAL,
    MEMORY_TYPE_EXPERIENCE,
    DEFAULT_EMBEDDING_DIM,
    DEFAULT_MAX_EXPERIENCE_TOKENS,
    TIME_LEVEL_WINDOWS,
    _compute_time_window,
    _estimate_tokens,
)

DIM = 1024 if USE_REAL_EMBEDDING else DEFAULT_EMBEDDING_DIM

# ==================================================================
# Encoder
# ==================================================================
_TOKEN_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*|[\u4e00-\u9fff]{2,4}")
_TOKEN_CACHE: Dict[str, np.ndarray] = {}


def _mock_encoder(text: str) -> np.ndarray:
    tokens = [t.lower() for t in _TOKEN_RE.findall(text)]
    v = np.zeros(DEFAULT_EMBEDDING_DIM, dtype=np.float32)
    for tok in tokens:
        tv = _TOKEN_CACHE.get(tok)
        if tv is None:
            seed = int(hashlib.md5(tok.encode()).hexdigest()[:8], 16)
            rng = np.random.default_rng(seed)
            tv = rng.standard_normal(DEFAULT_EMBEDDING_DIM).astype(np.float32)
            _TOKEN_CACHE[tok] = tv
        v += tv
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-9 else v


def _new_engine(space_id: str) -> AIMemoryEngine:
    # 关闭降级提醒：既有 77 个用例断言的是记忆条目本身，提醒项属于生产可观测性附加物
    if USE_REAL_EMBEDDING:
        return get_ai_memory(space_id=space_id, db_path=DB_PATH,
                             faiss_dir=IDX_DIR, encoder_prefer="st",
                             degrade_warning=False)
    return get_ai_memory(space_id=space_id, db_path=DB_PATH,
                         faiss_dir=IDX_DIR, encoder=_mock_encoder,
                         dim=DEFAULT_EMBEDDING_DIM, degrade_warning=False)


def _enc(text: str) -> np.ndarray:
    if USE_REAL_EMBEDDING:
        from ai_memory import build_encoder
        enc_fn, _, _ = build_encoder(prefer="st", verbose=False)
        return enc_fn(text)
    return _mock_encoder(text)


# ==================================================================
# 合格语料库：10 主题（7 技术 + 3 非技术）
# ==================================================================
TOPIC_DATA: Dict[str, Dict[str, Any]] = {
    "python": {
        "mems": [
            "用户询问了 Python 协程的实现原理和调度机制",
            "用户想了解 Python asyncio 的并发编程模型",
            "用户提到需要用 Python 装饰器简化重复代码",
            "用户讨论了 Python 生成器的惰性求值优势",
            "用户咨询了 Python 类型注解在大型项目中的作用",
            "用户提到 Python 的 GIL 会影响多线程性能",
        ],
        "query": "Python 协程怎么用",
    },
    "database": {
        "mems": [
            "用户咨询了 SQL 索引的选择性和覆盖索引优化",
            "用户讨论了数据库事务的四种隔离级别",
            "用户询问了 SQLite 的 WAL 模式对并发的作用",
            "用户提到需要处理多表 JOIN 查询的性能问题",
            "用户咨询了连接池大小和超时配置的建议",
            "用户询问了分库分表的常见策略",
        ],
        "query": "SQL 数据库 优化",
    },
    "frontend": {
        "mems": [
            "用户询问了 React Hooks 在函数组件中的使用场景",
            "用户讨论了前端状态管理的几种主流方案",
            "用户咨询了父子组件通信的最佳实践",
            "用户提到了虚拟 DOM 的 diff 算法性能优势",
            "用户询问了前端路由懒加载的配置方式",
            "用户咨询了 CSS-in-JS 方案的取舍",
        ],
        "query": "React 前端 组件",
    },
    "network": {
        "mems": [
            "用户询问了 HTTP 常见状态码的含义",
            "用户讨论了 TCP 三次握手的完整流程",
            "用户咨询了接口超时和重试的策略",
            "用户提到了负载均衡的一致性哈希算法",
            "用户询问了 CDN 缓存的命中优化",
            "用户咨询了 WebSocket 长连接的心跳机制",
        ],
        "query": "HTTP 网络 协议",
    },
    "storage": {
        "mems": [
            "用户询问了大文件读写的性能瓶颈",
            "用户讨论了磁盘 IO 的批量优化方法",
            "用户咨询了内存缓冲区的使用建议",
            "用户提到了序列化格式对存储的影响",
            "用户询问了冷热数据分层的设计",
            "用户咨询了日志滚动和归档的策略",
        ],
        "query": "文件 存储 磁盘",
    },
    "security": {
        "mems": [
            "用户询问了对称加密和非对称加密的选型",
            "用户讨论了 JWT 签名验证的流程",
            "用户咨询了访问令牌的有效期设置",
            "用户提到了 RBAC 权限模型的设计",
            "用户询问了防止 SQL 注入的常见措施",
            "用户咨询了 HTTPS 握手的证书验证",
        ],
        "query": "加密 安全 认证",
    },
    "ai": {
        "mems": [
            "用户询问了向量检索中余弦相似度的计算",
            "用户讨论了 embedding 模型的选型对比",
            "用户咨询了召回率和准确率的权衡",
            "用户提到了时间窗口在记忆系统中的作用",
            "用户询问了相似度阈值对召回结果的影响",
            "用户咨询了多轮召回策略的设计思路",
        ],
        "query": "向量 embedding 相似度",
    },
    "cooking": {
        "mems": [
            "用户询问了红烧肉的火候控制和上色技巧",
            "用户想了解四川火锅底料的配方和比例",
            "用户提到喜欢清蒸鱼的原汁原味做法",
            "用户咨询了烘焙蛋糕时蛋白打发的关键点",
            "用户讨论了日本料理刀工的练习方法",
            "用户询问了咖啡豆的烘焙曲线和风味关系",
        ],
        "query": "烹饪 做菜 美食",
    },
    "travel": {
        "mems": [
            "用户提到想规划一次云南深度自由行",
            "用户询问了北海道冬季滑雪的路线推荐",
            "用户咨询了东南亚海岛游的签证要求",
            "用户讨论了西藏高原反应的预防措施",
            "用户提到喜欢徒步露营的户外活动方式",
            "用户询问了欧洲铁路通票的购买和使用",
        ],
        "query": "旅游 出行 攻略",
    },
    "music": {
        "mems": [
            "用户询问了钢琴和弦转位的练习方法",
            "用户提到喜欢爵士乐即兴演奏的风格",
            "用户咨询了吉他指弹曲目的入门推荐",
            "用户讨论了摇滚乐和金属乐的区别",
            "用户询问了编曲软件的选择和使用建议",
            "用户提到喜欢古典音乐的交响乐作品",
        ],
        "query": "音乐 乐器 演奏",
    },
}


def _mems_for(topic: str, n: int) -> List[str]:
    base = TOPIC_DATA[topic]["mems"]
    return [base[i % len(base)] for i in range(n)]


def _query_for(topic: str) -> str:
    return TOPIC_DATA[topic]["query"]


# ==================================================================
# 测试框架
# ==================================================================
_ALL_CASES: List[Tuple[str, Any]] = []
_PASS = 0
_FAIL = 0
_SKIP = 0
_FAILED: List[str] = []


def case(group: str, name: str):
    def deco(fn):
        _ALL_CASES.append((f"{group} · {name}", fn))
        return fn
    return deco


def assert_true(v, msg=""):
    assert bool(v), f"{msg} got {v!r}"

def assert_eq(a, b, msg=""):
    assert a == b, f"{msg} expect={b!r} got={a!r}"

def assert_ge(a, b, msg=""):
    assert a >= b, f"{msg} expect >= {b} got {a}"

def assert_le(a, b, msg=""):
    assert a <= b, f"{msg} expect <= {b} got {a}"

def assert_in(v, seq, msg=""):
    assert v in seq, f"{msg} {v!r} not in {seq!r}"

def assert_not_in(v, seq, msg=""):
    assert v not in seq, f"{msg} {v!r} in {seq!r}"


class _SkipCase(Exception):
    pass

def skip(reason: str):
    raise _SkipCase(reason)


# ==================================================================
# A · 数据模型
# ==================================================================

@case("A1", "Event 写入与读取")
def t_A1():
    eng = _new_engine("a1"); eng.clear()
    ts = 1_700_000_000.0
    eid = eng.add_event("[用户消息] 帮我总结 Q4 财报的核心内容", ts)
    assert_true(isinstance(eid, int) and eid > 0)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM ai_event WHERE event_id=?", (eid,)).fetchone()
    finally:
        con.close()
    assert_eq(row["raw_content"], "[用户消息] 帮我总结 Q4 财报的核心内容")
    assert_eq(row["timestamp"], ts)


@case("A2", "Memory 写入与读取")
def t_A2():
    eng = _new_engine("a2"); eng.clear()
    eid = eng.add_event("[用户消息] 帮我总结 Q4 财报", 1_700_000_000.0)
    mid = eng.add_memory(eid, "用户要求总结 Q4 财报的核心内容", MEMORY_TYPE_NORMAL)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM ai_memory WHERE memory_id=?", (mid,)).fetchone()
    finally:
        con.close()
    assert_eq(row["memory_content"], "用户要求总结 Q4 财报的核心内容")


@case("A3", "Event ↔ Memory 绑定")
def t_A3():
    eng = _new_engine("a3"); eng.clear()
    eid = eng.add_event("[用户消息] 总结 Q4 财报", 1_700_000_000.0)
    m1 = eng.add_memory(eid, "用户要求总结 Q4 财报", MEMORY_TYPE_NORMAL)
    m2 = eng.add_memory(eid, "用户提到需要提炼核心内容", MEMORY_TYPE_NORMAL)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT event_id FROM ai_memory WHERE memory_id IN (?,?)",
                           (m1, m2)).fetchall()
    finally:
        con.close()
    assert_eq(len(rows), 2)
    for r in rows:
        assert_eq(r["event_id"], eid)


@case("A4", "Memory 继承 Event 时间戳")
def t_A4():
    eng = _new_engine("a4"); eng.clear()
    ts = 1_700_111_222.0
    eid = eng.add_event("[推理输出] 分析报告结构", ts)
    mid = eng.add_memory(eid, "用户需要了解报告的整体结构", MEMORY_TYPE_NORMAL)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT timestamp FROM ai_memory WHERE memory_id=?",
                          (mid,)).fetchone()
    finally:
        con.close()
    assert_eq(row["timestamp"], ts)


@case("A5", "一个 Event 挂多条 Memory（含经验解耦）")
def t_A5():
    eng = _new_engine("a5"); eng.clear()
    eid, normal_ids, exp_ids = eng.write("[推理输出] 综合分析", [
        {"content": "用户要求总结产品说明书", "type": MEMORY_TYPE_NORMAL},
        {"content": "产品说明书位于工作目录 /docs", "type": MEMORY_TYPE_NORMAL},
        {"content": "用户偏好结论先行的总结风格", "type": MEMORY_TYPE_EXPERIENCE},
    ])
    assert_eq(len(normal_ids), 2)
    assert_eq(len(exp_ids), 1)
    con = sqlite3.connect(DB_PATH)
    try:
        n_mem = con.execute("SELECT COUNT(*) FROM ai_memory WHERE event_id=?", (eid,)).fetchone()[0]
        n_exp = con.execute("SELECT COUNT(*) FROM ai_experience WHERE source_event_id=?", (eid,)).fetchone()[0]
    finally:
        con.close()
    assert_eq(n_mem, 2)
    assert_eq(n_exp, 1)


@case("A6", "孤儿 Memory 拒绝")
def t_A6():
    eng = _new_engine("a6"); eng.clear()
    try:
        eng.add_memory(999999, "用户询问了某个技术细节", MEMORY_TYPE_NORMAL)
        assert_true(False, "应抛 ValueError")
    except ValueError:
        pass


@case("A7", "删除 Event 连带删除普通 Memory")
def t_A7():
    eng = _new_engine("a7"); eng.clear()
    eid, normal_ids, _ = eng.write("[用户消息] 讨论技术方案", [
        {"content": "用户询问了 API 鉴权的实现细节", "type": MEMORY_TYPE_NORMAL},
        {"content": "用户提到需要支持 OAuth2 协议", "type": MEMORY_TYPE_NORMAL},
    ])
    eng.delete_by_llm(event_ids=[eid])
    con = sqlite3.connect(DB_PATH)
    try:
        c_mem = con.execute("SELECT COUNT(*) FROM ai_memory WHERE event_id=?", (eid,)).fetchone()[0]
        c_evt = con.execute("SELECT COUNT(*) FROM ai_event WHERE event_id=?", (eid,)).fetchone()[0]
    finally:
        con.close()
    assert_eq(c_mem, 0)
    assert_eq(c_evt, 0)


# ==================================================================
# B · 记忆类型
# ==================================================================

@case("B1", "普通记忆生成 embedding")
def t_B1():
    eng = _new_engine("b1"); eng.clear()
    eid = eng.add_event("[用户消息] 讨论 Python 协程", 1_700_000_000.0)
    mid = eng.add_memory(eid, "用户询问了 Python 协程的实现原理", MEMORY_TYPE_NORMAL)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT memory_type, embedding FROM ai_memory WHERE memory_id=?",
                          (mid,)).fetchone()
    finally:
        con.close()
    assert_eq(row["memory_type"], 0)
    assert_true(row["embedding"] is not None)


@case("B2", "经验记忆不带 embedding（独立表）")
def t_B2():
    eng = _new_engine("b2"); eng.clear()
    exp_id = eng.add_experience("用户偏好简洁回答先给结论")
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT exp_id, exp_content FROM ai_experience WHERE exp_id=?",
                          (exp_id,)).fetchone()
    finally:
        con.close()
    assert_eq(row["exp_id"], exp_id)
    assert_true("简洁回答" in row["exp_content"])


@case("B3", "普通记忆进 FAISS")
def t_B3():
    eng = _new_engine("b3"); eng.clear()
    for i in range(5):
        eng.write(f"[用户消息] 讨论主题 {i}",
                 [{"content": f"用户询问了技术主题 {i} 的实现细节",
                   "type": MEMORY_TYPE_NORMAL}])
    assert_eq(eng.stats()["index_ntotal"], 5)


@case("B4", "经验记忆不进 FAISS")
def t_B4():
    eng = _new_engine("b4"); eng.clear()
    eng.write("[用户消息] x", [{"content": "用户询问了 Python 协程", "type": MEMORY_TYPE_NORMAL}])
    eng.add_experience("用户偏好结论先行的回答")
    eng.add_experience("用户不喜欢道歉套话")
    assert_eq(eng.stats()["index_ntotal"], 1)


@case("B5", "add_memory 拒绝经验类型")
def t_B5():
    eng = _new_engine("b5"); eng.clear()
    eid = eng.add_event("[经验] x", 1_700_000_000.0)
    try:
        eng.add_memory(eid, "某经验", MEMORY_TYPE_EXPERIENCE)
        assert_true(False, "应抛 ValueError")
    except ValueError:
        pass


@case("B6", "经验独立表存在")
def t_B6():
    eng = _new_engine("b6"); eng.clear()
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        rows = con.execute("PRAGMA table_info(ai_experience)").fetchall()
    finally:
        con.close()
    cols = {r["name"] for r in rows}
    for c in ("exp_id", "space_id", "timestamp", "exp_content",
              "source_event_id", "token_count"):
        assert_in(c, cols, f"ai_experience 缺字段 {c}")


# ==================================================================
# C · 存储层
# ==================================================================

@case("C1", "ai_event 表结构")
def t_C1():
    eng = _new_engine("c1"); eng.clear()
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        rows = con.execute("PRAGMA table_info(ai_event)").fetchall()
    finally:
        con.close()
    cols = {r["name"] for r in rows}
    for c in ("event_id", "space_id", "timestamp", "raw_content"):
        assert_in(c, cols, f"缺字段 {c}")


@case("C2", "ai_memory 表结构")
def t_C2():
    eng = _new_engine("c2"); eng.clear()
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        rows = con.execute("PRAGMA table_info(ai_memory)").fetchall()
    finally:
        con.close()
    cols = {r["name"] for r in rows}
    for c in ("memory_id", "event_id", "timestamp", "memory_content",
              "memory_type", "embedding"):
        assert_in(c, cols, f"缺字段 {c}")


@case("C3", "FAISS 顶层类型 IndexIDMap")
def t_C3():
    try:
        import faiss
    except ImportError:
        skip("未安装 faiss")
    eng = _new_engine("c3"); eng.clear()
    eng.write("[用户消息] x",
             [{"content": "用户询问了 Python 协程的实现", "type": MEMORY_TYPE_NORMAL}])
    assert_true(isinstance(eng._index, faiss.IndexIDMap))


@case("C4", "FAISS 索引维度正确")
def t_C4():
    eng = _new_engine("c4"); eng.clear()
    assert_eq(eng.dim, DIM)
    if eng._index is not None:
        assert_eq(eng._index.d, DIM)


@case("C5", "向量 BLOB 往返无损")
def t_C5():
    from ai_memory import _pack_vector, _unpack_vector
    v = np.random.rand(DIM).astype(np.float32)
    v2 = _unpack_vector(_pack_vector(v))
    assert_true(np.allclose(v, v2))


@case("C6", "索引 ID 是 memory_id")
def t_C6():
    try:
        import faiss
    except ImportError:
        skip("未安装 faiss")
    eng = _new_engine("c6"); eng.clear()
    mems = _mems_for("python", 3)
    _, mids, _ = eng.write("[批量写入] Python 相关讨论", [
        {"content": m, "type": MEMORY_TYPE_NORMAL} for m in mems
    ])
    qv = _enc(_query_for("python"))
    hits = eng._vector_search(qv, 3)
    hit_ids = {h[0] for h in hits}
    assert_true(hit_ids.issubset(set(mids)))


# ==================================================================
# D · 时间窗口
# ==================================================================

@case("D1", "hour 窗口 ±2h / 宽度 4h")
def t_D1():
    lo, hi = _compute_time_window(1_700_000_000.0, "hour")
    assert_eq(hi - lo, 4 * 3600)


@case("D2", "day 窗口 ±1d / 宽度 2d")
def t_D2():
    lo, hi = _compute_time_window(1_700_000_000.0, "day")
    assert_eq(hi - lo, 2 * 24 * 3600)


@case("D3", "year 窗口 ±30d / 宽度 60d")
def t_D3():
    lo, hi = _compute_time_window(1_700_000_000.0, "year")
    assert_eq(hi - lo, 60 * 24 * 3600)


@case("D4", "非法 time_level 返回 None")
def t_D4():
    assert_true(_compute_time_window(1_700_000_000.0, "month") is None)


@case("D5", "hour 窗口过滤")
def t_D5():
    eng = _new_engine("d5"); eng.clear()
    base = 1_700_000_000.0
    mem_text = "用户询问了 Python 协程的实现原理"
    _, m_in, _ = eng._write_at("[用户消息] 讨论 Python 协程",
                          [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                          timestamp=base)
    _, m_5d, _ = eng._write_at("[用户消息] 讨论 Python 协程",
                          [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                          timestamp=base - 5 * 86400)
    _, m_3h, _ = eng._write_at("[用户消息] 讨论 Python 协程",
                          [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                          timestamp=base + 3 * 3600)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, timestamp_target=base,
                        time_level="hour", top_k=5)
    ids = {r["memory_id"] for r in results if r["hit_kind"] != "experience"}
    assert_in(m_in[0], ids, "窗口内目标应命中")
    assert_not_in(m_5d[0], ids, "5 天前应被剔除")
    assert_not_in(m_3h[0], ids, "+3h 应被剔除")


@case("D6", "day 窗口过滤")
def t_D6():
    eng = _new_engine("d6"); eng.clear()
    base = 1_700_000_000.0
    mem_text = "用户询问了 SQL 索引优化的策略"
    _, m_in, _ = eng._write_at("[用户消息] SQL 优化",
                          [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                          timestamp=base - 12 * 3600)
    _, m_out, _ = eng._write_at("[用户消息] SQL 优化",
                           [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                           timestamp=base - 3 * 86400)
    qv = _enc(_query_for("database"))
    results = eng.recall(query_vector=qv, timestamp_target=base,
                        time_level="day", top_k=5)
    ids = {r["memory_id"] for r in results if r["hit_kind"] != "experience"}
    assert_in(m_in[0], ids, "12h 前应命中")
    assert_not_in(m_out[0], ids, "3 天前应被剔除")


@case("D7", "year 窗口过滤")
def t_D7():
    eng = _new_engine("d7"); eng.clear()
    base = 1_700_000_000.0
    mem_text = "用户询问了 HTTP 协议的超时处理"
    _, m_in, _ = eng._write_at("[用户消息] HTTP 问题",
                          [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                          timestamp=base - 20 * 86400)
    _, m_out, _ = eng._write_at("[用户消息] HTTP 问题",
                           [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
                           timestamp=base - 60 * 86400)
    qv = _enc(_query_for("network"))
    results = eng.recall(query_vector=qv, timestamp_target=base,
                        time_level="year", top_k=5)
    ids = {r["memory_id"] for r in results if r["hit_kind"] != "experience"}
    assert_in(m_in[0], ids, "20 天前应命中")
    assert_not_in(m_out[0], ids, "60 天前应被剔除")


@case("D8", "窗口内至少返回 1 条")
def t_D8():
    eng = _new_engine("d8"); eng.clear()
    base = 1_700_000_000.0
    eng._write_at("[用户消息] Python 问题",
             [{"content": "用户询问了 Python 装饰器的用法", "type": MEMORY_TYPE_NORMAL}],
             timestamp=base)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, timestamp_target=base,
                        time_level="hour", top_k=5)
    assert_ge(len(results), 1)


# ==================================================================
# E · 召回核心
# ==================================================================

@case("E1", "向量 TopK 命中相关记忆点")
def t_E1():
    eng = _new_engine("e1"); eng.clear()
    base = 1_700_000_000.0
    topics = ["python", "database", "frontend", "network", "security"]
    for i, topic in enumerate(topics):
        eng._write_at(f"[用户消息] 讨论 {topic}",
                 [{"content": TOPIC_DATA[topic]["mems"][0], "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=3, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    if USE_REAL_EMBEDDING:
        assert_in("Python", bulls[0]["memory_content"], "Top1 应是 Python 相关")


@case("E2", "向量匹配的记忆点粒度")
def t_E2():
    if not USE_REAL_EMBEDDING:
        skip("mock encoder 无法验证语义粒度")
    eng = _new_engine("e2"); eng.clear()
    base = 1_700_000_000.0
    _, mids, _ = eng._write_at("[推理输出] 综合分析报告", [
        {"content": "用户提到 Q4 财报营收增长 20%", "type": MEMORY_TYPE_NORMAL},
        {"content": "报告由 Python 脚本自动生成", "type": MEMORY_TYPE_NORMAL},
        {"content": "报告由张三负责撰写和校对", "type": MEMORY_TYPE_NORMAL},
    ], timestamp=base)
    q1 = _enc("Python 脚本 技术实现")
    q2 = _enc("张三 撰写 人员")
    r1 = eng.recall(query_vector=q1, top_k=1, max_rounds=1)
    r2 = eng.recall(query_vector=q2, top_k=1, max_rounds=1)
    b1 = [r for r in r1 if r["hit_kind"] == "bullseye"]
    b2 = [r for r in r2 if r["hit_kind"] == "bullseye"]
    assert_ge(len(b1), 1)
    assert_ge(len(b2), 1)
    assert_true(b1[0]["memory_id"] != b2[0]["memory_id"],
                "不同查询应命中不同 memory_id")


@case("E3", "靶心带 Event 原文（多个靶心都带）")
def t_E3():
    eng = _new_engine("e3"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 5)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python 讨论 #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=3, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    for r in bulls:
        assert_true(r["event_raw"], f"靶心 {r['memory_id']} 应带原文")


@case("E4", "辐射不带原文（每个靶心辐射的都不带）")
def t_E4():
    eng = _new_engine("e4"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 20)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python 讨论 #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=2, max_rounds=1)
    rads = [r for r in results if r["hit_kind"] == "radiation"]
    assert_ge(len(rads), 1)
    for r in rads:
        assert_true(not r["event_raw"])


@case("E5", "辐射时序范围（首轮前后各 5 条）")
def t_E5():
    eng = _new_engine("e5"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 30)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python 讨论 #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=1, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    rads = [r for r in results if r["hit_kind"] == "radiation"]
    assert_ge(len(bulls), 1)
    assert_ge(len(rads), 1)
    bull_ts = bulls[0]["timestamp"]
    before = [r for r in rads if r["timestamp"] < bull_ts]
    after = [r for r in rads if r["timestamp"] > bull_ts]
    assert_le(len(before), 5)
    assert_le(len(after), 5)


@case("E6", "时间窗口 + 向量混合召回")
def t_E6():
    eng = _new_engine("e6"); eng.clear()
    base = 1_700_000_000.0
    mem_text = "用户询问了 Python 协程的实现原理"
    eng._write_at("[用户消息] Python",
             [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
             timestamp=base)
    eng._write_at("[用户消息] Python",
             [{"content": mem_text, "type": MEMORY_TYPE_NORMAL}],
             timestamp=base - 10 * 86400)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, timestamp_target=base,
                        time_level="hour", top_k=5, max_rounds=1)
    lo, hi = base - 2 * 3600, base + 2 * 3600
    for r in results:
        if r["hit_kind"] == "experience":
            continue
        assert_true(lo <= r["timestamp"] <= hi)


@case("E7", "返回结果按时间戳升序")
def t_E7():
    eng = _new_engine("e7"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 10)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    ts_list = [r["timestamp"] for r in results]
    assert_eq(ts_list, sorted(ts_list))


# ==================================================================
# F · 多轮深度召回
# ==================================================================

@case("F1", "轮次增加扩大靶心 K")
def t_F1():
    eng = _new_engine("f1"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 60)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    r1 = eng.recall(query_vector=qv, top_k=5, max_rounds=1, max_tokens=600)
    r2 = eng.recall(query_vector=qv, top_k=5, max_rounds=2, max_tokens=600)
    b1 = sum(1 for r in r1 if r["hit_kind"] == "bullseye")
    b2 = sum(1 for r in r2 if r["hit_kind"] == "bullseye")
    assert_ge(b2, b1)


@case("F2", "轮次增加扩大辐射范围")
def t_F2():
    eng = _new_engine("f2"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 80)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    r1 = eng.recall(query_vector=qv, top_k=3, max_rounds=1, max_tokens=600)
    r2 = eng.recall(query_vector=qv, top_k=3, max_rounds=2, max_tokens=600)
    assert_ge(len(r2), len(r1))


@case("F3", "全局去重（memory_id 无重复）")
def t_F3():
    eng = _new_engine("f3"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 50)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=10, max_rounds=3, max_tokens=600)
    ids = [r["memory_id"] for r in results]
    assert_eq(len(ids), len(set(ids)))


@case("F4", "增量补充（不超预算时 第2轮⊇第1轮）")
def t_F4():
    eng = _new_engine("f4"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 60)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    r1 = eng.recall(query_vector=qv, top_k=3, max_rounds=1, max_tokens=None)
    r2 = eng.recall(query_vector=qv, top_k=3, max_rounds=2, max_tokens=None)
    ids1 = {r["memory_id"] for r in r1}
    ids2 = {r["memory_id"] for r in r2}
    assert_true(ids1.issubset(ids2),
                f"不超预算时 第2轮应包含第1轮全部: 丢失 {len(ids1 - ids2)} 条")


@case("F4b", "多轮 + 超预算（按时间裁剪）")
def t_F4b():
    eng = _new_engine("f4b"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 60)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    r2 = eng.recall(query_vector=qv, top_k=3, max_rounds=2, max_tokens=400)
    total_tok = sum(
        _estimate_tokens(r.get("event_raw") or r["memory_content"])
        for r in r2
    )
    assert_le(total_tok, 400 * 1.5,
              f"裁剪后总 token 应 ≤ 600（放宽 50%），实际 {total_tok}")
    ret_ids = {r["memory_id"] for r in r2}
    if ret_ids:
        min_ret_id = min(ret_ids)
        assert_true(min_ret_id > 1,
                    f"最老的记忆应被裁掉，实际最小 id = {min_ret_id}")


@case("F5", "max_tokens 终止")
def t_F5():
    eng = _new_engine("f5"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 100)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=10, max_rounds=5, max_tokens=400)
    total_chars = sum(
        len(r.get("event_raw") or r["memory_content"]) for r in results
    )
    assert_le(total_chars, 1600)


@case("F6", "max_rounds 终止")
def t_F6():
    eng = _new_engine("f6"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 100)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=2, max_tokens=600)
    assert_ge(len(results), 1)


@case("F7", "无新增靶心时提前终止")
def t_F7():
    eng = _new_engine("f7"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 3)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=5, max_tokens=600)
    assert_ge(len(results), 1)


@case("F8", "空库召回返回空列表")
def t_F8():
    eng = _new_engine("f8"); eng.clear()
    qv = _enc("任意技术问题")
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=3)
    assert_eq(len(results), 0)


# ==================================================================
# G · 经验记忆
# ==================================================================

EXPERIENCE_TEXTS = [
    "用户偏好简洁回答先给结论再给理由",
    "用户不喜欢道歉套话和客套话",
    "用户认为代码示例优于纯文字描述",
]


@case("G1", "无查询时经验全量返回")
def t_G1():
    eng = _new_engine("g1"); eng.clear()
    exp_ids = []
    for i, txt in enumerate(EXPERIENCE_TEXTS):
        eid = eng.add_experience(txt)
        exp_ids.append(eid)
    results = eng.recall(query_vector=None)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids))


@case("G2", "有查询时经验仍全量返回")
def t_G2():
    eng = _new_engine("g2"); eng.clear()
    exp_ids = []
    for i, txt in enumerate(EXPERIENCE_TEXTS):
        eid = eng.add_experience(txt)
        exp_ids.append(eid)
    eng.write("[用户消息] Python 问题",
             [{"content": "用户询问了 Python 协程的用法", "type": MEMORY_TYPE_NORMAL}])
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=5)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids))


@case("G3", "经验不受时间窗口过滤")
def t_G3():
    eng = _new_engine("g3"); eng.clear()
    base = 1_700_000_000.0
    exp_ids = []
    for i, txt in enumerate(EXPERIENCE_TEXTS):
        eid = eng.add_experience(txt, timestamp=base + i * 86400 * 10)
        exp_ids.append(eid)
    qv = _enc("技术问题")
    results = eng.recall(query_vector=qv, timestamp_target=base,
                        time_level="hour", top_k=5)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids))


@case("G4", "经验不受 max_tokens 影响")
def t_G4():
    eng = _new_engine("g4"); eng.clear()
    exp_ids = []
    for i in range(5):
        eid = eng.add_experience(f"用户提到偏好类型 {i} 的回答方式")
        exp_ids.append(eid)
    results = eng.recall(query_vector=None, max_tokens=10)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids), "经验应被保护，不受 max_tokens 截断")


@case("G5", "经验 + 普通混合 hit_kind 分类")
def t_G5():
    eng = _new_engine("g5"); eng.clear()
    em = eng.add_experience("用户偏好直接给结论的回答方式")
    _, nm, _ = eng.write("[用户消息] Python 讨论",
                        [{"content": "用户询问了 Python 协程的实现原理",
                          "type": MEMORY_TYPE_NORMAL}])
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=5)
    kinds = {r["memory_id"]: r["hit_kind"] for r in results}
    assert_eq(kinds.get(em), "experience")
    assert_in(kinds.get(nm[0]), ("bullseye", "radiation"))


# ==================================================================
# H · 冲突处理
# ==================================================================

@case("H1", "互斥记忆同时返回")
def t_H1():
    eng = _new_engine("h1"); eng.clear()
    base = 1_700_000_000.0
    eng._write_at("[用户消息] 聊口味偏好",
             [{"content": "用户表示自己很喜欢吃辣的菜", "type": MEMORY_TYPE_NORMAL}],
             timestamp=base)
    eng._write_at("[用户消息] 更正口味",
             [{"content": "用户澄清自己其实不太能吃辣", "type": MEMORY_TYPE_NORMAL}],
             timestamp=base + 3600)
    qv = _enc("用户对辣味的偏好")
    results = eng.recall(query_vector=qv, top_k=10)
    contents = [r["memory_content"] for r in results]
    has_like = any("很喜欢吃辣" in c for c in contents)
    has_dislike = any("不太能吃辣" in c for c in contents)
    assert_true(has_like, "应有『喜欢辣』")
    assert_true(has_dislike, "应有『不喜欢辣』")


@case("H2", "时间戳原样返回")
def t_H2():
    eng = _new_engine("h2"); eng.clear()
    ts = 1_700_123_456.0
    eng._write_at("[用户消息] 讨论",
             [{"content": "用户询问了 Redis 缓存的淘汰策略", "type": MEMORY_TYPE_NORMAL}],
             timestamp=ts)
    qv = _enc("Redis 缓存")
    results = eng.recall(query_vector=qv, top_k=5)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    assert_eq(bulls[0]["timestamp"], ts)


@case("H3", "内容原样返回")
def t_H3():
    eng = _new_engine("h3"); eng.clear()
    content = "用户提到需要在生产环境部署 Python 服务并配置监控告警"
    eng.write("[用户消息] 部署讨论",
             [{"content": content, "type": MEMORY_TYPE_NORMAL}])
    qv = _enc("生产环境 Python 服务部署")
    results = eng.recall(query_vector=qv, top_k=5)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    assert_eq(bulls[0]["memory_content"], content)


# ==================================================================
# I · 删除通路
# ==================================================================

@case("I1", "按 memory_id 物理删除")
def t_I1():
    eng = _new_engine("i1"); eng.clear()
    _, mids, _ = eng.write("[用户消息] Python 讨论", [
        {"content": "用户询问了 Python 协程的实现原理", "type": MEMORY_TYPE_NORMAL},
        {"content": "用户想了解 Python asyncio 的用法", "type": MEMORY_TYPE_NORMAL},
    ])
    n = eng.delete_by_llm(memory_ids=[mids[0]])
    assert_eq(n, 1)


@case("I2", "按 event_id 删除连带所有普通 Memory")
def t_I2():
    eng = _new_engine("i2"); eng.clear()
    eid, _, _ = eng.write("[用户消息] Python 讨论", [
        {"content": "用户询问了 Python 协程的实现原理", "type": MEMORY_TYPE_NORMAL},
        {"content": "用户想了解 Python asyncio 的用法", "type": MEMORY_TYPE_NORMAL},
        {"content": "用户提到了 Python GIL 的影响", "type": MEMORY_TYPE_NORMAL},
    ])
    n = eng.delete_by_llm(event_ids=[eid])
    assert_eq(n, 3)


@case("I3", "孤儿 Event 清理")
def t_I3():
    eng = _new_engine("i3"); eng.clear()
    eid, mids, _ = eng.write("[用户消息] SQL 优化",
                            [{"content": "用户咨询了 SQL 索引的选择性",
                              "type": MEMORY_TYPE_NORMAL}])
    eng.delete_by_llm(memory_ids=mids)
    con = sqlite3.connect(DB_PATH)
    try:
        n = con.execute("SELECT COUNT(*) FROM ai_event WHERE event_id=?", (eid,)).fetchone()[0]
    finally:
        con.close()
    assert_eq(n, 0)


@case("I4", "删除后 FAISS 索引重建")
def t_I4():
    eng = _new_engine("i4"); eng.clear()
    mems = _mems_for("python", 5)
    _, mids, _ = eng.write("[批量] Python",
                          [{"content": m, "type": MEMORY_TYPE_NORMAL} for m in mems])
    assert_eq(eng.stats()["index_ntotal"], 5)
    eng.delete_by_llm(memory_ids=mids[:2])
    assert_eq(eng.stats()["index_ntotal"], 3)


@case("I5", "容量超限淘汰最早 20%")
def t_I5():
    eng = _new_engine("i5"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 30)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    n = eng.enforce_capacity(max_count=10, ratio=0.20)
    assert_eq(n, 2)


@case("I6", "淘汰的是最早时序")
def t_I6():
    eng = _new_engine("i6"); eng.clear()
    base = 1_700_000_000.0
    for i in range(30):
        topic = list(TOPIC_DATA.keys())[i % 7]
        m = TOPIC_DATA[topic]["mems"][0]
        eng._write_at(f"[用户消息] 讨论 #{i}",
                 [{"content": f"会话{i}：{m}", "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    eng.enforce_capacity(max_count=10, ratio=0.20)
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute("SELECT memory_content FROM ai_memory WHERE space_id=? "
                          "ORDER BY timestamp ASC LIMIT 1",
                          (eng.space_id,)).fetchone()
    finally:
        con.close()
    assert_in("会话2", row[0], "最早两条应被删")


@case("I7", "未超限不淘汰")
def t_I7():
    eng = _new_engine("i7"); eng.clear()
    mems = _mems_for("python", 5)
    for i, m in enumerate(mems):
        eng.write(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}])
    n = eng.enforce_capacity(max_count=100, ratio=0.20)
    assert_eq(n, 0)


@case("I8", "删除 Event 不连带删除经验，source_event_id 置 NULL")
def t_I8():
    eng = _new_engine("i8"); eng.clear()
    eid, _, exp_ids = eng.write("[用户消息] 讨论偏好", [
        {"content": "用户询问了 Python 协程的实现", "type": MEMORY_TYPE_NORMAL},
        {"content": "用户偏好简洁回答", "type": MEMORY_TYPE_EXPERIENCE},
    ])
    # 确认经验存在且绑定了 event
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT source_event_id FROM ai_experience WHERE exp_id=?", (exp_ids[0],)
        ).fetchone()
    finally:
        con.close()
    assert_eq(row["source_event_id"], eid)

    # 删除 Event
    eng.delete_by_llm(event_ids=[eid])

    # 经验仍在，source_event_id 变 NULL
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT exp_id, source_event_id FROM ai_experience WHERE exp_id=?",
            (exp_ids[0],)
        ).fetchone()
    finally:
        con.close()
    assert_true(row is not None, "经验应保留")
    assert_true(row["source_event_id"] is None, "source_event_id 应变 NULL")


@case("I9", "delete_experiences 独立删除")
def t_I9():
    eng = _new_engine("i9"); eng.clear()
    exp_ids = []
    for i in range(3):
        eid = eng.add_experience(f"用户偏好类型 {i}")
        exp_ids.append(eid)
    assert_eq(eng.stats()["experience_count"], 3)
    n = eng.delete_experiences([exp_ids[0]])
    assert_eq(n, 1)
    assert_eq(eng.stats()["experience_count"], 2)


@case("I10", "经验超 token 上限时淘汰最早的")
def t_I10():
    eng = _new_engine("i10"); eng.clear()
    # 写 30 条较长的经验（每条约 30~50 token）
    for i in range(30):
        eng.add_experience(
            f"用户长期表现出偏好类型 {i} 的回答方式，倾向于简洁直接的中文表达",
            timestamp=1_700_000_000.0 + i * 60,
        )
    before_tokens = eng.stats()["experience_tokens"]
    # 手动触发，上限设很小
    n = eng.enforce_experience_capacity(max_tokens=200, ratio=0.20)
    after_tokens = eng.stats()["experience_tokens"]
    print(f"    (经验 token: {before_tokens} → {after_tokens}，删除 {n} 条)")
    assert_ge(n, 1, "应至少删除 1 条经验")
    assert_true(after_tokens < before_tokens, "token 总量应下降")


# ==================================================================
# J · 边界与异常
# ==================================================================

@case("J1", "空 raw_content 拒绝")
def t_J1():
    eng = _new_engine("j1"); eng.clear()
    try:
        eng.add_event("", 1_700_000_000.0)
        assert_true(False)
    except ValueError:
        pass


@case("J2", "空 content 拒绝")
def t_J2():
    eng = _new_engine("j2"); eng.clear()
    eid = eng.add_event("[用户消息] 测试", 1_700_000_000.0)
    try:
        eng.add_memory(eid, "", MEMORY_TYPE_NORMAL)
        assert_true(False)
    except ValueError:
        pass


@case("J3", "空 space_id 拒绝")
def t_J3():
    try:
        _new_engine("")
        assert_true(False)
    except ValueError:
        pass


@case("J4", "非法 memory_type 拒绝")
def t_J4():
    eng = _new_engine("j4"); eng.clear()
    eid = eng.add_event("[用户消息] 测试", 1_700_000_000.0)
    try:
        eng.add_memory(eid, "用户询问了 Python 协程", 99)
        assert_true(False)
    except ValueError:
        pass


@case("J5", "不存在的 event_id 拒绝")
def t_J5():
    eng = _new_engine("j5"); eng.clear()
    try:
        eng.add_memory(999999, "用户询问了 Python 协程", MEMORY_TYPE_NORMAL)
        assert_true(False)
    except ValueError:
        pass


@case("J6", "维度错配拒绝")
def t_J6():
    eng = _new_engine("j6"); eng.clear()
    eid = eng.add_event("[用户消息] 测试", 1_700_000_000.0)
    bad_vec = np.zeros(eng.dim + 5, dtype=np.float32)
    try:
        eng.add_memory(eid, "用户询问了 Python 协程", MEMORY_TYPE_NORMAL, embedding=bad_vec)
        assert_true(False)
    except ValueError:
        pass


@case("J7", "不存在的 memory_id 删除返回 0")
def t_J7():
    eng = _new_engine("j7"); eng.clear()
    n = eng.delete_by_llm(memory_ids=[999999])
    assert_eq(n, 0)


# ==================================================================
# K · 工程约束
# ==================================================================

def _src_path():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_memory.py")
    if not os.path.exists(p):
        p = os.path.abspath("ai_memory.py")
    return p


@case("K1", "源码无 UPDATE 语句")
def t_K1():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    for m in re.finditer(r'conn\.execute\(\s*"""(.*?)"""', src, re.S):
        assert_true("UPDATE " not in m.group(1).upper())


@case("K2", "无权重/重要度字段")
def t_K2():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    create_part = src.split("CREATE TABLE")[1] if "CREATE TABLE" in src else ""
    for kw in ("weight", "priority", "importance", "validity"):
        assert_not_in(kw, create_part.lower())


@case("K3", "无图谱/关系表")
def t_K3():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    create_part = src.split("CREATE TABLE")[1] if "CREATE TABLE" in src else ""
    for kw in ("graph", "relation_edge", "edge_table"):
        assert_not_in(kw, create_part.lower())


@case("K4", "召回只读，数据不变")
def t_K4():
    eng = _new_engine("k4"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 5)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i)
    con = sqlite3.connect(DB_PATH)
    try:
        before = con.execute(
            "SELECT memory_id, memory_content, timestamp FROM ai_memory "
            "WHERE space_id=? ORDER BY memory_id", (eng.space_id,)
        ).fetchall()
    finally:
        con.close()
    qv = _enc(_query_for("python"))
    for _ in range(3):
        eng.recall(query_vector=qv, top_k=5, max_rounds=3)
    con = sqlite3.connect(DB_PATH)
    try:
        after = con.execute(
            "SELECT memory_id, memory_content, timestamp FROM ai_memory "
            "WHERE space_id=? ORDER BY memory_id", (eng.space_id,)
        ).fetchall()
    finally:
        con.close()
    assert_eq(before, after)


@case("K5", "ai_memory.py 独立无外部依赖")
def t_K5():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    for kw in ("from memory_store", "import memory_store", "MemoryManager",
               "get_memory_manager"):
        assert_not_in(kw, src)


# ==================================================================
# L · 业务场景
# ==================================================================

@case("L1", "多主题语料语义纯度")
def t_L1():
    if not USE_REAL_EMBEDDING:
        skip("需要真 embedding")
    eng = _new_engine("l1"); eng.clear()
    base = 1_700_000_000.0
    topic_mids: Dict[str, set] = {}
    ts = base
    for topic in TOPIC_DATA:
        for i, m in enumerate(TOPIC_DATA[topic]["mems"]):
            _, mids, _ = eng._write_at(f"[用户消息] 讨论 {topic}",
                                  [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                                  timestamp=ts)
            topic_mids.setdefault(topic, set()).add(mids[0])
            ts += 60

    purities = []
    for topic in TOPIC_DATA:
        qv = _enc(_query_for(topic))
        results = eng.recall(query_vector=qv, top_k=10, max_rounds=1)
        bulls = [r for r in results if r["hit_kind"] == "bullseye"]
        if not bulls:
            purities.append(0.0)
            continue
        same = sum(1 for r in bulls if r["memory_id"] in topic_mids[topic])
        purities.append(same / len(bulls))
    avg = float(np.mean(purities))
    print(f"    (平均语义纯度: {avg:.1%})")
    assert_ge(avg, 0.7)


@case("L2", "记忆链形态可视化")
def t_L2():
    eng = _new_engine("l2"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 20)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python 讨论 #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i * 60)
    qv = _enc(_query_for("python"))
    results = eng.recall(query_vector=qv, top_k=3, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    rads = [r for r in results if r["hit_kind"] == "radiation"]
    assert_ge(len(bulls), 1)
    assert_ge(len(rads), 1)
    print(f"    [记忆链] 靶心 {len(bulls)} 条，辐射 {len(rads)} 条")
    for r in sorted(results, key=lambda x: x["timestamp"]):
        mark = "★" if r["hit_kind"] == "bullseye" else "○" if r["hit_kind"] == "radiation" else "E"
        has_raw = "带原文" if r["event_raw"] else "     "
        print(f"      {mark} [{r['hit_kind']:>10}] ts={r['timestamp']:.0f} "
              f"{has_raw}  {r['memory_content'][:40]}")


@case("L3", "脏池抗干扰")
def t_L3():
    if not USE_REAL_EMBEDDING:
        skip("需要真 embedding")
    eng = _new_engine("l3"); eng.clear()
    base = 1_700_000_000.0
    ts = base
    target_ids = set()
    for i in range(100):
        _, m, _ = eng._write_at(f"[用户消息] Python 编程 #{i}",
                           [{"content": f"用户询问了 Python 协程的并发实现方案 {i}",
                             "type": MEMORY_TYPE_NORMAL}],
                           timestamp=ts)
        target_ids.add(m[0])
        ts += 60
    for i in range(200):
        eng._write_at(f"[用户消息] Python 动物 #{i}",
                 [{"content": f"用户询问了 Python 蛇的饲养方法和习性 {i}",
                   "type": MEMORY_TYPE_NORMAL}],
                 timestamp=ts)
        ts += 60
    qv = _enc("Python 协程 并发编程")
    results = eng.recall(query_vector=qv, top_k=10, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    if bulls:
        pure = sum(1 for r in bulls if r["memory_id"] in target_ids) / len(bulls)
        print(f"    (脏池纯度: {pure:.1%})")
        assert_ge(pure, 0.7)


@case("L4", "无匹配查询不崩溃")
def t_L4():
    eng = _new_engine("l4"); eng.clear()
    base = 1_700_000_000.0
    mems = _mems_for("python", 10)
    for i, m in enumerate(mems):
        eng._write_at(f"[用户消息] Python #{i}",
                 [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                 timestamp=base + i)
    em = eng.add_experience("用户偏好结论先行的回答方式")
    qv = _enc("量子计算 超导材料 拓扑量子比特")
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    ret_exp = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret_exp, {em}, "经验应全量返回")


# ==================================================================
# M · 数组查询（多词映射召回）
# ==================================================================

@case("M1", "数组查询：并集召回且不重复")
def t_M1():
    eng = _new_engine("m1"); eng.clear()
    base = 1_700_000_000.0
    for i, topic in enumerate(["python", "database"]):
        for j, m in enumerate(_mems_for(topic, 2)):
            eng._write_at(f"[用户消息] 讨论 {topic} #{j}",
                      [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                      timestamp=base + i * 10 + j)
    results = eng.recall(
        query_text=[_query_for("python"), _query_for("database")],
        top_k=2, max_rounds=1, max_tokens=None, score_threshold=None,
    )
    ids = [r["memory_id"] for r in results]
    assert_eq(len(ids), len(set(ids)), "同一 memory_id 不应重复出现")
    assert_ge(len(results), 1)


@case("M2", "复合键：exp_id 与 memory_id 撞号不漏召回")
def t_M2():
    eng = _new_engine("m2"); eng.clear()
    # 重置两张表的自增序列，构造 exp_id == memory_id == 1 的必然撞号场景
    with eng._new_conn() as conn:
        with conn:
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('ai_memory','ai_experience')"
            )
    base = 1_700_000_000.0
    normal = _mems_for("python", 1)[0]
    eng._write_at(f"[用户消息] {normal}",
              [{"content": normal, "type": MEMORY_TYPE_NORMAL}],
              timestamp=base)
    eng.add_experience(EXPERIENCE_TEXTS[0])
    results = eng.recall(
        query_text=_query_for("python"), top_k=2, max_rounds=2,
        max_tokens=None, score_threshold=None,
    )
    kinds = [r["hit_kind"] for r in results]
    assert_true("experience" in kinds, "经验应被召回")
    assert_true(any(k in ("bullseye", "radiation") for k in kinds),
                "与 exp_id=1 撞号的普通记忆不应被经验整条吃掉")


@case("M3", "单字符串与单元素数组等价")
def t_M3():
    eng = _new_engine("m3"); eng.clear()
    base = 1_700_000_000.0
    q = _query_for("python")
    for i, m in enumerate(_mems_for("python", 5)):
        eng._write_at(f"[用户消息] Python #{i}",
                  [{"content": m, "type": MEMORY_TYPE_NORMAL}],
                  timestamp=base + i)
    kw = dict(top_k=2, max_rounds=1, max_tokens=None, score_threshold=None)
    r_str = eng.recall(query_text=q, **kw)
    r_arr = eng.recall(query_text=[q], **kw)
    assert_eq({r["memory_id"] for r in r_str},
              {r["memory_id"] for r in r_arr})


@case("M4", "空数组仅返回经验项")
def t_M4():
    eng = _new_engine("m4"); eng.clear()
    exp_ids = [eng.add_experience(txt) for txt in EXPERIENCE_TEXTS[:2]]
    results = eng.recall(query_text=[], top_k=2, max_rounds=1)
    assert_eq({r["memory_id"] for r in results}, set(exp_ids))


@case("M5", "encoder 降级时结果末尾追加提醒，正常时不追加")
def t_M5():
    eng = get_ai_memory(
        space_id="m5", db_path=DB_PATH, faiss_dir=IDX_DIR,
        encoder=_mock_encoder, dim=DEFAULT_EMBEDDING_DIM,
        degrade_warning=True,
    )
    try:
        kw = dict(query_text=_query_for("python"), top_k=2, max_rounds=1,
                  max_tokens=None, score_threshold=None)
        normal = eng.recall(**kw)
        assert_true(all(not r.get("is_warning") for r in normal),
                    "未降级时不应出现提醒项")

        eng._encoder_degraded = True  # 模拟 bge-m3 加载失败后的降级状态
        degraded = eng.recall(**kw)
        assert_true(degraded[-1].get("is_warning") is True,
                    "降级时末尾应追加提醒项")
        assert_true("hash-encoder" in degraded[-1]["memory_content"],
                    "提醒应说明降级原因")
        assert_true(all(not r.get("is_warning") for r in degraded[:-1]),
                    "提醒只应追加一条且位于末尾")
    finally:
        eng.close()


@case("M6", "经验表独立读取接口：全量/过滤/分页/排序")
def t_M6():
    eng = _new_engine("m6"); eng.clear()
    base = 1_700_000_000.0
    eid = eng.add_event("[用户消息] 来源事件", timestamp=base)
    ids = [
        eng.add_experience("经验A", source_event_id=eid, timestamp=base + 1),
        eng.add_experience("经验B", timestamp=base + 2),
        eng.add_experience("经验C", timestamp=base + 3),
    ]

    all_exps = eng.get_experiences()
    assert_eq([r["exp_id"] for r in all_exps], ids)
    assert_eq([r["exp_content"] for r in all_exps], ["经验A", "经验B", "经验C"])
    assert_true(all(r["memory_type"] == MEMORY_TYPE_EXPERIENCE for r in all_exps))
    assert_true(all(r["event_raw"] is None for r in all_exps))

    by_event = eng.get_experiences(source_event_id=eid)
    assert_eq([r["exp_id"] for r in by_event], [ids[0]])

    page = eng.get_experiences(limit=1, offset=1)
    assert_eq([r["exp_id"] for r in page], [ids[1]])

    desc = eng.get_experiences(order_desc=True, limit=1)
    assert_eq([r["exp_id"] for r in desc], [ids[-1]])

    assert_eq(eng.get_experiences(exp_ids=[]), [])
    assert_eq([r["exp_id"] for r in eng.get_experiences(exp_ids=[ids[2]])], [ids[2]])


# ==================================================================
# M7: 就近无条件召回
# ==================================================================

@case("M7", "就近召回：默认关闭时不出现 recent 项")
def t_M7_default_off():
    eng = _new_engine("m7_off"); eng.clear()
    base = 1_700_000_000.0
    for i in range(5):
        eng._write_at(f"[用户消息] 就近默认关闭 #{i}",
                      [{"content": f"记忆{i}", "type": MEMORY_TYPE_NORMAL}],
                      timestamp=base + i)
    # 不传 include_recent → 读配置(默认 false)
    r = eng.recall(query_vector=None)
    assert_true(all(x.get("hit_kind") != "recent" for x in r),
                "默认关闭时不应有 recent 项")
    # 显式关闭
    r2 = eng.recall(query_vector=None, include_recent=False)
    assert_true(all(x.get("hit_kind") != "recent" for x in r2),
                "显式关闭时不应有 recent 项")
    eng.close()


@case("M7", "就近召回：打开后无条件返回最近记忆，且按时间升序")
def t_M7_basic():
    eng = _new_engine("m7_basic"); eng.clear()
    base = 1_700_000_000.0
    for i in range(5):
        eng._write_at(f"[事件] #{i}",
                      [{"content": f"记忆{i}", "type": MEMORY_TYPE_NORMAL}],
                      timestamp=base + i)
    # query 完全无关，就近仍应返回
    qv = _enc("完全不相关的查询zzzz")
    r = eng.recall(query_vector=qv, top_k=1, max_rounds=1,
                   include_recent=True, recent_n=3, recent_max_tokens=1000)
    recents = [x for x in r if x.get("hit_kind") == "recent"]
    assert_eq(len(recents), 3, "应返回 3 条就近记忆")
    # 本轮改动：就近项带 event_raw 原文，供注入正式上下文（P2/P3）
    assert_eq([x["event_raw"] for x in recents], ["[事件] #2", "[事件] #3", "[事件] #4"],
              "就近项应带最近三条的事件原文")
    ts = [x["timestamp"] for x in recents]
    assert_true(ts == sorted(ts), "结果按时间升序")
    eng.close()


@case("M7", "就近召回：带原文、按 size 封顶（超长条降级记忆点、不断档）")
def t_M7_raw_with_size_cap():
    eng = _new_engine("m7_rawsize"); eng.clear()
    base = 1_700_000_000.0
    short = "[事件] 短消息"
    long_raw = "[事件] " + "超长文本" * 5000  # 单条远超 size 上限
    eng._write_at(short, [{"content": "短记忆", "type": MEMORY_TYPE_NORMAL}],
                  timestamp=base)
    eng._write_at(long_raw, [{"content": "长记忆", "type": MEMORY_TYPE_NORMAL}],
                  timestamp=base + 1)

    # size 上限 100：最新超长条不跳过、改用该条记忆点；较早短条仍是原文；序列不断档
    r = eng.recall(query_vector=None, include_recent=True, max_tokens=1000000,
                   recent_n=10, recent_max_tokens=100000, recent_max_size=100)
    recents = [x for x in r if x.get("hit_kind") == "recent"]
    assert_eq(len(recents), 2, "两条都应在，超长条降级而非跳过（就近序列不断档）")
    assert_eq(recents[0]["event_raw"], short, "较早的短条仍是原文")
    assert_eq(recents[0]["inject_kind"], "raw", "短条标记为原文")
    assert_eq(recents[1]["event_raw"], "长记忆", "超长条降级为该条记忆点")
    assert_eq(recents[1]["inject_kind"], "memory_point", "超长条标记为记忆点")
    assert_true(all(x["timestamp"] for x in recents), "降级项仍保留时间戳/位置")

    # size 上限放宽到足够大：两条都进，且原文完整回传
    r2 = eng.recall(query_vector=None, include_recent=True, max_tokens=1000000,
                    recent_n=10, recent_max_tokens=100000, recent_max_size=100000)
    recents2 = [x for x in r2 if x.get("hit_kind") == "recent"]
    assert_eq(len(recents2), 2, "size 足够大时两条都应返回")
    assert_true(any(x["event_raw"] == long_raw for x in recents2), "超长原文应完整回传")
    assert_true(all(x["inject_kind"] == "raw" for x in recents2), "预算充足时均为原文")
    eng.close()


@case("M7", "召回侧记忆点上下文：get_recent_memory_context 取记忆点、按字符封顶")
def t_M7_memory_point_context():
    eng = _new_engine("m7_mpctx"); eng.clear()
    base = 1_700_000_000.0
    eng._write_at("[事件原文A] 很长很长的原文内容不应出现在记忆点上下文里",
                  [{"content": "记忆点甲", "type": MEMORY_TYPE_NORMAL}], timestamp=base)
    eng._write_at("[事件原文B] 另一段长原文",
                  [{"content": "记忆点乙", "type": MEMORY_TYPE_NORMAL}], timestamp=base + 1)

    ctx = eng.get_recent_memory_context(max_chars=100)
    assert_in("记忆点甲", ctx, "应含较早的记忆点")
    assert_in("记忆点乙", ctx, "应含较新的记忆点")
    assert_not_in("很长很长的原文", ctx, "不应含事件原文")
    assert_true(ctx.index("记忆点甲") < ctx.index("记忆点乙"), "应按时间升序拼接")

    ctx2 = eng.get_recent_memory_context(max_chars=4)
    assert_eq(ctx2, "记忆点乙", "字符上限应生效，只取最新一条")
    eng.close()


@case("M7", "就近召回：条数上限与 token 上限双触发取交集")
def t_M7_limits():
    eng = _new_engine("m7_limits"); eng.clear()
    base = 1_700_000_000.0
    for i in range(10):
        eng._write_at(f"[事件] #{i}",
                      [{"content": "记忆" + str(i) + "内容很长" * 5,
                        "type": MEMORY_TYPE_NORMAL}],
                      timestamp=base + i)
    # 条数上限 2
    r1 = eng.recall(query_vector=None, include_recent=True,
                    recent_n=2, recent_max_tokens=100000)
    assert_eq(len([x for x in r1 if x.get("hit_kind") == "recent"]), 2,
              "条数上限应生效")
    # token 上限很小：每条约 (2 + 30) token，给 10 token 应一条都取不到
    r2 = eng.recall(query_vector=None, include_recent=True,
                    recent_n=10, recent_max_tokens=1)
    assert_eq(len([x for x in r2 if x.get("hit_kind") == "recent"]), 0,
              "token 上限应生效，超阈值即停")
    eng.close()


@case("M7", "就近召回：经验不进就近通道")
def t_M7_no_experience():
    eng = _new_engine("m7_noexp"); eng.clear()
    base = 1_700_000_000.0
    eid = eng.add_event("[事件]", timestamp=base)
    eng.add_experience("一条经验", source_event_id=eid, timestamp=base + 100)
    for i in range(3):
        eng._write_at(f"[事件] #{i}",
                      [{"content": f"记忆{i}", "type": MEMORY_TYPE_NORMAL}],
                      timestamp=base + i)
    r = eng.recall(query_vector=None, include_recent=True,
                   recent_n=10, recent_max_tokens=10000)
    recents = [x for x in r if x.get("hit_kind") == "recent"]
    assert_true(all(x["memory_type"] == MEMORY_TYPE_NORMAL for x in recents),
                "经验不应进就近通道")
    exps = [x for x in r if x.get("hit_kind") == "experience"]
    assert_true(len(exps) >= 1, "经验仍应通过经验通道全量入集")
    eng.close()


@case("M7", "就近召回：同一条被映射命中时保留映射标记（映射优先）")
def t_M7_mapping_priority():
    eng = _new_engine("m7_priority"); eng.clear()
    base = 1_700_000_000.0
    # 只有一条记忆，既是最新的、又会被向量命中
    eng._write_at("[事件] 靶心",
                  [{"content": "Python 协程 调度", "type": MEMORY_TYPE_NORMAL}],
                  timestamp=base)
    qv = _enc("Python 协程")
    r = eng.recall(query_vector=qv, top_k=1, max_rounds=1,
                   include_recent=True, recent_n=10, recent_max_tokens=10000)
    # 这条记忆只能出现一次，且 hit_kind 应为 bullseye（映射优先，不被 recent 覆盖）
    hits = [x for x in r if x["memory_content"] == "Python 协程 调度"]
    assert_eq(len(hits), 1, "同一条记忆不应重复出现")
    assert_true(hits[0]["hit_kind"] in ("bullseye", "radiation"),
                "映射命中应优先于 recent")
    eng.close()


@case("M7", "就近召回：显式 True 覆盖配置的默认关闭")
def t_M7_override():
    eng = _new_engine("m7_override"); eng.clear()
    base = 1_700_000_000.0
    for i in range(2):
        eng._write_at(f"[事件] #{i}",
                      [{"content": f"记忆{i}", "type": MEMORY_TYPE_NORMAL}],
                      timestamp=base + i)
    r = eng.recall(query_vector=None, include_recent=True,
                   recent_n=1, recent_max_tokens=1000)
    assert_eq(len([x for x in r if x.get("hit_kind") == "recent"]), 1,
              "显式 True 应覆盖配置默认关闭")
    eng.close()


@case("M8", "跨会话：经验全局共享，普通记忆按会话隔离")
def t_M8_cross_session_scope():
    s1 = _new_engine("m8_s1"); s1.clear()
    s2 = _new_engine("m8_s2"); s2.clear()
    base = 1_700_000_000.0

    # s1 写 1 条普通记忆 + 1 条经验
    eid1, mids1, exp1 = s1._write_at(
        "[s1事件]", [{"content": "会话1独有普通记忆", "type": MEMORY_TYPE_NORMAL},
                   {"content": "全局可复用经验", "type": MEMORY_TYPE_EXPERIENCE}],
        timestamp=base)
    assert_eq(len(mids1), 1, "s1 普通记忆 1 条")
    assert_eq(len(exp1), 1, "s1 经验 1 条")

    # s2 只写自己的普通记忆
    eid2, mids2, exp2 = s2._write_at(
        "[s2事件]", [{"content": "会话2独有普通记忆", "type": MEMORY_TYPE_NORMAL}],
        timestamp=base + 10)

    # 1) s2 的 get_experiences 应看到 s1 的经验（跨会话共享）
    s2_exps = s2.get_experiences()
    s2_exp_ids = {r["exp_id"] for r in s2_exps}
    assert_in(exp1[0], s2_exp_ids, "s2 应看到 s1 写入的全局经验")

    # 2) s2 的 recall 经验项也应包含 s1 经验
    hit_exp_ids = {r["memory_id"] for r in s2.recall(query_vector=None)
                   if r.get("hit_kind") == "experience"}
    assert_in(exp1[0], hit_exp_ids, "s2 recall 应含 s1 的全局经验")

    # 3) s2 的普通记忆列表不含 s1 的普通记忆（会话隔离）
    s2_normal = {r["memory_id"] for r in s2.list_memories(memory_type=0)}
    assert_not_in(mids1[0], s2_normal, "s2 不应看到 s1 的普通记忆")
    assert_in(mids2[0], s2_normal, "s2 应看到自己的普通记忆")

    # 4) recall 映射/就近项不含 s1 普通记忆
    s2_hit_normal = {r["memory_id"] for r in s2.recall(query_vector=None,
                                                        include_recent=True)
                     if r.get("hit_kind") in ("bullseye", "radiation", "recent")}
    assert_not_in(mids1[0], s2_hit_normal, "s2 召回不应命中 s1 的普通记忆")

    s1.close(); s2.close()


@case("M8", "跨会话：clear 默认清全局经验，include_global_experience=False 保留")
def t_M8_clear_scope():
    s1 = _new_engine("m8_clear1"); s1.clear()
    s2 = _new_engine("m8_clear2"); s2.clear()

    e1 = s1.add_experience("待保留的共享经验A")
    s1._write_at("[s1]", [{"content": "s1记忆", "type": MEMORY_TYPE_NORMAL}],
                 timestamp=1_700_000_000.0)

    # s1 清空但保留全局经验
    s1.clear(include_global_experience=False)
    ids_after = {r["exp_id"] for r in s2.get_experiences()}
    assert_in(e1, ids_after, "clear(False) 后 s2 仍应看到全局经验")

    # s1 普通记忆应被清掉
    assert_eq(len(s1.list_memories(memory_type=0)), 0, "clear 应清本会话普通记忆")

    # 默认 clear() 清全局经验
    s1.clear()
    assert_eq(s2.get_experiences(), [], "默认 clear 应清掉全局经验")

    s1.close(); s2.close()


# ==================================================================
# main
# ==================================================================

def main():
    print("=" * 72)
    print(" AI 记忆系统 —— 全面测试套件（经验解耦版）")
    print("=" * 72)
    print(f"临时库: {DB_PATH}")
    print(f"Encoder: {'bge-m3 (真实)' if USE_REAL_EMBEDDING else 'mock'}")
    print(f"总用例: {len(_ALL_CASES)}")
    print("=" * 72)

    global _PASS, _FAIL, _SKIP
    t_start = time.time()

    for name, fn in _ALL_CASES:
        try:
            print(f"\n[{name}]")
            fn()
            _PASS += 1
            print(f"  [PASS]")
        except _SkipCase as e:
            _SKIP += 1
            print(f"  [SKIP] {e}")
        except AssertionError as e:
            _FAIL += 1
            _FAILED.append(name)
            print(f"  [FAIL] {e}")
            traceback.print_exc()
        except Exception as e:
            _FAIL += 1
            _FAILED.append(name)
            print(f"  [ERROR] {type(e).__name__}: {e}")
            traceback.print_exc()

    elapsed = time.time() - t_start
    print("\n" + "=" * 72)
    print(f" 结果: PASS={_PASS}  FAIL={_FAIL}  SKIP={_SKIP}  耗时={elapsed:.1f}s")
    if _FAILED:
        print(" 失败用例:")
        for c in _FAILED:
            print(f"   - {c}")
    print(f" 临时目录: {TMP_DIR}")
    print("=" * 72)
    sys.exit(1 if _FAIL else 0)


if __name__ == "__main__":
    main()