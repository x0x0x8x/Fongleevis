import asyncio
import json
import time
import random
from .common import BaseSkill, SkillResult

# 延迟导入 BrowserAutomator，避免模块加载时依赖过重
# BrowserAutomator 位于 browser_tool.py，此处仅做封装

BROWSER_DESCRIPTION = """
浏览器访问工具.可在默认的百度搜索界面直接开启搜索(推荐，方法为直接查找input元素再点击搜索按钮)，或指定目标网址访问后任意操作.(在执行任何操作之前，务必先使用list命令查看实时页面元素信息)

可用命令: go, list, detail, scroll, move, click, type, view, back, forward, history, tabs, switch, page, reset, close, init, refresh, dump
"""

class BrowserSkill(BaseSkill):
    name = "browser"

    def __init__(self):
        self._automator = None
        self._loop = None
        self._last_call_time = 0.0
        self._min_gap = 3.0

    def init(self, **kwargs):
        """初始化浏览器自动化器（惰性，首次 execute 时真正创建）"""
        pass

    def _ensure_automator(self):
        """按需导入并创建 BrowserAutomator 实例，确保存在可用的当前事件循环"""
        if self._automator is None:
            from .browser_tool import BrowserAutomator
            from .browser_tool import _TARGET_INTERACTIVE_AND_TEXT
            if self._loop is None or self._loop.is_closed():
                try:
                    self._loop = asyncio.get_event_loop()
                except RuntimeError:
                    self._loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(self._loop)
            self._automator = BrowserAutomator(
                auto_init=True,
                default_url="https://www.baidu.com",
                target_tags=_TARGET_INTERACTIVE_AND_TEXT
            )
        return self._automator

    def _run_coro(self, coro):
        """在当前/专用事件循环中运行协程并返回结果"""
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        if self._loop.is_running():
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=120)
        return self._loop.run_until_complete(coro)

    def execute(self, **kwargs) -> SkillResult:
        """
        执行浏览器操作，按 action(cmd) 分发到 BrowserAutomator.execute
        参数: cmd(必填), 及 url/index/text/tag_filter 等
        """
        cmd = kwargs.get("cmd")
        if not cmd:
            return SkillResult(success=False, error_message="No cmd provided", data=None)

        # 节流：确保两次调用之间有足够间隔，防止触发自动化保护
        now = time.time()
        elapsed = now - self._last_call_time
        if elapsed < self._min_gap:
            # 补足最小间隔，并加入 0~1.5 秒的随机抖动
            sleep_time = (self._min_gap - elapsed) + random.uniform(0, 1.5)
            time.sleep(sleep_time)

        try:
            automator = self._ensure_automator()

            # 收集除 cmd 外的参数
            params = {k: v for k, v in kwargs.items() if k != "cmd"}

            # 在事件循环中执行异步 execute
            result = self._run_coro(automator.execute(cmd, **params))

            if result.get("success"):
                return SkillResult(
                    success=True,
                    error_message=None,
                    data=json.dumps(result, ensure_ascii=False),
                )
            else:
                return SkillResult(
                    success=False,
                    error_message=result.get("message", "Browser Error"),
                    data=None,
                )

        except Exception as e:
            return SkillResult(
                success=False,
                error_message=f"Browser Error: {e}",
                data=None,
            )
        finally:
            # 记录本次调用结束的时间戳（无论成功或异常）
            self._last_call_time = time.time()

    def get_tool_description(self) -> dict:
        """返回 LLM 格式的 function 结构工具说明"""
        return {
            "type": "function",
            "function": {
                "name": BrowserSkill.name,
                "description": BROWSER_DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "cmd": {
                            "type": "string",
                            "description": "命令名称",
                            "enum": ["go", "list", "detail", "scroll", "move", "click", "type", "view", "back", "forward", "history", "tabs", "switch", "page", "reset", "close", "init", "refresh", "dump"]
                        },
                        "url": {
                            "type": "string",
                            "description": "目标 URL(用于 go)",
                            "default": "https://www.baidu.com"
                        },
                        "index": {
                            "type": "integer",
                            "description": "元素索引(用于 detail, scroll, move, click, type..)"
                        },
                        "text": {
                            "type": "string",
                            "description": "要输入的文本(用于 type)"
                        },
                        "tag_filter": {
                            "type": "string",
                            "description": "list 命令按标签筛选(如:list input; list button; list a)"
                        }
                    },
                    "required": ["cmd"]
                }
            }
        }

    def get_tool_info(self):
        return BROWSER_DESCRIPTION

    def drop(self):
        """关闭浏览器并释放资源"""
        if self._automator is not None:
            try:
                self._run_coro(self._automator.close())
            except Exception:
                pass
            self._automator = None


if __name__ == "__main__":
    bs = BrowserSkill()
    bs.init()
    resp = bs.execute(cmd="view")
    print(resp)
    bs.drop()
