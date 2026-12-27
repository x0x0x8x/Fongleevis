#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Fongleevis Agent Launcher
自动检测环境、创建项目根目录 .venv、安装依赖、初始化 .env 并启动 Agent。

约定：
- 虚拟环境固定放在仓库根目录 `.venv/`（已被 .gitignore 忽略）。
- 仅在 requirements 文件内容哈希变化时重新执行 pip install，重复启动不重复装包。
- `.env` 缺失或密钥仍是占位符时，自动生成随机 SFA_SECRET_KEY，保证首次运行可启动。
- 安装依赖失败直接以非零码退出，不带残缺环境硬起服务；非交互终端不阻塞 input()。
"""

import hashlib
import os
import secrets
import subprocess
import sys
from pathlib import Path

VENV_DIR_NAME = ".venv"
ENV_PLACEHOLDER = "replace-with-strong-random-secret"


def _info(msg):  print(f"[INFO] {msg}", flush=True)
def _ok(msg):    print(f"[OK] {msg}", flush=True)
def _warn(msg):  print(f"[WARN] {msg}", flush=True)
def _err(msg):   print(f"[ERROR] {msg}", flush=True)


def project_root() -> Path:
    return Path(__file__).resolve().parent


def get_venv_paths(root: Path | None = None):
    root = root or project_root()
    venv_dir = root / VENV_DIR_NAME
    if sys.platform.startswith("win"):
        python_exe = venv_dir / "Scripts" / "python.exe"
    else:
        python_exe = venv_dir / "bin" / "python"
    return venv_dir, python_exe


def check_venv_support() -> bool:
    """同时检查 venv 与 ensurepip（Ubuntu 缺 python3-venv 时 import venv 仍可能成功）。"""
    try:
        import venv  # noqa: F401
        import ensurepip  # noqa: F401
        return True
    except ImportError:
        return False


def print_venv_install_hint() -> None:
    _err("当前 Python 缺少 venv/ensurepip 支持（无法自动创建带 pip 的虚拟环境）。")
    if sys.platform.startswith("linux"):
        ver = f"python{sys.version_info.major}.{sys.version_info.minor}-venv"
        _err(f"Ubuntu/Debian 请执行: sudo apt update && sudo apt install -y python3-venv {ver}")


def create_venv(venv_dir: Path) -> bool:
    py_in_venv = venv_dir / ("Scripts/python.exe" if sys.platform.startswith("win") else "bin/python")
    if py_in_venv.exists():
        _info(f"虚拟环境已存在，复用: {venv_dir}")
        return True
    _info(f"创建虚拟环境: {venv_dir}")
    res = subprocess.run(
        [sys.executable, "-m", "venv", str(venv_dir)],
        capture_output=True, text=True, timeout=180,
    )
    if res.returncode != 0:
        _err(f"创建虚拟环境失败:\n{res.stdout}\n{res.stderr}")
        return False
    _ok("虚拟环境创建成功")
    return True


def get_requirements_file(root: Path | None = None) -> Path:
    root = root or project_root()
    if sys.platform.startswith("win"):
        candidate = root / "requirements_windows.txt"
    else:
        candidate = root / "requirements_linux.txt"
    if candidate.exists():
        return candidate
    return root / "requirements.txt"


def _requirements_hash(req_file: Path) -> str:
    return hashlib.sha256(req_file.read_bytes()).hexdigest()


def install_dependencies(python_exe: Path, root: Path | None = None, force: bool = False) -> bool:
    root = root or project_root()
    req_file = get_requirements_file(root)
    if not req_file.exists():
        _err(f"未找到依赖文件: {req_file}")
        return False

    marker = python_exe.parent.parent / ".deps_fingerprint"
    digest = _requirements_hash(req_file)
    if not force and marker.exists() and marker.read_text(encoding="utf-8").strip() == digest:
        _ok(f"依赖未变化，跳过 pip install（如需强制重装: 删除 {marker.name}）")
        return True

    _info(f"安装依赖（{req_file.name}）...")
    cmd = [str(python_exe), "-m", "pip", "install", "--retries", "5", "--timeout", "120", "-r", str(req_file)]
    res = subprocess.run(cmd)
    if res.returncode != 0:
        _err("依赖安装失败，已停止启动。请检查网络/代理后重试。")
        if not os.environ.get("PIP_INDEX_URL"):
            _err("国内网络可使用镜像源: PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple python launcher.py")
        return False

    marker.write_text(digest + "\n", encoding="utf-8")
    _ok("依赖安装完成")
    return True


def ensure_framework_env(root: Path | None = None) -> Path:
    """确保 fastapi_framework/.env 存在且 SFA_SECRET_KEY 为真实随机值（不覆盖用户已有有效密钥）。"""
    root = root or project_root()
    fw = root / "fastapi_framework"
    env_file = fw / ".env"
    example = fw / ".env.example"

    if not env_file.exists():
        content = example.read_text(encoding="utf-8") if example.exists() else "SFA_SECRET_KEY=\nSFA_DEBUG=0\n"
        env_file.write_text(content, encoding="utf-8")

    lines = env_file.read_text(encoding="utf-8").splitlines()
    found = False
    changed = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("SFA_SECRET_KEY="):
            found = True
            val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            if not val or val == ENV_PLACEHOLDER:
                lines[i] = f"SFA_SECRET_KEY={secrets.token_hex(32)}"
                changed = True
            break
    if not found:
        lines.append(f"SFA_SECRET_KEY={secrets.token_hex(32)}")
        changed = True

    if changed:
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _ok(f"已初始化随机 SFA_SECRET_KEY -> {env_file}")
    else:
        _info(f".env 已存在且密钥有效，保持不变: {env_file}")
    return env_file


def find_entry_file(root: Path | None = None) -> str | None:
    root = root or project_root()
    for entry in ("run.py", "main.py"):
        if (root / entry).exists():
            return entry
    return None


def main() -> int:
    root = project_root()
    print("=" * 56)
    print("  Fongleevis Agent Launcher")
    print(f"  Python: {sys.version.split()[0]} | OS: {sys.platform} | Dir: {root}")
    print("=" * 56)

    if sys.version_info < (3, 10):
        _err("需要 Python 3.10 或更高版本。")
        return 2
    if not check_venv_support():
        print_venv_install_hint()
        return 2

    if not create_venv(get_venv_paths(root)[0]):
        return 1
    _, python_exe = get_venv_paths(root)
    if not python_exe.exists():
        _err(f"虚拟环境解释器不存在: {python_exe}")
        return 1

    if not install_dependencies(python_exe, root):
        return 1

    ensure_framework_env(root)

    entry = find_entry_file(root)
    if not entry:
        _err("未找到入口文件 run.py")
        return 1

    port = os.environ.get("PORT", "5000")
    _info(f"启动服务: http://localhost:{port}/agent （健康检查: /agent/health）")
    print("-" * 56, flush=True)
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run([str(python_exe), entry], cwd=str(root), env=env)
        return proc.returncode
    except KeyboardInterrupt:
        _info("收到 Ctrl+C，服务已停止")
        return 0


if __name__ == "__main__":
    sys.exit(main())
