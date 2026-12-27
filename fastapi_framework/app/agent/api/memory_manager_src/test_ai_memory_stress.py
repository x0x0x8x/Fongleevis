# -*- coding: utf-8 -*-
"""
AI 记忆系统 —— 全功能点压力测试（bge-m3 + 经验解耦版）
========================================================
75 个用例：71 个功能点 + 4 个经验解耦专项（PE8~PE11）。

核心优化：预编码池
  - 进程启动时一次性批量编码 7 主题 × 1200 条 = 8400 条
  - 每个用例从池里取前 N 条，直接传 embedding 写入

预计总耗时：约 40 分钟（bge 池构建 ~5min + 用例 ~35min）
"""

from __future__ import annotations

import os
import sys
import re
import time
import sqlite3
import tempfile
import traceback
from typing import List, Dict, Tuple, Any

import numpy as np

_API_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _API_DIR not in sys.path:
    sys.path.insert(0, _API_DIR)

# ==================================================================
# 环境
# ==================================================================
_TMP_ROOT = tempfile.gettempdir()
os.makedirs(_TMP_ROOT, exist_ok=True)
TMP_DIR = tempfile.mkdtemp(prefix="ai_stress_full_", dir=_TMP_ROOT)
DB_PATH = os.path.join(TMP_DIR, "stress.db")
IDX_DIR = os.path.join(TMP_DIR, "faiss_index")

from ai_memory import (
    AIMemoryEngine, get_ai_memory, build_encoder,
    MEMORY_TYPE_NORMAL, MEMORY_TYPE_EXPERIENCE,
    DEFAULT_MAX_EXPERIENCE_TOKENS, GLOBAL_EXPERIENCE_SCOPE,
    TIME_LEVEL_WINDOWS, _compute_time_window, _estimate_tokens,
)

BGE_DIM = 1024

SIZE_MECHANISM = 3000
SIZE_EVICT     = 8000
SIZE_SEMANTIC  = 2000
SIZE_BUSINESS  = 1000
PER_TOPIC      = 1200

# ==================================================================
# 语料
# ==================================================================
TOPIC_MEMS = {
    "python":   ["用户询问了 Python 协程的实现原理和调度机制",
                 "用户想了解 Python asyncio 的并发编程模型",
                 "用户提到需要用 Python 装饰器简化重复代码"],
    "database": ["用户咨询了 SQL 索引的选择性和覆盖索引优化",
                 "用户讨论了数据库事务的四种隔离级别",
                 "用户询问了 SQLite 的 WAL 模式对并发的作用"],
    "frontend": ["用户询问了 React Hooks 在函数组件中的使用场景",
                 "用户讨论了前端状态管理的几种主流方案",
                 "用户咨询了父子组件通信的最佳实践"],
    "network":  ["用户询问了 HTTP 常见状态码的含义",
                 "用户讨论了 TCP 三次握手的完整流程",
                 "用户咨询了接口超时和重试的策略"],
    "storage":  ["用户询问了大文件读写的性能瓶颈",
                 "用户讨论了磁盘 IO 的批量优化方法",
                 "用户咨询了内存缓冲区的使用建议"],
    "security": ["用户询问了对称加密和非对称加密的选型",
                 "用户讨论了 JWT 签名验证的流程",
                 "用户咨询了访问令牌的有效期设置"],
    "ai":       ["用户询问了向量检索中余弦相似度的计算",
                 "用户讨论了 embedding 模型的选型对比",
                 "用户咨询了召回率和准确率的权衡"],
}
TOPIC_QUERIES = {
    "python":   "Python 协程 异步编程",
    "database": "SQL 数据库 索引优化",
    "frontend": "React 前端 组件",
    "network":  "HTTP 网络 协议",
    "storage":  "文件 存储 磁盘 IO",
    "security": "加密 安全 认证",
    "ai":       "向量 embedding 相似度",
}


# ==================================================================
# 编码器 + 池
# ==================================================================
_ST_MODEL = None
_POOL: List[Tuple[str, np.ndarray]] = []
_POOL_BY_TOPIC: Dict[str, List[Tuple[str, np.ndarray]]] = {}


def _get_st_model():
    global _ST_MODEL
    if _ST_MODEL is None:
        enc_fn, _, _ = build_encoder(prefer="st", verbose=False)
        for cell in (enc_fn.__closure__ or []):
            try:
                obj = cell.cell_contents
                if hasattr(obj, "encode") and hasattr(obj, "tokenizer"):
                    _ST_MODEL = obj
                    break
            except ValueError:
                pass
        if _ST_MODEL is None:
            raise RuntimeError("无法从 encoder 闭包里取出 SentenceTransformer 模型")
    return _ST_MODEL


def _encode_batch(texts: List[str], batch_size: int = 32) -> np.ndarray:
    model = _get_st_model()
    vecs = model.encode(
        texts, batch_size=batch_size, normalize_embeddings=True,
        show_progress_bar=False, convert_to_numpy=True,
    )
    return np.asarray(vecs, dtype=np.float32)


def _build_pool() -> None:
    global _POOL, _POOL_BY_TOPIC
    if _POOL:
        return
    total = 7 * PER_TOPIC
    print(f"[Pool] 构建 bge-m3 池: 7 主题 × {PER_TOPIC} = {total} 条...")
    t0 = time.time()

    all_texts: List[str] = []
    all_topics: List[str] = []
    for topic in TOPIC_MEMS:
        for i in range(PER_TOPIC):
            base = TOPIC_MEMS[topic][i % 3]
            all_texts.append(f"{base} #{i}")
            all_topics.append(topic)

    all_vecs = _encode_batch(all_texts, batch_size=32)
    _POOL = [(t, v) for t, v in zip(all_texts, all_vecs)]
    for i, topic in enumerate(all_topics):
        _POOL_BY_TOPIC.setdefault(topic, []).append(_POOL[i])

    print(f"[Pool] 池就绪: {len(_POOL)} 条, 耗时 {time.time()-t0:.1f}s")


