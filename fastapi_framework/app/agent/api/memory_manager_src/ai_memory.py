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

try:
    from ..agent_config import get_config, IS_WINDOWS, resolve_platform_path
except ImportError:  # 允许从 src 目录直接运行测试脚本（顶层模块模式）
    from agent_config import get_config, IS_WINDOWS, resolve_platform_path

try:
    from ..runtime_paths import data_dir as _rt_data_dir
except ImportError:  # 顶层模块模式回退
    try:
        from runtime_paths import data_dir as _rt_data_dir
    except ImportError:
        def _rt_data_dir():
            return None

_RT_DATA = _rt_data_dir()
_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
_MODEL_CACHE_FALLBACK = (
    str(_RT_DATA / "model_cache") if _RT_DATA is not None else os.path.join(_SRC_DIR, "model_cache")
)

MODEL_CACHE_DIR = resolve_platform_path(
    get_config("agent.memory.model_cache_dir", ""),
    fallback=_MODEL_CACHE_FALLBACK,
)
os.makedirs(MODEL_CACHE_DIR, exist_ok=True)
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
os.environ["HF_HOME"] = MODEL_CACHE_DIR
os.environ["TRANSFORMERS_CACHE"] = MODEL_CACHE_DIR
os.environ["SENTENCE_TRANSFORMERS_HOME"] = MODEL_CACHE_DIR
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["HF_HUB_OFFLINE"] = "1"

import time
import json
import uuid
import sqlite3
import threading
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import List, Dict, Optional, Tuple, Any, Callable, Union

import numpy as np

_MODULE_DIR = _SRC_DIR
DEFAULT_AI_DB_PATH = (
    str(_RT_DATA / "ai_memory.db") if _RT_DATA is not None
    else os.path.join(_MODULE_DIR, "ai_memory.db")
)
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

# ⭐ 经验记忆跨会话共享：经验表用固定 scope，不绑定具体 space_id。
# 普通记忆/Event 仍按真实 space_id 隔离；经验全局可见（跨会话复用）。
GLOBAL_EXPERIENCE_SCOPE = "__global_experience__"

# ⭐ 普通记忆条数上限
DEFAULT_MAX_MEMORY_CNT   = 5000
DEFAULT_EVICTION_RATIO   = 0.20

DEFAULT_BULLSEYE_RADIUS  = 1
DEFAULT_RADIATION_BEFORE = 5
DEFAULT_RADIATION_AFTER  = 5

DEFAULT_SCORE_THRESHOLD  = 1.0
DEFAULT_RELATIVE_THRESHOLD: Optional[float] = None

# ⭐ 就近无条件召回（默认关闭；None 表示运行时读配置）
DEFAULT_INCLUDE_RECENT     = False
DEFAULT_RECENT_N           = 10
DEFAULT_RECENT_MAX_TOKENS  = 1500
DEFAULT_RECENT_MAX_SIZE    = 8000   # 就近项注入原文的字符上限（按 size、不按条数）

TIME_LEVEL_WINDOWS: Dict[str, float] = {
    "hour": 2 * 3600,
    "day":  24 * 3600,
    "year": 30 * 24 * 3600,
}

MEMORY_TYPE_NORMAL     = 0
MEMORY_TYPE_EXPERIENCE = 1

BGE_M3_MODEL_NAME    = "BAAI/bge-m3"
BGE_M3_DIM           = 1024

# ⭐ 记忆附件（非文本附件留存）两级容量阈值（按 space 累计存储字节数计）
# 一级：触发压缩（图片降分辨率重编码；文本附件提炼重要内容并裁剪）
# 二级：直接丢弃最旧附件，直到回落到阈值以内
DEFAULT_ATTACHMENT_LEVEL1_BYTES = 20 * 1024 * 1024   # 20MB
DEFAULT_ATTACHMENT_LEVEL2_BYTES = 80 * 1024 * 1024   # 80MB
DEFAULT_ATTACHMENT_IMAGE_MAX_EDGE = 768
DEFAULT_ATTACHMENT_IMAGE_QUALITY = 78
DEFAULT_ATTACHMENT_TEXT_MAX_CHARS = 800


def _cfg_int(path: str, default: int) -> int:
    try:
        value = get_config(path)
    except Exception:
        value = None
    if value is None:
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _attachment_config(
    level1_bytes: Optional[int] = None,
    level2_bytes: Optional[int] = None,
    image_max_edge: Optional[int] = None,
    image_quality: Optional[int] = None,
    text_max_chars: Optional[int] = None,
) -> Dict[str, int]:
    """读取附件容量/压缩参数；显式入参优先（便于测试与按需覆盖）。"""
    l1 = _cfg_int("agent.memory.attachments.level1_bytes", DEFAULT_ATTACHMENT_LEVEL1_BYTES) \
        if level1_bytes is None else int(level1_bytes)
    l2 = _cfg_int("agent.memory.attachments.level2_bytes", DEFAULT_ATTACHMENT_LEVEL2_BYTES) \
        if level2_bytes is None else int(level2_bytes)
    if l1 > 0 and l2 > 0 and l1 > l2:
        l1 = l2
    return {
        "level1_bytes": max(0, l1),
        "level2_bytes": max(0, l2),
        "image_max_edge": max(64, int(
            _cfg_int("agent.memory.attachments.image_max_edge", DEFAULT_ATTACHMENT_IMAGE_MAX_EDGE)
            if image_max_edge is None else image_max_edge
        )),
        "image_quality": min(95, max(30, int(
            _cfg_int("agent.memory.attachments.image_jpeg_quality", DEFAULT_ATTACHMENT_IMAGE_QUALITY)
            if image_quality is None else image_quality
        ))),
        "text_max_chars": max(80, int(
            _cfg_int("agent.memory.attachments.text_max_chars", DEFAULT_ATTACHMENT_TEXT_MAX_CHARS)
            if text_max_chars is None else text_max_chars
        )),
    }


def _trim_attachment_text(text: str, max_chars: int) -> str:
    """文本附件兜底裁剪：保留头部关键信息 + 尾部少量收尾，中间标注已裁剪。"""
    if len(text) <= max_chars:
        return text
    marker = "\n…（中间内容已裁剪）…\n"
    budget = max(40, max_chars - len(marker))
    head = int(budget * 0.72)
    tail = max(20, budget - head)
    return text[:head].rstrip() + marker + text[-tail:].lstrip()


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


def _read_recent_config() -> Tuple[bool, int, int, int]:
    """从 agent.memory.recent.* 读取就近召回配置，缺省回退到内置默认值。

    get_config 无 default 参数，且缺失时返回 None，故在此统一做类型校验与兜底。
    返回 (include, n, max_tokens, max_size)；max_size 是就近项注入原文的字符上限。
    """
    try:
        include = get_config("agent.memory.recent.include_recent")
    except Exception:
        include = None
    try:
        n = get_config("agent.memory.recent.recent_n")
    except Exception:
        n = None
    try:
        max_tok = get_config("agent.memory.recent.recent_max_tokens")
    except Exception:
        max_tok = None
    try:
        max_size = get_config("agent.memory.recent.recent_max_size")
    except Exception:
        max_size = None

    if include is None:
        include = DEFAULT_INCLUDE_RECENT
    if n is None:
        n = DEFAULT_RECENT_N
    if max_tok is None:
        max_tok = DEFAULT_RECENT_MAX_TOKENS
    if max_size is None:
        max_size = DEFAULT_RECENT_MAX_SIZE
    return bool(include), max(1, int(n)), max(1, int(max_tok)), max(1, int(max_size))


# ============================================================
# Encoder（两级：st → hash；按需加载 + 空闲释放）
# ============================================================
_DEFAULT_ENCODER_IDLE_SECONDS = 1800.0  # 30 分钟无记忆命令则释放模型；配置 <=0 关闭
_ENCODER_CACHE: Dict[str, Tuple[Callable[[str], np.ndarray], int, str]] = {}
_ENCODER_LAST_USED: Dict[str, float] = {}
_ENCODER_CACHE_LOCK = threading.RLock()   # 只保护缓存字典/时间戳（快操作）
_ENCODER_LOAD_LOCK = threading.Lock()     # 串行化模型加载，避免并发重复加载
_ENCODER_REAPER: Optional[threading.Thread] = None
_ENCODER_REAPER_LOCK = threading.Lock()


def _read_encoder_idle_seconds() -> float:
    """读取 agent.memory.encoder_idle_seconds；缺省 1800s，<=0 表示关闭空闲释放。"""
    try:
        v = get_config("agent.memory.encoder_idle_seconds")
    except Exception:
        v = None
    if v is None:
        return _DEFAULT_ENCODER_IDLE_SECONDS
    try:
        return float(v)
    except (TypeError, ValueError):
        return _DEFAULT_ENCODER_IDLE_SECONDS


def _start_encoder_reaper() -> None:
    """惰性启动全局回收线程（仅首次成功加载模型后启动一次）。"""
    global _ENCODER_REAPER
    with _ENCODER_REAPER_LOCK:
        if _ENCODER_REAPER is not None and _ENCODER_REAPER.is_alive():
            return
        _ENCODER_REAPER = threading.Thread(
            target=_encoder_reaper_loop,
            name="ai-memory-encoder-reaper",
            daemon=True,
        )
        _ENCODER_REAPER.start()


def _encoder_reaper_loop() -> None:
    while True:
        idle = _read_encoder_idle_seconds()
        interval = 30.0 if idle <= 0 else min(30.0, max(1.0, idle / 4.0))
        time.sleep(interval)
        try:
            unload_idle_encoders()
        except Exception:
            pass


def unload_idle_encoders(now: Optional[float] = None,
                         idle_seconds: Optional[float] = None) -> int:
    """释放空闲超过阈值的已加载模型，返回释放个数。

    判定基于每个缓存 encoder 的最后使用时间；任何记忆命令（含后台任务
    的写入/召回/消息追加）都会刷新该时间，因此活跃期间不会被释放。
    """
    idle = _read_encoder_idle_seconds() if idle_seconds is None else float(idle_seconds)
    if idle <= 0:
        return 0
    now = time.time() if now is None else float(now)
    evicted: List[str] = []
    with _ENCODER_CACHE_LOCK:
        for key in list(_ENCODER_CACHE.keys()):
            last = _ENCODER_LAST_USED.get(key, 0.0)
            if now - last >= idle:
                _ENCODER_CACHE.pop(key, None)
                _ENCODER_LAST_USED.pop(key, None)
                evicted.append(key)
    if evicted:
        import gc
        gc.collect()
        gc.collect()  # torch 模型存在引用环，二次回收确保释放
        print(f"[AIMemory] encoder 空闲超过 {idle:.0f}s，已释放模型: {', '.join(evicted)}")
    return len(evicted)


def get_encoder_cache_status() -> Dict[str, Dict[str, Any]]:
    """诊断用：当前驻留的 encoder 缓存（key -> src / last_used）。"""
    with _ENCODER_CACHE_LOCK:
        return {
            k: {"src": v[2], "dim": v[1], "last_used": _ENCODER_LAST_USED.get(k, 0.0)}
            for k, v in _ENCODER_CACHE.items()
        }


def _find_local_bge_m3() -> Optional[str]:
    """
    探测本地 bge-m3 目录，供离线环境优先加载。

    严格校验 modules.json，避免把空目录当成可用模型。
    """
    candidates = [
        os.path.join(MODEL_CACHE_DIR, "bge-m3"),
        os.path.join(MODEL_CACHE_DIR, "BAAI", "bge-m3"),
        os.path.join(MODEL_CACHE_DIR, "hub", "models--BAAI--bge-m3"),
        # ModelScope snapshot_download 的默认布局
        os.path.join(MODEL_CACHE_DIR, "models", "BAAI--bge-m3", "snapshots", "master"),
    ]
    for p in candidates:
        if os.path.isdir(p) and os.path.exists(os.path.join(p, "modules.json")):
            return p
    for root in (
        os.path.join(MODEL_CACHE_DIR, "hub", "models--BAAI--bge-m3", "snapshots"),
        os.path.join(MODEL_CACHE_DIR, "models", "BAAI--bge-m3", "snapshots"),
    ):
        if os.path.isdir(root):
            for name in sorted(os.listdir(root), reverse=True):
                p = os.path.join(root, name)
                if os.path.exists(os.path.join(p, "modules.json")):
                    return p
    return None


