# -*- coding: utf-8 -*-
"""运行时路径基准：区分源码运行与 PyInstaller 冻结（exe / ELF）运行。

设计约束：
- 非冻结（源码）模式下 ``data_dir()`` 返回 ``None``，所有调用方保持原有路径逻辑不变；
- 冻结模式下可写数据统一放到可执行文件同级 ``data/`` 目录（可用环境变量
  ``MYAGENT_RUNTIME_DATA_DIR`` 覆盖，便于测试或高级用户自定义数据位置），
  保证替换升级程序目录时不丢配置、记忆库与技能改动。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

ENV_RUNTIME_DATA_DIR = "MYAGENT_RUNTIME_DATA_DIR"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def data_dir() -> Optional[Path]:
    """冻结模式返回外置数据目录；源码模式返回 ``None``（保持原行为）。"""
    if not is_frozen():
        return None
    override = os.environ.get(ENV_RUNTIME_DATA_DIR, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(sys.executable).resolve().parent / "data"


def bundle_dir() -> Path:
    """只读资源根目录（PyInstaller ``_MEIPASS``；源码模式为 ``fastapi_framework/``）。"""
    if is_frozen() and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    # .../fastapi_framework/app/agent/api/runtime_paths.py -> parents[3] = fastapi_framework
    return Path(__file__).resolve().parents[3]
