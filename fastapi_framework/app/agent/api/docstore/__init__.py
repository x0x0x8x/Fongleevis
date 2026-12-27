# -*- coding: utf-8 -*-
"""独立文档文件管理模块（docstore / docpipe）。

- docpipe：白名单结构化解析 + 索引/按需读段 + 资产导出 + 安全编辑；
- store：序列化容器（ZIP）原件持久化，按 space_id 隔离、doc_id 句柄访问；
  容量淘汰决策留在记忆系统，本模块仅提供 compress/discard/purge 执行接口。
"""
from . import docpipe, store
from .store import (
    DocStore,
    default_docstore_root,
    get_docstore,
    get_docstore_for_db,
)

__all__ = [
    "docpipe", "store", "DocStore", "default_docstore_root",
    "get_docstore", "get_docstore_for_db",
]
