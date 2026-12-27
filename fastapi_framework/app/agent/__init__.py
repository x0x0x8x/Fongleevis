# app/agent/__init__.py
from .routes import router
from .deps import get_agent, init_agent, shutdown_agent
from .api import config_guard as _config_guard

# 启动期配置环境扫描：与当前环境不匹配时打印警告；
# 存在 error 级问题时，路由层会以 503 禁止会话操作（配置/健康检查接口保持可用）。
try:
    _config_guard.scan_now()
except Exception as _e:  # pragma: no cover - 守卫自身异常不阻断启动
    print(f"[ConfigGuard] 启动扫描异常（已忽略）: {_e}", flush=True)

__all__ = ['router', 'get_agent', 'init_agent', 'shutdown_agent']