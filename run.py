# -*- coding: utf-8 -*-
"""FastAPI + uvicorn 启动入口。

启动: python run.py （可用环境变量 PORT 指定端口，默认 5000）
验证: GET http://127.0.0.1:5000/agent/health

"""
import json
import os
import sys
from pathlib import Path

# 项目根目录（run.py 所在目录）
PROJECT_ROOT = Path(__file__).resolve().parent

# 优先加载 fastapi_framework 作为新服务层，避免命中根目录旧 Flask app 包
sys.path.insert(0, str(PROJECT_ROOT / "fastapi_framework"))

import uvicorn  # noqa: E402
from app import create_app  # noqa: E402  指向 fastapi_framework/app 的 FastAPI 工厂


# ============================================================
# 启动前：按当前项目结构重建 base_skills.json 中的 path
# 不依赖任何硬编码旧路径，只依据 skill 名 + 当前项目目录
# ============================================================
SKILL_MANAGER_DIR = (
    PROJECT_ROOT
    / "fastapi_framework"
    / "app"
    / "agent"
    / "api"
    / "skill_manager"
)
SKILLS_JSON = SKILL_MANAGER_DIR / "base_skills.json"


def normalize_skills_path(json_path: Path, skill_manager_dir: Path) -> None:
    if not json_path.exists():
        print(f"[SKIP] skills json not found: {json_path}")
        return

    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[WARN] failed to read {json_path}: {e}")
        return

    if not isinstance(data, dict):
        print(f"[SKIP] skills json is not a dict: {json_path}")
        return

    changed = False

    for skill_name, cfg in data.items():
        if not isinstance(cfg, dict):
            continue

        expected_path = str(skill_manager_dir / skill_name)
        current_path = cfg.get("path")

        if current_path != expected_path:
            cfg["path"] = expected_path
            changed = True
            print(f"[PATCH] {skill_name}: {current_path} -> {expected_path}")

    if changed:
        json_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=4) + "\n",
            encoding="utf-8",
        )
        print(f"[OK] updated: {json_path}")
    else:
        print(f"[OK] skills path already correct: {json_path}")


normalize_skills_path(SKILLS_JSON, SKILL_MANAGER_DIR)


app = create_app()


if __name__ == "__main__":
    print("=" * 60)
    print("  FastAPI Framework 服务启动中...")
    port = int(os.environ.get("PORT", "5000"))
    print(f"  访问地址: http://localhost:{port}/agent")
    print(f"  健康检查: http://127.0.0.1:{port}/agent/health")
    print("  按 Ctrl+C 停止服务")
    print("=" * 60)

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )