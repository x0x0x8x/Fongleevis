# -*- coding: utf-8 -*-
"""桌面发行版（PyInstaller --onedir）独立启动入口。

与面向源码部署的 ``launcher.py`` / ``run.py`` 不同：
1. 不创建 venv、不调用 pip（依赖已随包分发）；
2. 可写数据全部放在外置 ``data/`` 目录（默认与可执行文件同级），首次启动从只读 ``seed``
   目录播种，后续重启绝不覆盖用户已有的配置、``.env``、技能脚本与注册 JSON；
3. 默认监听 ``127.0.0.1``（避免局域网暴露与 Windows 防火墙弹窗），端口被占用时自动顺延；
4. 支持 ``--self-test`` 自检模式：验证外置路径、原生文档库、记忆库 SQLite/FAISS 与 shell 技能。
"""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Optional

ENV_DATA_DIR = "MYAGENT_RUNTIME_DATA_DIR"
ENV_SKILLS_DIR = "MYAGENT_SKILLS_DIR"

# 外置到 data/skills 下的技能子包目录（与 base_skills.json / dynamic_skills.json 对应）
SKILL_SUBDIRS = ("shell", "fileio", "browser", "mobile_ctrl")


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


def _source_api_dir() -> Path:
    return _repo_root() / "fastapi_framework" / "app" / "agent" / "api"


def resolve_data_dir(cli_data_dir: Optional[str] = None) -> Path:
    if cli_data_dir:
        return Path(cli_data_dir).expanduser().resolve()
    env_val = (os.environ.get(ENV_DATA_DIR) or "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    if is_frozen():
        return Path(sys.executable).resolve().parent / "data"
    return _repo_root() / "data"


def _read_env_file_into_environ(env_path: Path) -> None:
    """把 .env 键值写入 os.environ（不覆盖已有环境变量，与框架 setdefault 语义一致）。"""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip("\"'")
        if k:
            os.environ.setdefault(k, v)


def _collect_seed_dirs(data_dir: Path, seed_dir: Optional[Path]) -> Dict[str, Path]:
    """返回 {config.json, registry.json, skills} 的来源目录；兼容 frozen 与源码运行。"""
    bundle = Path(getattr(sys, "_MEIPASS", "")) if is_frozen() else Path()
    # 源码模式下允许直接从仓库原始文件播种（方便 python desktop_entry.py 本地验证）
    api_dir = _source_api_dir()
    return {
        "seed_dir": seed_dir if seed_dir is not None else (bundle / "seed"),
        "config_candidates": [
            *( [seed_dir / "config.json"] if seed_dir is not None else [] ),
            *( [bundle / "seed" / "config.json"] if is_frozen() else [] ),
            api_dir / "config.json",
            api_dir / "config.example.json",
        ],
        "registry_candidates": [
            *( [seed_dir / "registry.json"] if seed_dir is not None else [] ),
            *( [bundle / "seed" / "registry.json"] if is_frozen() else [] ),
            _repo_root() / "fastapi_framework" / "registry.json",
        ],
        "skills_candidates": [
            *( [seed_dir / "skills"] if seed_dir is not None else [] ),
            *( [bundle / "seed" / "skills"] if is_frozen() else [] ),
            api_dir / "skill_manager",
        ],
    }


def _first_existing(paths) -> Optional[Path]:
    for p in paths:
        if p and p.exists():
            return p
    return None


def prepare_external_data(
    data_dir: Path,
    seed_dir: Optional[Path] = None,
) -> Path:
    """初始化外置 data 目录并设置运行环境变量；幂等，绝不覆盖已有用户文件。"""
    data_dir = data_dir.resolve()
    src = _collect_seed_dirs(data_dir, seed_dir)

    for sub in ("log", "temp", "model_cache", "docstore_data", "agentspace", "secure_root", "skills"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    # 1. .env：首次生成强随机 SFA_SECRET_KEY
    env_path = data_dir / ".env"
    if not env_path.exists():
        env_path.write_text(f"SFA_SECRET_KEY={secrets.token_hex(32)}\n", encoding="utf-8")
    _read_env_file_into_environ(env_path)
    if not os.environ.get("SFA_SECRET_KEY"):
        raise RuntimeError(f"SFA_SECRET_KEY 未配置且无法从 {env_path} 读取")

    # 2. config.json：首次从种子复制
    cfg_path = data_dir / "config.json"
    if not cfg_path.exists():
        cfg_src = _first_existing(src["config_candidates"])
        if cfg_src is None:
            raise FileNotFoundError("找不到 config.json 种子文件，无法初始化外置配置")
        shutil.copy2(str(cfg_src), str(cfg_path))

    # 3. registry.json：首次从种子复制（框架 SubsiteRegistry 读取用）
    reg_path = data_dir / "registry.json"
    if not reg_path.exists():
        reg_src = _first_existing(src["registry_candidates"])
        if reg_src is not None:
            shutil.copy2(str(reg_src), str(reg_path))

    # 4. skills/：仅首次（base_skills.json 不存在时）整体播种，之后完全交给用户编辑
    skills_dir = data_dir / "skills"
    if not (skills_dir / "base_skills.json").exists():
        sk_src = _first_existing(src["skills_candidates"])
        if sk_src is None:
            raise FileNotFoundError("找不到技能种子目录，无法初始化外置 skills/")
        for json_name in ("base_skills.json", "dynamic_skills.json", "mcp_servers.json"):
            jf = sk_src / json_name
            if jf.is_file():
                shutil.copy2(str(jf), str(skills_dir / json_name))
        for sub in SKILL_SUBDIRS:
            sub_src = sk_src / sub
            if sub_src.is_dir():
                shutil.copytree(
                    str(sub_src),
                    str(skills_dir / sub),
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "test_*.py"),
                )

    os.environ[ENV_DATA_DIR] = str(data_dir)
    os.environ[ENV_SKILLS_DIR] = str(skills_dir)
    os.chdir(str(data_dir))
    return data_dir


def find_available_port(host: str, start_port: int, max_tries: int = 20) -> int:
    for p in range(start_port, start_port + max_tries):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, p))
            return p
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError(f"端口 {start_port}~{start_port + max_tries - 1} 均被占用")