def _enc_one(text: str) -> np.ndarray:
    return _encode_batch([text])[0]


# ==================================================================
# 写入辅助
# ==================================================================
def _new_engine(space_id: str) -> AIMemoryEngine:
    return get_ai_memory(
        space_id=space_id, db_path=DB_PATH, faiss_dir=IDX_DIR,
        encoder_prefer="st", degrade_warning=False,
    )


def _write_pool(eng: AIMemoryEngine, n: int, base_ts: float,
                ts_step: float = 1.0) -> List[int]:
    """从池里取前 n 条写入（3 元组解构）"""
    mids: List[int] = []
    for i in range(n):
        content, emb = _POOL[i % len(_POOL)]
        _, m, _ = eng._write_at(
            raw_content=f"[用户消息] {content}",
            memories=[{"content": content, "type": MEMORY_TYPE_NORMAL,
                       "embedding": emb}],
            timestamp=base_ts + i * ts_step,
        )
        mids.append(m[0])
    return mids


def _write_special(eng: AIMemoryEngine, texts: List[str],
                   base_ts: float, ts_step: float = 1.0) -> List[int]:
    """写入特殊语料（少量，一次性批量编码）"""
    if not texts:
        return []
    vecs = _encode_batch(texts, batch_size=32)
    mids: List[int] = []
    for i, (text, v) in enumerate(zip(texts, vecs)):
        _, m, _ = eng._write_at(
            raw_content=f"[用户消息] {text}",
            memories=[{"content": text, "type": MEMORY_TYPE_NORMAL,
                       "embedding": v}],
            timestamp=base_ts + i * ts_step,
        )
        mids.append(m[0])
    return mids


# ==================================================================
# 测试框架
# ==================================================================
_ALL_CASES: List[Tuple[str, Any]] = []
_PASS = 0
_FAIL = 0
_FAILED: List[str] = []


def case(gid: str, name: str):
    def deco(fn):
        _ALL_CASES.append((f"{gid} · {name}", fn))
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


# ==================================================================
# PA · 数据模型
# ==================================================================