def _try_sentence_transformers_bge_m3():
    from sentence_transformers import SentenceTransformer
    local_dir = _find_local_bge_m3()
    model_src = local_dir or BGE_M3_MODEL_NAME
    model = SentenceTransformer(model_src, device="cpu")
    def encode(text: str) -> np.ndarray:
        v = model.encode(text, normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(v, dtype=np.float32)
    src = "sentence-transformers/bge-m3" + (" (local)" if local_dir else "")
    return encode, BGE_M3_DIM, src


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
    now = time.time()
    with _ENCODER_CACHE_LOCK:
        cached = _ENCODER_CACHE.get(cache_key)
        if cached is not None:
            _ENCODER_LAST_USED[cache_key] = now
            return cached

    # 加载串行化：多个会话/线程同时首次使用时只加载一份模型
    with _ENCODER_LOAD_LOCK:
        with _ENCODER_CACHE_LOCK:
            cached = _ENCODER_CACHE.get(cache_key)
            if cached is not None:
                _ENCODER_LAST_USED[cache_key] = time.time()
                return cached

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
                    _ENCODER_LAST_USED[cache_key] = time.time()
                _start_encoder_reaper()
                return result
            except Exception as e:
                last_err = e
                if verbose:
                    print(f"[AIMemory] encoder 加载失败 [{name}]: {type(e).__name__}: {e}")
        raise RuntimeError(f"无法构建任何 encoder: {last_err}")


_ENCODER_WARMUP_LOCK = threading.Lock()
_ENCODER_WARMUP_THREAD: Optional[threading.Thread] = None


def warmup_encoder(prefer: Optional[str] = None) -> Dict[str, Any]:
    """在后台线程预热记忆向量模型（非阻塞），并供前端在线心跳保活。

    - 模型尚未加载：启动后台线程执行 build_encoder()，立即返回 loading；
      后续真正需要编码/召回的请求直接复用同一份缓存（由 _ENCODER_LOAD_LOCK 串行化）。
    - 模型已加载：仅刷新空闲计时并返回 ready，避免在线期间被回收线程释放。

    返回: {"status": "ready"|"loading", "loaded": bool, "src": str, "dim": int}
    """
    global _ENCODER_WARMUP_THREAD
    cache_key = prefer or "auto"
    with _ENCODER_CACHE_LOCK:
        cached = _ENCODER_CACHE.get(cache_key)
        if cached is not None:
            _ENCODER_LAST_USED[cache_key] = time.time()
            return {
                "status": "ready",
                "loaded": True,
                "src": str(cached[2]),
                "dim": int(cached[1]),
            }

    with _ENCODER_WARMUP_LOCK:
        t = _ENCODER_WARMUP_THREAD
        if t is not None and t.is_alive():
            return {"status": "loading", "loaded": False, "src": "", "dim": 0}

        def _load() -> None:
            try:
                fn, dim, src = build_encoder(prefer=prefer)
                print(f"[AIMemory] encoder 后台预热完成: {src} (dim={dim})", flush=True)
            except Exception as e:
                print(f"[AIMemory] encoder 后台预热失败: {type(e).__name__}: {e}", flush=True)

        t = threading.Thread(
            target=_load,
            name="ai-memory-encoder-warmup",
            daemon=True,
        )
        _ENCODER_WARMUP_THREAD = t
        t.start()
    return {"status": "loading", "loaded": False, "src": "", "dim": 0}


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
        degrade_warning: bool = True,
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

        # 降级状态：仅当"本意要用 bge-m3、实际回退 hash"时才算退化。
        # 显式 encoder_prefer="hash" 或外部注入 encoder 属于调用方主动选择，不算退化。
        self._degrade_warning = bool(degrade_warning)
        self._encoder_lock = threading.RLock()
        self._custom_encoder: Optional[Callable[[str], np.ndarray]] = None
        self._encoder_prefer = encoder_prefer
        self._explicit_dim = int(dim) if dim is not None else None
        self._encoder_degraded = False
        self._degrade_warning_printed = False
        self._last_encoder_use = 0.0

        if encoder is not None:
            if dim is None:
                raise ValueError("传入自定义 encoder 时必须同时指定 dim 参数")
            self._custom_encoder = encoder
            encoder_src = f"custom/{type(encoder).__name__}"
            dim = int(dim)
        else:
            # 懒加载：此处只确定预测维度/展示名，不真正加载模型（bge-m3 约 9.5s）。
            # 真正加载推迟到首次需要编码（写记忆/召回）时由 _get_encoder() 完成，
            # 空闲超过 agent.memory.encoder_idle_seconds 后由回收线程释放。
            if encoder_prefer == "hash":
                if dim is None:
                    dim = DEFAULT_EMBEDDING_DIM
                encoder_src = "hash-encoder"
            else:
                if dim is None:
                    dim = BGE_M3_DIM
                encoder_src = (
                    "sentence-transformers/bge-m3"
                    + (" (local)" if _find_local_bge_m3() else "")
                )

        self.space_id = space_id
        self.dim = int(dim)
        self.encoder_src = encoder_src
        self._index: Any = None
        self._last_save_ts = 0.0
        self._initialized = True

        self._conn = self._open_conn()

        with self._lock:
            self._init_tables()
            self._load_or_create_index()

    # ========================================================
    # Encoder 懒加载 / 空闲释放
    # ========================================================
    @property
    def encoder(self) -> Callable[[str], np.ndarray]:
        """兼容旧访问方式：返回按需加载的编码函数。

        不把模型长期存在实例上：全局 _ENCODER_CACHE 是唯一持有者，
        空闲回收线程移除缓存后模型即可被释放，下次使用自动重新加载。
        """
        return self._get_encoder()

    def _get_encoder(self) -> Callable[[str], np.ndarray]:
        now = time.time()
        self._last_encoder_use = now
        if self._custom_encoder is not None:
            return self._custom_encoder

        fn, loaded_dim, src = build_encoder(prefer=self._encoder_prefer)
        degraded = (self._encoder_prefer != "hash" and src == "hash-encoder")
        if (loaded_dim != self.dim or src != self.encoder_src
                or degraded != self._encoder_degraded):
            with self._lock:
                if self._explicit_dim is not None and loaded_dim != self._explicit_dim:
                    raise ValueError(
                        f"显式 dim={self._explicit_dim} 与 encoder 实际 dim={loaded_dim} 不符"
                    )
                dim_changed = loaded_dim != self.dim
                self.dim = int(loaded_dim)
                self.encoder_src = src
                if degraded and not self._degrade_warning_printed:
                    self._degrade_warning_printed = True
                    print(
                        "[AIMemory] 警告：bge-m3 真实模型不可用，已回退 hash-encoder；"
                        f"请在 {MODEL_CACHE_DIR} 准备模型缓存并恢复依赖后重试。"
                    )
                self._encoder_degraded = degraded
                if dim_changed:
                    # 加载时才发现实际维度（如 bge 不可用回退 hash=384）：重建索引
                    self._rebuild_index_internal()
        return fn

    def _encode(self, text: str) -> np.ndarray:
        return self._get_encoder()(text)

    def _touch_encoder_activity(self) -> None:
        """任何记忆命令（含后台任务写入/召回/消息追加）都刷新空闲计时。"""
        now = time.time()
        self._last_encoder_use = now
        if self._custom_encoder is not None:
            return
        key = self._encoder_prefer or "auto"
        with _ENCODER_CACHE_LOCK:
            if key in _ENCODER_CACHE:
                _ENCODER_LAST_USED[key] = now

    def unload_encoder(self) -> bool:
        """主动卸载当前类型 encoder 的全局缓存（管理/测试用，下次使用会重新加载）。"""
        if self._custom_encoder is not None:
            return False
        key = self._encoder_prefer or "auto"
        with _ENCODER_CACHE_LOCK:
            existed = key in _ENCODER_CACHE
            _ENCODER_CACHE.pop(key, None)
            _ENCODER_LAST_USED.pop(key, None)
        if existed:
            import gc
            gc.collect()
            gc.collect()
        return existed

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
                        raw_content TEXT NOT NULL,
                        task_id     INTEGER
                    );
                    -- 会话内持久任务号计数器（只增不复用；子任务不单独编号）
                    CREATE TABLE IF NOT EXISTS ai_task_seq (
                        space_id    TEXT PRIMARY KEY,
                        next_seq    INTEGER NOT NULL DEFAULT 1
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
                    -- 会话消息（兼容旧 MemorySpace 的对话消息流协议：前端历史/删除/清空）
                    CREATE TABLE IF NOT EXISTS ai_message (
                        message_id   TEXT PRIMARY KEY,
                        space_id     TEXT NOT NULL,
                        role         TEXT NOT NULL,
                        content      TEXT,
                        summary      TEXT NOT NULL DEFAULT '',
                        tool_calls   TEXT,
                        tool_call_id TEXT,
                        created_at   TEXT NOT NULL,
                        updated_at   TEXT NOT NULL,
                        access_count INTEGER NOT NULL DEFAULT 0,
                        last_access  TEXT,
                        length       INTEGER NOT NULL DEFAULT 0,
                        task_id      INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_ai_message_space_created
                        ON ai_message(space_id, created_at);
                    -- 非文本记忆附件句柄：原件与派生数据由独立 docstore 管理，
                    -- 本表只存句柄 doc_id 与元信息，随事件级联清理
                    CREATE TABLE IF NOT EXISTS ai_attachment (
                        attachment_id  INTEGER PRIMARY KEY AUTOINCREMENT,
                        space_id       TEXT NOT NULL,
                        event_id       INTEGER,
                        kind           TEXT NOT NULL DEFAULT 'file',
                        name           TEXT NOT NULL DEFAULT '',
                        mime           TEXT NOT NULL DEFAULT '',
                        created_at     REAL NOT NULL,
                        size_bytes     INTEGER NOT NULL DEFAULT 0,
                        raw_size_bytes INTEGER NOT NULL DEFAULT 0,
                        width          INTEGER,
                        height         INTEGER,
                        preview_width  INTEGER,
                        preview_height INTEGER,
                        storage_mime   TEXT,
                        compressed     INTEGER NOT NULL DEFAULT 0,
                        doc_id         TEXT,
                        source_url     TEXT,
                        FOREIGN KEY(event_id) REFERENCES ai_event(event_id)
                            ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_ai_attachment_space
                        ON ai_attachment(space_id, attachment_id);
                    CREATE INDEX IF NOT EXISTS idx_ai_attachment_event
                        ON ai_attachment(event_id);
                    """
                )
            # 旧库补列（附件两态元信息：原件尺寸/MIME 保留，模糊版尺寸另存；事件任务号）
            self._ensure_attachment_columns(conn, self.db_path)
            self._ensure_task_columns(conn)

    @staticmethod
    def _ensure_task_columns(conn: sqlite3.Connection) -> None:
        """为旧库 ai_event / ai_message 补齐 task_id 列（幂等）。"""
        try:
            ev_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ai_event)")}
            if ev_cols and "task_id" not in ev_cols:
                with conn:
                    conn.execute("ALTER TABLE ai_event ADD COLUMN task_id INTEGER")
            msg_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ai_message)")}
            if msg_cols and "task_id" not in msg_cols:
                with conn:
                    conn.execute("ALTER TABLE ai_message ADD COLUMN task_id INTEGER")
        except sqlite3.DatabaseError:
            return

    @staticmethod
    def _docstore(db_path: Optional[str] = None):
        """惰性获取与当前记忆库对应的独立文档存储。"""
        try:
            from ..docstore import get_docstore_for_db
        except ImportError:
            try:
                from docstore import get_docstore_for_db  # type: ignore
            except ImportError:
                from store import get_docstore_for_db  # type: ignore
        return get_docstore_for_db(db_path or DEFAULT_AI_DB_PATH)

    @staticmethod
    def _ensure_attachment_columns(
        conn: sqlite3.Connection, db_path: Optional[str] = None
    ) -> None:
        """旧库补列 + 一次性把 ai_attachment 的 content/text_content 迁出至 docstore（幂等）。"""
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ai_attachment)")}
        except sqlite3.DatabaseError:
            return
        if not cols:
            return
        wanted = {
            "preview_width": "INTEGER",
            "preview_height": "INTEGER",
            "storage_mime": "TEXT",
            "doc_id": "TEXT",
        }
        with conn:
            for name, decl in wanted.items():
                if name not in cols:
                    conn.execute(f"ALTER TABLE ai_attachment ADD COLUMN {name} {decl}")
        cols.update(wanted)
        legacy = [c for c in ("content", "text_content") if c in cols]
        if not legacy:
            return

        # 一次性迁移：先把每条旧附件字节写入 docstore 容器，成功后再更新句柄并删旧列
        store = AIMemoryEngine._docstore(db_path)
        cond = " OR ".join(f"{c} IS NOT NULL" for c in legacy)
        rows = conn.execute(f"SELECT * FROM ai_attachment WHERE {cond}").fetchall()
        for row in rows:
            content = bytes(row["content"]) if row["content"] is not None else None
            text = row["text_content"]
            if content is None and not text:
                continue
            kind = str(row["kind"] or "file")
            name = str(row["name"] or "attachment")
            if kind == "image" and "." not in name.rsplit("/", 1)[-1]:
                name += ".jpg"
            elif kind != "image" and "." not in name.rsplit("/", 1)[-1]:
                name += ".txt"
            raw = content if content is not None else str(text).encode("utf-8")
            if not raw:
                continue
            sid = str(row["space_id"])
            did = store.put(raw, {"name": name, "mime": str(row["mime"] or "")}, space_id=sid)
            if int(row["compressed"] or 0):
                if kind == "image" and content:
                    store.replace_with_fuzzy(
                        did, sid, content, mime=str(row["storage_mime"] or row["mime"] or "")
                    )
                elif text:
                    store.compress(did, sid, str(text))
            with conn:
                conn.execute(
                    "UPDATE ai_attachment SET doc_id = ? WHERE attachment_id = ?",
                    (did, int(row["attachment_id"])),
                )
        with conn:
            for c in legacy:
                conn.execute(f"ALTER TABLE ai_attachment DROP COLUMN {c}")

    @staticmethod
    def _read_image_size(data: bytes) -> Tuple[Optional[int], Optional[int]]:
        """读取图片原始宽高（仅元信息，失败返回 (None, None)）。"""
        if not data:
            return None, None
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(data)) as img:
                w, h = img.size
                return int(w), int(h)
        except Exception:
            return None, None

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
                # 索引是派生数据：若 db 文件明显晚于索引文件（典型场景是整库替换/复制覆盖
                # ai_memory.db 后旧索引残留），则丢弃旧索引并按 embedding 重建。
                if os.path.exists(self.db_path) and (
                    os.path.getmtime(self.db_path) > os.path.getmtime(path) + 2.0
                ):
                    self._index = self._new_empty_index()
                    if self._count_embedded_normal_memories() > 0:
                        self._rebuild_index_internal()
                    return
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
        # 不做时间节流：曾按 1s 节流跳过写入，同秒内批量 add 的最后几条
        # 只留在内存索引、磁盘 index 落后于 ai_memory，重启后丢向量召回。
        # 索引体量小（每条 1024 float），直接写盘。force 参数保留兼容。
        try:
            faiss.write_index(self._index, self._index_path())
            self._last_save_ts = time.time()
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
            self._save_index(force=True)
        except Exception:
            self._save_index(force=True)

    # ========================================================
    # 写入：Event
    # ========================================================
    def next_task_id(self) -> int:
        """分配本会话下一个持久任务号（1、2、3…），删除事件后也不复用。"""
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO ai_task_seq (space_id, next_seq) VALUES (?, 1)",
                        (self.space_id,),
                    )
                    row = conn.execute(
                        "SELECT next_seq FROM ai_task_seq WHERE space_id = ?",
                        (self.space_id,),
                    ).fetchone()
                    seq = int(row["next_seq"]) if row else 1
                    conn.execute(
                        "UPDATE ai_task_seq SET next_seq = ? WHERE space_id = ?",
                        (seq + 1, self.space_id),
                    )
                    return seq

    def add_event(self, raw_content: str, timestamp: Optional[float] = None,
                  task_id: Optional[int] = None) -> int:
        if raw_content is None or not str(raw_content):
            raise ValueError("raw_content must not be empty")
        if timestamp is None:
            timestamp = time.time()

        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO ai_event (space_id, timestamp, raw_content, task_id) "
                        "VALUES (?,?,?,?)",
                        (self.space_id, float(timestamp), raw_content,
                         int(task_id) if task_id is not None else None),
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

                if embedding is None:
                    embedding = self._encode(content)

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
        replaces: Optional[List[int]] = None,
    ) -> int:
        """
        写入经验记忆。与 Event 表弱引用（source_event_id 可为 None）。

        参数:
            content: 经验文本
            source_event_id: 可选，生成这条经验的参考事件 ID
            timestamp: 可选，不传则用 source_event_id 的时间戳，再不行用当前时间
            replaces: 可选，要被本条覆盖（删除）的旧经验 ID 列表。冲突覆盖时，
                在同一事务内先删旧再插新；经验全局共享，删除不按 space 过滤。
        """
        if content is None or not str(content).strip():
            raise ValueError("experience content must not be empty")

        victim_ids = list({int(x) for x in (replaces or [])})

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
                    # 冲突覆盖：同一事务内先删被替换的旧经验，再插入新经验。
                    if victim_ids:
                        ph = ",".join("?" * len(victim_ids))
                        conn.execute(
                            f"DELETE FROM ai_experience WHERE exp_id IN ({ph})",
                            victim_ids,
                        )
                    cur = conn.execute(
                        """
                        INSERT INTO ai_experience
                        (space_id, timestamp, exp_content, source_event_id, token_count)
                        VALUES (?,?,?,?,?)
                        """,
                        (GLOBAL_EXPERIENCE_SCOPE, float(timestamp), str(content),
                         int(source_event_id) if source_event_id is not None else None,
                         int(token_count)),
                    )
                    exp_id = int(cur.lastrowid)

            # 每次写入触发经验容量检查
            self.enforce_experience_capacity()
            return exp_id

    def replace_experience(
        self,
        old_exp_id: int,
        content: str,
        source_event_id: Optional[int] = None,
        timestamp: Optional[float] = None,
    ) -> Optional[int]:
        """主动替换：删除指定旧经验并写入新经验，返回新 exp_id；旧经验不存在返回 None。

        与 add_experience(replaces=[id]) 等价的显式接口，供外部（管理接口/测试）
        主动调用。旧经验按全局 scope 查找（经验跨会话共享）。
        """
        with self._lock:
            with self._new_conn() as conn:
                row = conn.execute(
                    "SELECT exp_id FROM ai_experience WHERE exp_id = ? AND space_id = ?",
                    (int(old_exp_id), GLOBAL_EXPERIENCE_SCOPE),
                ).fetchone()
            if not row:
                return None
        return self.add_experience(
            content, source_event_id=source_event_id, timestamp=timestamp,
            replaces=[int(old_exp_id)],
        )

    # ========================================================
    # 写入：批量（⭐ 返回 3 元组）
    # ========================================================
    def write(
        self,
        raw_content: str,
        memories: List[Dict[str, Any]],
        attachments: Optional[List[Dict[str, Any]]] = None,
        task_id: Optional[int] = None,
    ) -> Tuple[int, List[int], List[int]]:
        """写入一条 Event + 一批 Memory（一次交互的完整落库）。

        【核心参数】
            raw_content : str
                事件原文（一次完整交互的文本）。原样存入 ai_event，
                召回命中普通记忆时作为 event_raw 带回，本身不参与向量检索。
            memories : List[Dict]
                从交互中提炼的记忆片段列表，每项字段：
                  - content : str  【必填】记忆正文；缺失会 KeyError
                  - type    : int  【默认 0】0=普通记忆(ai_memory,可检索)，
                              1=经验(ai_experience,不检索、长期保留)
                  - embedding : np.ndarray  【高级可选】外部预编码向量。
                       normally 不用——不传时由引擎的 encoder 自动编码。
                       仅当调用方自己持有同维度向量(如复用外部模型)时才传；
                       维度必须等于 engine.dim，否则抛 ValueError。
            attachments : List[Dict] | None
                非文本记忆附件（随事件留存），每项字段：
                  - kind: 'image' | 'text'
                  - name/mime: 展示用元信息
                  - data: bytes（图片二进制）| text: str（文档提取文本）
                  - source_url: 远程图片地址（可选）
                  - raw_size: 原始大小（可选）
                写入后触发两级附件容量策略（L1 压缩 / L2 丢弃）。

        【不暴露】时间戳由模块内部生成(time.time)，调用方无需关心。

        返回: (event_id, normal_memory_ids, experience_ids)
              event_id 为 int，后两者为 int 列表，分别对应写入的两张表。
        """
        return self._write_at(raw_content, memories, timestamp=None,
                              attachments=attachments, task_id=task_id)

    def _write_at(
        self,
        raw_content: str,
        memories: List[Dict[str, Any]],
        timestamp: Optional[float],
        attachments: Optional[List[Dict[str, Any]]] = None,
        task_id: Optional[int] = None,
    ) -> Tuple[int, List[int], List[int]]:
        """内部写入入口：允许指定时间戳（供测试构造时间窗/辐射场景）。"""
        self._touch_encoder_activity()
        if timestamp is None:
            timestamp = time.time()

        with self._lock:
            event_id = self.add_event(raw_content, timestamp, task_id=task_id)
            normal_ids: List[int] = []
            exp_ids: List[int] = []

            if attachments:
                self.add_attachments(event_id, attachments, timestamp=timestamp)

            for m in memories or []:
                mtype = int(m.get("type", MEMORY_TYPE_NORMAL))
                if mtype == MEMORY_TYPE_EXPERIENCE:
                    eid = self.add_experience(
                        content=m["content"],
                        source_event_id=event_id,
                        timestamp=timestamp,
                        replaces=m.get("replaces"),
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
            if attachments:
                try:
                    self.enforce_attachment_capacity()
                except Exception:
                    # 附件淘汰失败不影响主写入
                    pass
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
        """全局经验记忆总 token 数（跨会话共享，固定 scope）"""
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(token_count), 0) AS s "
                "FROM ai_experience WHERE space_id = ?",
                (GLOBAL_EXPERIENCE_SCOPE,),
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

    def get_entries(self, event_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """按事件条目读取 `{原文 + [记忆点]*N}` 结构。

        一次 write 的完整单位是一个条目：
          - raw_content：事件原文（ai_event.raw_content）
          - memories：该原文下提炼出的全部记忆点（ai_memory 全部兄弟节点，
            含本次已命中的与未命中的；每项带 memory_id/content/type=0）
          - experiences：由该事件沉淀的 type=1 经验（ai_experience.source_event_id）
        返回: {event_id: {event_id, timestamp, raw_content, memories, experiences}}
        """
        ids = [int(x) for x in (event_ids or [])]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        entries: Dict[int, Dict[str, Any]] = {}
        with self._new_conn() as conn:
            try:
                ev_rows = conn.execute(
                    f"SELECT event_id, timestamp, raw_content, task_id FROM ai_event "
                    f"WHERE space_id = ? AND event_id IN ({marks})",
                    (self.space_id, *ids),
                ).fetchall()
            except sqlite3.DatabaseError:
                ev_rows = conn.execute(
                    f"SELECT event_id, timestamp, raw_content FROM ai_event "
                    f"WHERE space_id = ? AND event_id IN ({marks})",
                    (self.space_id, *ids),
                ).fetchall()
            for r in ev_rows:
                eid = int(r["event_id"])
                entries[eid] = {
                    "event_id": eid,
                    "timestamp": float(r["timestamp"]),
                    "raw_content": r["raw_content"],
                    "task_id": (int(r["task_id"]) if r["task_id"] is not None else None)
                    if "task_id" in r.keys() else None,
                    "memories": [],
                    "experiences": [],
                    "attachments": [],
                }
            if not entries:
                return {}
            mem_rows = conn.execute(
                f"SELECT memory_id, event_id, memory_content, memory_type "
                f"FROM ai_memory WHERE space_id = ? AND event_id IN ({marks}) "
                f"ORDER BY memory_id ASC",
                (self.space_id, *ids),
            ).fetchall()
            for r in mem_rows:
                eid = int(r["event_id"])
                if eid in entries:
                    entries[eid]["memories"].append({
                        "memory_id": int(r["memory_id"]),
                        "content": r["memory_content"],
                        "type": int(r["memory_type"]),
                    })
            exp_rows = conn.execute(
                f"SELECT exp_id, source_event_id, exp_content FROM ai_experience "
                f"WHERE space_id = ? AND source_event_id IN ({marks}) ORDER BY exp_id ASC",
                (GLOBAL_EXPERIENCE_SCOPE, *ids),
            ).fetchall()
            for r in exp_rows:
                eid = int(r["source_event_id"])
                if eid in entries:
                    entries[eid]["experiences"].append({
                        "exp_id": int(r["exp_id"]),
                        "content": r["exp_content"],
                        "type": MEMORY_TYPE_EXPERIENCE,
                    })
            # 附件元信息（不含正文/摘要/二进制；召回只给引用，模型按需调用
            # read_memory_attachment(attachment_id, mode) 单独提取文本或上传文件）
            try:
                att_rows = conn.execute(
                    f"SELECT attachment_id, event_id, kind, name, mime, storage_mime, "
                    f"size_bytes, raw_size_bytes, width, height, preview_width, "
                    f"preview_height, compressed, doc_id, source_url "
                    f"FROM ai_attachment WHERE space_id = ? AND event_id IN ({marks}) "
                    f"ORDER BY attachment_id ASC",
                    (self.space_id, *ids),
                ).fetchall()
            except sqlite3.DatabaseError:
                att_rows = []
            for r in att_rows:
                eid = int(r["event_id"])
                if eid not in entries:
                    continue
                entries[eid]["attachments"].append({
                    "attachment_id": int(r["attachment_id"]),
                    "kind": r["kind"],
                    "name": r["name"],
                    "mime": r["mime"],
                    "storage_mime": r["storage_mime"],
                    "size_bytes": int(r["size_bytes"] or 0),
                    "raw_size_bytes": int(r["raw_size_bytes"] or 0),
                    "width": r["width"],
                    "height": r["height"],
                    "preview_width": r["preview_width"],
                    "preview_height": r["preview_height"],
                    "compressed": int(r["compressed"] or 0),
                    "doc_id": r["doc_id"],
                    "source_url": r["source_url"],
                    "has_content": bool(r["doc_id"]) and not int(r["compressed"] or 0),
                    "has_text": bool(r["doc_id"]) and str(r["kind"] or "") != "image",
                })
        return entries

    # ⭐ 从 ai_experience 表读
    def _get_experience_memories(self) -> List[Dict[str, Any]]:
        """内部便捷入口：取当前空间全部经验（供 recall 全量入集使用）。"""
        return self.get_experiences()

    # ========================================================
    # 读取：经验记忆（独立表，不经过向量召回）
    # ========================================================
    def get_experiences(
        self,
        exp_ids: Optional[List[int]] = None,
        source_event_id: Optional[int] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        order_desc: bool = False,
    ) -> List[Dict[str, Any]]:
        """独立读取 ai_experience 表（不经过向量召回）。

        与 recall() 的区别：本接口只读经验表、不做向量检索、不参与 token 预算裁剪，
        适合直接枚举 / 分页 / 按来源事件查看全局经验。

        注意：经验记忆是**跨会话共享**的（固定 GLOBAL_EXPERIENCE_SCOPE），
        任意 space 调用本接口看到的都是同一批全局经验；普通记忆才按 space 隔离。

        【核心参数 —— 日常调用基本不用传，取全部即可】
            无必填参数；直接 get_experiences() 返回全部全局经验。

        【高级可选 —— 过滤与分页】
            exp_ids : List[int] | None  按经验 ID 精确过滤；传空列表直接返回 []
            source_event_id : int | None  按来源 Event ID 过滤
            limit : int | None  最大返回条数，None 表示不限
            offset : int  跳过前 N 条（默认 0）
            order_desc : bool  True 按时间倒序，默认升序

        返回: List[Dict]，字段：
            exp_id / memory_id（兼容别名）、exp_content / memory_content（兼容别名）、
            source_event_id / event_id（兼容别名）、timestamp、token_count、
            memory_type、event_raw（恒为 None）
        """
        offset = max(0, int(offset))
        clauses = ["space_id = ?"]
        params: List[Any] = [GLOBAL_EXPERIENCE_SCOPE]

        if exp_ids is not None:
            ids = [int(x) for x in exp_ids]
            if not ids:
                return []
            clauses.append(f"exp_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        if source_event_id is not None:
            clauses.append("source_event_id = ?")
            params.append(int(source_event_id))

        # 排序列固定，不接受外部输入，避免 SQL 注入
        order = "timestamp DESC, exp_id DESC" if order_desc else "timestamp ASC, exp_id ASC"
        sql = (
            "SELECT exp_id, source_event_id, timestamp, exp_content, token_count "
            "FROM ai_experience WHERE " + " AND ".join(clauses) + f" ORDER BY {order}"
        )
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([max(0, int(limit)), offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)

        with self._new_conn() as conn:
            rows = conn.execute(sql, params).fetchall()

        return [{
            "exp_id": int(r["exp_id"]),
            "memory_id": int(r["exp_id"]),  # 兼容 recall 中经验项的字段命名
            "exp_content": r["exp_content"],
            "memory_content": r["exp_content"],
            "source_event_id": (
                int(r["source_event_id"]) if r["source_event_id"] is not None else None
            ),
            "event_id": int(r["source_event_id"]) if r["source_event_id"] is not None else None,
            "timestamp": float(r["timestamp"]),
            "token_count": int(r["token_count"]),
            "memory_type": MEMORY_TYPE_EXPERIENCE,
            "event_raw": None,  # 经验不再关联 Event 原文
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

    def _filter_by_max_event(self, max_event_id: int,
                             include_event_ids: Optional[List[int]] = None) -> List[int]:
        """取 event_id <= max_event_id 的普通记忆 ID（本轮召回水位之外的写入被屏蔽）。

        include_event_ids：显式豁免水位的事件 ID（本轮被采纳的用户中途指导事件），
        即使 event_id > 水位也参与本轮召回（实时插入、就近可见）。
        """
        extra_ids = sorted({int(x) for x in (include_event_ids or []) if x is not None})
        with self._new_conn() as conn:
            if extra_ids:
                marks = ",".join("?" * len(extra_ids))
                rows = conn.execute(
                    "SELECT memory_id FROM ai_memory "
                    "WHERE space_id = ? AND memory_type = 0 "
                    f"AND (event_id <= ? OR event_id IN ({marks}))",
                    (self.space_id, int(max_event_id), *extra_ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT memory_id FROM ai_memory "
                    "WHERE space_id = ? AND memory_type = 0 AND event_id <= ?",
                    (self.space_id, int(max_event_id)),
                ).fetchall()
        return [int(r["memory_id"]) for r in rows]

    def get_recall_watermark(self) -> Dict[str, int]:
        """抓取当前写入水位：本空间现有最大 event_id（无事件时为 0）。

        调用方在请求开始时抓一次并传给 recall(before_event_id=...)，使本轮新写入的
        事件（用户输入、规划、节点输出）不会在本轮被自身召回成"历史记忆"。
        """
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(event_id), 0) AS m FROM ai_event WHERE space_id = ?",
                (self.space_id,),
            ).fetchone()
        return {"max_event_id": int(row["m"])}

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

        fetch_k = top_k if not candidate_ids else max(top_k * 5, len(candidate_ids))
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
        results: Dict[Tuple[str, int], Dict[str, Any]],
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

        evicted: List[Tuple[str, int]] = []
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
        query_text: Optional[Union[str, List[str]]] = None,
        timestamp_target: Optional[float] = None,
        time_level: Optional[str] = None,
        top_k: int = DEFAULT_TOP_K,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        max_tokens: Optional[int] = DEFAULT_MAX_TOKENS,
        exp_evict_after_normal: Optional[int] = DEFAULT_EXP_EVICT_AFTER_NORMAL,
        score_threshold: Optional[float] = DEFAULT_SCORE_THRESHOLD,
        relative_threshold: Optional[float] = DEFAULT_RELATIVE_THRESHOLD,
        include_recent: Optional[bool] = None,
        recent_n: Optional[int] = None,
        recent_max_tokens: Optional[int] = None,
        recent_max_size: Optional[int] = None,
        before_event_id: Optional[int] = None,
        include_event_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """从记忆库中召回与查询相关的记忆。

        【核心参数 —— 日常只用这些】
            query_text : str | List[str]
                查询词/句，[核心入口]。传字符串或数组；数组每项独立编码、
                独立执行"靶心+辐射"检索，结果按记忆 ID 并集合并去重。
            top_k : int
                每轮靶心数量基数（默认 10），第 n 轮实际取 top_k×(n+1) 条。
            max_tokens : int | None
                返回结果的 token 预算（默认 20000），超出时按时间淘汰最旧的。

        【高级可选 —— 特殊场景才调，默认值通常够用】
            max_rounds : int          多轮扩散轮数（默认 3）。
            time_level + timestamp_target :
                时间窗过滤，两个都要传才生效。hour/day/year = ±2h/±24h/±30d。
                注意：经验项不受时间窗限制，始终全量入集。
            score_threshold : float   L2 距离绝对上界（默认 1.0）。
            relative_threshold : float  相对最高命中距离的比例上界（默认关闭）。
            exp_evict_after_normal :
                超预算时经验的淘汰策略。None=优先淘汰普通记忆、保护经验；
                0=经验与普通记忆一起按时间淘汰；N=每淘汰 N 条普通记忆才动 1 条经验。
            query_vector : np.ndarray  【外部编码支持，锦上添花】
                直接传已编码好的向量，跳过"文本→向量"步骤。与 query_text
                并列参与检索，可同时传。与 write 里的 embedding 同理：仅在
                调用方已持有同维度向量时才用，正常传 query_text 即可。

        【就近无条件召回 —— 开关由配置 agent.memory.recent.* 控制】
            include_recent : bool | None
                是否无条件并入最近记忆。None=读配置(默认 False，不改变现有行为)；
                True/False=显式覆盖。打开后在映射召回之外额外取最近记忆。
            recent_n : int | None    就近条数上限（None 读配置，默认 10）。
            recent_max_tokens : int | None
                就近 token 上限（None 读配置，默认 1500）。条数与 token 双上限
                谁先触发谁停；经验不进就近通道；与映射结果按复合键去重合并，
                重叠时映射标记优先，hit_kind="recent"。
            recent_max_size : int | None
                就近项"原文"的字符上限（None 读配置，默认 8000）。就近项现在带
                event_raw 原文用于注入正式上下文；此参数按原文字符数封顶，
                防止单条超长消息把上下文撑爆。与条数/token 上限谁先触发谁停。

        【本轮隔离 —— 避免把"当前输入"当成历史记忆】
            before_event_id : int | None
                只允许 event_id <= 该值的普通记忆（向量/辐射/就近均受限）。
                由调用方在请求开始时用 get_recall_watermark() 抓水位后传入，
                使本轮新写入的事件（用户输入、规划、节点输出）不被本轮自身召回。
                经验(type=1)不参与此过滤（全局跨任务、含本轮失败教训供重试复用）。
            include_event_ids : list[int] | None
                水位豁免事件 ID（例如本轮被采纳的用户中途指导事件）：
                这些事件即使晚于水位，也参与本轮向量/辐射/就近召回（实时插入、就近可见）。

        返回: List[Dict]，按 timestamp 升序。每条含 memory_id/event_id/
              timestamp/memory_content/memory_type 及 hit_kind：
              bullseye=向量直接命中(带 event_raw 原文与 score)、
              radiation=命中项的时间邻居(不带原文)、
              experience=经验项(全量入集、无原文)、
              recent=就近无条件召回项(带 event_raw 原文，供注入正式上下文)。
              若引擎实际降级为 hash 编码，末尾追加一条 is_warning=True 的提醒。
        """
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        self._touch_encoder_activity()

        # ---- 就近召回开关：None 读配置，显式传值覆盖 ----
        cfg_include, cfg_n, cfg_max_tok, cfg_max_size = _read_recent_config()
        want_recent = cfg_include if include_recent is None else bool(include_recent)
        n_recent = cfg_n if recent_n is None else max(1, int(recent_n))
        max_recent_tok = cfg_max_tok if recent_max_tokens is None else max(1, int(recent_max_tokens))
        max_recent_size = cfg_max_size if recent_max_size is None else max(1, int(recent_max_size))

        # ---- 归一化查询列表：每个词/句独立编码成一个查询向量 ----
        # query_text 兼容 str 与 List[str]，query_vector 作为一项并列参与。
        queries: List[np.ndarray] = []
        if query_vector is not None:
            queries.append(_as_unit(query_vector, self.dim))

        if query_text is not None:
            if isinstance(query_text, str):
                texts = [query_text]
            else:
                texts = [str(t) for t in query_text if t is not None and str(t).strip()]
            for t in texts:
                t = str(t)
                if not t.strip():
                    continue
                queries.append(_as_unit(self._encode(t), self.dim))

        with self._lock:
            # 复合键 ("exp", exp_id) / ("mem", memory_id)：
            # ai_experience 与 ai_memory 各自 AUTOINCREMENT，纯整数键必然撞号，
            # 经验先入集会把同号的普通记忆整条吃掉，造成漏召回。
            results: Dict[Tuple[str, int], Dict[str, Any]] = {}

            # 经验全量入集（不参与向量检索）
            for exp in self._get_experience_memories():
                exp = dict(exp)
                exp["hit_kind"] = "experience"
                results[("exp", exp["memory_id"])] = exp

            def merge_recent_into(target: Dict[Tuple[str, int], Dict[str, Any]]) -> None:
                """就近项并入结果集；同一 key 已被映射命中时保留映射标记。"""
                if not want_recent:
                    return
                for item in self._collect_recent(
                    n_recent, max_recent_tok, max_recent_size,
                    before_event_id=before_event_id,
                    include_event_ids=include_event_ids,
                ):
                    key = ("mem", item["memory_id"])
                    if key in target:
                        continue  # 映射标记优先（bullseye/radiation/experience）
                    target[key] = item

            candidate_ids: Optional[List[int]] = None
            if time_level is not None and timestamp_target is not None:
                window = _compute_time_window(float(timestamp_target), time_level)
                if window is not None:
                    candidate_ids = self._filter_by_time_window(*window)
                    if not candidate_ids:
                        merge_recent_into(results)
                        self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
                        return self._with_encoder_warning(self._finalize(results))

            # 本轮隔离：只保留水位（请求开始前）已存在的事件下的记忆，
            # 向量靶心、辐射邻居、就近通道统一受限。
            if before_event_id is not None:
                bounded = self._filter_by_max_event(int(before_event_id), include_event_ids)
                if candidate_ids is None:
                    candidate_ids = bounded
                else:
                    bounded_set = set(bounded)
                    candidate_ids = [x for x in candidate_ids if x in bounded_set]
                if not candidate_ids:
                    merge_recent_into(results)
                    self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
                    return self._with_encoder_warning(self._finalize(results))

            if not queries:
                merge_recent_into(results)
                self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
                return self._with_encoder_warning(self._finalize(results))

            # 每个查询向量独立走多轮靶心 + 辐射，命中并入同一结果集（按复合键去重）
            for qv in queries:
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
                        key = ("mem", mid)
                        existing = results.get(key)
                        if existing is not None:
                            # 先被辐射命中、后成为靶心时，补回 Event 原文
                            if existing["hit_kind"] == "radiation":
                                item = self._load_memory_with_event(mid)
                                if item is not None:
                                    item["hit_kind"] = "bullseye"
                                    item["score"] = float(score)
                                    results[key] = item
                            elif existing["hit_kind"] == "bullseye":
                                if float(score) < float(existing.get("score", float("inf"))):
                                    existing["score"] = float(score)
                            continue
                        item = self._load_memory_with_event(mid)
                        if item is None:
                            continue
                        item["hit_kind"] = "bullseye"
                        item["score"]    = float(score)
                        results[key] = item
                        new_bullseye += 1

                    rad_cand_set = set(candidate_ids) if candidate_ids is not None else None
                    for mid, _ in hits:
                        ts = self._load_memory_timestamp(mid)
                        if ts is None:
                            continue
                        for nid in self._time_neighbors(ts, rad_before, rad_after):
                            key = ("mem", nid)
                            if key in results:
                                continue
                            if rad_cand_set is not None and nid not in rad_cand_set:
                                continue
                            item = self._load_memory_only(nid)
                            if item is None:
                                continue
                            item["hit_kind"] = "radiation"
                            results[key] = item

                    if new_bullseye == 0 and round_idx > 0:
                        break

            merge_recent_into(results)
            self._apply_token_budget(results, max_tokens, exp_evict_after_normal)
            return self._with_encoder_warning(self._finalize(results))

    def _collect_recent(self, recent_n: int, recent_max_tokens: int,
                        recent_max_size: int,
                        before_event_id: Optional[int] = None,
                        include_event_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        """就近无条件召回：从最新往前取连续的普通记忆，JOIN Event 原文用于注入正式上下文。

        上限（保证就近序列连续、无断档）：
          - 条数 recent_n：取满即停；
          - 累计 token recent_max_tokens、累计字符数 recent_max_size：预算用尽
            即停止遍历，取到的始终是从最新往旧的**连续一段**。

        单条超长处理（不断档）：
          某条原文放不进剩余 size/token 预算时，**不跳过该条**，改用该条提炼
          后的记忆点 memory_content 作为注入内容（更短、仍保留该条语义与位置）；
          连记忆点也放不下时才 break。因此绝不会在时间序列中间挖洞——就近
          上下文断档会让 LLM 看到不连贯的历史，记忆反而混乱。
          （超长生成本身另用文件载体规避，属另一件事。）

        返回项 hit_kind="recent"；event_raw 为**实际注入内容**（正常=事件原文，
        超长/预算吃紧=该条记忆点），inject_kind 标记 "raw" / "memory_point"。
        经验表不进此通道。须在 recall 的 self._lock 内调用。
        """
        with self._new_conn() as conn:
            sql = (
                "SELECT m.memory_id, m.event_id, m.timestamp, m.memory_content, "
                "       e.raw_content AS event_raw "
                "FROM ai_memory m LEFT JOIN ai_event e ON m.event_id = e.event_id "
                "WHERE m.space_id = ? AND m.memory_type = ?"
            )
            params: List[Any] = [self.space_id, MEMORY_TYPE_NORMAL]
            if before_event_id is not None:
                extra_ids = sorted({int(x) for x in (include_event_ids or []) if x is not None})
                if extra_ids:
                    marks = ",".join("?" * len(extra_ids))
                    sql += f" AND (m.event_id <= ? OR m.event_id IN ({marks}))"
                    params.append(int(before_event_id))
                    params.extend(extra_ids)
                else:
                    sql += " AND m.event_id <= ?"
                    params.append(int(before_event_id))
            sql += " ORDER BY m.timestamp DESC"
            rows = conn.execute(sql, params).fetchall()

        picked: List[Dict[str, Any]] = []
        acc_tok = 0
        acc_size = 0
        for r in rows:
            if len(picked) >= recent_n:
                break
            content = str(r["memory_content"])
            # 注入侧默认用原文；原文缺失（事件已被清理）时记忆点兜底
            raw = r["event_raw"] if r["event_raw"] is not None else content
            inject = str(raw)
            inject_kind = "raw" if r["event_raw"] is not None else "memory_point"
            size = len(inject)
            tok = _estimate_tokens(inject)
            if acc_tok + tok > recent_max_tokens or acc_size + size > recent_max_size:
                # 原文放不下 → 用该条记忆点替换，绝不跳过（避免就近序列断档）
                inject = content
                inject_kind = "memory_point"
                size = len(inject)
                tok = _estimate_tokens(inject)
                if acc_tok + tok > recent_max_tokens or acc_size + size > recent_max_size:
                    break  # 连记忆点都放不下：从最新往旧停，序列仍是连续前缀
            picked.append({
                "memory_id": int(r["memory_id"]),
                "event_id": int(r["event_id"]),
                "timestamp": float(r["timestamp"]),
                "memory_content": content,
                "memory_type": MEMORY_TYPE_NORMAL,
                "event_raw": inject,
                "inject_kind": inject_kind,
                "hit_kind": "recent",
            })
            acc_tok += tok
            acc_size += size
        return picked

    def get_recent_memory_context(self, max_chars: int = 800,
                                  before_event_id: Optional[int] = None,
                                  include_event_ids: Optional[List[int]] = None) -> str:
        """召回侧短就近上下文：取本空间最近普通记忆的"记忆点"拼串，按字符封顶。

        与 _collect_recent 的区别（两条独立通道）：
          - 本方法取 memory_content（提炼后的记忆点），喂给 LLM 辅助判断"该回忆什么"，
            短而聚焦、成本低；
          - _collect_recent 取 event_raw（事件原文），用于召回后注入正式上下文，保真。
        经验表不进此通道。倒序取、反向拼接，保持时序。
        before_event_id：只取该水位及之前事件的记忆点（本轮新写入不参与）。
        include_event_ids：水位豁免事件 ID（本轮用户中途指导事件，实时可见）。
        """
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        self._touch_encoder_activity()
        limit = max(1, int(max_chars or 0))
        with self._new_conn() as conn:
            sql = (
                "SELECT memory_content FROM ai_memory "
                "WHERE space_id = ? AND memory_type = ?"
            )
            params: List[Any] = [self.space_id, MEMORY_TYPE_NORMAL]
            if before_event_id is not None:
                extra_ids = sorted({int(x) for x in (include_event_ids or []) if x is not None})
                if extra_ids:
                    marks = ",".join("?" * len(extra_ids))
                    sql += f" AND (event_id <= ? OR event_id IN ({marks}))"
                    params.append(int(before_event_id))
                    params.extend(extra_ids)
                else:
                    sql += " AND event_id <= ?"
                    params.append(int(before_event_id))
            sql += " ORDER BY timestamp DESC"
            rows = conn.execute(sql, params).fetchall()
        parts: List[str] = []
        used = 0
        for r in rows:
            seg = str(r["memory_content"] or "").strip()
            if not seg:
                continue
            if used + len(seg) > limit:
                break
            parts.append(seg)
            used += len(seg)
        return "\n".join(reversed(parts))

    def _with_encoder_warning(self, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """bge-m3 实际降级为 hash-encoder 时，在召回结果末尾追加一条明确提醒。"""
        if not self._degrade_warning or not self._encoder_degraded:
            return results
        notice = {
            "hit_kind": "encoder_warning",
            "is_warning": True,
            "memory_id": None,
            "event_id": None,
            "timestamp": time.time(),
            "memory_content": (
                "【召回降级提醒】bge-m3 真实模型加载失败，当前使用 hash-encoder；"
                "词/句仅做精确哈希映射，语义相似度召回不可用。"
                f"请安装 sentence-transformers/torch 并在 {MODEL_CACHE_DIR} 备好模型缓存后重启。"
            ),
            "memory_type": -1,
            "event_raw": None,
            "score": None,
        }
        return results + [notice]

    @staticmethod
    def _finalize(results: Dict[Tuple[str, int], Dict[str, Any]]) -> List[Dict[str, Any]]:
        return sorted(results.values(), key=lambda x: x["timestamp"])

    # ========================================================
    # 删除 / 淘汰
    # ========================================================
    def delete_by_llm(
        self,
        memory_ids: Optional[List[int]] = None,
        event_ids: Optional[List[int]] = None,
    ) -> int:
        """物理删除普通记忆和/或 Event（不可恢复）。

        【核心参数 —— 至少传一个，可同时传】
            memory_ids : List[int] | None  要删除的普通记忆 ID 列表。
            event_ids : List[int] | None  要删除的 Event ID 列表，会连带删掉
                其下所有普通记忆；经验记忆不删，仅把 source_event_id 置 NULL。

        【行为说明】
            删完后若某 Event 下已无任何普通记忆，该 Event 会被自动清理。
            有实际删除时自动重建向量索引。

        返回: 实际删除的普通记忆条数（int，不含经验项）。
        """
        removed = 0
        doc_ids: List[str] = []
        mem_ids = list({int(x) for x in (memory_ids or [])})
        evt_ids = list({int(x) for x in (event_ids or [])})

        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    has_att = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_attachment'"
                    ).fetchone() is not None
                    if evt_ids:
                        ph = ",".join("?" * len(evt_ids))
                        cur = conn.execute(
                            f"DELETE FROM ai_memory WHERE space_id = ? AND event_id IN ({ph})",
                            [self.space_id] + evt_ids,
                        )
                        removed += int(cur.rowcount or 0)
                        # 必须在删除 ai_event 前收集句柄（ON DELETE CASCADE 会先清掉附件行）
                        if has_att:
                            doc_ids.extend(self._collect_attachment_doc_ids(conn, evt_ids))
                        # ai_experience 的 source_event_id 由外键 ON DELETE SET NULL 自动处理
                        conn.execute(
                            f"DELETE FROM ai_event WHERE space_id = ? AND event_id IN ({ph})",
                            [self.space_id] + evt_ids,
                        )
                        if has_att:
                            conn.execute(
                                f"DELETE FROM ai_attachment WHERE event_id IN ({ph})",
                                evt_ids,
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
                        orphan_events: List[int] = []
                        for eid in affected:
                            row = conn.execute(
                                "SELECT COUNT(*) AS c FROM ai_memory "
                                "WHERE space_id = ? AND event_id = ?",
                                (self.space_id, eid),
                            ).fetchone()
                            if int(row["c"]) == 0:
                                orphan_events.append(eid)
                                if has_att:
                                    doc_ids.extend(self._collect_attachment_doc_ids(conn, [eid]))
                                conn.execute(
                                    "DELETE FROM ai_event WHERE space_id = ? AND event_id = ?",
                                    (self.space_id, eid),
                                )
                        if has_att and orphan_events:
                            ph2 = ",".join("?" * len(orphan_events))
                            conn.execute(
                                f"DELETE FROM ai_attachment WHERE event_id IN ({ph2})",
                                orphan_events,
                            )
            if doc_ids:
                self._purge_docstore_ids(doc_ids)
            if removed:
                self._rebuild_index_internal()
        return removed

    def _collect_attachment_doc_ids(
        self, conn: sqlite3.Connection, event_ids: List[int]
    ) -> List[str]:
        """删除事件前收集关联句柄，供 docstore 同步清理。"""
        if not event_ids:
            return []
        ph = ",".join("?" * len(event_ids))
        try:
            rows = conn.execute(
                f"SELECT doc_id FROM ai_attachment "
                f"WHERE space_id = ? AND event_id IN ({ph}) AND doc_id IS NOT NULL",
                [self.space_id] + [int(e) for e in event_ids],
            ).fetchall()
            return [str(r["doc_id"]) for r in rows if r["doc_id"]]
        except sqlite3.DatabaseError:
            return []

    def _purge_docstore_ids(self, doc_ids: List[str]) -> int:
        """按句柄清理独立文档容器；失败只告警，不影响记忆表已提交的删除。"""
        if not doc_ids:
            return 0
        try:
            return self._docstore(self.db_path).purge_by_ids(doc_ids, self.space_id)
        except Exception as e:
            print(f"[docstore] purge failed: {e}")
            return 0

    def delete_memories(self, memory_ids: List[int]) -> int:
        return self.delete_by_llm(memory_ids=memory_ids)

    def delete_events(self, event_ids: List[int]) -> int:
        return self.delete_by_llm(event_ids=event_ids)

    # ========================================================
    # 可视化编辑：修改正文并重建向量（篡改语义）
    # ========================================================
    def update_memory_content(self, memory_id: int, new_content: str) -> bool:
        """修改普通记忆正文，重新编码向量并重建本 space 索引。

        仅允许修改本 space、memory_type=0 的普通记忆。返回是否命中并更新。
        编码走既有 _encode（首次会懒加载 encoder），向量用 _as_unit 归一化后落库，
        最后统一 _rebuild_index_internal 保证召回与展示一致。
        """
        if new_content is None or not str(new_content).strip():
            raise ValueError("memory content must not be empty")
        mid = int(memory_id)
        with self._lock:
            with self._new_conn() as conn:
                row = conn.execute(
                    "SELECT memory_id FROM ai_memory "
                    "WHERE memory_id = ? AND space_id = ? AND memory_type = 0",
                    (mid, self.space_id),
                ).fetchone()
                if not row:
                    return False
                vec = self._encode(str(new_content))
                emb_blob = _pack_vector(_as_unit(vec, self.dim))
                with conn:
                    conn.execute(
                        "UPDATE ai_memory SET memory_content = ?, embedding = ? "
                        "WHERE memory_id = ? AND space_id = ?",
                        (str(new_content), emb_blob, mid, self.space_id),
                    )
            self._rebuild_index_internal()
            return True

    def update_event_content(self, event_id: int, new_content: str) -> bool:
        """修改事件原文（raw_content）。事件正文参与召回展示，改后需调用方
        决定是否同步重建索引（原文改变不直接改向量，故不自动重建）。"""
        if new_content is None or not str(new_content):
            raise ValueError("event raw_content must not be empty")
        eid = int(event_id)
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "UPDATE ai_event SET raw_content = ? "
                        "WHERE event_id = ? AND space_id = ?",
                        (str(new_content), eid, self.space_id),
                    )
                    return int(cur.rowcount or 0) > 0

    def update_experience_content(self, exp_id: int, new_content: str) -> bool:
        """修改全局经验正文（经验跨会话共享，不按 space 过滤）。"""
        if new_content is None or not str(new_content).strip():
            raise ValueError("experience content must not be empty")
        eid = int(exp_id)
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "UPDATE ai_experience SET exp_content = ? WHERE exp_id = ?",
                        (str(new_content), eid),
                    )
                    return int(cur.rowcount or 0) > 0

    # ⭐ 新增：删除经验记忆
    def delete_experiences(self, exp_ids: List[int]) -> int:
        ids = list({int(x) for x in (exp_ids or [])})
        if not ids:
            return 0
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    ph = ",".join("?" * len(ids))
                    # 经验全局共享：删除不按当前 space 过滤，exp_id 全局唯一
                    cur = conn.execute(
                        f"DELETE FROM ai_experience WHERE exp_id IN ({ph})",
                        ids,
                    )
                    return int(cur.rowcount or 0)

    # ========================================================
    # 非文本记忆附件：写入 / 查询 / 两级容量淘汰
    # ========================================================
    def sync_attachment_size(self, doc_id: str, size_bytes: int) -> int:
        """docstore 原件被重写后同步记忆附件句柄的容量统计（按 doc_id 匹配）。"""
        did = str(doc_id or "").strip().lower()
        if not did or size_bytes is None:
            return 0
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "UPDATE ai_attachment SET size_bytes = ?, raw_size_bytes = MAX(raw_size_bytes, ?) "
                        "WHERE space_id = ? AND doc_id = ?",
                        (int(size_bytes), int(size_bytes), self.space_id, did),
                    )
                    return int(cur.rowcount or 0)

    def get_attachment_refs(self, attachment_ids: List[Any]) -> List[Dict[str, Any]]:
        """仅返回附件引用元信息（不含二进制/正文），供中途正式消息携带 [attachment_id]。"""
        ids: List[int] = []
        for x in attachment_ids or []:
            try:
                v = int(x)
                if v > 0 and v not in ids:
                    ids.append(v)
            except (TypeError, ValueError):
                continue
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self._new_conn() as conn:
            rows = conn.execute(
                f"SELECT attachment_id, kind, name, mime, storage_mime, size_bytes, compressed, "
                f"doc_id, source_url "
                f"FROM ai_attachment WHERE space_id = ? AND attachment_id IN ({marks}) "
                f"ORDER BY attachment_id ASC",
                (self.space_id, *ids),
            ).fetchall()
        return [{
            "attachment_id": int(r["attachment_id"]),
            "kind": r["kind"],
            "name": r["name"],
            "mime": r["mime"],
            "storage_mime": r["storage_mime"],
            "size_bytes": int(r["size_bytes"] or 0),
            "compressed": bool(r["compressed"]),
            "doc_id": r["doc_id"],
            "source_url": r["source_url"],
            "has_content": bool(r["doc_id"]) and not int(r["compressed"] or 0),
            "has_text": bool(r["doc_id"]) and str(r["kind"] or "") != "image",
        } for r in rows]

    def bind_attachments_to_event(self, event_id: int, attachment_ids: List[Any]) -> int:
        """把已先行落库的附件绑定到落定事件（L1/L2 淘汰与召回随事件生效）。"""
        ids: List[int] = []
        for x in attachment_ids or []:
            try:
                v = int(x)
                if v > 0 and v not in ids:
                    ids.append(v)
            except (TypeError, ValueError):
                continue
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        f"UPDATE ai_attachment SET event_id = ? "
                        f"WHERE space_id = ? AND attachment_id IN ({marks}) AND event_id IS NULL",
                        (int(event_id), self.space_id, *ids),
                    )
                    return int(cur.rowcount or 0)

    def add_attachments(
        self,
        event_id: Optional[int],
        attachments: List[Dict[str, Any]],
        timestamp: Optional[float] = None,
    ) -> List[int]:
        """把若干附件句柄挂到指定事件下，返回新附件 ID 列表。

        event_id 可为 None（附件先落 docstore、待事件落定时由 bind_attachments_to_event 绑定）。
        item 字段：kind(image|text|file)、name、mime、data(bytes)、text(str)、
        source_url(str)、raw_size(int)、doc_id(str，调用方已写入 docstore 的句柄)。
        原件字节与派生文本统一落入独立 docstore，本表只保存句柄与元信息。
        """
        if not attachments:
            return []
        now = timestamp if timestamp is not None else time.time()
        store = self._docstore(self.db_path)
        new_ids: List[int] = []
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    for item in attachments:
                        if not isinstance(item, dict):
                            continue
                        kind = str(item.get("kind") or "file").strip() or "file"
                        name = str(item.get("name") or "").strip()
                        mime = str(item.get("mime") or "").strip()
                        content = item.get("data")
                        text = item.get("text")
                        source_url = item.get("source_url")
                        if content is not None and not isinstance(content, (bytes, bytearray)):
                            content = None
                        if content is not None:
                            content = bytes(content)
                        text = str(text) if text is not None else None
                        source_url = str(source_url) if source_url else None
                        doc_id = str(item.get("doc_id") or "").strip() or None

                        width = height = None
                        if kind == "image" and content is not None:
                            width, height = self._read_image_size(content)

                        # 已有句柄：只登记元信息（校验 space 隔离）
                        if doc_id:
                            meta = store.get_meta(doc_id, self.space_id)
                            if meta is None:
                                continue
                            name = name or str(meta.get("name") or "")
                            mime = mime or str(meta.get("mime") or "")
                            size = int(meta.get("size_bytes") or 0)
                            raw_size = size
                        else:
                            raw = content
                            if raw is None and text:
                                raw = text.encode("utf-8")
                                if not name:
                                    name = "attachment.txt"
                                mime = mime or "text/plain"
                            elif raw is not None and not name:
                                ext = ".jpg" if kind == "image" else ".bin"
                                name = "attachment" + ext
                            if raw:
                                try:
                                    doc_id = store.put(
                                        raw, {"name": name, "mime": mime}, space_id=self.space_id
                                    )
                                except Exception as e:
                                    print(f"[docstore] put failed ({name}): {e}")
                                    continue
                                meta = store.get_meta(doc_id, self.space_id) or {}
                                size = int(meta.get("size_bytes") or len(raw))
                                raw_size = max(size, len(raw))
                            else:
                                size = len(source_url.encode("utf-8")) if source_url else 0
                                raw_size = size

                        if size <= 0 and not source_url:
                            continue
                        cur = conn.execute(
                            "INSERT INTO ai_attachment "
                            "(space_id, event_id, kind, name, mime, storage_mime, "
                            " created_at, size_bytes, raw_size_bytes, width, height, "
                            " compressed, doc_id, source_url) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
                            (
                                self.space_id,
                                int(event_id) if event_id is not None else None,
                                kind, name, mime,
                                mime or None, float(now),
                                int(size), int(raw_size),
                                width, height,
                                doc_id, source_url,
                            ),
                        )
                        new_ids.append(int(cur.lastrowid))
        return new_ids

    def attachment_usage(self) -> Dict[str, int]:
        """当前 space 附件数量与占用字节数（按存储后大小计）。"""
        with self._new_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(size_bytes), 0) AS s "
                "FROM ai_attachment WHERE space_id = ?",
                (self.space_id,),
            ).fetchone()
        return {"count": int(row["c"]), "bytes": int(row["s"])}

    def _compress_attachment(
        self, entry: Dict[str, Any], cfg: Dict[str, int]
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """压缩 docstore 中单个附件；返回 (新大小, 更新字段) 或 None。"""
        doc_id = entry.get("doc_id")
        if not doc_id:
            return None
        store = self._docstore(self.db_path)
        kind = str(entry.get("kind") or "")
        if kind == "image":
            data = store.get_raw(str(doc_id), self.space_id)
            if not data:
                return None
            try:
                import io
                from PIL import Image, ImageOps
            except Exception:
                return None
            try:
                img = Image.open(io.BytesIO(bytes(data)))
                img.load()
                img = ImageOps.exif_transpose(img)
                w, h = img.size
                changed = False
                max_edge = int(cfg["image_max_edge"])
                if max(w, h) > max_edge:
                    scale = max_edge / float(max(w, h))
                    img = img.resize(
                        (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                        Image.LANCZOS,
                    )
                    changed = True
                has_alpha = img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info
                )
                if has_alpha:
                    rgba = img.convert("RGBA")
                    out = Image.new("RGB", rgba.size, (255, 255, 255))
                    out.paste(rgba, mask=rgba.split()[-1])
                else:
                    out = img.convert("RGB")
                buf = io.BytesIO()
                out.save(
                    buf, format="JPEG",
                    quality=int(cfg["image_quality"]), optimize=True,
                )
                new_data = buf.getvalue()
                if not changed and len(new_data) >= len(data):
                    return None
                if not store.replace_with_fuzzy(
                    str(doc_id), self.space_id, new_data, mime="image/jpeg"
                ):
                    return None
                fields: Dict[str, Any] = {
                    # 模糊版的实际内容类型单独记录；mime 保留原件 MIME 不覆盖
                    "storage_mime": "image/jpeg",
                    "preview_width": int(out.width),
                    "preview_height": int(out.height),
                }
                if entry.get("width") is None or entry.get("height") is None:
                    fields["width"] = int(w)
                    fields["height"] = int(h)
                return len(new_data), fields
            except Exception:
                return None

        if kind == "text":
            text = store.get_text(str(doc_id), self.space_id)
            if not text:
                return None
            max_chars = int(cfg["text_max_chars"])
            old_size = int(entry.get("size_bytes") or 0)
            # 文本已够短且没有原件可释放：无可压缩收益
            if len(text) <= max_chars and old_size <= len(text.encode("utf-8")):
                return None
            if len(text) <= max_chars:
                new_text = text
            else:
                new_text = ""
                try:
                    from . import memory_llm  # type: ignore
                except Exception:
                    try:
                        import memory_llm  # type: ignore
                    except Exception:
                        memory_llm = None
                if memory_llm is not None:
                    try:
                        new_text = memory_llm.summarize_attachment_text(
                            str(entry.get("name") or ""), text, max_chars
                        ) or ""
                    except Exception:
                        new_text = ""
                new_text = new_text.strip()
                if not new_text or len(new_text) >= len(text):
                    new_text = _trim_attachment_text(text, max_chars)
                if len(new_text) > max_chars:
                    new_text = new_text[:max_chars]
            new_size = len(new_text.encode("utf-8"))
            if not new_text or new_size >= old_size:
                return None
            if not store.compress(str(doc_id), self.space_id, new_text):
                return None
            return new_size, {"storage_mime": None}
        return None

    def enforce_attachment_capacity(
        self,
        level1_bytes: Optional[int] = None,
        level2_bytes: Optional[int] = None,
        image_max_edge: Optional[int] = None,
        image_jpeg_quality: Optional[int] = None,
        text_max_chars: Optional[int] = None,
    ) -> Dict[str, int]:
        """附件两级容量淘汰决策（按当前 space 累计存储大小）。

        本方法负责决策并更新 ai_attachment 句柄；实际原件释放由 docstore 执行：
        - 二级：从最旧附件开始丢弃句柄并 purge 对应容器，直到 <= 二级阈值；
        - 一级：从最旧未压缩附件开始压缩（docstore.compress / replace_with_fuzzy）。
        """
        cfg = _attachment_config(
            level1_bytes=level1_bytes,
            level2_bytes=level2_bytes,
            image_max_edge=image_max_edge,
            image_quality=image_jpeg_quality,
            text_max_chars=text_max_chars,
        )
        l1 = int(cfg["level1_bytes"])
        l2 = int(cfg["level2_bytes"])

        with self._lock:
            with self._new_conn() as conn:
                rows = conn.execute(
                    "SELECT attachment_id, kind, name, mime, size_bytes, compressed, "
                    "doc_id, source_url, raw_size_bytes, width, height, "
                    "preview_width, preview_height, storage_mime "
                    "FROM ai_attachment WHERE space_id = ? "
                    "ORDER BY created_at ASC, attachment_id ASC",
                    (self.space_id,),
                ).fetchall()
            if not rows:
                return {"total_bytes": 0, "compressed": 0, "discarded": 0}

            entries = [dict(r) for r in rows]
            total = sum(int(e.get("size_bytes") or 0) for e in entries)
            discarded = 0
            compressed = 0
            if total <= l1:
                return {"total_bytes": total, "compressed": 0, "discarded": 0}

            # 二级：直接丢弃最旧附件 + 清理 docstore 容器
            if l2 > 0 and total > l2:
                dropping: List[int] = []
                drop_docs: List[str] = []
                for e in entries:
                    if total <= l2:
                        break
                    dropping.append(int(e["attachment_id"]))
                    if e.get("doc_id"):
                        drop_docs.append(str(e["doc_id"]))
                    total -= int(e.get("size_bytes") or 0)
                if dropping:
                    self._purge_docstore_ids(drop_docs)
                    with self._new_conn() as conn:
                        with conn:
                            ph = ",".join("?" * len(dropping))
                            conn.execute(
                                f"DELETE FROM ai_attachment WHERE space_id = ? "
                                f"AND attachment_id IN ({ph})",
                                [self.space_id] + dropping,
                            )
                    discarded = len(dropping)
                    drop_set = set(dropping)
                    entries = [e for e in entries if int(e["attachment_id"]) not in drop_set]

            # 一级：压缩最旧的未压缩附件
            if l1 > 0 and total > l1:
                for e in entries:
                    if total <= l1:
                        break
                    if int(e.get("compressed") or 0):
                        continue
                    # 仅存远程 URL 的图片没有本地字节可压缩，不纳入压缩（也不算模糊版）
                    if str(e.get("kind") or "") == "image" and not e.get("doc_id"):
                        continue
                    aid = int(e["attachment_id"])
                    result = self._compress_attachment(e, cfg)
                    old_size = int(e.get("size_bytes") or 0)
                    if result is None:
                        # 图片无法再压：标记已压缩避免后续每次写入重复解码尝试；
                        # 文本无收益则不标记（判断为 O(1)）
                        if str(e.get("kind") or "") == "image":
                            with self._new_conn() as conn:
                                with conn:
                                    conn.execute(
                                        "UPDATE ai_attachment SET compressed = 1 "
                                        "WHERE attachment_id = ? AND space_id = ?",
                                        (aid, self.space_id),
                                    )
                        continue
                    new_size, fields = result
                    sets = ["size_bytes = ?", "compressed = 1"]
                    params: List[Any] = [int(new_size)]
                    for key in (
                        "storage_mime", "preview_width", "preview_height",
                        "width", "height",
                    ):
                        if key in fields:
                            sets.append(f"{key} = ?")
                            params.append(fields[key])
                    params.extend([aid, self.space_id])
                    with self._new_conn() as conn:
                        with conn:
                            conn.execute(
                                f"UPDATE ai_attachment SET {', '.join(sets)} "
                                f"WHERE attachment_id = ? AND space_id = ?",
                                params,
                            )
                    total += int(new_size) - old_size
                    compressed += 1

            return {
                "total_bytes": max(0, total),
                "compressed": compressed,
                "discarded": discarded,
            }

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
                    (GLOBAL_EXPERIENCE_SCOPE,),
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
                        f"DELETE FROM ai_experience WHERE exp_id IN ({ph})",
                        victims,
                    )
            return int(cur.rowcount or 0)

    def list_memories(
        self,
        memory_type: Optional[int] = MEMORY_TYPE_NORMAL,
        limit: Optional[int] = None,
        offset: int = 0,
        order_desc: bool = False,
    ) -> List[Dict[str, Any]]:
        """只读枚举普通记忆（不向量检索、不参与预算），供管理接口适配层使用。

        memory_type=None 表示不按类型过滤；默认只列普通记忆（与旧 MemorySpace 对齐）。
        返回项字段与 recall 一致：memory_id/event_id/timestamp/memory_content/memory_type/event_raw。
        """
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        offset = max(0, int(offset))
        clauses = ["space_id = ?"]
        params: List[Any] = [self.space_id]
        if memory_type is not None:
            clauses.append("memory_type = ?")
            params.append(int(memory_type))
        order = "timestamp DESC, memory_id DESC" if order_desc else "timestamp ASC, memory_id ASC"
        sql = (
            "SELECT memory_id, event_id, timestamp, memory_content, memory_type "
            "FROM ai_memory WHERE " + " AND ".join(clauses) + f" ORDER BY {order}"
        )
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([max(0, int(limit)), offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)

        with self._lock:
            with self._new_conn() as conn:
                rows = conn.execute(sql, params).fetchall()
        return [{
            "memory_id": int(r["memory_id"]),
            "event_id": int(r["event_id"]),
            "timestamp": float(r["timestamp"]),
            "memory_content": r["memory_content"],
            "memory_type": int(r["memory_type"]),
            "event_raw": None,
        } for r in rows]

    # ========================================================
    # 会话消息（兼容旧 MemorySpace 协议）
    # ========================================================
    # 旧 MemorySpace 把对话消息流（role/content/summary/tool_calls/tool_call_id）
    # 与记忆管理接口混在一张表里；AI 后端拆成：
    #   - ai_message：真实会话消息（前端刷新历史、删除/清空消息、编排层 top_history）
    #   - ai_event / ai_memory / ai_experience：提炼后的记忆节点与经验
    # 这里提供旧接口所需的全部消息持久化/查询方法，不拿记忆点冒充对话消息。

    _MESSAGE_ORDER_EXPRS = {
        "created_at DESC",
        "created_at ASC",
        "updated_at DESC",
        "updated_at ASC",
        "length DESC",
        "length ASC",
        "access_count DESC",
        "access_count ASC",
        "last_access DESC",
        "last_access ASC",
    }

    @classmethod
    def _message_order_expr(cls, order_by: Optional[str]) -> str:
        if not order_by:
            return "created_at ASC"
        expr = " ".join(str(order_by).split())
        return expr if expr in cls._MESSAGE_ORDER_EXPRS else "created_at ASC"

    @staticmethod
    def _prepare_message(
        role: Any,
        content: Any = None,
        summary: Any = "",
        tool_calls: Any = None,
        tool_call_id: Any = None,
        created_at: Any = None,
        task_id: Any = None,
    ) -> Dict[str, Any]:
        role_str = str(role or "").strip()
        if not role_str:
            raise ValueError("role must not be empty")

        if tool_calls is not None:
            if not isinstance(tool_calls, list):
                raise ValueError("tool_calls must be a list")
            for item in tool_calls:
                if not isinstance(item, dict):
                    raise ValueError("Each tool_call item must be a dict")

        if role_str == "tool":
            if not tool_call_id:
                raise ValueError("tool role requires tool_call_id")
            if content is not None and str(content).strip() == "":
                content = None
        else:
            if role_str == "assistant" and tool_calls:
                if content is not None and str(content).strip() == "":
                    content = None
            else:
                if content is None or str(content).strip() == "":
                    raise ValueError(f"content must not be empty for role {role_str}")

        content_val = None if content is None else str(content)
        summary_val = str(summary).strip() if summary else ""
        if created_at is None or str(created_at).strip() == "":
            ts = datetime.now(timezone.utc).isoformat()
        else:
            ts = str(created_at)

        return {
            "message_id": uuid.uuid4().hex,
            "role": role_str,
            "content": content_val,
            "summary": summary_val,
            "tool_calls": json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
            "tool_call_id": str(tool_call_id) if tool_call_id is not None else None,
            "created_at": ts,
            "updated_at": ts,
            "length": len(content_val) if content_val is not None else 0,
            "task_id": (
                int(task_id)
                if task_id is not None and str(task_id).strip() != ""
                else None
            ),
        }

    @staticmethod
    def _message_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        tc = row["tool_calls"]
        if tc:
            try:
                tc = json.loads(tc)
            except (TypeError, ValueError):
                tc = None
        else:
            tc = None
        return {
            "memory_id": row["message_id"],
            "message_id": row["message_id"],
            "space_id": row["space_id"],
            "role": row["role"],
            "content": row["content"],
            "summary": row["summary"] or "",
            "tool_calls": tc,
            "tool_call_id": row["tool_call_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "timestamp": row["created_at"],
            "length": int(row["length"]),
            "access_count": int(row["access_count"] or 0),
            "last_access": row["last_access"],
            "task_id": (
                int(row["task_id"])
                if "task_id" in row.keys() and row["task_id"] is not None
                else None
            ),
            "source": "message",
        }

    def append_message(
        self,
        role: str,
        content: Optional[str] = None,
        summary: str = "",
        tool_calls: Optional[List[Dict]] = None,
        tool_call_id: Optional[str] = None,
        created_at: Optional[str] = None,
        task_id: Optional[int] = None,
    ) -> str:
        """写入一条真实会话消息，返回 str message_id（兼容旧 append）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        self._touch_encoder_activity()
        item = self._prepare_message(
            role=role, content=content, summary=summary,
            tool_calls=tool_calls, tool_call_id=tool_call_id, created_at=created_at,
            task_id=task_id,
        )
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO ai_message
                        (message_id, space_id, role, content, summary, tool_calls,
                         tool_call_id, created_at, updated_at, length, task_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["message_id"], self.space_id, item["role"],
                            item["content"], item["summary"], item["tool_calls"],
                            item["tool_call_id"], item["created_at"],
                            item["updated_at"], item["length"], item["task_id"],
                        ),
                    )
        return item["message_id"]

    def append_messages(self, memories: List[Dict[str, Any]]) -> List[str]:
        """批量写入真实会话消息，返回 str message_id 列表（兼容旧 append_batch）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        self._touch_encoder_activity()
        if not memories:
            return []
        prepared: List[Dict[str, Any]] = []
        for idx, mem in enumerate(memories):
            if not isinstance(mem, dict):
                raise ValueError(f"memories[{idx}] must be a dict")
            prepared.append(self._prepare_message(
                role=mem.get("role", ""),
                content=mem.get("content"),
                summary=mem.get("summary", ""),
                tool_calls=mem.get("tool_calls"),
                tool_call_id=mem.get("tool_call_id"),
                created_at=mem.get("created_at"),
                task_id=mem.get("task_id"),
            ))
        ids = [p["message_id"] for p in prepared]
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    conn.executemany(
                        """
                        INSERT INTO ai_message
                        (message_id, space_id, role, content, summary, tool_calls,
                         tool_call_id, created_at, updated_at, length, task_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                p["message_id"], self.space_id, p["role"],
                                p["content"], p["summary"], p["tool_calls"],
                                p["tool_call_id"], p["created_at"],
                                p["updated_at"], p["length"], p["task_id"],
                            )
                            for p in prepared
                        ],
                    )
        return ids

    def get_message_summaries(
        self,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, str]:
        """会话消息 ID → 摘要映射（兼容旧 get_all_summaries）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        expr = self._message_order_expr(order_by)
        sql = (
            "SELECT message_id, summary FROM ai_message "
            f"WHERE space_id = ? ORDER BY {expr}, rowid ASC"
        )
        params: List[Any] = [self.space_id]
        if limit is not None and isinstance(limit, int) and limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            with self._new_conn() as conn:
                rows = conn.execute(sql, params).fetchall()
        return {r["message_id"]: (r["summary"] or "") for r in rows}

    def get_messages_by_ids(self, message_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """按 ID 批量取会话消息正文明细（兼容旧 get_memory）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        ids = [str(x) for x in (message_ids or []) if x is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        sql = (
            "SELECT message_id, space_id, role, content, summary, tool_calls, "
            "tool_call_id, created_at, updated_at, access_count, last_access, length "
            f"FROM ai_message WHERE space_id = ? AND message_id IN ({placeholders})"
        )
        with self._lock:
            with self._new_conn() as conn:
                rows = conn.execute(sql, [self.space_id] + ids).fetchall()
        return {r["message_id"]: self._message_row_to_dict(r) for r in rows}

    def get_messages_with_metadata(
        self,
        order_by: str = "created_at ASC",
    ) -> List[Dict[str, Any]]:
        """按时间返回会话消息元数据列表（兼容旧前端协议字段形状）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        expr = self._message_order_expr(order_by)
        sql = (
            "SELECT message_id, role, content, summary, created_at, updated_at, "
            "access_count, last_access, length "
            f"FROM ai_message WHERE space_id = ? ORDER BY {expr}, rowid ASC"
        )
        with self._lock:
            with self._new_conn() as conn:
                rows = conn.execute(sql, (self.space_id,)).fetchall()
        return [{
            "id": r["message_id"],
            "role": r["role"],
            "content": r["content"] if r["content"] is not None else "",
            "summary": r["summary"] or "",
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "access_count": int(r["access_count"] or 0),
            "last_access": r["last_access"],
            "length": int(r["length"] or 0),
        } for r in rows]

    def delete_message(self, message_id: str) -> bool:
        """删除一条会话消息（兼容旧 delete）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        if message_id is None:
            return False
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM ai_message WHERE space_id = ? AND message_id = ?",
                        (self.space_id, str(message_id)),
                    )
                    return int(cur.rowcount or 0) > 0

    @staticmethod
    def _iso_to_ts(value: Any) -> Optional[float]:
        if value is None:
            return None
        s = str(value).strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None

    def delete_message_round(self, message_id: str) -> Dict[str, Any]:
        """删除一条消息所属的整轮问答：成对消息 + 该轮记忆区段。

        - 消息带 task_id：删除同 task_id 的全部会话消息；事件取同 task_id，
          并补上落在本轮消息时间区间内且 task_id 为空（游离）的事件。
        - 旧消息无 task_id：按相邻 user/assistant 成对定位消息，用该消息时间区间
          匹配事件（兼容历史数据）。

        返回: {"message_ids": [...], "event_ids": [...], "messages": n, "memories": n}
        """
        result: Dict[str, Any] = {
            "message_ids": [], "event_ids": [], "messages": 0, "memories": 0
        }
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        if message_id is None:
            return result
        mid = str(message_id).strip()
        if not mid:
            return result

        with self._lock:
            with self._new_conn() as conn:
                rows = conn.execute(
                    "SELECT rowid, message_id, role, created_at, task_id FROM ai_message "
                    "WHERE space_id = ? ORDER BY created_at ASC, rowid ASC",
                    (self.space_id,),
                ).fetchall()
                target = next((r for r in rows if r["message_id"] == mid), None)
                if target is None:
                    return result
                tid = target["task_id"]
                if tid is not None:
                    group = [r for r in rows if r["task_id"] == tid]
                else:
                    idx = rows.index(target)
                    group = [target]
                    if target["role"] == "user":
                        if idx + 1 < len(rows) and rows[idx + 1]["role"] == "assistant":
                            group.append(rows[idx + 1])
                    elif target["role"] == "assistant":
                        if idx - 1 >= 0 and rows[idx - 1]["role"] == "user":
                            group.insert(0, rows[idx - 1])

                msg_ids = [str(r["message_id"]) for r in group]
                times = [self._iso_to_ts(r["created_at"]) for r in group]
                times = [t for t in times if t is not None]
                low = (min(times) - 0.5) if times else None
                high = (max(times) + 0.5) if times else None

                ev_rows = conn.execute(
                    "SELECT event_id, task_id, timestamp FROM ai_event WHERE space_id = ?",
                    (self.space_id,),
                ).fetchall()
                event_ids: List[int] = []
                for r in ev_rows:
                    in_window = (
                        low is not None and high is not None
                        and low <= float(r["timestamp"]) <= high
                    )
                    if tid is not None:
                        if r["task_id"] == tid or (r["task_id"] is None and in_window):
                            event_ids.append(int(r["event_id"]))
                    elif in_window:
                        event_ids.append(int(r["event_id"]))

        if event_ids:
            removed = self.delete_by_llm(event_ids=event_ids)
            result["memories"] = int(removed or 0)

        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    ph = ",".join("?" * len(msg_ids))
                    cur = conn.execute(
                        f"DELETE FROM ai_message WHERE space_id = ? "
                        f"AND message_id IN ({ph})",
                        [self.space_id] + msg_ids,
                    )
                    result["messages"] = int(cur.rowcount or 0)

        result["message_ids"] = msg_ids
        result["event_ids"] = event_ids
        return result

    def clear_messages(self) -> int:
        """清空当前 space 的会话消息（兼容旧 clear）。"""
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    cur = conn.execute(
                        "DELETE FROM ai_message WHERE space_id = ?",
                        (self.space_id,),
                    )
                    return int(cur.rowcount or 0)

    def count_messages(self) -> int:
        if self._closed:
            raise AIMemoryClosedError(f"AIMemoryEngine[{self.space_id}] 已关闭")
        with self._lock:
            with self._new_conn() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM ai_message WHERE space_id = ?",
                    (self.space_id,),
                ).fetchone()
        return int(row["c"])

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
                      (SELECT COUNT(*) FROM ai_memory WHERE space_id = ? AND embedding IS NOT NULL) AS embedded_cnt,
                      (SELECT COUNT(*) FROM ai_message WHERE space_id = ?) AS message_cnt
                    """,
                    (self.space_id, self.space_id, self.space_id,
                     GLOBAL_EXPERIENCE_SCOPE, GLOBAL_EXPERIENCE_SCOPE, self.space_id,
                     self.space_id),
                ).fetchone()
            return {
                "space_id": self.space_id,
                "db_path": self.db_path,
                "event_count": int(row["event_cnt"]),
                "memory_count": int(row["memory_cnt"]),
                "message_count": int(row["message_cnt"]),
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

    def clear(self, include_global_experience: bool = True) -> int:
        """清空当前 space 的普通记忆/Event。

        Args:
            include_global_experience: 是否连带清空全局经验（默认 True，便于测试隔离）。
                生产环境若要保留跨会话共享经验，显式传 False。
        """
        with self._lock:
            with self._new_conn() as conn:
                with conn:
                    if include_global_experience:
                        conn.execute(
                            "DELETE FROM ai_experience WHERE space_id = ?",
                            (GLOBAL_EXPERIENCE_SCOPE,),
                        )
                    cur = conn.execute(
                        "DELETE FROM ai_memory WHERE space_id = ?", (self.space_id,)
                    )
                    removed = int(cur.rowcount or 0)
                    conn.execute(
                        "DELETE FROM ai_attachment WHERE space_id = ?", (self.space_id,)
                    )
                    conn.execute(
                        "DELETE FROM ai_event WHERE space_id = ?", (self.space_id,)
                    )
            try:
                self._docstore(self.db_path).purge_space(self.space_id)
            except Exception as e:
                print(f"[docstore] purge_space failed: {e}")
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
    degrade_warning: bool = True,
) -> AIMemoryEngine:
    """获取（或创建）指定空间的记忆引擎实例。

    【核心参数 —— 日常只用这个】
        space_id : str
            记忆空间 ID，不同 space 之间数据完全隔离。必填。

    【高级可选 —— 存储路径，一般默认值即可】
        db_path : str | None   SQLite 数据库路径，默认 src/ai_memory.db。
        faiss_dir : str | None 索引目录，默认 db 同级的 faiss_index。

    【高级可选 —— 外部编码支持，锦上添花，正常不用】
        encoder : Callable[[str], np.ndarray] | None
            自定义文本编码函数。不传则由引擎自动选 bge-m3(本地优先)，
            失败降级 hash。仅在调用方要用自己的模型时传。
        dim : int | None     向量维度，传自定义 encoder 时必须同时指定。
        encoder_prefer : str | None  "hash"=强制用 hash 编码；默认自动。
        degrade_warning : bool  降级为 hash 时是否在召回结果末尾追加提醒（默认 True）。

    注意: 引擎按 (db_path, space_id) 做单例——同样参数重复调用返回同一实例，
          第一次传入的配置生效，后续改动不会重新生效。

    返回: AIMemoryEngine 实例。
    """
    return AIMemoryEngine(
        space_id=space_id,
        db_path=db_path,
        faiss_dir=faiss_dir,
        encoder=encoder,
        dim=dim,
        encoder_prefer=encoder_prefer,
        degrade_warning=degrade_warning,
    )


def close_all_engines(db_path: Optional[str] = None) -> int:
    """关闭并移除指定 db 路径下的全部引擎单例（整库替换前调用）。

    只影响给定 db（默认 DEFAULT_AI_DB_PATH）的实例；关闭前会尽量落盘索引，
    若调用方随即删除/重建索引目录也无影响（索引可由 ai_memory.embedding 重建）。
    """
    abs_db = os.path.abspath(db_path or DEFAULT_AI_DB_PATH)
    with AIMemoryEngine._engines_lock:
        keys = [k for k in list(AIMemoryEngine._engines.keys()) if k[0] == abs_db]
        engines = [AIMemoryEngine._engines.pop(k) for k in keys]
    for eng in engines:
        try:
            eng.close()
        except Exception:
            pass
    return len(engines)


__all__ = [
    "AIMemoryEngine",
    "AIMemoryClosedError",
    "get_ai_memory",
    "close_all_engines",
    "build_encoder",
    "unload_idle_encoders",
    "get_encoder_cache_status",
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
    "DEFAULT_ATTACHMENT_LEVEL1_BYTES",
    "DEFAULT_ATTACHMENT_LEVEL2_BYTES",
    "_estimate_tokens",
]