def run_self_test(data_dir: Path) -> int:
    """在冻结包内验证关键运行时能力；成功打印 SELF_TEST_OK 并返回 0。"""
    try:
        if not is_frozen():
            ff = str(_repo_root() / "fastapi_framework")
            if ff not in sys.path:
                sys.path.insert(0, ff)

        from app.agent.api import agent_config, config_guard
        from app.agent.api.memory_manager_src import ai_memory
        from app.agent.api.docstore import docpipe, store  # noqa: F401  验证文档解析顶层依赖可导入
        from app.agent import routes

        data_str = str(data_dir)
        # 1. 配置路径必须指向外置 data/config.json
        cfg_file = os.path.abspath(agent_config._CONFIG_FILE_ABSOLUTE_PATH)
        assert os.path.dirname(cfg_file) == data_str, f"config path mismatch: {cfg_file}"
        assert os.path.isfile(cfg_file), f"config.json missing: {cfg_file}"

        # 2. 记忆库默认路径必须在 data/ 下，且 SQLite + hash 编码器可写可读
        db_path = os.path.abspath(ai_memory.DEFAULT_AI_DB_PATH)
        assert os.path.dirname(db_path) == data_str, f"db path mismatch: {db_path}"
        eng = ai_memory.AIMemoryEngine(
            "selftest_space", db_path=os.path.join(data_str, "selftest_memory.db"),
            encoder_prefer="hash", degrade_warning=False,
        )
        try:
            eid = eng.add_event(raw_content="packaged memory selftest event")
            assert eid > 0
        finally:
            eng.close()

        # 3. 文档解析核心原生/三方库在冻结环境可用
        import pymupdf
        pdf = pymupdf.open()
        page = pdf.new_page()
        page.insert_text((72, 72), "pdf selftest ok")
        assert "pdf selftest ok" in page.get_text()
        pdf.close()

        from docx import Document
        import io
        buf = io.BytesIO()
        Document().save(buf)
        assert len(buf.getvalue()) > 0

        from ruamel.yaml import YAML
        yaml = YAML()
        assert yaml.load("a: 1\nb: [x, y]\n")["b"] == ["x", "y"]

        # 4. ConfigGuard 扫描不因外置相对路径误报阻断（占位 key 阻断属预期，这里只查路径类 error）
        path_errors = [
            i for i in config_guard.scan_now().errors
            if str(getattr(i, "code", "")).startswith("path_")
        ]
        assert not path_errors, f"path config_guard errors: {path_errors}"

        # 5. 外置技能加载与 shell 实际执行
        from app.agent.api.skill_manager.skill_main import skill_manager as sm
        loaded = {k: v for k, v in sm.all_skills.items() if k in ("shell", "fileio")}
        assert "shell" in loaded and "fileio" in loaded, f"skills not loaded: {list(loaded)}"
        for name, sk in loaded.items():
            p = getattr(sk, "_path", "") or ""
            assert os.path.abspath(p).startswith(os.path.join(data_str, "skills") + os.sep), (
                f"skill {name} not loaded from external data/skills: {p}"
            )

        sh = loaded["shell"]
        res = sh.execute(command="echo packaged_shell_ok", session_id="selftest_shell")
        d = res if isinstance(res, dict) else (res.to_dict() if hasattr(res, "to_dict") else vars(res))
        assert d.get("success"), f"shell failed: {d}"
        assert "packaged_shell_ok" in str(d.get("data")), f"unexpected shell output: {d}"
        if hasattr(sh, "drop"):
            sh.drop()

        fio = loaded["fileio"]
        test_file = os.path.join(data_str, "temp", "fileio_selftest.txt")
        wres = fio.execute(operation="write", file_path=test_file, content="中文自检内容 selftest 42")
        assert isinstance(wres, dict) and wres.get("success"), f"fileio write failed: {wres}"
        rres = fio.execute(operation="read", file_path=test_file)
        assert isinstance(rres, dict) and rres.get("success"), f"fileio read failed: {rres}"
        assert "selftest 42" in str(rres.get("data")), f"fileio read content mismatch: {rres}"

        # 6. 前端静态资源已随包分发且路由定位正确
        assert os.path.isfile(os.path.join(routes.STATIC_DIR, "index.html")), (
            f"STATIC_DIR index.html missing: {routes.STATIC_DIR}"
        )

        print("SELF_TEST_OK", flush=True)
        return 0
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"SELF_TEST_FAIL: {type(e).__name__}: {e}", flush=True)
        return 1


