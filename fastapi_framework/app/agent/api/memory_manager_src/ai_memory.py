# -*- coding: utf-8 -*-
"""
AI 记忆系统 (AI Memory Engine) —— 独立模块
============================================
本模块完全独立自足，不 import 任何外部记忆模块。

本版核心变更：
  - 经验记忆独立表 ai_experience，与 ai_memory 解耦
  - 经验记忆有独立的 token 上限（DEFAULT_MAX_EXPERIENCE_TOKENS）
  - Event 删除不连带删除经验记忆（source_event_id 自动置 NULL）
  - add_memory() 拒绝经验类型，强制使用 add_experience()
  - write() 返回 (event_id, normal_ids, exp_ids)
"""

from __future__ import annotations

import os

from ..agent_config import get_config, IS_WINDOWS

MODEL_CACHE_DIR = get_config(
    "agent.memory.model_cache_dir",
    r"C:\1temp" if IS_WINDOWS else "/mnt/win_h/MoveDisk/tmp2",
)
os.makedirs(MODEL_CACHE_DIR, exist_ok=True)
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
os.environ["HF_HOME"] = MODEL_CACHE_DIR
os.environ["TRANSFORMERS_CACHE"] = MODEL_CACHE_DIR
os.environ["SENTENCE_TRANSFORMERS_HOME"] = MODEL_CACHE_DIR
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["HF_HUB_OFFLINE"] = "1"

import time
import sqlite3
import threading
import hashlib
from contextlib import contextmanager
from typing import List, Dict, Optional, Tuple, Any, Callable

import numpy as np

_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_AI_DB_PATH   = os.path.join(_MODULE_DIR, "ai_memory.db")
DEFAULT_FAISS_SUBDIR = "faiss_index"

try:
    import faiss
    _HAS_FAISS = True
except Exception:
    faiss = None
    _HAS_FAISS = False


class AIMemoryClosedError(RuntimeError):
    """引擎已关闭，或底层连接已失效，无法继续服务。"""
    pass


# ============================================================
# 全局常量
# ============================================================
DEFAULT_EMBEDDING_DIM    = 384
DEFAULT_TOP_K            = 10
DEFAULT_MAX_ROUNDS       = 3

DEFAULT_MAX_TOKENS: Optional[int] = 20000
DEFAULT_EXP_EVICT_AFTER_NORMAL: Optional[int] = None

# ⭐ 经验记忆独立 token 上限（存储层）
DEFAULT_MAX_EXPERIENCE_TOKENS = 20000

# ⭐ 普通记忆条数上限
DEFAULT_MAX_MEMORY_CNT   = 5000
DEFAULT_EVICTION_RATIO   = 0.20

DEFAULT_BULLSEYE_RADIUS  = 1
DEFAULT_RADIATION_BEFORE = 5
DEFAULT_RADIATION_AFTER  = 5

DEFAULT_SCORE_THRESHOLD  = 1.0
DEFAULT_RELATIVE_THRESHOLD: Optional[float] = None

TIME_LEVEL_WINDOWS: Dict[str, float] = {
    "hour": 2 * 3600,
    "day":  24 * 3600,
    "year": 30 * 24 * 3600,
}

MEMORY_TYPE_NORMAL     = 0
MEMORY_TYPE_EXPERIENCE = 1

BGE_M3_MODEL_NAME    = "BAAI/bge-m3"
BGE_M3_DIM           = 1024


# ============================================================
# 工具
# ============================================================
def _pack_vector(vec: np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).ravel().tobytes()

def _unpack_vector(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)

def _as_unit(vec: np.ndarray, dim: int) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).ravel()
    if arr.shape[0] != dim:
        raise ValueError(f"vector dim mismatch: expect {dim}, got {arr.shape[0]}")
    return arr

def _compute_time_window(target_ts: float, level: str) -> Optional[Tuple[float, float]]:
    span = TIME_LEVEL_WINDOWS.get(level)
    if span is None:
        return None
    return target_ts - span, target_ts + span

def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cn = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other = len(text) - cn
    return cn + (other + 3) // 4


# ============================================================
# Encoder（两级：st → hash）
# ============================================================
_ENCODER_CACHE: Dict[str, Tuple[Callable[[str], np.ndarray], int, str]] = {}
_ENCODER_CACHE_LOCK = threading.Lock()


def _try_sentence_transformers_bge_m3():
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(BGE_M3_MODEL_NAME, device="cpu")
    def encode(text: str) -> np.ndarray:
        v = model.encode(text, normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(v, dtype=np.float32)
    return encode, BGE_M3_DIM, "sentence-transformers/bge-m3"


def _hash_encoder():
    dim = DEFAULT_EMBEDDING_DIM
    cache: Dict[str, np.ndarray] = {}
    def encode(text: str) -> np.ndarray:
        v = cache.get(text)
        if v is None:
            seed = int(hashlib.md5(text.encode("utf-8")).hexdigest()[:8], 16)
            rng = np.random.default_rng(seed)
            v = rng.standard_normal(dim).astype(np.float32)
            n = float(np.linalg.norm(v))
            if n > 1e-9:
                v = v / n
            cache[text] = v
        return v
    return encode, dim, "hash-encoder"


def build_encoder(prefer: Optional[str] = None, verbose: bool = True):
    cache_key = prefer or "auto"
    with _ENCODER_CACHE_LOCK:
        if cache_key in _ENCODER_CACHE:
            return _ENCODER_CACHE[cache_key]

    if prefer == "hash":
        candidates = [("hash-encoder", _hash_encoder)]
    else:
        candidates = [
            ("sentence-transformers/bge-m3", _try_sentence_transformers_bge_m3),
            ("hash-encoder", _hash_encoder),
        ]

    last_err = None
    for name, builder in candidates:
        try:
            fn, dim, src = builder()
            if verbose:
                print(f"[AIMemory] encoder 就绪: {src} (dim={dim}), 缓存目录={MODEL_CACHE_DIR}")
            result = (fn, dim, src)
            with _ENCODER_CACHE_LOCK:
                _ENCODER_CACHE[cache_key] = result
            return result
        except Exception as e:
            last_err = e
            if verbose:
                print(f"[AIMemory] encoder 加载失败 [{name}]: {type(e).__name__}: {e}")
    raise RuntimeError(f"无法构建任何 encoder: {last_err}")


# ============================================================
# NumPy 降级索引
# ============================================================
class _NumpyIndex:
    def __init__(self, dim: int):
        self.dim = int(dim)
        self._ids = np.zeros((0,), dtype=np.int64)
        self._vecs = np.zeros((0, self.dim), dtype=np.float32)

    @property
    def ntotal(self) -> int:
        return int(self._ids.shape[0])

    def reset(self) -> None:
        self._ids = np.zeros((0,), dtype=np.int64)
        self._vecs = np.zeros((0, self.dim), dtype=np.float32)

    def add_with_ids(self, vecs: np.ndarray, ids: np.ndarray) -> None:
        vecs = np.asarray(vecs, dtype=np.float32).reshape(-1, self.dim)
        ids  = np.asarray(ids, dtype=np.int64).reshape(-1)
        if vecs.shape[0] != ids.shape[0]:
            raise ValueError("vecs / ids 数量不一致")
        if vecs.shape[0] == 0:
            return
        self._vecs = np.vstack([self._vecs, vecs]) if self._vecs.size else vecs
        self._ids  = np.concatenate([self._ids, ids]) if self._ids.size else ids

    def search(self, q: np.ndarray, k: int) -> Tuple[np.ndarray, np.ndarray]:
        q = np.asarray(q, dtype=np.float32).reshape(-1, self.dim)
        D = np.full((q.shape[0], k), -1.0, dtype=np.float32)
        I = np.full((q.shape[0], k), -1,   dtype=np.int64)
        if self.ntotal == 0 or k <= 0:
            return D, I
        for qi in range(q.shape[0]):
            d2 = np.sum((self._vecs - q[qi]) ** 2, axis=1)
            order = np.argsort(d2)[:k]
            for j, oi in enumerate(order):
                D[qi, j] = float(d2[oi])
                I[qi, j] = int(self._ids[oi])
        return D, I


# ============================================================
# 主引擎
# ============================================================
class AIMemoryEngine:
    _engines: Dict[Tuple[str, str], "AIMemoryEngine"] = {}
    _engines_lock = threading.Lock()

    def __new__(cls, space_id: str, db_path: Optional[str] = None, *args, **kwargs):
        abs_db = os.path.abspath(db_path or DEFAULT_AI_DB_PATH)
        key = (abs_db, space_id)
        with cls._engines_lock:
            if key in cls._engines:
                return cls._engines[key]
            obj = super().__new__(cls)
            cls._engines[key] = obj
            return obj

    def __init__(
        self,
        space_id: str,
        db_path: Optional[str] = None,
        faiss_dir: Optional[str] = None,
        encoder: Optional[Callable[[str], np.ndarray]] = None,
        dim: Optional[int] = None,
        encoder_prefer: Optional[str] = None,
    ):
        if getattr(self, "_initialized", False):
            return
        if not space_id or not space_id.strip():
            raise ValueError("space_id must not be empty")

        self.db_path = os.path.abspath(db_path or DEFAULT_AI_DB_PATH)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

        if faiss_dir is None:
            faiss_dir = os.path.join(os.path.dirname(self.db_path), DEFAULT_FAISS_SUBDIR)
        os.makedirs(faiss_dir, exist_ok=True)
        self.faiss_dir = faiss_dir

        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._closed = False

        if encoder is None:
            encoder, detected_dim, encoder_src = build_encoder(prefer=encoder_prefer)
            if dim is None:
                dim = detected_dim
            elif dim != detected_dim:
                raise ValueError(f"显式 dim={dim} 与 encoder 实际 dim={detected_dim} 不符")
        else:
            if dim is None:
                raise ValueError("传入自定义 encoder 时必须同时指定 dim 参数")
            encoder_src = f"custom/{type(encoder).__name__}"

        self.space_id = space_id
        self.dim = int(dim)
        self.encoder = encoder
        self.encoder_src = encoder_src
        self._index: Any = None
        self._last_save_ts = 0.0
        self._initialized = True

        self._conn = self._open_conn()

        with self._lock:
            self._init_tables()
            self._load_or_create_index()

    # ========================================================
    # 连接管理
    # ========================================================
    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _new_conn(self):
        if self._closed or self._conn is None:
            raise AIMemoryClosedError(
                f"AIMemoryEngine[{self.space_id}] 已关闭，无法继续操作"
            )
        try:
            yield self._conn
        except sqlite3.ProgrammingError as e:
            self._conn = None
            self._closed = True
            raise AIMemoryClosedError(
                f"AIMemoryEngine[{self.space_id}] 连接失效: {e}"
            ) from e

    # ========================================================
    # 表初始化（⭐ 新增 ai_experience）
    # ========================================================
    def _init_tables(self) -> None:
        with self._new_conn() as conn:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS ai_event (
                        event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                        space_id    TEXT NOT NULL,
                        timestamp   REAL NOT NULL,
                        raw_content TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS ai_memory (
                        memory_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                        space_id       TEXT NOT NULL,
                        event_id       INTEGER NOT NULL,
                        timestamp      REAL NOT NULL,
                        memory_content TEXT NOT NULL,
                        memory_type    INTEGER NOT NULL DEFAULT 0,
                        embedding      BLOB,
                        FOREIGN KEY(event_id) REFERENCES ai_event(event_id)
                    );
                    -- ⭐ 独立经验记忆表
                    CREATE TABLE IF NOT EXISTS ai_experience (
                        exp_id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        space_id        TEXT NOT NULL,
                        timestamp       REAL NOT NULL,
                        exp_content     TEXT NOT NULL,
                        source_event_id INTEGER,
                        token_count     INTEGER NOT NULL DEFAULT 0,
                        FOREIGN KEY(source_event_id) REFERENCES ai_event(event_id)
                            ON DELETE SET NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ai_event_space_ts
                        ON ai_event(space_id, timestamp);
                    CREATE INDEX IF NOT EXISTS idx_ai_memory_space_ts
                        ON ai_memory(space_id, timestamp);
                    CREATE INDEX IF NOT EXISTS idx_ai_memory_space_event
                        ON ai_memory(space_id, event_id);
                    CREATE INDEX IF NOT EXISTS idx_ai_memory_space_type
                        ON ai_memory(space_id, memory_type);
                    CREATE INDEX IF NOT EXISTS idx_ai_exp_space_ts
                        ON ai_experience(space_id, timestamp);
                    """
                )

    # ========================================================
    # FAISS
    # ========================================================
    def _index_path(self) -> str:
        return os.path.join(self.faiss_dir, f"{self.space_id}.index")

    def _new_empty_index(self) -> Any:
        if _HAS_FAISS:
            return faiss.IndexIDMap(faiss.IndexFlatL2(self.dim))
        return _NumpyIndex(self.dim)

    def _load_or_create_index(self) -> None:
        path = self._index_path()
        if _HAS_FAISS and os.path.exists(path):
            try:
                self._index = faiss.read_index(path)
                if self._index.d != self.dim:
                    self._index = self._new_empty_index()
                    self._rebuild_index_internal()
                return
            except Exception:
                pass
        self._index = self._new_empty_index()
        if self._count_embedded_normal_memories() > 0:
            self._rebuild_index_internal()

    def _save_index(self, force: bool = False) -> None:
        if not _HAS_FAISS or self._index is None:
            return
        now = time.time()
        if not force and now - self._last_save_ts < 1.0:
            return
        try:
            faiss.write_index(self._index, self._index_path())
            self._last_save_ts = now
        except Exception:
            pass

    def rebuild_index(self) -> None:
        with self._lock:
            self._rebuild_index_internal()

    def _rebuild_index_internal(self) -> None:
        idx = self._new_empty_index()
        with self._new_conn() as conn:
            rows = conn.execute(
                "SELECT memory_id, embedding FROM ai_memory "
                "WHERE space_id = ? AND memory_type = 0 AND embedding IS NOT NULL",
                (self.space_id,),
            ).fetchall()
        if rows:
            valid_ids, valid_vecs = [], []
            for r in rows:
                v = _unpack_vector(r["embedding"])
                if v.shape[0] == self.dim:
                    valid_ids.append(int(r["memory_id"]))
                    valid_vecs.append(v)
            if valid_ids:
                ids = np.array(valid_ids, dtype=np.int64)
                vecs = np.vstack(valid_vecs).astype(np.float32)
                try:
                    idx.add_with_ids(vecs, ids)
                except Exception:
                    pass
        self._index = idx
        self._save_index(force=True)

    def _add_to_index(self, memory_id: int, vec: np.ndarray) -> None:
        if self._index is None:
            self._index = self._new_empty_index()
        try:
            v = np.asarray(vec, dtype=np.float32).reshape(1, -1)
            i = np.array([memory_id], dtype=np.int64)
            self._index.add_with_ids(v, i)
            self._save_index()
        except Exception:
            self._save_index(force=True)

    # ========================================================
    # 写入：Event
    # ========================================================
    def add_event(self, raw_content: str, timestamp: Optional[float] = None) -> int:
        if raw_content is None or not str(raw_content):
            raise ValueError("raw_content must not be empty")
        if timestamp is None:
            timestamp = time.time()

        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO ai_event (space_id, timestamp, raw_content) VALUES (?,?,?)",
                        (self.space_id, float(timestamp), raw_content),
                    )
                    return int(cur.lastrowid)

    # ========================================================
    # 写入：普通记忆（⭐ 拒绝经验类型）
    # ========================================================
    def add_memory(
        self,
        event_id: int,
        content: str,
        memory_type: int = MEMORY_TYPE_NORMAL,
        embedding: Optional[np.ndarray] = None,
        timestamp: Optional[float] = None,
    ) -> int:
        if memory_type == MEMORY_TYPE_EXPERIENCE:
            raise ValueError(
                "经验记忆请使用 add_experience() 写入，不再走 add_memory()"
            )
        if memory_type != MEMORY_TYPE_NORMAL:
            raise ValueError("memory_type must be 0 (经验请用 add_experience)")
        if content is None or not str(content).strip():
            raise ValueError("memory content must not be empty")

        with self._lock:
            with self._new_conn() as conn:
                if timestamp is None:
                    row = conn.execute(
                        "SELECT timestamp FROM ai_event WHERE event_id = ? AND space_id = ?",
                        (event_id, self.space_id),
                    ).fetchone()
                    if not row:
                        raise ValueError(f"event_id {event_id} not found in space {self.space_id}")
                    timestamp = float(row["timestamp"])

                if embedding is None and self.encoder is not None:
                    embedding = self.encoder(content)

                emb_blob = None
                if embedding is not None:
                    v = _as_unit(embedding, self.dim)
                    emb_blob = _pack_vector(v)

                with conn:
                    cur = conn.execute(
                        """
                        INSERT INTO ai_memory
                        (space_id, event_id, timestamp, memory_content, memory_type, embedding)
                        VALUES (?,?,?,?,?,?)
                        """,
                        (self.space_id, int(event_id), float(timestamp),
                         str(content), MEMORY_TYPE_NORMAL, emb_blob),
                    )
                    memory_id = int(cur.lastrowid)

            if emb_blob is not None:
                self._add_to_index(memory_id, _unpack_vector(emb_blob))
            return memory_id

    # ========================================================
    # ⭐ 写入：经验记忆（独立表）
    # ========================================================
    def add_experience(
        self,
        content: str,
        source_event_id: Optional[int] = None,
        timestamp: Optional[float] = None,
    ) -> int:
        """
        写入经验记忆。与 Event 表弱引用（source_event_id 可为 None）。

        参数:
            content: 经验文本
            source_event_id: 可选，生成这条经验的参考事件 ID
            timestamp: 可选，不传则用 source_event_id 的时间戳，再不行用当前时间
        """
        if content is None or not str(content).strip():
            raise ValueError("experience content must not be empty")

        with self._lock:
            if timestamp is None:
                if source_event_id is not None:
                    with self._new_conn() as conn:
                        row = conn.execute(
                            "SELECT timestamp FROM ai_event WHERE event_id = ? AND space_id = ?",
                            (source_event_id, self.space_id),
                        ).fetchone()
                    if not row:
                        raise ValueError(
                            f"event_id {source_event_id} not found in space {self.space_id}"
                        )
                    timestamp = float(row["timestamp"])
                else:
                    timestamp = time.time()

            token_count = _estimate_tokens(str(content))

            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        """
                        INSERT INTO ai_experience
                        (space_id, timestamp, exp_content, source_event_id, token_count)
                        VALUES (?,?,?,?,?)
                        """,
                        (self.space_id, float(timestamp), str(content),
                         int(source_event_id) if source_event_id is not None else None,
                         int(token_count)),
                    )
                    exp_id = int(cur.lastrowid)

            # 每次写入触发经验容量检查
            self.enforce_experience_capacity()
            return exp_id

    # ========================================================
    # 写入：批量（⭐ 返回 3 元组）
    # ========================================================
    def write(
        self,
        raw_content: str,
        memories: List[Dict[str, Any]],
        timestamp: Optional[float] = None,
    ) -> Tuple[int, List[int], List[int]]:
        """
        写入 Event + 多条 Memory（普通 / 经验可混合）。

        返回: (event_id, normal_memory_ids, experience_ids)
        """
        if timestamp is None:
            timestamp = time.time()

        with self._lock:
            event_id = self.add_event(raw_content, timestamp)
            normal_ids: List[int] = []
            exp_ids: List[int] = []

            for m in memories or []:
                mtype = int(m.get("type", MEMORY_TYPE_NORMAL))
                if mtype == MEMORY_TYPE_EXPERIENCE:
                    eid = self.add_experience(
                        content=m["content"],
                        source_event_id=event_id,
                        timestamp=timestamp,
                    )
                    exp_ids.append(eid)
                else:
                    mid = self.add_memory(
                        event_id=event_id,
                        content=m["content"],
                        memory_type=MEMORY_TYPE_NORMAL,
                        embedding=m.get("embedding"),
                        timestamp=timestamp,
                    )
                    normal_ids.append(mid)

            self.enforce_capacity()   # 普通记忆条数上限
        return event_id, normal_ids, exp_ids

    # ========================================================
    # 查询辅助
    # ========================================================
    def _count_embedded_normal_memories(self) -> int:
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_memory "
                "WHERE space_id = ? AND memory_type = 0 AND embedding IS NOT NULL",
                (self.space_id,),
            ).fetchone()
        return int(row["c"])

    def _count_memories(self) -> int:
        """普通记忆条数（不含经验）"""
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_memory WHERE space_id = ?",
                (self.space_id,),
            ).fetchone()
        return int(row["c"])

    def _count_experience_tokens(self) -> int:
        """经验记忆总 token 数"""
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(token_count), 0) AS s "
                "FROM ai_experience WHERE space_id = ?",
                (self.space_id,),
            ).fetchone()
        return int(row["s"])

    def _load_memory_with_event(self, memory_id: int) -> Optional[Dict[str, Any]]:
        with self._new_conn() as conn:
            row = conn.execute(
                """
                SELECT m.memory_id, m.event_id, m.timestamp, m.memory_content,
                       m.memory_type, e.raw_content AS event_raw
                FROM ai_memory m
                JOIN ai_event  e ON m.event_id = e.event_id
                WHERE m.space_id = ? AND m.memory_id = ?
                """,
                (self.space_id, memory_id),
            ).fetchone()
        if not row:
            return None
        return {
            "memory_id": int(row["memory_id"]),
            "event_id": int(row["event_id"]),
            "timestamp": float(row["timestamp"]),
            "memory_content": row["memory_content"],
            "memory_type": int(row["memory_type"]),
            "event_raw": row["event_raw"],
        }

    def _load_memory_only(self, memory_id: int) -> Optional[Dict[str, Any]]:
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT memory_id, event_id, timestamp, memory_content, memory_type "
                "FROM ai_memory WHERE space_id = ? AND memory_id = ?",
                (self.space_id, memory_id),
            ).fetchone()
        if not row:
            return None
        return {
            "memory_id": int(row["memory_id"]),
            "event_id": int(row["event_id"]),
            "timestamp": float(row["timestamp"]),
            "memory_content": row["memory_content"],
            "memory_type": int(row["memory_type"]),
            "event_raw": None,
        }

    def _load_memory_timestamp(self, memory_id: int) -> Optional[float]:
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT timestamp FROM ai_memory WHERE space_id = ? AND memory_id = ?",
                (self.space_id, memory_id),
            ).fetchone()
        return float(row["timestamp"]) if row else None

    # ⭐ 从 ai_experience 表读
    def _get_experience_memories(self) -> List[Dict[str, Any]]:
        with self._new_conn() as conn:
            rows = conn.execute(
                """
                SELECT exp_id, source_event_id, timestamp, exp_content
                FROM ai_experience
                WHERE space_id = ?
                ORDER BY timestamp ASC
                """,
                (self.space_id,),
            ).fetchall()
        return [{
            "memory_id": int(r["exp_id"]),
            "event_id": int(r["source_event_id"]) if r["source_event_id"] is not None else None,
            "timestamp": float(r["timestamp"]),
            "memory_content": r["exp_content"],
            "memory_type": MEMORY_TYPE_EXPERIENCE,
            "event_raw": None,   # 经验不再关联 Event 原文
        } for r in rows]

    def _filter_by_time_window(self, low: float, high: float) -> List[int]:
        with self._new_conn() as conn:
            rows = conn.execute(
                "SELECT memory_id FROM ai_memory "
                "WHERE space_id = ? AND memory_type = 0 "
                "  AND timestamp >= ? AND timestamp <= ?",
                (self.space_id, float(low), float(high)),
            ).fetchall()
        return [int(r["memory_id"]) for r in rows]

    def _time_neighbors(self, center_ts: float, before: int, after: int) -> List[int]:
        if before <= 0 and after <= 0:
            return []
        with self._new_conn() as conn:
            rows_before = conn.execute(
                "SELECT memory_id FROM ai_memory "
                "WHERE space_id = ? AND memory_type = 0 AND timestamp < ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (self.space_id, float(center_ts), int(before)),
            ).fetchall()
            rows_after = conn.execute(
                "SELECT memory_id FROM ai_memory "
                "WHERE space_id = ? AND memory_type = 0 AND timestamp > ? "
                "ORDER BY timestamp ASC LIMIT ?",
                (self.space_id, float(center_ts), int(after)),
            ).fetchall()
        return [int(r["memory_id"]) for r in rows_before] + \
               [int(r["memory_id"]) for r in rows_after]

    # ========================================================
    # 向量检索
    # ========================================================
    def _vector_search(
        self,
        query_vector: np.ndarray,
        top_k: int,
        candidate_ids: Optional[List[int]] = None,
    ) -> List[Tuple[int, float]]:
        if top_k <= 0:
            return []
        q = _as_unit(query_vector, self.dim).reshape(1, -1)

        if not _HAS_FAISS or self._index is None or self._index.ntotal == 0:
            return self._brute_force_search(q.ravel(), top_k, candidate_ids)

        fetch_k = top_k if not candidate_ids else max(top_k * 5, top_k)
        fetch_k = min(fetch_k, max(1, self._index.ntotal))

        try:
            D, I = self._index.search(q, fetch_k)
        except Exception:
            return self._brute_force_search(q.ravel(), top_k, candidate_ids)

        cand_set = set(candidate_ids) if candidate_ids is not None else None
        hits: List[Tuple[int, float]] = []
        for d, i in zip(D[0].tolist(), I[0].tolist()):
            if i is None or i < 0:
                continue
            mid = int(i)
            if cand_set is not None and mid not in cand_set:
                continue
            hits.append((mid, float(d)))
            if len(hits) >= top_k:
                break
        return hits

    def _brute_force_search(
        self,
        query_vec: np.ndarray,
        top_k: int,
        candidate_ids: Optional[List[int]],
    ) -> List[Tuple[int, float]]:
        with self._new_conn() as conn:
            if candidate_ids is None:
                rows = conn.execute(
                    "SELECT memory_id, embedding FROM ai_memory "
                    "WHERE space_id = ? AND memory_type = 0 AND embedding IS NOT NULL",
                    (self.space_id,),
                ).fetchall()
            else:
                if not candidate_ids:
                    return []
                placeholders = ",".join("?" * len(candidate_ids))
                rows = conn.execute(
                    f"SELECT memory_id, embedding FROM ai_memory "
                    f"WHERE space_id = ? AND memory_type = 0 "
                    f"  AND embedding IS NOT NULL "
                    f"  AND memory_id IN ({placeholders})",
                    [self.space_id] + [int(x) for x in candidate_ids],
                ).fetchall()

        if not rows:
            return []
        valid_ids, valid_vecs = [], []
        for r in rows:
            v = _unpack_vector(r["embedding"])
            if v.shape[0] == self.dim:
                valid_ids.append(int(r["memory_id"]))
                valid_vecs.append(v)
        if not valid_ids:
            return []
        ids = np.array(valid_ids, dtype=np.int64)
        mat = np.vstack(valid_vecs).astype(np.float32)
        d2 = np.sum((mat - query_vec.reshape(1, -1)) ** 2, axis=1)
        order = np.argsort(d2)[:top_k]
        return [(int(ids[i]), float(d2[i])) for i in order]

    # ========================================================
    # 阈值过滤
    # ========================================================
    @staticmethod
    def _filter_hits_by_threshold(
        hits: List[Tuple[int, float]],
        score_threshold: Optional[float],
        relative_threshold: Optional[float],
    ) -> List[Tuple[int, float]]:
        if not hits:
            return []
        if score_threshold is None and relative_threshold is None:
            return hits
        abs_cut = score_threshold if score_threshold is not None else float("inf")
        top1 = hits[0][1]
        rel_cut = (top1 * relative_threshold) if relative_threshold is not None else float("inf")
        cutoff = min(abs_cut, rel_cut)
        return [h for h in hits if h[1] <= cutoff]

    # ========================================================
    # Token 预算裁剪（召回结果）
    # ========================================================
    @staticmethod
    def _apply_token_budget(
        results: Dict[int, Dict[str, Any]],
        max_tokens: Optional[int],
        exp_evict_after_normal: Optional[int],
    ) -> None:
        if max_tokens is None:
            return

        def _tok(it: Dict[str, Any]) -> int:
            return _estimate_tokens(it.get("event_raw") or it["memory_content"])

        total = sum(_tok(it) for it in results.values())
        if total <= max_tokens:
            return

        if exp_evict_after_normal == 0:
            all_items = sorted(results.items(), key=lambda kv: kv[1]["timestamp"])
            evicted = []
            for mid, it in all_items:
                if total <= max_tokens:
                    break
                total -= _tok(it)
                evicted.append(mid)
            for mid in evicted:
                del results[mid]
            return

        normals = sorted(
            [(mid, it) for mid, it in results.items() if it["hit_kind"] != "experience"],
            key=lambda x: x[1]["timestamp"],
        )
        exps = sorted(
            [(mid, it) for mid, it in results.items() if it["hit_kind"] == "experience"],
            key=lambda x: x[1]["timestamp"],
        )

        evicted: List[int] = []
        i_n = 0
        i_e = 0

        while total > max_tokens:
            can_n = i_n < len(normals)
            can_e = i_e < len(exps)

            if exp_evict_after_normal is None:
                if not can_n:
                    break
                mid, it = normals[i_n]
                total -= _tok(it)
                evicted.append(mid)
                i_n += 1
            else:
                allow_exp = (i_n >= exp_evict_after_normal * (i_e + 1))
                if can_e and allow_exp:
                    mid, it = exps[i_e]
                    total -= _tok(it)
                    evicted.append(mid)
                    i_e += 1
                elif can_n:
                    mid, it = normals[i_n]
                    total -= _tok(it)
                    evicted.append(mid)
                    i_n += 1
                elif can_e:
                    mid, it = exps[i_e]
                    total -= _tok(it)
                    evicted.append(mid)
                    i_e += 1
                else:
                    break

        for mid in evicted:
            del results[mid]

    # ========================================================
    # 召回
    # ========================================================
    def recall(
        self,
        query_vector: Optional[np.ndarray] = None,
        query_text: Optional[str] = None,
        timestamp_target: Optional[float] = None,
        time_level: Optional[str] = None,
        top_k: int = DEFAULT_TOP_K,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        max_tokens: Optional[int] = DEFAULT_MAX_TOKENS,
        exp_evict_after_normal: Optional[int] = DEFAULT_EXP_EVICT_AFTER_NORMAL,
        score_threshold: Optional[float] = DEFAULT_SCORE_THRESHOLD,
        relative_threshold: Optional[float] = DEFAULT_RELATIVE_THRESHOLD,
    ) -> List[Dict[str, Any]]:
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")

        qv: Optional[np.ndarray] = None
        if query_vector is not None:
            qv = _as_unit(query_vector, self.dim)
        elif query_text is not None:
            if self.encoder is None:
                raise ValueError("未提供 encoder")
            qv = _as_unit(self.encoder(query_text), self.dim)

        with self._lock:
            results: Dict[int, Dict[str, Any]] = {}

            # 经验全量入集
            for exp in self._get_experience_memories():
                exp = dict(exp)
                exp["hit_kind"] = "experience"
                results[exp["memory_id"]] = exp

            candidate_ids: Optional[List[int]] = None
            if time_level is not None and timestamp_target is not None:
                window = _compute_time_window(float(timestamp_target), time_level)
                if window is not None:
                    candidate_ids = self._filter_by_time_window(*window)
                    if not candidate_ids:
                        self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
                        return self._finalize(results)

            if qv is None:
                self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
                return self._finalize(results)

            for round_idx in range(max(1, int(max_rounds))):
                scale = round_idx + 1
                k_this_round = max(1, int(top_k) * DEFAULT_BULLSEYE_RADIUS * scale)
                rad_before = DEFAULT_RADIATION_BEFORE * scale
                rad_after  = DEFAULT_RADIATION_AFTER  * scale

                hits = self._vector_search(qv, k_this_round, candidate_ids)
                if not hits:
                    break
                hits = self._filter_hits_by_threshold(
                    hits, score_threshold, relative_threshold
                )
                if not hits:
                    break

                new_bullseye = 0
                for mid, score in hits:
                    if mid in results:
                        continue
                    item = self._load_memory_with_event(mid)
                    if item is None:
                        continue
                    item["hit_kind"] = "bullseye"
                    item["score"]    = float(score)
                    results[mid] = item
                    new_bullseye += 1

                rad_cand_set = set(candidate_ids) if candidate_ids is not None else None
                for mid, _ in hits:
                    ts = self._load_memory_timestamp(mid)
                    if ts is None:
                        continue
                    for nid in self._time_neighbors(ts, rad_before, rad_after):
                        if nid in results:
                            continue
                        if rad_cand_set is not None and nid not in rad_cand_set:
                            continue
                        item = self._load_memory_only(nid)
                        if item is None:
                            continue
                        item["hit_kind"] = "radiation"
                        results[nid] = item

                if new_bullseye == 0 and round_idx > 0:
                    break

            self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
            return self._finalize(results)

    @staticmethod
    def _finalize(results: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
        return sorted(results.values(), key=lambda x: x["timestamp"])

    # ========================================================
    # 删除 / 淘汰
    # ========================================================
    def delete_by_llm(
        self,
        memory_ids: Optional[List[int]] = None,
        event_ids: Optional[List[int]] = None,
    ) -> int:
        """
        物理删除。
        - memory_ids: 删除普通记忆
        - event_ids: 删除 Event 及其下的普通记忆（经验记忆的 source_event_id 自动置 NULL）
        """
        removed = 0
        mem_ids = list({int(x) for x in (memory_ids or [])})
        evt_ids = list({int(x) for x in (event_ids or [])})

        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    if evt_ids:
                        ph = ",".join("?" * len(evt_ids))
                        cur = conn.execute(
                            f"DELETE FROM ai_memory WHERE space_id = ? AND event_id IN ({ph})",
                            [self.space_id] + evt_ids,
                        )
                        removed += int(cur.rowcount or 0)
                        # ai_experience 的 source_event_id 由外键 ON DELETE SET NULL 自动处理
                        conn.execute(
                            f"DELETE FROM ai_event WHERE space_id = ? AND event_id IN ({ph})",
                            [self.space_id] + evt_ids,
                        )
                    if mem_ids:
                        ph = ",".join("?" * len(mem_ids))
                        rows = conn.execute(
                            f"SELECT DISTINCT event_id FROM ai_memory "
                            f"WHERE space_id = ? AND memory_id IN ({ph})",
                            [self.space_id] + mem_ids,
                        ).fetchall()
                        affected = [int(r["event_id"]) for r in rows]
                        cur = conn.execute(
                            f"DELETE FROM ai_memory WHERE space_id = ? AND memory_id IN ({ph})",
                            [self.space_id] + mem_ids,
                        )
                        removed += int(cur.rowcount or 0)
                        for eid in affected:
                            row = conn.execute(
                                "SELECT COUNT(*) AS c FROM ai_memory "
                                "WHERE space_id = ? AND event_id = ?",
                                (self.space_id, eid),
                            ).fetchone()
                            if int(row["c"]) == 0:
                                conn.execute(
                                    "DELETE FROM ai_event WHERE space_id = ? AND event_id = ?",
                                    (self.space_id, eid),
                                )
            if removed:
                self._rebuild_index_internal()
        return removed

    def delete_memories(self, memory_ids: List[int]) -> int:
        return self.delete_by_llm(memory_ids=memory_ids)

    def delete_events(self, event_ids: List[int]) -> int:
        return self.delete_by_llm(event_ids=event_ids)

    # ⭐ 新增：删除经验记忆
    def delete_experiences(self, exp_ids: List[int]) -> int:
        ids = list({int(x) for x in (exp_ids or [])})
        if not ids:
            return 0
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    ph = ",".join("?" * len(ids))
                    cur = conn.execute(
                        f"DELETE FROM ai_experience WHERE space_id = ? AND exp_id IN ({ph})",
                        [self.space_id] + ids,
                    )
                    return int(cur.rowcount or 0)

    # 普通记忆条数上限
    def enforce_capacity(
        self,
        max_count: int = DEFAULT_MAX_MEMORY_CNT,
        ratio: float = DEFAULT_EVICTION_RATIO,
    ) -> int:
        with self._lock:
            total = self._count_memories()
            if total <= max_count:
                return 0
            to_delete = max(1, int(max_count * ratio))
            with self._new_conn() as conn:
                rows = conn.execute(
                    "SELECT memory_id FROM ai_memory WHERE space_id = ? "
                    "ORDER BY timestamp ASC, memory_id ASC LIMIT ?",
                    (self.space_id, to_delete),
                ).fetchall()
            victim_ids = [int(r["memory_id"]) for r in rows]
            if not victim_ids:
                return 0
            return self.delete_by_llm(memory_ids=victim_ids)

    # ⭐ 新增：经验 token 上限淘汰
    def enforce_experience_capacity(
        self,
        max_tokens: int = DEFAULT_MAX_EXPERIENCE_TOKENS,
        ratio: float = DEFAULT_EVICTION_RATIO,
    ) -> int:
        """
        经验记忆超 token 上限时，按时间从老到新淘汰最早 20%。
        """
        with self._lock:
            total = self._count_experience_tokens()
            if total <= max_tokens:
                return 0

            # 目标：淘汰约 max_tokens * ratio 的 token 量
            target_tokens = max(1, int(max_tokens * ratio))

            with self._new_conn() as conn:
                rows = conn.execute(
                    "SELECT exp_id, token_count FROM ai_experience "
                    "WHERE space_id = ? ORDER BY timestamp ASC, exp_id ASC",
                    (self.space_id,),
                ).fetchall()

            victims: List[int] = []
            acc = 0
            for r in rows:
                if acc >= target_tokens:
                    break
                victims.append(int(r["exp_id"]))
                acc += int(r["token_count"])

            if not victims:
                return 0

            with self._new_conn() as conn:
                with conn:
                    ph = ",".join("?" * len(victims))
                    cur = conn.execute(
                        f"DELETE FROM ai_experience WHERE space_id = ? AND exp_id IN ({ph})",
                        [self.space_id] + victims,
                    )
            return int(cur.rowcount or 0)

    # ========================================================
    # 运维
    # ========================================================
    def stats(self) -> Dict[str, Any]:
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        with self._lock:
            with self._new_conn() as conn:
                row = conn.execute(
                    """
                    SELECT
                      (SELECT COUNT(*) FROM ai_event  WHERE space_id = ?) AS event_cnt,
                      (SELECT COUNT(*) FROM ai_memory WHERE space_id = ?) AS memory_cnt,
                      (SELECT COUNT(*) FROM ai_memory WHERE space_id = ? AND memory_type = 0) AS normal_cnt,
                      (SELECT COUNT(*) FROM ai_experience WHERE space_id = ?) AS exp_cnt,
                      (SELECT COALESCE(SUM(token_count), 0) FROM ai_experience WHERE space_id = ?) AS exp_tokens,
                      (SELECT COUNT(*) FROM ai_memory WHERE space_id = ? AND embedding IS NOT NULL) AS embedded_cnt
                    """,
                    (self.space_id,) * 6,
                ).fetchone()
            return {
                "space_id": self.space_id,
                "db_path": self.db_path,
                "event_count": int(row["event_cnt"]),
                "memory_count": int(row["memory_cnt"]),
                "normal_count": int(row["normal_cnt"]),
                "experience_count": int(row["exp_cnt"]),
                "experience_tokens": int(row["exp_tokens"]),
                "embedded_count": int(row["embedded_cnt"]),
                "index_ntotal": int(self._index.ntotal) if self._index is not None else 0,
                "faiss_available": _HAS_FAISS,
                "dim": self.dim,
                "encoder": self.encoder_src,
                "cache_dir": MODEL_CACHE_DIR,
                "score_threshold": DEFAULT_SCORE_THRESHOLD,
                "relative_threshold": DEFAULT_RELATIVE_THRESHOLD,
                "max_tokens": DEFAULT_MAX_TOKENS,
                "max_experience_tokens": DEFAULT_MAX_EXPERIENCE_TOKENS,
                "exp_evict_after_normal": DEFAULT_EXP_EVICT_AFTER_NORMAL,
                "closed": self._closed,
            }

    def clear(self) -> int:
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    conn.execute(
                        "DELETE FROM ai_experience WHERE space_id = ?", (self.space_id,)
                    )
                    cur = conn.execute(
                        "DELETE FROM ai_memory WHERE space_id = ?", (self.space_id,)
                    )
                    removed = int(cur.rowcount or 0)
                    conn.execute(
                        "DELETE FROM ai_event WHERE space_id = ?", (self.space_id,)
                    )
            self._rebuild_index_internal()
            return removed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._save_index(force=True)
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            self._closed = True


# ============================================================
# 模块级入口
# ============================================================
def get_ai_memory(
    space_id: str,
    db_path: Optional[str] = None,
    faiss_dir: Optional[str] = None,
    encoder: Optional[Callable[[str], np.ndarray]] = None,
    dim: Optional[int] = None,
    encoder_prefer: Optional[str] = None,
) -> AIMemoryEngine:
    return AIMemoryEngine(
        space_id=space_id,
        db_path=db_path,
        faiss_dir=faiss_dir,
        encoder=encoder,
        dim=dim,
        encoder_prefer=encoder_prefer,
    )


__all__ = [
    "AIMemoryEngine",
    "AIMemoryClosedError",
    "get_ai_memory",
    "build_encoder",
    "MEMORY_TYPE_NORMAL",
    "MEMORY_TYPE_EXPERIENCE",
    "DEFAULT_EMBEDDING_DIM",
    "DEFAULT_TOP_K",
    "DEFAULT_MAX_ROUNDS",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_MAX_EXPERIENCE_TOKENS",
    "DEFAULT_EXP_EVICT_AFTER_NORMAL",
    "DEFAULT_MAX_MEMORY_CNT",
    "DEFAULT_EVICTION_RATIO",
    "DEFAULT_SCORE_THRESHOLD",
    "DEFAULT_RELATIVE_THRESHOLD",
    "TIME_LEVEL_WINDOWS",
    "DEFAULT_AI_DB_PATH",
    "MODEL_CACHE_DIR",
    "_estimate_tokens",
]