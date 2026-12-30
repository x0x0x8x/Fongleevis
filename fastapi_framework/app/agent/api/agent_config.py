"""
agent_config.py
全局配置加载 - 从 config.json 读取所有模块配置
"""

import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional, Union, Tuple

# =========================================================
# 系统类型检测（模块级导出 - 可被 import）
# =========================================================

SYSTEM_TYPE = os.name
IS_WINDOWS = SYSTEM_TYPE == "nt"
IS_LINUX = SYSTEM_TYPE == "posix" and sys.platform != "darwin"
IS_MACOS = sys.platform == "darwin"

# =========================================================
# 跨平台路径解析
# =========================================================

try:
    from .runtime_paths import data_dir as _rt_data_dir
except ImportError:  # 支持在 api/ 目录下以顶层模块方式导入
    try:
        from runtime_paths import data_dir as _rt_data_dir
    except ImportError:
        def _rt_data_dir():
            return None

_RUNTIME_DATA_DIR = _rt_data_dir()

# ✅ 模块当前目录（提前定义供回退分支使用）
_CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

# 项目根目录：源码模式向上 4 级 = fastapi_framework；冻结模式用外置 data/ 作为相对路径基准
if _RUNTIME_DATA_DIR is not None:
    PROJECT_ROOT = str(_RUNTIME_DATA_DIR)
else:
    PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_CURRENT_DIR)))
    if not os.path.isdir(os.path.join(PROJECT_ROOT, "app")):
        PROJECT_ROOT = _CURRENT_DIR

# Windows 绝对路径（盘符 E:\... / E:/... 或 UNC \\server\...）
_WIN_ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def is_foreign_windows_path(value: Any) -> bool:
    """非 Windows 系统上遇到 Windows 绝对路径（配置从 Windows 迁移而来）时返回 True。"""
    if IS_WINDOWS or not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and bool(_WIN_ABS_PATH_RE.match(text))


def resolve_platform_path(raw: Any, fallback: Optional[str] = None,
                          base: Optional[str] = None) -> Optional[str]:
    """跨平台解析配置里的本地路径。

    - Windows 上原样解析（相对路径按 base，默认项目根）；
    - Linux / macOS 上忽略 Windows 盘符或 UNC 绝对路径并回退 fallback，
      避免把 `E:\\...` / `H:\\...` 当相对路径在当前目录建出怪异目录；
    - `~` 展开；空值使用 fallback；fallback 也为空则返回 None。
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if is_foreign_windows_path(text):
        text = ""
    if not text:
        text = fallback.strip() if isinstance(fallback, str) else ""
    if not text:
        return None
    path_obj = Path(text).expanduser()
    if not path_obj.is_absolute():
        path_obj = Path(base or PROJECT_ROOT) / path_obj
    return str(path_obj)

# =========================================================
# 配置文件路径（模块加载时计算一次，后续复用）
# =========================================================

CONFIG_FILE = "config.json"

# 配置文件路径：冻结模式放在外置 data/config.json（用户可编辑且升级不丢），源码模式保持原位置
if _RUNTIME_DATA_DIR is not None:
    _CONFIG_FILE_ABSOLUTE_PATH = os.path.join(str(_RUNTIME_DATA_DIR), CONFIG_FILE)
else:
    _CONFIG_FILE_ABSOLUTE_PATH = os.path.join(_CURRENT_DIR, CONFIG_FILE)

# =========================================================
# 配置加载
# =========================================================

_DEFAULT_CONFIG = '''{
  "ai_router": {
    "gateway": {
      "timeout": 600,
      "connect_timeout": 30,
      "read_timeout": 300,
      "max_retries": 99,
      "retry_delays": [1, 2, 4],
      "max_wait_seconds": 30,
      "fake_streaming": false,
      "log_requests": true,
      "log_responses": true,
      "log_system_prompt": false,
      "log_level": "none",
      "persist_chunks": false,
      "debug": false
    },
    "rate_limiter": {
      "default_max_requests_per_minute": 38,
      "window_size": 60
    },
    "defaults": {
      "thinking_level": "medium",
      "temperature": 0.7,
      "top_p": 0.95,
      "max_tokens": 32768
    },
    "auth": {
      "bearer_nvidia": "YOUR_NVIDIA_API_KEY",
      "bearer_SenseNova": "YOUR_SENSENOVA_API_KEY",
      "bearer_minimax": "YOUR_MINIMAX_API_KEY",
      "bearer_deepseek": "YOUR_DEEPSEEK_API_KEY",
      "bearer_anthropic": "YOUR_ANTHROPIC_API_KEY"
    },
    "models": {
      "deepseek-v4-flash": {
        "provider": "deepseek",
        "api_type": "chat_completions",
        "base_url": "https://api.deepseek.com/v1/chat/completions",
        "model": "deepseek-v4-flash",
        "auth": "bearer_deepseek",
        "supports_thinking": true,
        "supports_tools": true,
        "supports_streaming": true,
        "thinking_config": {
          "type": "boolean",
          "param_path": "enable_thinking",
          "supports_levels": false,
          "enabled_value": true
        },
        "multimodal": {
          "image": false,
          "audio": false,
          "video": false,
          "document": false,
          "output_audio": false
        },
        "extra_body": {}
      },
      "local-model": {
        "provider": "llama",
        "api_type": "chat_completions",
        "base_url": "http://localhost:8080/v1/chat/completions",
        "model": "local-model-name",
        "auth": null,
        "supports_thinking": true,
        "supports_tools": true,
        "supports_streaming": true,
        "thinking_config": {
          "type": "boolean",
          "param_path": "enable_thinking",
          "supports_levels": false,
          "enabled_value": true
        },
        "multimodal": {
          "image": false,
          "audio": false,
          "video": false,
          "document": false,
          "output_audio": false
        },
        "extra_body": {}
      }
    },
    "logging": {
      "persist_to_disk": true,
      "persist_path": "./logs"
    }
  },
  "agent": {
    "root": {
      "default_root_dir": "./agentspace"
    },
    "executor": {
      "max_retries": 10,
      "max_verify_retries": 3,
      "max_tool_iterations": 50,
      "persist_size_threshold": 16384
    },
    "planner": {
      "max_depth": 5,
      "max_replan_limit": 10
    },
    "defaults": {
      "model": "deepseek-v4-flash",
      "thinking": true,
      "temperature": 0.7,
      "max_tokens": 4096,
      "top_p": 0.95,
      "safe_verify_timeout": 600
    },
    "safety": {},
    "logging": {
      "level": "INFO",
      "enable_thinking_log": true
    }
  },
  "fileio": {
    "encoding": "utf-8",
    "max_snapshots": 100,
    "auto_cleanup": true
  },
  "other_module": {
    "some_config": "value"
  }
}'''

# =========================================================
# 全局配置变量 & 锁
# =========================================================

_CONFIG_FILE_LOCK = threading.Lock()
_FULL_CONFIG: Optional[dict] = None
_CONFIG_FILE_PATH: Optional[str] = None  # 实际使用的配置文件路径

# 旧代码使用的配置变量（向后兼容）
_CONFIG = {}

# 这些变量会在 _init_legacy_config() 中赋值
ROOT_DIR = None
TOOLS_DIR = None
CONVERSATIONS_DIR = None
LOGS_DIR = None
DEFAULT_ROOT_DIR = None
EXECUTOR_RETRY_CNT_MAX = None
VERIFY_CNT_MAX = None
MAX_TOOL_ITERATIONS = None
PERSIST_SIZE_THRESHOLD = None
MAX_DEPTH = None
MAX_REPLAN_LIMIT = None
DEFAULT_MODEL = None
DEFAULT_THINKING = None
DEFAULT_TEMPERATURE = None
DEFAULT_MAX_TOKENS = None
DEFAULT_TOP_P = None
LOG_LEVEL = None
ENABLE_THINKING_LOG = None


# =========================================================
# 转义字符处理函数
# =========================================================

def escape_path(path: str) -> str:
    """
    自动转义路径中的特殊字符（. 和 \），使其可作为单键名在点号路径中使用。

    Args:
        path: 原始路径字符串（可以是完整的路径或单个键名）

    Returns:
        转义后的路径字符串
    """
    escaped = path.replace('\\', '\\\\').replace('.', '\\.')
    return escaped


def unescape_path(path: str) -> str:
    """
    自动检测并反转义路径中的转义序列（. 和 \\）为原字符。
    此函数会自动识别哪些是转义符，哪些是普通字符。

    Args:
        path: 可能包含转义序列的路径字符串

    Returns:
        反转义后的原始路径字符串
    """
    result = []
    i = 0
    n = len(path)
    while i < n:
        ch = path[i]
        if ch == '\\':
            if i + 1 < n:
                next_ch = path[i + 1]
                if next_ch == '.' or next_ch == '\\':
                    result.append(next_ch)
                    i += 2
                    continue
                else:
                    result.append(ch)
                    i += 1
                    continue
            else:
                result.append(ch)
                i += 1
                continue
        else:
            result.append(ch)
            i += 1

    ret = ''.join(result)
    return ret


def _has_unescaped_dot(key: str) -> bool:
    """判断键名是否含未转义的点号（含则按点号路径写入嵌套字典）。"""
    i = 0
    n = len(key)
    while i < n:
        ch = key[i]
        if ch == "\\" and i + 1 < n and key[i + 1] in (".", "\\"):
            i += 2
            continue
        if ch == ".":
            return True
        i += 1
    return False


def _split_path(path: str) -> List[str]:
    """
    按点号分割路径，但忽略转义的点号（.）和转义的反斜杠（\\）。
    返回键名列表（已还原转义）。
    """
    parts = []
    current = []
    i = 0
    n = len(path)
    while i < n:
        ch = path[i]
        if ch == '\\':
            if i + 1 < n:
                next_ch = path[i + 1]
                if next_ch == '.' or next_ch == '\\':
                    current.append(next_ch)
                    i += 2
                    continue
                else:
                    current.append(ch)
                    i += 1
                    continue
            else:
                current.append(ch)
                i += 1
                continue
        elif ch == '.':
            parts.append(''.join(current))
            current = []
            i += 1
            continue
        else:
            current.append(ch)
            i += 1
    if current:
        parts.append(''.join(current))
    return parts


# =========================================================
# 统一配置文件访问函数（带文件锁）
# =========================================================

def _access_config_file(
    path: str,
    mode: str = "r",
    config: Optional[dict] = None,
) -> Optional[dict]:
    """
    统一配置文件访问函数，内部使用 _CONFIG_FILE_LOCK 保证原子性
    """
    with _CONFIG_FILE_LOCK:
        if mode == "r":
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except FileNotFoundError:
                return None
            except json.JSONDecodeError:
                return None
        elif mode == "w":
            # ✅ 确保目录存在
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
            return None
        else:
            raise ValueError(f"不支持的配置文件访问模式: {mode}")


# =========================================================
# 内部配置加载/保存函数
# =========================================================

def _get_full_config() -> dict:
    """获取完整配置（包含所有模块）"""
    global _FULL_CONFIG, _CONFIG_FILE_PATH

    if _FULL_CONFIG is not None:
        return _FULL_CONFIG

    # ✅ 直接使用预计算的绝对路径
    if os.path.exists(_CONFIG_FILE_ABSOLUTE_PATH):
        try:
            data = _access_config_file(_CONFIG_FILE_ABSOLUTE_PATH, "r")
            if data is not None:
                _FULL_CONFIG = data
                _CONFIG_FILE_PATH = _CONFIG_FILE_ABSOLUTE_PATH
                print(f"[Config] ✅ 加载配置文件: {_CONFIG_FILE_ABSOLUTE_PATH}")
                return _FULL_CONFIG
        except Exception as e:
            print(f"[Config] ⚠️ 读取配置文件失败: {e}")

    print(f"[Config] ⚠️ 配置文件不存在，使用默认配置")
    try:
        _FULL_CONFIG = json.loads(_DEFAULT_CONFIG)
    except json.JSONDecodeError as e:
        print(f"[Config] ❌ 默认配置格式错误: {e}")
        _FULL_CONFIG = {}
    return _FULL_CONFIG


def _save_full_config():
    """保存完整配置到文件"""
    global _FULL_CONFIG, _CONFIG_FILE_PATH

    if _FULL_CONFIG is None:
        _get_full_config()

    # ✅ 使用预计算的绝对路径
    _CONFIG_FILE_PATH = _CONFIG_FILE_ABSOLUTE_PATH

    # ✅ 确保目录存在
    os.makedirs(os.path.dirname(_CONFIG_FILE_PATH), exist_ok=True)

    try:
        _access_config_file(_CONFIG_FILE_PATH, "w", _FULL_CONFIG)
        print(f"[Config] ✅ 配置已保存: {_CONFIG_FILE_PATH}")
    except Exception as e:
        print(f"[Config] ❌ 保存配置文件失败: {e}")


def _load_full_config_from_file(config_path: str) -> dict:
    """从文件加载完整配置（支持自定义路径）"""
    # ✅ 如果传入的是相对路径，尝试转为绝对路径
    if not os.path.isabs(config_path):
        # 先尝试相对于当前文件目录
        abs_path = os.path.join(_CURRENT_DIR, config_path)
        if os.path.exists(abs_path):
            data = _access_config_file(abs_path, "r")
            if data is not None:
                return data
        # 再尝试相对于当前工作目录
        abs_path = os.path.join(os.getcwd(), config_path)
        if os.path.exists(abs_path):
            data = _access_config_file(abs_path, "r")
            if data is not None:
                return data

    if os.path.exists(config_path):
        data = _access_config_file(config_path, "r")
        if data is not None:
            return data
    return {}


# =========================================================
# 内部工具函数（路径解析/合并/扁平化）
# =========================================================

def _get_nested_value(data: dict, path: str) -> Any:
    """根据路径获取嵌套值（自动处理转义字符）"""
    if not data:
        return None
    keys = _split_path(path)
    current = data
    for key in keys:
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return None
    return current


def _set_nested_value(data: dict, path: str, value: Any) -> Tuple[bool, str]:
    """根据路径设置嵌套值（自动处理转义字符）"""
    keys = _split_path(path)
    current = data
    for i, key in enumerate(keys[:-1]):
        if isinstance(current, dict):
            if key not in current:
                current[key] = {}
            current = current[key]
        else:
            return False, f"路径 '{'.'.join(keys[:i + 1])}' 不是字典类型"

    last_key = keys[-1]
    if isinstance(current, dict):
        current[last_key] = value
        return True, ""
    else:
        return False, f"无法设置 '{last_key}'，父路径不是字典类型"


def _deep_merge(base: dict, updates: dict) -> dict:
    """递归合并字典，支持任意嵌套"""
    for key, value in updates.items():
        if isinstance(value, dict) and key in base and isinstance(base[key], dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def _delete_nested_value(data: dict, path: str) -> Tuple[bool, str]:
    """根据路径删除嵌套值（自动处理转义字符）"""
    keys = _split_path(path)
    current = data
    for i, key in enumerate(keys[:-1]):
        if isinstance(current, dict):
            if key not in current:
                return False, f"路径 '{'.'.join(keys[:i + 1])}' 不存在"
            current = current[key]
        else:
            return False, f"路径 '{'.'.join(keys[:i + 1])}' 不是字典类型"

    last_key = keys[-1]
    if isinstance(current, dict):
        if last_key in current:
            del current[last_key]
            return True, ""
        else:
            return False, f"键 '{last_key}' 不存在"
    else:
        return False, f"无法删除 '{last_key}'，父路径不是字典类型"


def _flatten_dict(data: dict, prefix: str = '') -> dict:
    """将嵌套字典扁平化，键名中的特殊字符会被自动转义"""
    result = {}
    for key, value in data.items():
        escaped_key = escape_path(key)
        new_key = f"{prefix}.{escaped_key}" if prefix else escaped_key
        if isinstance(value, dict) and not isinstance(value, list):
            result.update(_flatten_dict(value, new_key))
        else:
            result[new_key] = value
    return result


# =========================================================
# 公开 API
# =========================================================

def get_config(path: Optional[str] = None, flatten: bool = False, reload: bool = False) -> Any:
    """
    获取配置（支持任意模块）

    Args:
        path: 配置路径，支持点号分隔
        flatten: 是否扁平化返回
        reload: 是否重新加载配置文件
    """
    if reload:
        reload_config()
    if _FULL_CONFIG is None:
        _get_full_config()

    if path is None:
        return _FULL_CONFIG if not flatten else _flatten_dict(_FULL_CONFIG)

    value = _get_nested_value(_FULL_CONFIG, path)

    if isinstance(value, dict) and flatten:
        return _flatten_dict(value)

    return value


def get_agent_config(path: Optional[str] = None, flatten: bool = False, reload: bool = False) -> Any:
    """获取 Agent 模块配置（向后兼容）"""
    if path is None:
        return get_config("agent", flatten=flatten, reload=reload)
    return get_config(f"agent.{path}", flatten=flatten, reload=reload)


def get_all_config() -> dict:
    """获取完整配置（包含所有模块）"""
    if _FULL_CONFIG is None:
        _get_full_config()
    return _FULL_CONFIG.copy()


def reload_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """重新加载配置文件"""
    global _FULL_CONFIG, _CONFIG_FILE_PATH

    try:
        if config_path:
            new_full_config = _load_full_config_from_file(config_path)
            if new_full_config:
                if _FULL_CONFIG is None:
                    _FULL_CONFIG = {}
                _FULL_CONFIG.clear()
                _FULL_CONFIG.update(new_full_config)
                _CONFIG_FILE_PATH = config_path
            else:
                print(f"[Config] ⚠️ 配置文件不存在或为空，使用默认配置")
                reset_result = reset_config_to_default()
                if not reset_result.get("success"):
                    return {"success": False, "message": "创建默认配置失败"}
        else:
            # ✅ 使用预计算的绝对路径
            if os.path.exists(_CONFIG_FILE_ABSOLUTE_PATH):
                data = _access_config_file(_CONFIG_FILE_ABSOLUTE_PATH, "r")
                if data is not None:
                    if _FULL_CONFIG is None:
                        _FULL_CONFIG = {}
                    _FULL_CONFIG.clear()
                    _FULL_CONFIG.update(data)
                    _CONFIG_FILE_PATH = _CONFIG_FILE_ABSOLUTE_PATH
                else:
                    return {"success": False, "message": "配置文件为空或格式错误"}
            else:
                return {"success": False, "message": f"配置文件不存在: {_CONFIG_FILE_ABSOLUTE_PATH}"}

        _init_legacy_config()
        print(f"[Config] 🔄 配置已重新加载")
        return {"success": True, "message": "配置已重新加载"}

    except json.JSONDecodeError as e:
        print(f"[Config] ❌ 配置文件格式错误: {e}")
        return {"success": False, "message": f"配置文件格式错误: {e}"}
    except Exception as e:
        print(f"[Config] ❌ 重新加载配置失败: {e}")
        import traceback
        traceback.print_exc()
        return {"success": False, "message": f"重新加载配置失败: {e}"}


def _collect_delete_paths(updates: dict, prefix: str = "") -> List[str]:
    """收集更新字典中值为 None 的删除路径（点号分隔，自动转义）"""
    paths = []
    for key, value in updates.items():
        # 顶层键含未转义点号视为点号路径，不再把点号转义成字面键
        if not prefix and isinstance(key, str) and _has_unescaped_dot(key):
            escaped_key = key
        else:
            escaped_key = escape_path(key)
        path = f"{prefix}.{escaped_key}" if prefix else escaped_key
        if value is None:
            paths.append(path)
        elif isinstance(value, dict):
            paths.extend(_collect_delete_paths(value, path))
    return paths


def _strip_none(updates: dict) -> dict:
    """剔除更新字典中的 None 值，仅保留需要合并的普通更新"""
    result = {}
    for key, value in updates.items():
        if value is None:
            continue
        elif isinstance(value, dict):
            sub = _strip_none(value)
            if sub:
                result[key] = sub
        else:
            result[key] = value
    return result


def update_config(updates: Dict[str, Any], save_to_file: bool = True) -> Dict[str, Any]:
    """更新配置（支持任意层级）

    值为 None 的键会被当作删除操作，调用 _delete_nested_value 直接从配置中抹除对应字段；
    非 None 值的键保持原有 _deep_merge 递归合并逻辑。
    """
    global _FULL_CONFIG

    if _FULL_CONFIG is None:
        _get_full_config()

    updated_fields = list(updates.keys())
    deleted_fields = []
    failed_fields = []

    print(f"[Config] 收到更新请求: {updates}")

    # 处理值为 None 的删除操作：直接从配置中抹除字段
    for path in _collect_delete_paths(updates):
        success, err = _delete_nested_value(_FULL_CONFIG, path)
        if success:
            deleted_fields.append(path)
        else:
            failed_fields.append(f"{path}: {err}")

    # 非 None 值的普通更新：顶层键含未转义点号（如 "agent.defaults.model"）按
    # 点号路径写入嵌套；其余沿用 _deep_merge 递归合并（支持嵌套字典）。
    merge_updates = _strip_none(updates)
    if merge_updates:
        nested_updates = {}
        for key, value in merge_updates.items():
            if isinstance(key, str) and _has_unescaped_dot(key):
                ok, err = _set_nested_value(_FULL_CONFIG, key, value)
                if not ok:
                    failed_fields.append(f"{key}: {err}")
            else:
                nested_updates[key] = value
        if nested_updates:
            _deep_merge(_FULL_CONFIG, nested_updates)

    if save_to_file and updated_fields:
        _save_full_config()
        _init_legacy_config()

    return {
        "success": True,
        "updated_fields": updated_fields,
        "deleted_fields": deleted_fields,
        "failed_fields": failed_fields,
        "message": f"成功更新 {len(updated_fields)} 个字段"
    }


def reset_config_to_default() -> Dict[str, Any]:
    """重置配置为默认值"""
    global _FULL_CONFIG, _CONFIG_FILE_PATH

    try:
        default_full_config = json.loads(_DEFAULT_CONFIG)
    except json.JSONDecodeError as e:
        return {"success": False, "message": f"默认配置格式错误: {e}"}

    if _FULL_CONFIG is None:
        _FULL_CONFIG = {}

    _FULL_CONFIG.clear()
    _FULL_CONFIG.update(default_full_config)

    try:
        _save_full_config()
    except Exception as e:
        print(f"[Config] ⚠️ 保存配置文件失败: {e}")

    _init_legacy_config()

    return {
        "success": True,
        "message": "配置已重置为默认值",
        "data": _FULL_CONFIG.copy()
    }


# =========================================================
# 向后兼容：初始化旧配置变量
# =========================================================

def _init_legacy_config():
    """初始化旧的配置变量（向后兼容）"""
    global _CONFIG, ROOT_DIR, TOOLS_DIR, CONVERSATIONS_DIR, LOGS_DIR, DEFAULT_ROOT_DIR
    global EXECUTOR_RETRY_CNT_MAX, VERIFY_CNT_MAX, MAX_TOOL_ITERATIONS, PERSIST_SIZE_THRESHOLD
    global MAX_DEPTH, MAX_REPLAN_LIMIT
    global DEFAULT_MODEL, DEFAULT_THINKING, DEFAULT_TEMPERATURE, DEFAULT_MAX_TOKENS, DEFAULT_TOP_P
    global LOG_LEVEL, ENABLE_THINKING_LOG

    full_config = _get_full_config()
    agent_config = full_config.get("agent", {})
    _CONFIG = agent_config

    # 根目录配置
    root_config = agent_config.get("root", {})
    # ✅ 跨平台默认工作目录（从 config.json 读取，默认值保持与原硬编码常量一致）
    _default_root_dir = root_config.get("default_root_dir", "./agentspace")
    _default_workspace_dir = root_config.get("default_workspace_dir", "")
    DEFAULT_ROOT_DIR = get_config(
        "agent.root.default_root_dir",
        "./agentspace"
    )
    DEFAULT_WORKSPACE_DIR = get_config(
        "agent.root.default_workspace_dir",
        "./temp"
    )
    ROOT_DIR = Path(os.environ.get("MYAGENT_DATA_DIR", DEFAULT_ROOT_DIR))
    TOOLS_DIR = ROOT_DIR / "tools"
    CONVERSATIONS_DIR = ROOT_DIR / "conversations"
    LOGS_DIR = ROOT_DIR / "logs"

    # 执行器配置
    executor_config = agent_config.get("executor", {})
    EXECUTOR_RETRY_CNT_MAX = executor_config.get("max_retries", 5)
    VERIFY_CNT_MAX = executor_config.get("max_verify_retries", 3)
    MAX_TOOL_ITERATIONS = executor_config.get("max_tool_iterations", 50)
    PERSIST_SIZE_THRESHOLD = executor_config.get("persist_size_threshold", 16 * 1024)

    # 规划器配置
    planner_config = agent_config.get("planner", {})
    MAX_DEPTH = planner_config.get("max_depth", 5)
    MAX_REPLAN_LIMIT = planner_config.get("max_replan_limit", 10)

    # 默认值
    defaults_config = agent_config.get("defaults", {})
    DEFAULT_MODEL = defaults_config.get("model", "deepseek-v4-flash")
    DEFAULT_THINKING = defaults_config.get("thinking", True)
    DEFAULT_TEMPERATURE = defaults_config.get("temperature", 0.7)
    DEFAULT_MAX_TOKENS = defaults_config.get("max_tokens", 4096)
    DEFAULT_TOP_P = defaults_config.get("top_p", 0.95)

    # 日志配置
    log_config = agent_config.get("logging", {})
    LOG_LEVEL = log_config.get("level", "INFO")
    ENABLE_THINKING_LOG = log_config.get("enable_thinking_log", True)

    # 确保目录存在
    for d in [TOOLS_DIR, CONVERSATIONS_DIR, LOGS_DIR]:
        d.mkdir(parents=True, exist_ok=True)

    def_work_dir = resolve_platform_path(get_config("agent.root.default_workspace_dir"), fallback="") or "暂无"
    print(f"默认工作目录: {def_work_dir}")

# 初始化
_init_legacy_config()


# =========================================================
# 辅助函数（向后兼容）
# =========================================================

def get_conversation_path(session_id: str) -> str:
    """获取会话文件路径"""
    return str(CONVERSATIONS_DIR / f"{session_id}.json")


def get_tools_path(filename: str = "") -> str:
    """获取工具文件路径"""
    if filename:
        return str(TOOLS_DIR / filename)
    return str(TOOLS_DIR)


def reset_root_dir(new_root: str):
    """重置根目录（用于测试）"""
    global ROOT_DIR, TOOLS_DIR, CONVERSATIONS_DIR, LOGS_DIR
    ROOT_DIR = Path(new_root)
    TOOLS_DIR = ROOT_DIR / "tools"
    CONVERSATIONS_DIR = ROOT_DIR / "conversations"
    LOGS_DIR = ROOT_DIR / "logs"
    for d in [TOOLS_DIR, CONVERSATIONS_DIR, LOGS_DIR]:
        d.mkdir(parents=True, exist_ok=True)