def _configure_stdio_utf8() -> None:
    """冻结 exe 在简体中文 Windows 默认 stdout 编码为 GBK，打印 ⚠️/emoji 会抛 UnicodeEncodeError。

    这里强制 UTF-8 + errors='replace' 兜底（极端控制台也不会因日志字符崩溃退出），
    并通知子进程 Python 默认 UTF-8。
    """
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None and hasattr(s, "reconfigure"):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PYTHONUTF8"] = "1"
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass


def main(argv=None) -> int:
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(description="FongleevisHarness 桌面独立版")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5000")))
    parser.add_argument("--data-dir", default=None, help="覆盖外置数据目录（默认 exe 同级 data/）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--self-test", action="store_true", help="运行打包自检后退出（不起服务）")
    args = parser.parse_args(argv)

    data_dir = prepare_external_data(resolve_data_dir(args.data_dir))

    if args.self_test:
        return run_self_test(data_dir)

    if not is_frozen():
        ff = str(_repo_root() / "fastapi_framework")
        if ff not in sys.path:
            sys.path.insert(0, ff)

    import uvicorn
    from app import create_app
    from app.core.config import SecureDefaultConfig

    class RuntimeConfig(SecureDefaultConfig):
        REGISTRY_PATH = data_dir / "registry.json"
        SECURE_ROOT = data_dir / "secure_root"

    fastapi_app = create_app(config_class=RuntimeConfig)
    host = args.host
    port = find_available_port(host, args.port)
    url = f"http://{host}:{port}/agent"

    print("=" * 64, flush=True)
    print("  FongleevisHarness 已启动", flush=True)
    print(f"  访问地址:   {url}", flush=True)
    print(f"  数据目录:   {data_dir}", flush=True)
    print(f"  配置文件:   {data_dir / 'config.json'}（修改后自动热加载，也可在网页配置管理器编辑）", flush=True)
    print("  停止服务:   按 Ctrl+C 或直接关闭本窗口", flush=True)
    print("=" * 64, flush=True)

    if not args.no_browser and os.environ.get("NO_BROWSER", "") != "1":
        def _open():
            time.sleep(1.5)
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(fastapi_app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="*")
    return 0


if __name__ == "__main__":
    sys.exit(main())
