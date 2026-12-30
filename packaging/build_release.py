# -*- coding: utf-8 -*-
"""跨平台 PyInstaller --onedir 构建脚本（Windows / Linux 各自在本平台执行，不支持交叉编译）。

用法（建议先建干净 venv，装好 requirements_windows.txt / requirements_linux.txt 与 pyinstaller）：
    python packaging/build_release.py --out-dir release_out --work-dir build_tmp --archive

说明：
- PyInstaller 安装在本脚本运行的 Python 环境中；--work-dir（中间构建产物、spec、.toc 等）
  默认放在系统临时目录，--clean-build-tmp 可在成功后自动清理；
- 技能脚本作为外部可写文件播种到用户目录 data/skills，不打进 PYZ 压缩包；
- 默认排除未安装/可选的 torch、transformers、sentence_transformers、matplotlib。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FF = REPO / "fastapi_framework"
APP_NAME = "FongleevisHarness"

# 服务通过 registry.json 的 "..agent:router" 动态导入，PyInstaller 静态分析必须显式加入
BASE_HIDDEN_IMPORTS = [
    "app.agent",
    "app.agent.routes",
    "app.agent.api.protocol",
    # uvicorn 运行时按字符串动态加载的子模块
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
]

# 外部技能目录 data/skills 中运行时 import、但 PyInstaller 不会静态扫到的可选包（存在才加）
SKILL_HIDDEN_IMPORTS = [
    "winpty",       # pywinpty（Windows 可选终端通道）
    "websockets",
]

EXCLUDE_MODULES = [
    "torch",
    "transformers",
    "sentence_transformers",
    "matplotlib",
    "PyQt5",
    "PySide6",
]


def prepare_seed_dir(dest: Path) -> Path:
    """把首次启动要播种到 data/ 的配置、registry 与技能目录复制到临时 seed 目录。"""
    api_dir = FF / "app" / "agent" / "api"
    sk_src = api_dir / "skill_manager"
    seed = dest / "seed"
    skills_dest = seed / "skills"
    skills_dest.mkdir(parents=True, exist_ok=True)

    shutil.copy2(str(api_dir / "config.json"), str(seed / "config.json"))
    shutil.copy2(str(FF / "registry.json"), str(seed / "registry.json"))

    for jname in ("base_skills.json", "dynamic_skills.json", "mcp_servers.json"):
        jf = sk_src / jname
        if jf.is_file():
            shutil.copy2(str(jf), str(skills_dest / jname))

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "test_*.py")
    for sub in ("shell", "fileio", "browser", "mobile_ctrl"):
        sub_dir = sk_src / sub
        if (sub_dir / "__init__.py").is_file():
            shutil.copytree(str(sub_dir), str(skills_dest / sub), ignore=ignore)
    return seed


def existing_hidden_imports() -> list[str]:
    imports = list(BASE_HIDDEN_IMPORTS)
    for mod in SKILL_HIDDEN_IMPORTS:
        try:
            if importlib.util.find_spec(mod) is not None:
                imports.append(mod)
        except Exception:
            continue
    # 可选 uvicorn 协议实现存在才收集
    for mod in ("uvicorn.protocols.http.httptools_impl", "uvicorn.protocols.websockets.wsproto_impl"):
        try:
            if importlib.util.find_spec(mod) is not None:
                imports.append(mod)
        except Exception:
            pass
    return sorted(set(imports))


def make_archive(app_dir: Path, platform_tag: str, out_dir: Path) -> Path:
    """把 onedir 目录打成压缩包（Windows zip，Linux tar.gz 保留可执行位）。"""
    stamp = time.strftime("%Y%m%d")
    if platform.system() == "Windows":
        arch = out_dir / f"{APP_NAME}-{platform_tag}-x64-{stamp}.zip"
        if arch.exists():
            arch.unlink()
        import zipfile
        with zipfile.ZipFile(str(arch), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for p in sorted(app_dir.rglob("*")):
                arcname = f"{app_dir.name}/{p.relative_to(app_dir).as_posix()}"
                if p.is_dir():
                    continue
                zf.write(str(p), arcname)
        return arch
    else:
        arch = out_dir / f"{APP_NAME}-{platform_tag}-x64-{stamp}.tar.gz"
        if arch.exists():
            arch.unlink()
        with tarfile.open(str(arch), "w:gz") as tf:
            tf.add(str(app_dir), arcname=app_dir.name)
        return arch


def build(out_dir: Path, work_dir: Path, archive: bool = True, keep_work: bool = False) -> Path:
    try:
        import PyInstaller.__main__
    except ImportError:
        raise SystemExit("未找到 PyInstaller，请先执行: python -m pip install pyinstaller")

    if not (FF / "app" / "static" / "agent" / "index.html").is_file():
        raise SystemExit(f"缺少前端构建产物: {FF / 'app' / 'static' / 'agent' / 'index.html'}")

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    tmp_seed_root = Path(tempfile.mkdtemp(prefix="fh_seed_"))
    app_dir = out_dir / APP_NAME

    try:
        seed_dir = prepare_seed_dir(tmp_seed_root)
        static_src = FF / "app" / "static" / "agent"
        sep = os.pathsep

        args = [
            "--noconfirm",
            "--clean",
            "--onedir",
            "--console",
            f"--name={APP_NAME}",
            f"--paths={FF}",
            f"--distpath={out_dir}",
            f"--workpath={work_dir / 'pyinstaller_work'}",
            f"--specpath={work_dir}",
            "--add-data", f"{seed_dir}{sep}seed",
            "--add-data", f"{static_src}{sep}app/static/agent",
            # ruamel.yaml 在运行时按名称加载子模块
            "--collect-submodules", "ruamel.yaml",
        ]
        for hi in existing_hidden_imports():
            args += ["--hidden-import", hi]
        for ex in EXCLUDE_MODULES:
            args += ["--exclude-module", ex]
        args.append(str(REPO / "desktop_entry.py"))

        print("[build] PyInstaller args prepared, start building...", flush=True)
        t0 = time.time()
        PyInstaller.__main__.run(args)
        print(f"[build] PyInstaller finished in {time.time() - t0:.1f}s", flush=True)

        exe = app_dir / (f"{APP_NAME}.exe" if platform.system() == "Windows" else APP_NAME)
        if not exe.is_file():
            raise SystemExit(f"构建产物可执行文件不存在: {exe}")

        # 附带精简说明，方便用户解压后直接上手
        readme_txt = out_dir / APP_NAME / "使用说明.txt" if platform.system() == "Windows" else out_dir / APP_NAME / "README_FIRST.txt"
        readme_txt.write_text(
            "FongleevisHarness 便携版使用说明\n"
            "================================\n"
            "1. 双击 FongleevisHarness（Windows 为 .exe）启动服务并自动打开浏览器；\n"
            "   默认地址 http://127.0.0.1:5000/agent （端口占用会自动顺延，控制台会打印实际地址）。\n"
            "2. 所有配置与数据都在本目录的 data/ 下：\n"
            "   - data/config.json：API Key 与模型配置（网页“配置管理”里改也可以）；\n"
            "   - data/.env：自动生成的框架密钥；\n"
            "   - data/skills/：外置技能脚本，可直接编辑或新增动态技能；\n"
            "   - data/ai_memory.db、data/faiss_index/、data/docstore_data/：记忆库与附件。\n"
            "3. 默认配置里的 API Key 是占位符，未填真实 Key 前会话接口会返回 503 提示，填好自动恢复。\n"
            "4. 升级版本时：只替换 FongleevisHarness 文件夹里的可执行文件与 _internal，保留 data/ 即可。\n"
            "5. 自检模式：FongleevisHarness --self-test\n",
            encoding="utf-8",
        )

        if archive:
            tag = "windows" if platform.system() == "Windows" else "linux"
            arch = make_archive(app_dir, tag, out_dir)
            print(f"[build] ARCHIVE={arch} ({arch.stat().st_size / 1024 / 1024:.1f} MB)", flush=True)
        print(f"[build] APP_DIR={app_dir}", flush=True)
        return app_dir
    finally:
        shutil.rmtree(tmp_seed_root, ignore_errors=True)
        if not keep_work:
            shutil.rmtree(work_dir, ignore_errors=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Build FongleevisHarness onedir release with PyInstaller")
    p.add_argument("--out-dir", default=str(REPO / "release_dist"))
    p.add_argument("--work-dir", default=None, help="中间构建目录（默认用系统临时目录，结束后自动清理）")
    p.add_argument("--no-archive", action="store_true", help="只生成 onedir 目录，不打压缩包")
    p.add_argument("--keep-work", action="store_true", help="保留中间构建目录便于排查")
    args = p.parse_args()

    work_dir = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="fh_pyinst_work_"))
    out_dir = Path(args.out_dir).resolve()
    build(out_dir, work_dir.resolve(), archive=not args.no_archive, keep_work=args.keep_work)
    return 0


if __name__ == "__main__":
    sys.exit(main())