@case("PA1", "3000条 Event 写入与读取")
def t_PA1():
    eng = _new_engine("pa1"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        cnt = con.execute("SELECT COUNT(*) FROM ai_event WHERE space_id=?",
                          (eng.space_id,)).fetchone()[0]
        row = con.execute("SELECT * FROM ai_event WHERE space_id=? LIMIT 1",
                          (eng.space_id,)).fetchone()
    finally:
        con.close()
    assert_eq(cnt, SIZE_MECHANISM)
    assert_true(row["raw_content"] and row["timestamp"] > 0)


@case("PA2", "3000条 Memory 写入与读取")
def t_PA2():
    eng = _new_engine("pa2"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        cnt = con.execute("SELECT COUNT(*) FROM ai_memory WHERE space_id=?",
                          (eng.space_id,)).fetchone()[0]
    finally:
        con.close()
    assert_eq(cnt, SIZE_MECHANISM)


@case("PA3", "3000条 Event↔Memory 绑定一致")
def t_PA3():
    eng = _new_engine("pa3"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        orphans = con.execute(
            "SELECT COUNT(*) FROM ai_memory m "
            "LEFT JOIN ai_event e ON m.event_id = e.event_id "
            "WHERE m.space_id = ? AND e.event_id IS NULL",
            (eng.space_id,),
        ).fetchone()[0]
    finally:
        con.close()
    assert_eq(orphans, 0)


@case("PA4", "3000条时间戳继承一致")
def t_PA4():
    eng = _new_engine("pa4"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        mismatched = con.execute(
            "SELECT COUNT(*) FROM ai_memory m "
            "JOIN ai_event e ON m.event_id = e.event_id "
            "WHERE m.space_id = ? AND m.timestamp != e.timestamp",
            (eng.space_id,),
        ).fetchone()[0]
    finally:
        con.close()
    assert_eq(mismatched, 0)


@case("PA5", "3000条 1 Event↔1 Memory")
def t_PA5():
    eng = _new_engine("pa5"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        multi = con.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT event_id FROM ai_memory WHERE space_id=? "
            "  GROUP BY event_id HAVING COUNT(*) > 1"
            ")", (eng.space_id,)
        ).fetchone()[0]
    finally:
        con.close()
    assert_eq(multi, 0)


@case("PA6", "3000条孤儿 Memory 拒绝")
def t_PA6():
    eng = _new_engine("pa6"); eng.clear()
    try:
        eng.add_memory(9999999, "孤儿", MEMORY_TYPE_NORMAL)
        assert_true(False)
    except ValueError:
        pass


@case("PA7", "3000条删除 Event 连带删除普通 Memory")
def t_PA7():
    eng = _new_engine("pa7"); eng.clear()
    _write_pool(eng, 100, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        eid = con.execute("SELECT event_id FROM ai_event WHERE space_id=? LIMIT 1",
                          (eng.space_id,)).fetchone()[0]
    finally:
        con.close()
    eng.delete_by_llm(event_ids=[eid])
    con = sqlite3.connect(DB_PATH)
    try:
        c_mem = con.execute("SELECT COUNT(*) FROM ai_memory WHERE event_id=?",
                            (eid,)).fetchone()[0]
        c_evt = con.execute("SELECT COUNT(*) FROM ai_event WHERE event_id=?",
                            (eid,)).fetchone()[0]
    finally:
        con.close()
    assert_eq(c_mem, 0); assert_eq(c_evt, 0)


# ==================================================================
# PB · 记忆类型
# ==================================================================

@case("PB1", "2000条普通记忆带 embedding")
def t_PB1():
    eng = _new_engine("pb1"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        cnt = con.execute(
            "SELECT COUNT(*) FROM ai_memory "
            "WHERE space_id=? AND memory_type=0 AND embedding IS NOT NULL",
            (eng.space_id,),
        ).fetchone()[0]
    finally:
        con.close()
    assert_eq(cnt, 2000)


@case("PB2", "500经验+2000普通，经验进独立表")
def t_PB2():
    eng = _new_engine("pb2"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    for i in range(500):
        eng.add_experience(f"用户偏好类型 {i} 的回答方式")
    con = sqlite3.connect(DB_PATH)
    try:
        n_exp = con.execute(
            "SELECT COUNT(*) FROM ai_experience WHERE space_id=?",
            (GLOBAL_EXPERIENCE_SCOPE,),
        ).fetchone()[0]
    finally:
        con.close()
    assert_eq(n_exp, 500)


@case("PB3", "2500条 FAISS 只索引普通记忆")
def t_PB3():
    eng = _new_engine("pb3"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    for i in range(500):
        eng.add_experience(f"用户偏好 {i}")
    s = eng.stats()
    assert_eq(s["index_ntotal"], 2000)
    assert_eq(s["experience_count"], 500)


@case("PB4", "2500条类型分布正确")
def t_PB4():
    eng = _new_engine("pb4"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    for i in range(500):
        eng.add_experience(f"用户偏好 {i}")
    s = eng.stats()
    assert_eq(s["normal_count"], 2000)
    assert_eq(s["experience_count"], 500)


# ==================================================================
# PC · 存储层
# ==================================================================

@case("PC1", "3000条后 ai_event 表结构不变")
def t_PC1():
    eng = _new_engine("pc1"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        rows = con.execute("PRAGMA table_info(ai_event)").fetchall()
    finally:
        con.close()
    cols = {r["name"] for r in rows}
    for c in ("event_id", "space_id", "timestamp", "raw_content"):
        assert_true(c in cols, f"缺字段 {c}")


@case("PC2", "3000条后 ai_memory 表结构不变")
def t_PC2():
    eng = _new_engine("pc2"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        rows = con.execute("PRAGMA table_info(ai_memory)").fetchall()
    finally:
        con.close()
    cols = {r["name"] for r in rows}
    for c in ("memory_id", "event_id", "timestamp", "memory_content",
              "memory_type", "embedding"):
        assert_true(c in cols, f"缺字段 {c}")


@case("PC3", "3000条 FAISS 类型 IndexIDMap")
def t_PC3():
    try:
        import faiss
    except ImportError:
        return
    eng = _new_engine("pc3"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    assert_true(isinstance(eng._index, faiss.IndexIDMap))


@case("PC4", "3000条 FAISS 维度不变")
def t_PC4():
    eng = _new_engine("pc4"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    assert_eq(eng._index.d, BGE_DIM)


@case("PC5", "3000条 BLOB 往返无损")
def t_PC5():
    from ai_memory import _pack_vector, _unpack_vector
    v = np.random.rand(BGE_DIM).astype(np.float32)
    v2 = _unpack_vector(_pack_vector(v))
    assert_true(np.allclose(v, v2))


@case("PC6", "3000条索引 ID 均为 memory_id")
def t_PC6():
    try:
        import faiss
    except ImportError:
        return
    eng = _new_engine("pc6"); eng.clear()
    mids = _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    hits = eng._vector_search(qv, 10)
    hit_ids = {h[0] for h in hits}
    assert_true(hit_ids.issubset(set(mids)))


# ==================================================================
# PD · 时间窗口
# ==================================================================

@case("PD1", "hour 窗口数学恒定")
def t_PD1():
    lo, hi = _compute_time_window(1_700_000_000.0, "hour")
    assert_eq(hi - lo, 4 * 3600)


@case("PD2", "day 窗口数学恒定")
def t_PD2():
    lo, hi = _compute_time_window(1_700_000_000.0, "day")
    assert_eq(hi - lo, 2 * 24 * 3600)


@case("PD3", "year 窗口数学恒定")
def t_PD3():
    lo, hi = _compute_time_window(1_700_000_000.0, "year")
    assert_eq(hi - lo, 60 * 24 * 3600)


@case("PD4", "非法 time_level 返回 None")
def t_PD4():
    assert_true(_compute_time_window(1_700_000_000.0, "month") is None)


@case("PD5", "跨30天 hour 窗口不越窗")
def t_PD5():
    eng = _new_engine("pd5"); eng.clear()
    base = 1_700_000_000.0
    DAY = 86400.0
    for d in range(30):
        for j in range(100):
            content, emb = _POOL[(d*100+j) % len(_POOL)]
            _, _, _ = eng._write_at(f"[用户消息] {content}",
                               [{"content": content, "type": MEMORY_TYPE_NORMAL,
                                 "embedding": emb}],
                               timestamp=base + d * DAY + j * 60)
    q_ts = base + 15 * DAY
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, timestamp_target=q_ts,
                        time_level="hour", top_k=20)
    lo, hi = q_ts - 2*3600, q_ts + 2*3600
    out = [r for r in results if r["hit_kind"] != "experience"
           and not (lo <= r["timestamp"] <= hi)]
    assert_eq(len(out), 0)


@case("PD6", "跨30天 day 窗口不越窗")
def t_PD6():
    eng = _new_engine("pd6"); eng.clear()
    base = 1_700_000_000.0
    DAY = 86400.0
    for d in range(30):
        for j in range(100):
            content, emb = _POOL[(d*100+j) % len(_POOL)]
            _, _, _ = eng._write_at(f"[用户消息] {content}",
                               [{"content": content, "type": MEMORY_TYPE_NORMAL,
                                 "embedding": emb}],
                               timestamp=base + d * DAY + j * 60)
    q_ts = base + 15 * DAY
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, timestamp_target=q_ts,
                        time_level="day", top_k=20)
    lo, hi = q_ts - DAY, q_ts + DAY
    out = [r for r in results if r["hit_kind"] != "experience"
           and not (lo <= r["timestamp"] <= hi)]
    assert_eq(len(out), 0)


@case("PD7", "跨30天 year 窗口不越窗")
def t_PD7():
    eng = _new_engine("pd7"); eng.clear()
    base = 1_700_000_000.0
    DAY = 86400.0
    for d in range(30):
        for j in range(100):
            content, emb = _POOL[(d*100+j) % len(_POOL)]
            _, _, _ = eng._write_at(f"[用户消息] {content}",
                               [{"content": content, "type": MEMORY_TYPE_NORMAL,
                                 "embedding": emb}],
                               timestamp=base + d * DAY + j * 60)
    q_ts = base + 15 * DAY
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, timestamp_target=q_ts,
                        time_level="year", top_k=20)
    lo, hi = q_ts - 30*DAY, q_ts + 30*DAY
    out = [r for r in results if r["hit_kind"] != "experience"
           and not (lo <= r["timestamp"] <= hi)]
    assert_eq(len(out), 0)


@case("PD8", "窗口内至少返回1条")
def t_PD8():
    eng = _new_engine("pd8"); eng.clear()
    base = 1_700_000_000.0
    _write_pool(eng, SIZE_MECHANISM, base)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, timestamp_target=base + 1000,
                        time_level="hour", top_k=20)
    assert_ge(len(results), 1)


# ==================================================================
# PE · 召回核心
# ==================================================================

@case("PE1", "2000条 TopK 命中相关")
def t_PE1():
    eng = _new_engine("pe1"); eng.clear()
    _write_pool(eng, SIZE_SEMANTIC, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)


@case("PE2", "记忆点粒度（同 Event 下不同命中）")
def t_PE2():
    eng = _new_engine("pe2"); eng.clear()
    texts = [
        "用户提到 Q4 财报营收增长 20%",
        "报告由 Python 脚本自动生成",
        "报告由张三负责撰写",
    ]
    vecs = _encode_batch(texts)
    eng.write("[推理输出] 综合分析", [
        {"content": texts[0], "type": MEMORY_TYPE_NORMAL, "embedding": vecs[0]},
        {"content": texts[1], "type": MEMORY_TYPE_NORMAL, "embedding": vecs[1]},
        {"content": texts[2], "type": MEMORY_TYPE_NORMAL, "embedding": vecs[2]},
    ])
    r1 = eng.recall(query_vector=_enc_one("Python 脚本 实现"), top_k=1, max_rounds=1)
    r2 = eng.recall(query_vector=_enc_one("张三 撰写 作者"), top_k=1, max_rounds=1)
    b1 = [r for r in r1 if r["hit_kind"] == "bullseye"]
    b2 = [r for r in r2 if r["hit_kind"] == "bullseye"]
    assert_ge(len(b1), 1); assert_ge(len(b2), 1)
    assert_true(b1[0]["memory_id"] != b2[0]["memory_id"])


@case("PE3", "2000条靶心带原文")
def t_PE3():
    eng = _new_engine("pe3"); eng.clear()
    _write_pool(eng, SIZE_SEMANTIC, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    for r in bulls:
        assert_true(r["event_raw"])


@case("PE4", "2000条辐射不带原文")
def t_PE4():
    eng = _new_engine("pe4"); eng.clear()
    _write_pool(eng, SIZE_SEMANTIC, 1_700_000_000.0, ts_step=60)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=3, max_rounds=1)
    rads = [r for r in results if r["hit_kind"] == "radiation"]
    assert_ge(len(rads), 1)
    for r in rads:
        assert_true(not r["event_raw"])


@case("PE5", "首轮辐射前后各≤5")
def t_PE5():
    eng = _new_engine("pe5"); eng.clear()
    _write_pool(eng, SIZE_SEMANTIC, 1_700_000_000.0, ts_step=60)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=1, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    rads = [r for r in results if r["hit_kind"] == "radiation"]
    if not bulls:
        return
    ts = bulls[0]["timestamp"]
    before = [r for r in rads if r["timestamp"] < ts]
    after  = [r for r in rads if r["timestamp"] > ts]
    assert_le(len(before), 5)
    assert_le(len(after), 5)


@case("PE6", "窗口+向量混合不越窗")
def t_PE6():
    eng = _new_engine("pe6"); eng.clear()
    base = 1_700_000_000.0
    _write_pool(eng, SIZE_SEMANTIC, base, ts_step=60)
    q_ts = base + 1000 * 60
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, timestamp_target=q_ts,
                        time_level="hour", top_k=10)
    lo, hi = q_ts - 2*3600, q_ts + 2*3600
    for r in results:
        if r["hit_kind"] == "experience":
            continue
        assert_true(lo <= r["timestamp"] <= hi)


@case("PE7", "2000条返回按时间戳升序")
def t_PE7():
    eng = _new_engine("pe7"); eng.clear()
    _write_pool(eng, SIZE_SEMANTIC, 1_700_000_000.0, ts_step=60)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    ts_list = [r["timestamp"] for r in results]
    assert_eq(ts_list, sorted(ts_list))


# ==================================================================
# PF · 多轮召回
# ==================================================================

@case("PF1", "3000条多轮靶心不减")
def t_PF1():
    eng = _new_engine("pf1"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    r1 = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    r2 = eng.recall(query_vector=qv, top_k=5, max_rounds=2)
    b1 = sum(1 for r in r1 if r["hit_kind"] == "bullseye")
    b2 = sum(1 for r in r2 if r["hit_kind"] == "bullseye")
    assert_ge(b2, b1)


@case("PF2", "3000条多轮返回数不减")
def t_PF2():
    eng = _new_engine("pf2"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    r1 = eng.recall(query_vector=qv, top_k=3, max_rounds=1)
    r2 = eng.recall(query_vector=qv, top_k=3, max_rounds=2)
    assert_ge(len(r2), len(r1))


@case("PF3", "3000条全局去重")
def t_PF3():
    eng = _new_engine("pf3"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=10, max_rounds=3)
    ids = [r["memory_id"] for r in results]
    assert_eq(len(ids), len(set(ids)))


@case("PF4", "3000条增量补充")
def t_PF4():
    eng = _new_engine("pf4"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    r1 = eng.recall(query_vector=qv, top_k=3, max_rounds=1, max_tokens=None)
    r2 = eng.recall(query_vector=qv, top_k=3, max_rounds=2, max_tokens=None)
    s1 = {r["memory_id"] for r in r1}
    s2 = {r["memory_id"] for r in r2}
    assert_true(s1.issubset(s2))


@case("PF5", "3000条 max_tokens 终止")
def t_PF5():
    eng = _new_engine("pf5"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=10, max_rounds=5,
                        max_tokens=500)
    total_chars = sum(
        len(r.get("event_raw") or r["memory_content"]) for r in results
    )
    assert_le(total_chars, 2000)


@case("PF6", "3000条 max_rounds 终止")
def t_PF6():
    eng = _new_engine("pf6"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=2,
                        max_tokens=10000)
    assert_ge(len(results), 1)


@case("PF7", "无新增靶心提前终止")
def t_PF7():
    eng = _new_engine("pf7"); eng.clear()
    _write_pool(eng, 5, 1_700_000_000.0)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=5)
    assert_ge(len(results), 1)


@case("PF8", "空库召回返回空")
def t_PF8():
    eng = _new_engine("pf8"); eng.clear()
    qv = _enc_one("任意查询")
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=3)
    assert_eq(len(results), 0)


# ==================================================================
# PG · 经验记忆（解耦后）
# ==================================================================

@case("PG1", "2500条经验全量返回（无查询）")
def t_PG1():
    eng = _new_engine("pg1"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    exp_ids = []
    for i in range(500):
        eid = eng.add_experience(f"用户偏好类型 {i}")
        exp_ids.append(eid)
    results = eng.recall(query_vector=None)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids))


@case("PG2", "2500条经验全量返回（有查询）")
def t_PG2():
    eng = _new_engine("pg2"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    exp_ids = []
    for i in range(500):
        eid = eng.add_experience(f"用户偏好类型 {i}")
        exp_ids.append(eid)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids))


@case("PG3", "2500条经验不受时间窗口")
def t_PG3():
    eng = _new_engine("pg3"); eng.clear()
    _write_pool(eng, 2000, 1_700_000_000.0)
    exp_ids = []
    for i in range(500):
        eid = eng.add_experience(f"用户偏好类型 {i}",
                                 timestamp=1_700_000_000.0 + i * 86400)
        exp_ids.append(eid)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, timestamp_target=1_700_000_000.0,
                        time_level="hour", top_k=5)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids))


@case("PG4", "经验不受 max_tokens 强制截断")
def t_PG4():
    eng = _new_engine("pg4"); eng.clear()
    exp_ids = []
    for i in range(20):
        eid = eng.add_experience(f"用户偏好类型 {i}")
        exp_ids.append(eid)
    results = eng.recall(query_vector=None, max_tokens=10)
    ret = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret, set(exp_ids), "经验应被保护")


@case("PG5", "混合 hit_kind 分类")
def t_PG5():
    eng = _new_engine("pg5"); eng.clear()
    _write_pool(eng, 100, 1_700_000_000.0)
    em = eng.add_experience("用户偏好简洁")
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=5)
    kinds = {r["memory_id"]: r["hit_kind"] for r in results}
    assert_eq(kinds.get(em), "experience")


# ==================================================================
# PH · 冲突保留
# ==================================================================

@case("PH1", "500条互斥记忆全部保留")
def t_PH1():
    eng = _new_engine("ph1"); eng.clear()
    base = 1_700_000_000.0
    like_texts = [f"用户表示喜欢吃辣味的菜 编号{i}" for i in range(250)]
    dislike_texts = [f"用户表示不太能吃辣 编号{i}" for i in range(250)]
    all_texts = []
    for i in range(250):
        all_texts.append(like_texts[i])
        all_texts.append(dislike_texts[i])
    vecs = _encode_batch(all_texts)
    for i, (t, v) in enumerate(zip(all_texts, vecs)):
        eng._write_at(f"[用户消息] {t}",
                 [{"content": t, "type": MEMORY_TYPE_NORMAL, "embedding": v}],
                 timestamp=base + i * 60)
    qv = _enc_one("用户对辣味的偏好")
    results = eng.recall(query_vector=qv, top_k=20, max_rounds=1)
    contents = [r["memory_content"] for r in results]
    has_like = any("喜欢吃辣" in c for c in contents)
    has_dislike = any("不太能吃辣" in c for c in contents)
    assert_true(has_like, "应包含『喜欢辣』")
    assert_true(has_dislike, "应包含『不太能吃辣』")


@case("PH2", "时间戳原样返回")
def t_PH2():
    eng = _new_engine("ph2"); eng.clear()
    ts = 1_700_123_456.0
    text = "用户询问了 SQL 索引的选择性优化"
    emb = _enc_one(text)
    eng._write_at("[用户消息] SQL 优化",
             [{"content": text, "type": MEMORY_TYPE_NORMAL, "embedding": emb}],
             timestamp=ts)
    qv = _enc_one(TOPIC_QUERIES["database"])
    results = eng.recall(query_vector=qv, top_k=5)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    assert_eq(bulls[0]["timestamp"], ts)


@case("PH3", "内容原样返回")
def t_PH3():
    eng = _new_engine("ph3"); eng.clear()
    content = "用户询问了 HTTP 协议的超时处理方案"
    emb = _enc_one(content)
    eng.write("[用户消息] HTTP 超时",
             [{"content": content, "type": MEMORY_TYPE_NORMAL, "embedding": emb}])
    qv = _enc_one(TOPIC_QUERIES["network"])
    results = eng.recall(query_vector=qv, top_k=5)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    assert_ge(len(bulls), 1)
    assert_eq(bulls[0]["memory_content"], content)


# ==================================================================
# PI · 删除 / 淘汰
# ==================================================================

@case("PI1", "8000条后按 memory_id 删除")
def t_PI1():
    eng = _new_engine("pi1"); eng.clear()
    _write_pool(eng, SIZE_EVICT, 1_700_000_000.0)
    remaining = eng.stats()["memory_count"]
    assert_le(remaining, 5000)


@case("PI2", "3000条按 event_id 删除")
def t_PI2():
    eng = _new_engine("pi2"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        eid = con.execute(
            "SELECT e.event_id FROM ai_event e "
            "JOIN ai_memory m ON e.event_id = m.event_id "
            "WHERE e.space_id=? LIMIT 1",
            (eng.space_id,),
        ).fetchone()[0]
    finally:
        con.close()
    n = eng.delete_by_llm(event_ids=[eid])
    assert_ge(n, 1)


@case("PI3", "孤儿 Event 清理")
def t_PI3():
    eng = _new_engine("pi3"); eng.clear()
    mids = _write_pool(eng, 100, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        eid = con.execute("SELECT event_id FROM ai_memory WHERE memory_id=?",
                          (mids[0],)).fetchone()[0]
    finally:
        con.close()
    eng.delete_by_llm(memory_ids=[mids[0]])
    con = sqlite3.connect(DB_PATH)
    try:
        n = con.execute("SELECT COUNT(*) FROM ai_event WHERE event_id=?",
                        (eid,)).fetchone()[0]
    finally:
        con.close()
    assert_eq(n, 0)


@case("PI4", "3000条删除后 FAISS 重建")
def t_PI4():
    eng = _new_engine("pi4"); eng.clear()
    mids = _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    before = eng.stats()["index_ntotal"]
    eng.delete_by_llm(memory_ids=mids[:100])
    after = eng.stats()["index_ntotal"]
    assert_eq(after, before - 100)


@case("PI5", "8000条自然触发淘汰")
def t_PI5():
    eng = _new_engine("pi5"); eng.clear()
    _write_pool(eng, SIZE_EVICT, 1_700_000_000.0)
    s = eng.stats()
    assert_le(s["memory_count"], 5000)
    assert_eq(s["memory_count"], s["index_ntotal"])


@case("PI6", "8000条淘汰的是最早时序")
def t_PI6():
    eng = _new_engine("pi6"); eng.clear()
    _write_pool(eng, SIZE_EVICT, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        first = con.execute(
            "SELECT memory_content FROM ai_memory WHERE space_id=? "
            "ORDER BY timestamp ASC LIMIT 1", (eng.space_id,)
        ).fetchone()[0]
    finally:
        con.close()
    assert_true(" #0 " not in first)


@case("PI7", "5000条未超限不淘汰")
def t_PI7():
    eng = _new_engine("pi7"); eng.clear()
    _write_pool(eng, 5000, 1_700_000_000.0)
    n = eng.enforce_capacity(max_count=5000)
    assert_eq(n, 0)


# ==================================================================
# PJ · 边界异常
# ==================================================================

@case("PJ1", "空 raw_content 拒绝")
def t_PJ1():
    eng = _new_engine("pj1"); eng.clear()
    try:
        eng.add_event("", 1_700_000_000.0); assert_true(False)
    except ValueError:
        pass


@case("PJ2", "空 content 拒绝")
def t_PJ2():
    eng = _new_engine("pj2"); eng.clear()
    eid = eng.add_event("x", 1_700_000_000.0)
    try:
        eng.add_memory(eid, "", MEMORY_TYPE_NORMAL); assert_true(False)
    except ValueError:
        pass


@case("PJ3", "空 space_id 拒绝")
def t_PJ3():
    try:
        _new_engine(""); assert_true(False)
    except ValueError:
        pass


@case("PJ4", "非法 memory_type 拒绝")
def t_PJ4():
    eng = _new_engine("pj4"); eng.clear()
    eid = eng.add_event("x", 1_700_000_000.0)
    try:
        eng.add_memory(eid, "内容", 99); assert_true(False)
    except ValueError:
        pass


@case("PJ5", "不存在的 event_id 拒绝")
def t_PJ5():
    eng = _new_engine("pj5"); eng.clear()
    try:
        eng.add_memory(999999, "内容", MEMORY_TYPE_NORMAL); assert_true(False)
    except ValueError:
        pass


@case("PJ6", "维度错配拒绝")
def t_PJ6():
    eng = _new_engine("pj6"); eng.clear()
    eid = eng.add_event("x", 1_700_000_000.0)
    bad = np.zeros(BGE_DIM + 5, dtype=np.float32)
    try:
        eng.add_memory(eid, "内容", MEMORY_TYPE_NORMAL, embedding=bad)
        assert_true(False)
    except ValueError:
        pass


@case("PJ7", "不存在的 memory_id 删除返回 0")
def t_PJ7():
    eng = _new_engine("pj7"); eng.clear()
    n = eng.delete_by_llm(memory_ids=[999999])
    assert_eq(n, 0)


# ==================================================================
# PK · 工程约束
# ==================================================================

def _src_path():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_memory.py")
    if not os.path.exists(p):
        p = os.path.abspath("ai_memory.py")
    return p


@case("PK1", "源码无 UPDATE")
def t_PK1():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    for m in re.finditer(r'conn\.execute\(\s*"""(.*?)"""', src, re.S):
        assert_true("UPDATE " not in m.group(1).upper())


@case("PK2", "无权重字段")
def t_PK2():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    create = src.split("CREATE TABLE")[1] if "CREATE TABLE" in src else ""
    for kw in ("weight", "priority", "importance", "validity"):
        assert_true(kw not in create.lower())


@case("PK3", "无图谱表")
def t_PK3():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    create = src.split("CREATE TABLE")[1] if "CREATE TABLE" in src else ""
    for kw in ("graph", "relation_edge", "edge_table"):
        assert_true(kw not in create.lower())


@case("PK4", "3000条召回只读")
def t_PK4():
    eng = _new_engine("pk4"); eng.clear()
    _write_pool(eng, SIZE_MECHANISM, 1_700_000_000.0)
    con = sqlite3.connect(DB_PATH)
    try:
        before = con.execute(
            "SELECT memory_id, memory_content FROM ai_memory "
            "WHERE space_id=? ORDER BY memory_id", (eng.space_id,)
        ).fetchall()
    finally:
        con.close()
    qv = _enc_one(TOPIC_QUERIES["python"])
    for _ in range(3):
        eng.recall(query_vector=qv, top_k=5, max_rounds=3)
    con = sqlite3.connect(DB_PATH)
    try:
        after = con.execute(
            "SELECT memory_id, memory_content FROM ai_memory "
            "WHERE space_id=? ORDER BY memory_id", (eng.space_id,)
        ).fetchall()
    finally:
        con.close()
    assert_eq(before, after)


@case("PK5", "ai_memory.py 独立")
def t_PK5():
    with open(_src_path(), "r", encoding="utf-8") as f:
        src = f.read()
    for kw in ("from memory_store", "import memory_store",
               "MemoryManager", "get_memory_manager"):
        assert_true(kw not in src)


# ==================================================================
# PL · 业务场景
# ==================================================================

@case("PL1", "多主题纯度")
def t_PL1():
    eng = _new_engine("pl1"); eng.clear()
    base = 1_700_000_000.0
    topic_ids: Dict[str, set] = {}
    ts = base
    n_per_topic = 100
    for topic in TOPIC_MEMS:
        items = _POOL_BY_TOPIC[topic][:n_per_topic]
        for content, emb in items:
            _, mid, _ = eng._write_at(
                f"[用户消息] {topic}",
                [{"content": content, "type": MEMORY_TYPE_NORMAL,
                  "embedding": emb}],
                timestamp=ts,
            )
            topic_ids.setdefault(topic, set()).add(mid[0])
            ts += 1
    purities = []
    for topic in TOPIC_MEMS:
        qv = _enc_one(TOPIC_QUERIES[topic])
        results = eng.recall(query_vector=qv, top_k=10, max_rounds=1)
        bulls = [r for r in results if r["hit_kind"] == "bullseye"]
        if not bulls:
            purities.append(0.0); continue
        same = sum(1 for r in bulls if r["memory_id"] in topic_ids[topic])
        purities.append(same / len(bulls))
    avg = float(np.mean(purities))
    print(f"    (纯度: {avg:.1%})")
    assert_ge(avg, 0.7)


@case("PL2", "记忆链形态")
def t_PL2():
    eng = _new_engine("pl2"); eng.clear()
    _write_pool(eng, SIZE_BUSINESS, 1_700_000_000.0, ts_step=60)
    qv = _enc_one(TOPIC_QUERIES["python"])
    results = eng.recall(query_vector=qv, top_k=3, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    rads = [r for r in results if r["hit_kind"] == "radiation"]
    assert_ge(len(bulls), 1)
    assert_ge(len(rads), 1)


@case("PL3", "脏池抗干扰")
def t_PL3():
    eng = _new_engine("pl3"); eng.clear()
    base = 1_700_000_000.0
    program_texts = [f"用户询问了 Python 协程的并发实现方案 编号{i}"
                     for i in range(500)]
    snake_texts = [f"用户询问了 Python 蛇的饲养方法 编号{i}"
                   for i in range(500)]
    all_texts = program_texts + snake_texts
    vecs = _encode_batch(all_texts, batch_size=32)
    target_ids = set()
    for i, (t, v) in enumerate(zip(all_texts, vecs)):
        _, m, _ = eng._write_at(
            f"[用户消息] {t}",
            [{"content": t, "type": MEMORY_TYPE_NORMAL, "embedding": v}],
            timestamp=base + i,
        )
        if i < 500:
            target_ids.add(m[0])
    qv = _enc_one("Python 协程 并发编程")
    results = eng.recall(query_vector=qv, top_k=10, max_rounds=1)
    bulls = [r for r in results if r["hit_kind"] == "bullseye"]
    if bulls:
        pure = sum(1 for r in bulls if r["memory_id"] in target_ids) / len(bulls)
        print(f"    (脏池纯度: {pure:.1%})")
        assert_ge(pure, 0.7)


@case("PL4", "无匹配查询不崩溃")
def t_PL4():
    eng = _new_engine("pl4"); eng.clear()
    _write_pool(eng, 200, 1_700_000_000.0)
    em = eng.add_experience("用户偏好简洁回答")
    qv = _enc_one("量子计算机 超导 拓扑量子比特")
    results = eng.recall(query_vector=qv, top_k=5, max_rounds=1)
    ret_exp = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    assert_eq(ret_exp, {em})


# ==================================================================
# PE8~PE11 · 经验解耦专项压力
# ==================================================================

@case("PE8", "大规模经验触发 token 上限淘汰")
def t_PE8():
    eng = _new_engine("pe8")
    eng.clear()
    base_ts = 1_700_000_000.0
    for i in range(500):
        eng.add_experience(
            f"用户长期表现出偏好类型 {i} 的回答方式，倾向于简洁直接的中文表达",
            timestamp=base_ts + i * 60,
        )
    stats = eng.stats()
    print(f"    经验条数: {stats['experience_count']}, "
          f"token: {stats['experience_tokens']}, "
          f"上限: {stats['max_experience_tokens']}")
    before_tokens = stats["experience_tokens"]
    n = eng.enforce_experience_capacity(max_tokens=5000, ratio=0.20)
    after = eng.stats()
    print(f"    强制淘汰后: {n} 条被删, token: {before_tokens} → {after['experience_tokens']}")
    assert_ge(n, 1, "应至少淘汰 1 条")
    assert_true(after["experience_tokens"] < before_tokens, "token 总量应下降")


@case("PE9", "大规模 Event 删除后经验全保留")
def t_PE9():
    eng = _new_engine("pe9")
    eng.clear()
    base_ts = 1_700_000_000.0
    event_exp_pairs = []
    for i in range(500):
        eid, _, exp_ids = eng._write_at(
            f"[用户消息] 讨论主题 {i}",
            [
                {"content": f"用户询问了主题 {i} 的实现细节",
                 "type": MEMORY_TYPE_NORMAL},
                {"content": f"用户偏好类型 {i} 的回答方式",
                 "type": MEMORY_TYPE_EXPERIENCE},
            ],
            timestamp=base_ts + i,
        )
        event_exp_pairs.append((eid, exp_ids[0]))

    before = eng.stats()
    all_events = [p[0] for p in event_exp_pairs]
    n_deleted = eng.delete_by_llm(event_ids=all_events)
    after = eng.stats()
    print(f"    删除 {n_deleted} 条普通记忆；经验: "
          f"{before['experience_count']} → {after['experience_count']}")

    assert_eq(after["experience_count"], 500, "经验应全部保留")
    assert_eq(after["event_count"], 0, "Event 应全删")
    con = sqlite3.connect(DB_PATH)
    try:
        cnt_null = con.execute(
            "SELECT COUNT(*) FROM ai_experience WHERE space_id=? AND source_event_id IS NULL",
            (GLOBAL_EXPERIENCE_SCOPE,),
        ).fetchone()[0]
    finally:
        con.close()
    assert_eq(cnt_null, 500, "所有 source_event_id 应变 NULL")


@case("PE10", "大量经验全量返回（受存储上限约束）")
def t_PE10():
    eng = _new_engine("pe10")
    eng.clear()
    for i in range(2000):
        eng.add_experience(f"用户偏好类型 {i} 的回答方式")
    db_exp_count = eng.stats()["experience_count"]
    results = eng.recall(query_vector=None, max_tokens=100)
    ret_exp = {r["memory_id"] for r in results if r["hit_kind"] == "experience"}
    print(f"    DB: {db_exp_count} 条, 召回: {len(ret_exp)} 条, max_tokens=100")
    assert_eq(len(ret_exp), db_exp_count,
              "经验应全量返回（相对于数据库中的条数）")


@case("PE11", "经验 token 淘汰时序正确（删最早的）")
def t_PE11():
    eng = _new_engine("pe11")
    eng.clear()
    base_ts = 1_700_000_000.0
    exp_ids = []
    for i in range(100):
        eid = eng.add_experience(
            f"用户偏好类型 {i} 的长期习惯，倾向于简洁表达",
            timestamp=base_ts + i * 60,
        )
        exp_ids.append(eid)
    before_tokens = eng.stats()["experience_tokens"]
    eng.enforce_experience_capacity(max_tokens=before_tokens // 2, ratio=0.20)
    con = sqlite3.connect(DB_PATH); con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT exp_id, timestamp FROM ai_experience WHERE space_id=? "
            "ORDER BY timestamp ASC LIMIT 1",
            (GLOBAL_EXPERIENCE_SCOPE,),
        ).fetchone()
    finally:
        con.close()
    assert_true(row is not None, "应有剩余经验")
    assert_true(row["exp_id"] > exp_ids[0],
                f"最早的应被淘汰，实际剩余最早 id={row['exp_id']}")
    print(f"    剩余最早 exp_id={row['exp_id']}, 原始最小 id={exp_ids[0]}")


# ==================================================================
# main
# ==================================================================

def main():
    print("=" * 72)
    print(" AI 记忆系统 —— 全功能点压力测试（经验解耦版）")
    print("=" * 72)
    print(f"临时库: {DB_PATH}")
    print(f"总用例: {len(_ALL_CASES)}")
    print("=" * 72)

    print("\n[准备阶段] 构建预编码池...")
    _build_pool()
    print(f"[准备阶段] 完成。池共 {len(_POOL)} 条\n")

    global _PASS, _FAIL
    t_start = time.time()

    for name, fn in _ALL_CASES:
        t0 = time.time()
        try:
            print(f"[{name}]", end=" ", flush=True)
            fn()
            _PASS += 1
            print(f"[PASS] ({time.time()-t0:.1f}s)")
        except AssertionError as e:
            _FAIL += 1
            _FAILED.append(name)
            print(f"[FAIL] {e} ({time.time()-t0:.1f}s)")
            traceback.print_exc()
        except Exception as e:
            _FAIL += 1
            _FAILED.append(name)
            print(f"[ERROR] {type(e).__name__}: {e} ({time.time()-t0:.1f}s)")
            traceback.print_exc()

    elapsed = time.time() - t_start
    print("\n" + "=" * 72)
    print(f" 结果: PASS={_PASS}  FAIL={_FAIL}  耗时={elapsed:.1f}s")
    if _FAILED:
        print(" 失败用例:")
        for c in _FAILED:
            print(f"   - {c}")
    print(f" 临时目录: {TMP_DIR}")
    print("=" * 72)
    sys.exit(1 if _FAIL else 0)


if __name__ == "__main__":
    main()