# -*- coding: utf-8 -*-
"""
记忆可视化 / 编辑 / 迁移 服务层
================================
为前端记忆可视化页面提供数据聚合与数据迁移能力，独立于会话编排逻辑。

职责：
  - 枚举所有记忆空间（space_id），体现会话隔离；经验为全局 scope，单独标注。
  - 按 space 聚合时间线数据：event（原文）+ memory（记忆点）+ experience，
    并挂接横向关联（memory_links）。
  - 编辑：正文修改委托给 AIMemoryEngine（会重建索引），本模块负责参数校验。
  - 迁移：整个记忆库就是单个 SQLite 文件 ai_memory.db；导出即下载该文件的
    一致快照，导入即整库覆盖替换（不做合并、不区分会话）。FAISS 索引属于派生
    数据，替换后按 ai_memory.embedding 重建，无需随迁移文件携带。

设计约束：
  - 只读聚合直接走 sqlite，不创建 AIMemoryEngine 单例，避免触发 encoder 加载。
  - 所有写操作（导入、删除）都在同一连接的事务内完成，失败整体回滚。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

try:
    # 作为 app.agent.api.memory_manager_src 包导入
    from .ai_memory import (
        DEFAULT_AI_DB_PATH,
        DEFAULT_FAISS_SUBDIR,
        GLOBAL_EXPERIENCE_SCOPE,
        close_all_engines,
        get_ai_memory,
    )
    from .memory_manager import DEFAULT_DB_PATH as SESSION_META_DB_PATH
except ImportError:
    # 扁平导入（测试脚本把本目录加入 sys.path 的场景）
    from ai_memory import (  # type: ignore
        DEFAULT_AI_DB_PATH,
        DEFAULT_FAISS_SUBDIR,
        GLOBAL_EXPERIENCE_SCOPE,
        close_all_engines,
        get_ai_memory,
    )
    try:
        from memory_manager import DEFAULT_DB_PATH as SESSION_META_DB_PATH  # type: ignore
    except ImportError:
        SESSION_META_DB_PATH = None

# 会话元数据路径在模块导入时固定，避免后续 skill 初始化切换 cwd 后解析到错误目录
_SESSION_META_PATH = os.path.abspath(SESSION_META_DB_PATH) if SESSION_META_DB_PATH else None

# 整库替换期间串行化迁移动作，避免并发导入/导出互相踩踏
_DB_SWAP_LOCK = threading.Lock()

# 判断一个文件是否为记忆库所需的最少表
_REQUIRED_TABLES = ("ai_event", "ai_memory")


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = os.path.abspath(db_path or DEFAULT_AI_DB_PATH)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    """取表列名集合（旧库缺新列时用于兜底，避免 SELECT 报错）。"""
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.DatabaseError:
        return set()


def _session_name_map() -> Dict[str, str]:
    """从 agent 会话元数据库读取 space_id -> 会话名，失败时静默降级为空映射。"""
    if not _SESSION_META_PATH:
        return {}
    path = _SESSION_META_PATH
    if not os.path.exists(path):
        return {}
    conn = None
    try:
        conn = sqlite3.connect(path)
        if not _table_exists(conn, "space_metadata"):
            return {}
        return {
            str(r[0]): str(r[1] or "")
            for r in conn.execute("SELECT space_id, name FROM space_metadata")
        }
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()


# ============================================================
# 空间枚举
# ============================================================
def list_spaces(db_path: Optional[str] = None) -> Dict[str, Any]:
    """枚举所有记忆空间及各空间的数据量，经验全局 scope 单独成组返回。"""
    conn = _connect(db_path)
    name_map = _session_name_map()
    try:
        spaces: Dict[str, Dict[str, Any]] = {}
        # 以 space_id 为键，汇总各表计数
        for table, count_col in (
            ("ai_event", "event_id"),
            ("ai_memory", "memory_id"),
            ("ai_message", "message_id"),
        ):
            if not _table_exists(conn, table):
                continue
            for row in conn.execute(
                f"SELECT space_id, COUNT(*) AS c FROM {table} GROUP BY space_id"
            ):
                sid = row["space_id"]
                item = spaces.setdefault(sid, {
                    "space_id": sid,
                    "space_name": name_map.get(str(sid)) or f"会话_{str(sid)[:8]}",
                    "event_count": 0, "memory_count": 0,
                    "message_count": 0, "experience_count": 0,
                })
                key = {
                    "ai_event": "event_count",
                    "ai_memory": "memory_count",
                    "ai_message": "message_count",
                }[table]
                item[key] = int(row["c"])

        # 经验全局统计
        exp_count = 0
        if _table_exists(conn, "ai_experience"):
            exp_count = int(conn.execute(
                "SELECT COUNT(*) AS c FROM ai_experience WHERE space_id = ?",
                (GLOBAL_EXPERIENCE_SCOPE,),
            ).fetchone()["c"])
            # 经验 scope 不作为普通 space 展示，但给出独立条目
            spaces[GLOBAL_EXPERIENCE_SCOPE] = {
                "space_id": GLOBAL_EXPERIENCE_SCOPE,
                "space_name": "全局经验",
                "event_count": 0, "memory_count": 0,
                "message_count": 0, "experience_count": exp_count,
                "is_global_experience": True,
            }
        else:
            spaces[GLOBAL_EXPERIENCE_SCOPE] = {
                "space_id": GLOBAL_EXPERIENCE_SCOPE,
                "space_name": "全局经验",
                "event_count": 0, "memory_count": 0,
                "message_count": 0, "experience_count": 0,
                "is_global_experience": True,
            }

        # 补上只有经验/关联的空间
        for sid, item in list(spaces.items()):
            if "experience_count" not in item:
                item["experience_count"] = 0
            if "space_name" not in item:
                item["space_name"] = name_map.get(str(sid)) or f"会话_{str(sid)[:8]}"

        result = sorted(
            spaces.values(),
            key=lambda x: (x.get("is_global_experience", False), x["space_id"]),
        )
        return {"success": True, "total": len(result), "spaces": result}
    finally:
        conn.close()


# ============================================================
# 时间线聚合（横向关联 + 会话隔离）
# ============================================================
def get_timeline(
    space_id: str,
    db_path: Optional[str] = None,
    offset: int = 0,
    limit: int = 200,
) -> Dict[str, Any]:
    """按 space 聚合时间线：event 节点（含其 memory 点）+ links 关联边。

    返回 nodes（按 timestamp 升序）与 links（from/to 为 memory_id 字符串），
    供前端以气泡+连线形式渲染。经验全局数据通过 include_experience 单独取。
    """
    offset = max(0, int(offset))
    limit = min(max(1, int(limit)), 1000)
    conn = _connect(db_path)
    try:
        nodes: List[Dict[str, Any]] = []
        # 事件 + 其下记忆点（task_id 为顶层大任务的会话内持久号；NULL=游离）
        ev_cols = _table_columns(conn, "ai_event")
        task_select = "task_id" if "task_id" in ev_cols else "NULL AS task_id"
        ev_rows = conn.execute(
            f"SELECT event_id, timestamp, raw_content, {task_select} FROM ai_event "
            "WHERE space_id = ? ORDER BY timestamp ASC, event_id ASC "
            "LIMIT ? OFFSET ?",
            (space_id, limit, offset),
        ).fetchall()
        total_events = int(conn.execute(
            "SELECT COUNT(*) AS c FROM ai_event WHERE space_id = ?", (space_id,)
        ).fetchone()["c"])

        mem_by_event: Dict[int, List[Dict[str, Any]]] = {}
        att_by_event: Dict[int, List[Dict[str, Any]]] = {}
        if ev_rows:
            eids = [int(r["event_id"]) for r in ev_rows]
            marks = ",".join("?" * len(eids))
            for r in conn.execute(
                f"SELECT memory_id, event_id, timestamp, memory_content, memory_type "
                f"FROM ai_memory WHERE space_id = ? AND event_id IN ({marks}) "
                f"ORDER BY timestamp ASC, memory_id ASC",
                (space_id, *eids),
            ):
                mem_by_event.setdefault(int(r["event_id"]), []).append({
                    "memory_id": int(r["memory_id"]),
                    "timestamp": float(r["timestamp"]),
                    "content": r["memory_content"],
                    "memory_type": int(r["memory_type"]),
                })
            # 附件元信息（不返回二进制/正文，详情按 id 单独取）
            if _table_exists(conn, "ai_attachment"):
                att_cols = _table_columns(conn, "ai_attachment")
                att_fields = [
                    "attachment_id", "event_id", "kind", "name", "mime",
                    "storage_mime", "size_bytes", "raw_size_bytes", "width",
                    "height", "preview_width", "preview_height", "compressed",
                    "doc_id",
                ]
                att_select = ", ".join(
                    c if c in att_cols else f"NULL AS {c}" for c in att_fields
                )
                for r in conn.execute(
                    f"SELECT {att_select} "
                    f"FROM ai_attachment WHERE event_id IN ({marks}) "
                    f"ORDER BY attachment_id ASC",
                    eids,
                ):
                    att_by_event.setdefault(int(r["event_id"]), []).append({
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
                        "has_content": bool(r["doc_id"]) and not int(r["compressed"] or 0),
                        "has_text": bool(r["doc_id"]) and str(r["kind"] or "") != "image",
                    })

        for r in ev_rows:
            eid = int(r["event_id"])
            nodes.append({
                "kind": "event",
                "event_id": eid,
                "timestamp": float(r["timestamp"]),
                "task_id": (int(r["task_id"]) if r["task_id"] is not None else None),
                "content": r["raw_content"],
                "memories": mem_by_event.get(eid, []),
                "attachments": att_by_event.get(eid, []),
            })

        # 经验（全局），只第一页附带，避免重复堆叠
        experiences: List[Dict[str, Any]] = []
        if offset == 0 and _table_exists(conn, "ai_experience"):
            for r in conn.execute(
                "SELECT exp_id, timestamp, exp_content, token_count FROM ai_experience "
                "WHERE space_id = ? ORDER BY timestamp ASC LIMIT 100",
                (GLOBAL_EXPERIENCE_SCOPE,),
            ):
                experiences.append({
                    "kind": "experience",
                    "exp_id": int(r["exp_id"]),
                    "timestamp": float(r["timestamp"]),
                    "content": r["exp_content"],
                    "token_count": int(r["token_count"] or 0),
                })

        # 横向关联边
        links: List[Dict[str, Any]] = []
        if _table_exists(conn, "memory_links"):
            for r in conn.execute(
                "SELECT from_id, to_id, link_count FROM memory_links "
                "WHERE space_id = ? ORDER BY link_count DESC",
                (space_id,),
            ):
                links.append({
                    "from": str(r["from_id"]),
                    "to": str(r["to_id"]),
                    "count": int(r["link_count"] or 0),
                })

        return {
            "success": True,
            "space_id": space_id,
            "total_events": total_events,
            "offset": offset,
            "limit": limit,
            "nodes": nodes,
            "experiences": experiences,
            "links": links,
        }
    finally:
        conn.close()


# ============================================================
# 删除（按类型）
# ============================================================
def delete_items(
    space_id: str,
    memory_ids: Optional[List[int]] = None,
    event_ids: Optional[List[int]] = None,
    exp_ids: Optional[List[int]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """选择性删除记忆点/事件/经验，级联清理关联边。返回各类删除数量。"""
    conn = _connect(db_path)
    deleted = {"memories": 0, "events": 0, "experiences": 0, "links": 0}
    try:
        with conn:
            if memory_ids:
                ids = [int(x) for x in memory_ids]
                marks = ",".join("?" * len(ids))
                cur = conn.execute(
                    f"DELETE FROM ai_memory WHERE space_id = ? AND memory_id IN ({marks})",
                    (space_id, *ids),
                )
                deleted["memories"] = int(cur.rowcount or 0)
                if _table_exists(conn, "memory_links"):
                    for mid in ids:
                        cur2 = conn.execute(
                            "DELETE FROM memory_links WHERE space_id = ? "
                            "AND (from_id = ? OR to_id = ?)",
                            (space_id, str(mid), str(mid)),
                        )
                        deleted["links"] += int(cur2.rowcount or 0)
            if event_ids:
                ids = [int(x) for x in event_ids]
                marks = ",".join("?" * len(ids))
                # 先删该事件下的记忆（级联计数）
                cur = conn.execute(
                    f"DELETE FROM ai_memory WHERE space_id = ? AND event_id IN ({marks})",
                    (space_id, *ids),
                )
                deleted["memories"] += int(cur.rowcount or 0)
                cur = conn.execute(
                    f"DELETE FROM ai_event WHERE space_id = ? AND event_id IN ({marks})",
                    (space_id, *ids),
                )
                deleted["events"] = int(cur.rowcount or 0)
                if _table_exists(conn, "ai_attachment"):
                    att_cols = _table_columns(conn, "ai_attachment")
                    if "doc_id" in att_cols:
                        doc_ids = [
                            str(r[0]) for r in conn.execute(
                                f"SELECT doc_id FROM ai_attachment WHERE space_id = ? "
                                f"AND event_id IN ({marks}) AND doc_id IS NOT NULL",
                                (space_id, *ids),
                            ) if r[0]
                        ]
                        if doc_ids:
                            try:
                                from ..docstore import get_docstore_for_db
                            except ImportError:
                                from docstore import get_docstore_for_db  # type: ignore
                            get_docstore_for_db(db_path).purge_by_ids(doc_ids, space_id)
                    conn.execute(
                        f"DELETE FROM ai_attachment WHERE space_id = ? "
                        f"AND event_id IN ({marks})",
                        (space_id, *ids),
                    )
            if exp_ids:
                ids = [int(x) for x in exp_ids]
                marks = ",".join("?" * len(ids))
                # 经验全局共享，不按 space 过滤
                cur = conn.execute(
                    f"DELETE FROM ai_experience WHERE exp_id IN ({marks})", ids
                )
                deleted["experiences"] = int(cur.rowcount or 0)
    finally:
        conn.close()

    # 删除后重建受影响 space 的索引（普通记忆变动）
    if deleted["memories"] or deleted["events"]:
        try:
            get_ai_memory(space_id=space_id, db_path=db_path).rebuild_index()
        except Exception:
            pass
    return {"success": True, "deleted": deleted}


# ============================================================
# 编辑（委托引擎，重建索引）
# ============================================================
def update_item(
    space_id: str,
    kind: str,
    item_id: int,
    content: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """按类型编辑正文。kind: memory | event | experience。"""
    engine = get_ai_memory(space_id=space_id, db_path=db_path)
    if kind == "memory":
        ok = engine.update_memory_content(int(item_id), content)
    elif kind == "event":
        ok = engine.update_event_content(int(item_id), content)
    elif kind == "experience":
        ok = engine.update_experience_content(int(item_id), content)
    else:
        return {"success": False, "error": f"unknown kind: {kind}"}
    return {"success": ok, "kind": kind, "id": int(item_id)}


def get_attachment(
    attachment_id: int,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """读取单个记忆附件的完整内容（图片二进制或文本正文）。

    附件两态：
      - exact（compressed=0）：库内即原文件，可原样下载/精确取用；
      - fuzzy（compressed=1）：一级淘汰触发后原件已被模糊版替换
        （图片降分辨率 JPEG / 文本提炼摘要），mime/width/height 仍保留原件信息。
    """
    conn = _connect(db_path)
    try:
        if not _table_exists(conn, "ai_attachment"):
            return None
        cols = _table_columns(conn, "ai_attachment")
        wanted = [
            "attachment_id", "space_id", "event_id", "kind", "name", "mime",
            "storage_mime", "size_bytes", "raw_size_bytes", "width", "height",
            "preview_width", "preview_height", "compressed", "doc_id", "source_url",
        ]
        selects = [c if c in cols else f"NULL AS {c}" for c in wanted]
        row = conn.execute(
            f"SELECT {', '.join(selects)} FROM ai_attachment WHERE attachment_id = ?",
            (int(attachment_id),),
        ).fetchone()
        if row is None:
            return None
        compressed = int(row["compressed"] or 0)
        doc_id = row["doc_id"]
        content = None
        text_content = None
        if doc_id:
            try:
                from ..docstore import get_docstore_for_db
            except ImportError:
                try:
                    from docstore import get_docstore_for_db  # type: ignore
                except ImportError:
                    from store import get_docstore_for_db  # type: ignore
            store = get_docstore_for_db(db_path)
            sid = str(row["space_id"])
            if compressed:
                content = store.get_fuzzy(str(doc_id), sid)
            else:
                content = store.get_raw(str(doc_id), sid)
            if str(row["kind"] or "") != "image":
                text_content = store.get_text(str(doc_id), sid)
        return {
            "attachment_id": int(row["attachment_id"]),
            "space_id": row["space_id"],
            "event_id": row["event_id"],
            "kind": row["kind"],
            "name": row["name"],
            "mime": row["mime"],
            # 当前存储内容的实际 MIME（模糊版图片为 image/jpeg）
            "storage_mime": row["storage_mime"],
            "content_mime": row["storage_mime"] or row["mime"] or "application/octet-stream",
            "size_bytes": int(row["size_bytes"] or 0),
            "raw_size_bytes": int(row["raw_size_bytes"] or 0),
            "width": row["width"],
            "height": row["height"],
            "preview_width": row["preview_width"],
            "preview_height": row["preview_height"],
            "compressed": compressed,
            "state": "fuzzy" if compressed else "exact",
            "doc_id": doc_id,
            "content": content,
            "text_content": text_content,
            "source_url": row["source_url"],
        }
    finally:
        conn.close()


# ============================================================
# 整库导出 / 替换（单文件迁移）
# ============================================================
def _db_file(db_path: Optional[str] = None) -> str:
    return os.path.abspath(db_path or DEFAULT_AI_DB_PATH)


def _cleanup_sqlite_files(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def export_db_bytes(db_path: Optional[str] = None) -> bytes:
    """整库导出：返回单个 ai_memory.db 文件的一致快照字节流。

    使用 sqlite backup API 生成快照，确保包含 WAL 中已提交的数据；
    快照临时文件用完即删，不落任何中间产物。
    """
    path = _db_file(db_path)
    if not os.path.exists(path):
        return b""
    fd, tmp_path = tempfile.mkstemp(prefix="aimem_export_", suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(path)
        try:
            dst = sqlite3.connect(tmp_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        _cleanup_sqlite_files(tmp_path)


def _validate_memory_db(path: str) -> None:
    """校验上传文件确实是可用的记忆库 SQLite 文件。"""
    try:
        with open(path, "rb") as f:
            header = f.read(16)
    except OSError as exc:
        raise ValueError(f"无法读取上传文件: {exc}")
    if header != b"SQLite format 3\x00":
        raise ValueError("不是有效的 SQLite 数据库文件")
    conn = sqlite3.connect(path)
    try:
        tables = {
            str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = [t for t in _REQUIRED_TABLES if t not in tables]
        if missing:
            raise ValueError("不是记忆库文件，缺少表: " + ", ".join(missing))
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise ValueError("数据库完整性检查未通过")
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"数据库文件损坏: {exc}")
    finally:
        conn.close()


def _backup_current_db(path: str) -> Optional[str]:
    """替换前把旧库快照备份到 .workbuddy/backups/memory_db/，用于回滚。"""
    if not os.path.exists(path):
        return None
    backup_dir = os.path.join(os.path.dirname(path), ".workbuddy", "backups", "memory_db")
    os.makedirs(backup_dir, exist_ok=True)
    backup_path = os.path.join(
        backup_dir, f"ai_memory_{time.strftime('%Y%m%d_%H%M%S')}.db"
    )
    src = sqlite3.connect(path)
    try:
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return backup_path


def replace_database(data: bytes, db_path: Optional[str] = None) -> Dict[str, Any]:
    """整库替换：用单个 ai_memory.db 文件覆盖当前记忆库。

    不做合并、不区分会话：上传文件即新的完整记忆库。流程：
    校验 → 关闭全部引擎 → 备份旧库 → 覆盖 → 清理派生 FAISS 索引 → 按 embedding 重建。
    """
    if not data:
        raise ValueError("上传内容为空")
    path = _db_file(db_path)
    fd, tmp_path = tempfile.mkstemp(prefix="aimem_import_", suffix=".db")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        _validate_memory_db(tmp_path)

        with _DB_SWAP_LOCK:
            close_all_engines(path)
            backup_path = _backup_current_db(path)
            for suffix in ("-wal", "-shm"):
                try:
                    os.remove(path + suffix)
                except OSError:
                    pass
            try:
                os.replace(tmp_path, path)
                tmp_path = ""  # 已移动，无需清理
            except OSError:
                # 旧文件句柄尚未释放时退回 sqlite 页面级覆盖
                src = sqlite3.connect(tmp_path)
                try:
                    dst = sqlite3.connect(path)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()

            # FAISS 索引是派生数据，整库替换后旧索引必然失效，直接清空
            faiss_dir = os.path.join(os.path.dirname(path), DEFAULT_FAISS_SUBDIR)
            if os.path.isdir(faiss_dir):
                for name in os.listdir(faiss_dir):
                    if name.endswith(".index"):
                        try:
                            os.remove(os.path.join(faiss_dir, name))
                        except OSError:
                            pass

            conn = _connect(path)
            try:
                counts: Dict[str, int] = {}
                for table in ("ai_event", "ai_memory", "ai_experience", "ai_message"):
                    if _table_exists(conn, table):
                        counts[table] = int(
                            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        )
                    else:
                        counts[table] = 0
                space_rows = conn.execute(
                    "SELECT DISTINCT space_id FROM ai_memory "
                    "WHERE memory_type = 0 AND embedding IS NOT NULL"
                ).fetchall()
            finally:
                conn.close()

            rebuilt: List[str] = []
            for r in space_rows:
                sid = str(r[0])
                try:
                    get_ai_memory(space_id=sid, db_path=path).rebuild_index()
                    rebuilt.append(sid)
                except Exception:
                    pass

        return {
            "success": True,
            "backup": backup_path,
            "spaces": len(rebuilt),
            "events": counts.get("ai_event", 0),
            "memories": counts.get("ai_memory", 0),
            "experiences": counts.get("ai_experience", 0),
            "messages": counts.get("ai_message", 0),
        }
    finally:
        if tmp_path:
            _cleanup_sqlite_files(tmp_path)


__all__ = [
    "list_spaces", "get_timeline", "delete_items", "update_item",
    "get_attachment", "export_db_bytes", "replace_database",
]
