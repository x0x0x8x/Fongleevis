# -*- coding: utf-8 -*-
"""FastAPI 主框架启动入口。

启动: python main.py （在 fastapi_framework 目录下运行，或用 python run.py；PORT 环境变量可改端口）
验证: GET http://127.0.0.1:5000/agent/health

"""
import os

import uvicorn

from app import create_app

app = create_app()


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), proxy_headers=True, forwarded_allow_ips="*")

