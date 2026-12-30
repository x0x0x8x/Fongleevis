# -*- coding: utf-8 -*-
"""ConfigGuard：启动期配置环境校验。

背景：配置里的目录、模型名等与运行环境强相关（例如 Windows 配置里指向当前机器
根本不存在的盘符 H:\\...）。这类问题若不提前暴露，会在运行期以「日志静默丢失 /
模型调用失败」的形式出现，很难定位。

行为：
- 启动时（``app.agent`` 包导入）扫描一次完整配置并打印报告；
- 每次会话操作前按 config.json 内容哈希自动重扫（避免文件系统 mtime 粒度漏判）：外部改配置或调用
  ``/agent/config/reload`` 修好之后立即解除阻断，无需重启；
- 存在 ``severity="error"`` 的问题时：打印明确警告，并禁止会话操作
  （HTTP 层返回 503 / CLI 直接退出）；配置接口、健康检查、技能管理保持可用，
  方便就地修复；
- ``severity="warning"`` 仅提示不阻断（例如 Linux 下残留 Windows 盘符路径，
  运行期由 ``resolve_platform_path`` 回退到默认值）。
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import agent_config

# 形如 E:\... / E:/... / \\server\share 的 Windows 绝对路径
_WIN_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
# 盘符路径（用于定位盘符根）
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:[\\/]|$)")

# 已知路径类配置键 -> 策略
#   dir         需要可创建/可写（不存在但祖先存在且可写即可）
#   existing_dir 配置后必须真实存在且为目录
#   optional    允许不存在，但所在盘符/根必须可用
_PATH_POLICIES: Dict[str, str] = {
    "ai_router.logging.persist_path": "dir",
    "agent.logging.goal_orchestrator_log_path": "dir",
    "agent.root.default_root_dir": "dir",
    "agent.root.default_workspace_dir": "dir",
    "agent.memory.model_cache_dir": "dir",
    "agent.memory.docstore_dir": "dir",
    "agent.safety.readonly_path": "existing_dir",
    "agent.safety.restricted_path": "optional",
}

# 不参与通用路径扫描的字符串键（值是命令/配置片段而非纯路径）
_GENERIC_SCAN_SKIP_KEYS: set = set()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class ConfigIssue:
    key: str
    value: Any
    code: str
    severity: str  # "error" | "warning"
    message: str
    hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "hint": self.hint,
        }


@dataclass
class ConfigGuardState:
    issues: List[ConfigIssue] = field(default_factory=list)
    scanned_at: str = ""
    config_path: str = ""
    config_mtime: Optional[int] = None
    config_sig: Optional[str] = None
    reload_error: str = ""

    @property
    def errors(self) -> List[ConfigIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> List[ConfigIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def blocked(self) -> bool:
        return bool(self.errors)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "ok": not self.blocked,
            "blocked": self.blocked,
            "scanned_at": self.scanned_at,
            "config_path": self.config_path,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "issues": [i.to_dict() for i in self.issues],
        }


# =========================================================
# 配置读取辅助
# =========================================================

def _dig(config: Dict[str, Any], key: str) -> Tuple[bool, Any]:
    """按点号路径取值，返回 (是否存在, 值)。"""
    cur: Any = config
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _iter_string_leaves(config: Any, prefix: str = "") -> Iterable[Tuple[str, str]]:
    """递归遍历配置里的字符串叶节点（仅走 dict，不进 list）。"""
    if isinstance(config, dict):
        for k, v in config.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            yield from _iter_string_leaves(v, sub)
    elif isinstance(config, str):
        yield prefix, config


def _nearest_existing(path_str: str) -> Optional[str]:
    p = os.path.abspath(os.path.expanduser(path_str))
    while True:
        if os.path.exists(p):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


# =========================================================
# 路径类校验
# =========================================================

def _check_path_config(key: str, value: Any, policy: str, is_windows: bool) -> List[ConfigIssue]:
    """校验一个路径类配置项。空值按「使用默认值」处理，不报错。"""
    issues: List[ConfigIssue] = []
    if value is None:
        return issues
    if not isinstance(value, str):
        issues.append(ConfigIssue(
            key, value, "path_type", "error",
            f"路径配置必须是字符串，当前是 {type(value).__name__}",
            "改成合法的目录路径字符串",
        ))
        return issues

    text = value.strip()
    if not text:
        return issues

    # --- 其他平台上残留的 Windows 绝对路径：平台回退，仅警告 ---
    if not is_windows and _WIN_ABS_RE.match(text):
        issues.append(ConfigIssue(
            key, value, "foreign_windows_path", "warning",
            f"当前平台 {sys.platform} 上配置的是 Windows 路径 {text!r}，将按跨平台规则忽略并回退默认值",
            "可忽略；若希望在本平台生效，请改成当前平台存在的绝对路径",
        ))
        return issues

    # --- UNC 网络路径不探测（避免网络挂载阻塞启动），只提示 ---
    if text.startswith("\\\\"):
        issues.append(ConfigIssue(
            key, value, "unc_path_unchecked", "warning",
            f"配置的是 UNC 网络路径 {text!r}，启动校验未探测其可达性",
            "请确认服务运行账号对网络共享有读写权限",
        ))
        return issues

    # --- Windows 盘符存在性 ---
    if is_windows:
        m = _WIN_DRIVE_RE.match(text)
        if m:
            drive_root = f"{m.group(1).upper()}:\\"
            if not os.path.exists(drive_root):
                issues.append(ConfigIssue(
                    key, value, "path_drive_missing", "error",
                    f"盘符 {drive_root} 在本机不存在，配置路径 {text!r} 无法访问",
                    "改为本机存在的目录（如项目内相对路径 ./log，或把盘符换成当前存在的盘），"
                    "或删除该配置改用默认值",
                ))
                return issues

    resolved = text if os.path.isabs(text) else os.path.join(agent_config.PROJECT_ROOT, text)
    resolved = os.path.abspath(os.path.expanduser(resolved))

    # --- 只读引用目录：必须真实存在且是目录 ---
    if policy == "existing_dir":
        if not os.path.exists(resolved):
            issues.append(ConfigIssue(
                key, value, "path_missing", "error",
                f"配置目录不存在：{resolved}",
                "创建该目录，或把配置改成当前存在的目录",
            ))
        elif not os.path.isdir(resolved):
            issues.append(ConfigIssue(
                key, value, "path_not_dir", "error",
                f"配置路径不是目录：{resolved}",
                "改成一个目录路径",
            ))
        return issues

    # --- dir / optional：找到最近存在的祖先，判断可达性与可写性 ---
    near = _nearest_existing(resolved)
    if near is None:
        issues.append(ConfigIssue(
            key, value, "path_unreachable", "error",
            f"配置路径没有任何一层上级目录存在：{resolved}",
            "改成当前机器存在的目录",
        ))
        return issues
    if not os.path.isdir(near):
        issues.append(ConfigIssue(
            key, value, "path_not_dir", "error",
            f"配置路径的上级 {near} 不是目录，无法创建/访问 {resolved}",
            "改成一个目录路径",
        ))
        return issues
    if policy == "dir" and not os.access(near, os.W_OK):
        issues.append(ConfigIssue(
            key, value, "path_not_writable", "error",
            f"配置目录不可写：{near}（无法创建/写入 {resolved}）",
            "换一个当前账号可写的目录，或修正目录权限",
        ))
    return issues


# =========================================================
# 模型 / 鉴权引用校验
# =========================================================

def _check_model_refs(config: Dict[str, Any]) -> List[ConfigIssue]:
    issues: List[ConfigIssue] = []

    _, models = _dig(config, "ai_router.models")
    if not isinstance(models, dict) or not models:
        issues.append(ConfigIssue(
            "ai_router.models", models, "models_missing", "error",
            "未配置任何可用模型（ai_router.models 为空或缺失）",
            "在 ai_router.models 中定义至少一个模型",
        ))
        return issues

    _, default_model = _dig(config, "agent.defaults.model")
    if not isinstance(default_model, str) or not default_model.strip():
        issues.append(ConfigIssue(
            "agent.defaults.model", default_model, "default_model_missing", "error",
            "未配置默认模型 agent.defaults.model",
            f"设为 ai_router.models 中的某个模型，例如 {sorted(models.keys())[0]!r}",
        ))
        return issues
    default_model = default_model.strip()

    model_cfg = models.get(default_model)
    if not isinstance(model_cfg, dict):
        issues.append(ConfigIssue(
            "agent.defaults.model", default_model, "default_model_unknown", "error",
            f"默认模型 {default_model!r} 不存在于 ai_router.models",
            f"改为已定义的模型之一：{', '.join(sorted(models.keys()))}",
        ))
        return issues

    base_url = model_cfg.get("base_url")
    if not (isinstance(base_url, str) and base_url.startswith(("http://", "https://"))):
        issues.append(ConfigIssue(
            f"ai_router.models.{default_model}.base_url", base_url,
            "model_base_url_invalid", "error",
            f"默认模型 {default_model!r} 的 base_url 不是合法的 http(s) 地址",
            "补全或修正该模型的 base_url",
        ))

    auth_name = model_cfg.get("auth")
    if auth_name:
        _, auth_map = _dig(config, "ai_router.auth")
        token = auth_map.get(auth_name) if isinstance(auth_map, dict) else None
        text = token.strip() if isinstance(token, str) else ""
        if not text or text.upper().startswith("YOUR_"):
            issues.append(ConfigIssue(
                f"ai_router.auth.{auth_name}", token if token is not None else "<缺失>",
                "model_auth_invalid", "error",
                f"默认模型 {default_model!r} 引用的鉴权 {auth_name!r} 缺失或仍是占位符",
                "在 ai_router.auth 中填入真实密钥，或把 agent.defaults.model 换成鉴权可用的模型",
            ))
    return issues


# =========================================================
# 纯函数式扫描入口（便于单测）
# =========================================================

def scan_config(config: Dict[str, Any], *, is_windows: Optional[bool] = None) -> List[ConfigIssue]:
    """扫描完整配置，返回与环境不匹配的问题列表（error 阻断会话 / warning 仅提示）。"""
    issues: List[ConfigIssue] = []
    if not isinstance(config, dict) or not config:
        issues.append(ConfigIssue(
            "<config>", config, "config_empty", "error",
            "配置为空或格式非法",
            "检查 config.json 是否为合法 JSON 对象",
        ))
        return issues

    win = agent_config.IS_WINDOWS if is_windows is None else bool(is_windows)

    # 1) 已知路径键
    handled = set()
    for key, policy in _PATH_POLICIES.items():
        exists, value = _dig(config, key)
        handled.add(key)
        if exists:
            issues.extend(_check_path_config(key, value, policy, win))

    # 2) 通用扫描：其余看起来是 Windows 绝对路径的字符串值也做一遍盘符/可达性检查
    for key, value in _iter_string_leaves(config):
        if key in handled or key in _GENERIC_SCAN_SKIP_KEYS:
            continue
        text = value.strip()
        if _WIN_ABS_RE.match(text):
            handled.add(key)
            # 未知语义的角色按 optional 检查（不要求存在，但盘符必须可用）
            issues.extend(_check_path_config(key, value, "optional", win))

    # 3) 默认模型 / 鉴权引用
    issues.extend(_check_model_refs(config))
    return issues


# =========================================================
# 全局状态：启动扫描 / 按 mtime 自动重扫 / 报告
# =========================================================

_lock = threading.RLock()
_state: Optional[ConfigGuardState] = None
_printed_signature: Optional[Tuple] = None


def _config_file_path() -> str:
    return getattr(agent_config, "_CONFIG_FILE_ABSOLUTE_PATH", "") or ""


def _file_mtime_ns(path: str) -> Optional[int]:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _file_signature(path: str) -> Optional[str]:
    """按文件内容计算 sha256 指纹。

    Linux 内核 coarse clock 下同一 jiffy 内连续两次写文件 st_mtime_ns 完全相同，
    仅按 mtime 判断会漏掉外部改配置；内容哈希不受文件系统时间戳粒度限制。
    """
    try:
        with open(path, "rb") as fp:
            return hashlib.sha256(fp.read()).hexdigest()
    except OSError:
        return None


def _issue_line(issue: ConfigIssue) -> str:
    line = f"  - [{issue.severity.upper()}] {issue.key} = {issue.value!r}：{issue.message}"
    if issue.hint:
        line += f"（建议：{issue.hint}）"
    return line


def format_report(state: ConfigGuardState) -> str:
    """把状态渲染成便于日志/终端阅读的多行文本。"""
    lines: List[str] = []
    if state.blocked:
        lines.append(
            f"[ConfigGuard] 配置与当前运行环境不匹配：{len(state.errors)} 项错误、"
            f"{len(state.warnings)} 项警告，会话操作已禁止"
        )
    elif state.warnings:
        lines.append(f"[ConfigGuard] 配置与当前运行环境存在差异：{len(state.warnings)} 项警告（不阻断会话）")
    else:
        lines.append("[ConfigGuard] 配置环境校验通过")
    for issue in state.issues:
        lines.append(_issue_line(issue))
    if state.blocked:
        lines.append(
            f"[ConfigGuard] 配置文件：{state.config_path}。修正后自动重新扫描生效"
            "（也可调用 POST /agent/config/reload），无需重启；配置/健康检查接口始终可用"
        )
    return "\n".join(lines)


def format_user_issues(issues: Iterable[ConfigIssue], limit: int = 5) -> str:
    """把问题列表渲染成面向用户的具体说明：`键：问题（建议：修正方式）`。"""
    items = list(issues)
    parts: List[str] = []
    for issue in items[:limit]:
        seg = f"{issue.key}：{issue.message}"
        if issue.hint:
            seg += f"（建议：{issue.hint}）"
        parts.append(seg)
    if len(items) > limit:
        parts.append(f"…另有 {len(items) - limit} 项")
    return "；".join(parts)


def format_block_message(state: ConfigGuardState) -> str:
    """一行式阻断原因（含具体出错的配置键与修正建议；CLI / HTTP 503 用）。"""
    brief = format_user_issues(state.errors, limit=5)
    return f"配置校验未通过（{len(state.errors)} 项错误），已禁止会话操作：{brief}"


def _signature(state: ConfigGuardState) -> Tuple:
    return (
        state.blocked,
        state.reload_error,
        tuple((i.severity, i.key, i.code) for i in state.issues),
    )


def _print_report(state: ConfigGuardState) -> None:
    global _printed_signature
    sig = _signature(state)
    if sig == _printed_signature:
        return
    _printed_signature = sig
    print(format_report(state), flush=True)


def scan_now(*, reload_if_changed: bool = True, print_report: bool = True) -> ConfigGuardState:
    """立即扫描一次配置并更新全局状态。"""
    global _state
    with _lock:
        path = _config_file_path()
        mtime = _file_mtime_ns(path)
        sig = _file_signature(path)
        prev = _state
        reload_error = ""
        issues: List[ConfigIssue] = []

        if prev is not None and reload_if_changed and sig != prev.config_sig:
            result = agent_config.reload_config(None)
            if not isinstance(result, dict) or not result.get("success"):
                reload_error = str(result.get("message") if isinstance(result, dict) else result)

        if reload_error:
            issues.append(ConfigIssue(
                "<config.json>", path, "config_reload_failed", "error",
                f"配置文件无法重新加载：{reload_error}",
                "确认 config.json 为合法 JSON 且可读后重试（POST /agent/config/reload）",
            ))
        else:
            try:
                config = agent_config.get_all_config() or {}
            except Exception as exc:  # noqa: BLE001
                issues.append(ConfigIssue(
                    "<config.json>", path, "config_load_failed", "error",
                    f"配置读取失败：{exc}",
                    "检查 config.json 是否为合法 JSON 对象",
                ))
            else:
                issues = scan_config(config)

        state = ConfigGuardState(
            issues=issues,
            scanned_at=_now(),
            config_path=path,
            config_mtime=mtime,
            config_sig=sig,
            reload_error=reload_error,
        )
        _state = state
        if print_report:
            _print_report(state)
        return state


def get_state(*, auto_refresh: bool = True) -> ConfigGuardState:
    """获取当前校验状态；配置文件内容变化时自动重扫（修好配置即解除阻断）。"""
    global _state
    state = _state
    if state is None:
        return scan_now()
    if auto_refresh:
        with _lock:
            if _file_signature(_config_file_path()) != state.config_sig:
                return scan_now()
            return state
    return state


def is_blocked() -> bool:
    return get_state().blocked
