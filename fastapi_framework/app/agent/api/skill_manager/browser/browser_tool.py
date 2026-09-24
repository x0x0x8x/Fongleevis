import asyncio
import nodriver as uc
from typing import Optional, Tuple, Dict, List, Any
import os
import json
from .WebPageParser import WebPageParser

os.environ["no_proxy"] = "127.0.0.1,localhost"

BROWSER_TOOL_CONFIG = {
    "browser_automator": {
        "enabled": True,
        "handler": "BrowserAutomator.execute",
        "description": "浏览器访问工具.可在默认的百度搜索界面直接开启搜索(推荐，方法为直接查找input元素再点击搜索按钮)，或指定目标网址访问后任意操作.(在执行任何操作之前，务必先使用list命令查看实时页面元素信息)",
        "parameters": {
            "cmd": {
                "type": "string",
                "description": "命令名称",
                "enum": [
                    #"init","forward","refresh","tabs","show","switch", "t", "hh", "force","dump"
                    "go", "list", "detail", "scroll", "move",
                    "click", "type", "view", "back",
                    "history", "page", "reset", "close"
                ]
            },
            "url": {
                "type": "string",
                "description": "目标 URL(用于go)",
                "default": "https://www.baidu.com"
            },
            #"headless": {
            #    "type": "boolean",
            #    "description": "是否无头模式（仅 init）",
            #    "default": False
            #},
            "index": {
                "type": "integer",
                "description": "元素索引(用于 detail, scroll, move, click, type..)"
            },
            "text": {
                "type": "string",
                "description": "要输入的文本(用于 type)"
            },
            #"highlight": {
            #    "type": "boolean",
            #    "description": "移动鼠标时高亮元素（move）",
            #    "default": False
            #},
            #"auto_switch": {
            #    "type": "boolean",
            #    "description": "点击后自动切换到新标签页（click）",
            #    "default": True
            #},
            #"limit": {
            #    "type": "integer",
            #    "description": "list 命令返回元素数量限制",
            #    "default": None
            #},
            "tag_filter": {
                "type": "string",
                "description": "list 命令按标签筛选(如:list input; list button; list a)",
                "default": None
            },
            #"save": {
            #    "type": "boolean",
            #    "description": "list 命令是否保存到文件",
            #    "default": False
            #},
            #"filename": {
            #    "type": "string",
            #    "description": "保存文件名（用于 list save 或 dump）",
            #    "default": "elements_list.txt"
            #}
        },
        "required": ["cmd"]
    }
}

_TARGET_INTERACTIVE_AND_TEXT = [
        'A', 'BUTTON', 'INPUT', 'TEXTAREA', 'SELECT',
        'DIV', 'SPAN', 'P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6',
        'LI', 'TD', 'TH', 'LABEL', 'TITLE','B'
    ]

class BrowserAutomator:
    """
    生产级浏览器自动化工具
    - 所有操作后自动刷新页面快照，返回统一结构 {success, message, pageinfo, result}
    - 页面栈基于 URL 记录，支持同标签页内后退
    - 交互式循环支持长短命令别名
    """

    # 命令常量
    CMD_INIT = "init"
    CMD_GO = "go"
    CMD_LIST = "list"
    CMD_DETAIL = "detail"
    CMD_SHOW = "show"
    CMD_SCROLL = "scroll"
    CMD_MOVE = "move"
    CMD_CLICK = "click"
    CMD_TYPE = "type"
    CMD_VIEW = "view"
    CMD_REFRESH = "refresh"
    CMD_BACK = "back"
    CMD_FORWARD = "forward"
    CMD_HISTORY = "history"
    CMD_TABS = "tabs"
    CMD_SWITCH = "switch"
    CMD_PAGE = "page"
    CMD_RESET = "reset"
    CMD_CLOSE = "close"
    CMD_DUMP = "dump"
    CMD_TEST = "t"
    CMD_HH = "hh"
    CMD_FORCE = "force"
    CMD_HELP = "h"
    CMD_QUIT = "q"

    # 帮助文本
    SHORT_HELP = "可用命令: init, go, list, detail, show, scroll, move, click, type, view, refresh, back, forward, history, tabs, switch, page, reset, close, dump, t, hh, force, h, q"
    HELP_TEXT = """
    ╔══════════════════════════════════════════════════════════════════════════════╗
    ║                        BrowserAutomator 交互式调试帮助                        ║
    ╚══════════════════════════════════════════════════════════════════════════════╝

    【基础命令】
      list [n] [tag]               - 列出元素（n为显示数量，tag为标签筛选）
      list save [n] [tag] [file]   - 列出元素并保存到文件（默认 elements_list.txt）
      detail <索引>                - 显示元素详细信息
      view                         - 查看视口信息
      refresh                      - 手动刷新页面信息
      dump [filename]              - 导出完整元素信息到 JSON 文件
      close                        - 关闭浏览器

    【导航命令】
      show <索引>                  - 确保元素可见（滚动）
      scroll <索引>                - 滚动到元素
      move <索引> [h]              - 移动鼠标到元素（h 表示高亮）
      click <索引> [auto_switch]   - 点击元素（auto_switch: true/false）
      type <索引> <文本>           - 输入文本（三级降级）

    【页面导航】
      back                         - 后退（优先栈，然后浏览器历史）
      forward                      - 前进（仅浏览器历史）
      history                      - 显示页面栈状态
      go <url>                     - 跳转到新 URL

    【标签页管理】
      tabs                         - 列出所有标签页
      switch <索引>                - 切换到指定标签页
      page                         - 当前页面信息
      reset                        - 重置到初始页面（关闭额外标签页）

    【调试命令】
      t <索引>                     - CDP 坐标调试（高亮、打印坐标）
      hh                           - 清除高亮并打印状态
      force                        - 占位命令（无实际作用）

    【其他】
      init [url] [headless]        - 重新初始化浏览器
      h                            - 显示此帮助
      q                            - 退出

    ════════════════════════════════════════════════════════════════════════════════
    """

    def __init__(
        self,
        target_tags: Optional[List[str]] = None,
        auto_refresh: bool = True,
        headless: bool = False,
        auto_init: bool = True,
        default_url: str = "https://www.baidu.com",
        window_size: Tuple[int, int] = (1920, 1080)
    ):
        global _TARGET_INTERACTIVE_AND_TEXT
        self.target_tags = target_tags
        if not self.target_tags:
            self.target_tags = _TARGET_INTERACTIVE_AND_TEXT
        self.auto_refresh = auto_refresh
        self.headless = headless
        self.auto_init = auto_init
        self.default_url = default_url
        self.window_size = window_size

        # 内部状态
        self._browser = None
        self._page = None
        self._initial_url = default_url
        self._initial_page = None
        # 页面栈存储字典：{'page': page对象或None, 'url': str, 'timestamp': float}
        self._page_stack = []
        self._stack_index = -1
        self._initialized = False
        self._last_url = ""

        # 页面解析数据
        self._parser = None
        self._elements = []
        self._links = []
        self._code_blocks = []
        self._bounds = []
        self._backend_ids = []

    # ==================== 私有辅助方法 ====================
    @staticmethod
    def _format_elements_for_llm(elements: List[Dict]) -> List[Dict]:
        """
        将原始元素列表转换为只包含有值字段的紧凑格式。
        用于 LLM 和交互式输出。
        """
        formatted = []
        for elem in elements:
            item = {
                "index": elem["index"],
                "tag": elem.get("tag", "")
            }
            # 只添加非空的可选字段
            if elem.get("id"):
                item["id"] = elem["id"]
            if elem.get("name"):
                item["name"] = elem["name"]
            if elem.get("text"):
                item["text"] = elem["text"]
            formatted.append(item)
        return formatted

    async def _ensure_parser(self):
        if self._parser is None and WebPageParser is not None:
            self._parser = WebPageParser(verbose=False, filter_css=True, css_threshold=0.5)
            pass

    async def _init_browser(self):
        self._browser = await uc.start(headless=self.headless)
        if hasattr(self._browser, 'set_window_size'):
            await self._browser.set_window_size(*self.window_size)
        await self._browser.update_targets()
        if self._browser.tabs:
            self._page = self._browser.tabs[0]
        else:
            self._page = await self._browser.get("about:blank")

    async def _navigate_to(self, url: str):
        # 规范化 URL
        if not url:
            raise ValueError("URL 不能为空")
        url = url.strip()
        if not url.startswith(('http://', 'https://')):
            url = 'https://' + url
        # 原有导航代码
        if hasattr(self._page, 'goto'):
            await self._page.goto(url)
        elif hasattr(self._page, 'navigate'):
            await self._page.navigate(url)
        else:
            await self._page.send(uc.cdp.page.navigate(url=url))
        await self._wait_loading()

    async def _wait_loading(self, timeout: float = 10):
        try:
            await asyncio.wait_for(
                self._page.evaluate("""
                    () => new Promise((resolve) => {
                        if (document.readyState === 'complete') {
                            resolve();
                        } else {
                            window.addEventListener('load', resolve);
                        }
                    })
                """),
                timeout=timeout
            )
        except asyncio.TimeoutError:
            print(f"页面加载超时 ({timeout}秒)")
        except Exception as e:
            # 捕获其他异常，避免静默失败
            print(f"等待页面加载时发生错误: {e}")
        finally:
            # 无论是否超时，都额外等待一小段时间，确保页面稳定
            await asyncio.sleep(0.5)

    async def _evaluate(self, expression: str):
        try:
            return await self._page.evaluate(expression)
        except Exception as e:
            # 忽略所有异常，返回 None，但记录错误以便调试
            print(f"[_evaluate] {expression} 失败: {e}")  # 可选
            return None

    async def _get_viewport_info(self) -> Dict[str, Any]:
        return {
            "scrollX": await self._evaluate("window.scrollX") or 0,
            "scrollY": await self._evaluate("window.scrollY") or 0,
            "viewportWidth": await self._evaluate("window.innerWidth") or 0,
            "viewportHeight": await self._evaluate("window.innerHeight") or 0,
            "devicePixelRatio": await self._evaluate("window.devicePixelRatio") or 1,
        }

    @staticmethod
    async def _get_page_url(page) -> str:
        try:
            return await page.evaluate("window.location.href")
        except (asyncio.TimeoutError, AttributeError, RuntimeError) as e:
            # 记录错误（可选），避免未使用变量警告
            print(f"获取页面 URL 失败: {e}")
            return getattr(page, 'url', 'about:blank')

    async def _record_page_visit(self, page_or_url):
        """记录访问：基于 URL，避免连续重复记录相同 URL"""
        if isinstance(page_or_url, str):
            url = page_or_url
            page_obj = None
        else:
            url = await self._get_page_url(page_or_url)
            page_obj = page_or_url
        # 如果栈非空且栈顶 URL 相同，不重复记录
        if self._page_stack and self._page_stack[-1]['url'] == url:
            return
        # 如果当前不在栈顶，截断后续
        if self._stack_index < len(self._page_stack) - 1:
            self._page_stack = self._page_stack[:self._stack_index + 1]
        self._page_stack.append({
            'page': page_obj,
            'url': url,
            'timestamp': asyncio.get_event_loop().time()
        })
        self._stack_index = len(self._page_stack) - 1

    async def _clean_page_stack(self):
        """移除已关闭的页面对象"""
        valid = []
        for rec in self._page_stack:
            if rec['page'] is None:
                valid.append(rec)
                continue
            try:
                await rec['page'].evaluate("1")
                valid.append(rec)
            except Exception as e:
                # 页面可能已关闭或失效，忽略并输出调试信息
                print(f"清理栈时跳过无效页面: {e}")
                continue
        self._page_stack = valid
        # 重新定位当前索引
        if self._page:
            current_url = await self._get_page_url(self._page)
            for i, rec in enumerate(self._page_stack):
                if rec['url'] == current_url:
                    self._stack_index = i
                    break
            else:
                # 当前页面不在栈中，添加
                self._stack_index = len(self._page_stack)
                self._page_stack.append(
                    {'page': self._page, 'url': current_url, 'timestamp': asyncio.get_event_loop().time()})
        else:
            self._stack_index = -1

    async def _refresh_snapshot(self):
        if not self._page:
            return
        await self._ensure_parser()
        if self._parser is None:
            print("[警告] WebPageParser 不可用")
            return
        current_url = await self._evaluate("window.location.href")
        if current_url and current_url != self._last_url:
            print(f"[刷新] URL: {current_url}")
            self._last_url = current_url
        await self._wait_loading()
        snapshot = await self._page.feed_cdp(
            uc.cdp.dom_snapshot.capture_snapshot(
                computed_styles=["display", "visibility"],
                include_dom_rects=True,
            )
        )
        (self._elements, self._links, self._code_blocks,
         self._bounds, self._backend_ids) = self._parser.extract_visible_elements_and_urllist(
            snapshot, target_tags=self.target_tags
        )
        bounds_cnt = sum(1 for b in self._bounds if b is not None)
        backend_cnt = sum(1 for bid in self._backend_ids if bid is not None)
        print(f"[刷新] 元素: {len(self._elements)}, 链接: {len(self._links)}, 有坐标: {bounds_cnt}, backend: {backend_cnt}")

    async def _get_element_center(self, index: int) -> Optional[Tuple[float, float]]:
        if index >= len(self._backend_ids):
            return None
        backend_id = self._backend_ids[index]
        if backend_id is None or not isinstance(backend_id, int) or backend_id <= 0:
            return None
        try:
            resolve = await self._page.send(uc.cdp.dom.resolve_node(backend_node_id=backend_id))  # type: ignore
            if not resolve or not hasattr(resolve, 'object_id'):
                return None
            obj_id = resolve.object_id
            call = await self._page.send(
                uc.cdp.runtime.call_function_on(
                    function_declaration="""
                    function() {
                        const r = this.getBoundingClientRect();
                        return { x: r.x, y: r.y, w: r.width, h: r.height };
                    }
                    """,
                    object_id=obj_id,
                    return_by_value=True
                )
            )
            rect = call[0].value
            if rect["w"] == 0 or rect["h"] == 0:
                return None
            return rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2
        except (asyncio.TimeoutError, AttributeError, KeyError, IndexError) as e:
            # 捕获常见异常并记录（可选）
            print(f"获取元素中心点失败: {e}")
            return None
        except Exception as e:
            # 其他未预期异常，记录后返回 None
            print(f"未预期的错误获取元素中心点: {e}")
            return None

    async def _ensure_element_visible(self, index: int) -> bool:
        # 方法1: CSS selector scrollIntoView
        elem = self._elements[index] if 0 <= index < len(self._elements) else None
        if isinstance(elem, dict):  # 确保 elem 是字典类型
            selector = None
            elem_id = elem.get('id')
            if elem_id:
                selector = f"#{elem_id}"
            elif elem.get('name'):
                tag = elem.get('tag', '')
                name = elem['name'].replace("'", "\\'")
                selector = f"{tag}[name='{name}']"
            elif elem.get('class'):
                tag = elem.get('tag', '')
                first_class = elem['class'].split()[0]
                selector = f"{tag}.{first_class}"
            if selector:
                try:
                    el_handle = await self._page.select(selector, timeout=2)
                    if el_handle:
                        if hasattr(el_handle, 'scroll_into_view'):
                            await el_handle.scroll_into_view()
                        else:
                            await el_handle.evaluate("el => el.scrollIntoView({behavior: 'smooth', block: 'center'})")
                        await asyncio.sleep(0.5)
                        return True
                except Exception as e:
                    print(f"CSS selector scroll failed: {e}")

        # 方法2: CDP scroll_into_view_if_needed
        if index < len(self._backend_ids) and self._backend_ids[index] is not None:
            try:
                await self._page.send(
                    uc.cdp.dom.scroll_into_view_if_needed(backend_node_id=self._backend_ids[index]))  # type: ignore
                await asyncio.sleep(0.3)
                return True
            except Exception as e:
                print(f"CDP scroll failed: {e}")

        # 方法3: 坐标滚动
        center = await self._get_element_center(index)
        if center is not None:
            cx, cy = center
            vp = await self._get_viewport_info()
            target_x = max(0, vp["scrollX"] + cx - vp["viewportWidth"] / 2)
            target_y = max(0, vp["scrollY"] + cy - vp["viewportHeight"] / 2)
            await self._page.evaluate(f"window.scrollTo({{left: {target_x}, top: {target_y}, behavior: 'smooth'}});")
            await asyncio.sleep(0.5)
            return True

        return False

    async def _ensure_initialized(self, url: Optional[str] = None):
        if not self._initialized:
            await self._init_browser()
            target = url or self.default_url
            await self._navigate_to(target)
            self._initial_url = target
            self._initial_page = self._page
            # 记录初始页面
            await self._record_page_visit(self._page)
            self._initialized = True
            await self._refresh_snapshot()

    async def _build_response(self, success: bool, message: str, result: Any) -> Dict[str, Any]:
        pageinfo = None
        if success and self._initialized and self._page:
            try:
                await self._refresh_snapshot()
                elements_preview = []
                for i, elem in enumerate(self._elements[:200]):
                    elements_preview.append({
                        "index": i,
                        "tag": elem.get("tag", ""),
                        "text": elem.get("text", "")[:80],
                        "has_backend": i < len(self._backend_ids) and self._backend_ids[i] is not None,
                    })
                pageinfo = {
                    "url": await self._evaluate("window.location.href") or "",
                    "title": await self._evaluate("document.title") or "",
                    "elements_count": len(self._elements),
                    "links_count": len(self._links),
                    "elements": elements_preview,
                    "viewport": await self._get_viewport_info(),
                }
            except Exception as e:
                print(f"构建 pageinfo 失败: {e}")
        return {"success": success, "message": message, "pageinfo": pageinfo, "result": result}

    # ==================== 命令实现 ====================

    async def _cmd_init(self, url: Optional[str] = None, headless: Optional[bool] = None):
        if self._initialized:
            await self._browser.aclose()
            self._initialized = False
        if headless is not None:
            self.headless = headless
        await self._ensure_initialized(url)
        return await self._build_response(True, f"浏览器已初始化，当前 URL: {self._last_url}", None)

    async def _cmd_go(self, url: str):
        await self._ensure_initialized(url)
        # 记录当前页面到栈
        await self._record_page_visit(self._page)
        await self._navigate_to(url)
        # 记录新页面
        await self._record_page_visit(self._page)
        return await self._build_response(True, f"已导航至 {url}", None)

    async def _cmd_list(self, limit: Optional[int] = None, tag_filter: Optional[str] = None,
                        save_to_file: bool = False, filename: str = "elements_list.txt"):
        await self._ensure_initialized()
        await self._refresh_snapshot()
        filtered = []
        for i, elem in enumerate(self._elements):
            if tag_filter is None or elem.get('tag', '').lower() == tag_filter.lower():
                filtered.append({
                    "index": i,
                    "tag": elem.get("tag", ""),
                    "id": elem.get("id", ""),
                    "name": elem.get("name", ""),
                    "text": elem.get("text", ""),
                    "has_backend": i < len(self._backend_ids) and self._backend_ids[i] is not None,
                    "backend_id": self._backend_ids[i] if i < len(self._backend_ids) else None,
                    "bounds": self._bounds[i] if i < len(self._bounds) else None,
                })
        total = len(filtered)
        display = filtered[:limit] if limit else filtered

        # 保存到文件（使用原始完整数据，便于调试）
        if save_to_file:
            try:
                with open(filename, 'w', encoding='utf-8') as f:
                    f.write("=" * 120 + "\n")
                    f.write(f"元素列表导出时间: {asyncio.get_event_loop().time()}\n")
                    if tag_filter:
                        f.write(f"类型筛选: {tag_filter}\n")
                    f.write("=" * 120 + "\n")
                    f.write(f"{'索引':<6} | {'标签':<12} | {'ID':<20} | {'后端ID':<12} | 文本预览\n")
                    f.write("-" * 120 + "\n")
                    for item in display:
                        bid_str = str(item['backend_id'])[:10] if item['backend_id'] else ''
                        text = item['text'][:60].replace('\n', ' ')
                        f.write(f"{item['index']:<6} | {item['tag']:<12} | {item['id']:<20} | {bid_str:<12} | {text}\n")
                    if limit and total > limit:
                        f.write(f"\n... 还有 {total - limit} 个元素未显示\n")
                print(f"✓ 元素列表已保存到文件: {filename}")
            except Exception as e:
                print(f"保存文件失败: {e}")

        # 返回格式化后的元素列表（用于 LLM 和交互式循环）
        formatted = self._format_elements_for_llm(display)
        result_data = {"elements": formatted, "total": total, "tag_filter": tag_filter}
        return await self._build_response(True, f"找到 {total} 个元素，显示 {len(formatted)} 个", result_data)
    async def _cmd_detail(self, index: int):
        if index >= len(self._elements):
            return await self._build_response(False, f"索引 {index} 超出范围", None)
        elem = self._elements[index]
        center = await self._get_element_center(index)
        detail = {
            "tag": elem.get("tag"),
            "id": elem.get("id"),
            "type": elem.get("type"),
            "name": elem.get("name"),
            "value": elem.get("value"),
            "placeholder": elem.get("placeholder"),
            "text": elem.get("text", "")[:500],
            "linkId": elem.get("linkId"),
            "backend_id": self._backend_ids[index] if index < len(self._backend_ids) else None,
            "center_x": center[0] if center else None,
            "center_y": center[1] if center else None,
        }
        return await self._build_response(True, "元素详情", detail)

    async def _cmd_show(self, index: int):
        success = await self._ensure_element_visible(index)
        return await self._build_response(success, "元素可见性确保" if success else "无法确保元素可见", {"visible": success})

    async def _cmd_scroll(self, index: int):
        return await self._cmd_show(index)

    async def _cmd_move(self, index: int, highlight: bool = False):
        if not await self._ensure_element_visible(index):
            return await self._build_response(False, "无法确保元素可见", None)
        center = await self._get_element_center(index)
        if not center:
            return await self._build_response(False, "无法获取元素坐标", None)
        await self._page.mouse_move_from_pos2(target_x=center[0], target_y=center[1], steps=20, flash=True)
        if highlight:
            backend_id = self._backend_ids[index] if index < len(self._backend_ids) else None
            if backend_id is not None and isinstance(backend_id, int) and backend_id > 0:
                await self._highlight_by_backend_id(backend_id)
            else:
                print("无法高亮：backend_id 无效")
        else:
            await self._clear_highlight()
        return await self._build_response(True, f"鼠标移动到 ({center[0]:.1f}, {center[1]:.1f})",
                                          {"x": center[0], "y": center[1]})

    async def _cmd_click(self, index: int, auto_switch: bool = True):
        before_tabs = self._browser.tabs.copy() if self._browser else []
        before_count = len(before_tabs)
        before_url = await self._evaluate("window.location.href")
        # 记录当前页面到栈
        await self._record_page_visit(self._page)

        if not await self._ensure_element_visible(index):
            return await self._build_response(False, "无法确保元素可见", None)
        center = await self._get_element_center(index)
        if not center:
            return await self._build_response(False, "无法获取元素坐标", None)

        await self._page.mouse_move_from_pos2(target_x=center[0], target_y=center[1], steps=10, flash=True)
        await asyncio.sleep(0.1)
        await self._page.mouse_click(center[0], center[1])
        await asyncio.sleep(1.5)

        if self._browser:
            await self._browser.update_targets()
        after_tabs = self._browser.tabs if self._browser else []
        new_opened = len(after_tabs) > before_count
        after_url = await self._evaluate("window.location.href")
        url_changed = (after_url != before_url)

        result_data = {"new_page_opened": new_opened, "url_changed": url_changed}

        if new_opened and auto_switch:
            old_ids = [id(t) for t in before_tabs]
            new_tab = next((t for t in after_tabs if id(t) not in old_ids), None)
            if new_tab is not None and hasattr(new_tab, 'activate'):
                self._page = new_tab
                await new_tab.activate()
                await self._record_page_visit(self._page)
                result_data["switched"] = True
            else:
                print("警告：无法切换到新标签页（无效或缺少 activate 方法）")
        elif url_changed:
            # 同标签页跳转，记录新 URL
            await self._record_page_visit(self._page)
        else:
            # 点击无效，撤销刚才记录的栈顶
            if self._page_stack and self._page_stack[-1]['url'] == before_url:
                self._page_stack.pop()
                self._stack_index = len(self._page_stack) - 1

        return await self._build_response(True, "点击完成", result_data)

    # 三级降级输入
    async def _input_by_css_selector(self, index: int, text: str) -> bool:
        if index >= len(self._elements):
            return False
        elem = self._elements[index]
        if not isinstance(elem, dict):
            return False
        elem_id = elem.get('id', '')
        tag = elem.get('tag', '').lower()
        selector = None
        if elem_id:
            selector = f"#{elem_id}"
        elif elem.get('name'):
            selector = f"{tag}[name={elem['name']}]"
        elif elem.get('class'):
            first_class = elem['class'].split()[0]
            selector = f"{tag}.{first_class}"
        if not selector:
            return False
        try:
            input_node = await self._page.select(selector, timeout=3)
            if not input_node:
                return False
            await input_node.click()
            await asyncio.sleep(0.2)
            try:
                await input_node.clear()
            except Exception as clear_err:
                # 清除失败不影响输入，继续
                print(f"Clear failed: {clear_err}")
            await input_node.send_keys(text)
            return True
        except Exception as e:
            print(f"CSS selector input failed: {e}")
            return False

    async def _input_by_cdp(self, index: int, text: str) -> bool:
        if index >= len(self._backend_ids) or self._backend_ids[index] is None:
            return False
        backend_id = self._backend_ids[index]
        try:
            resolve = await self._page.send(uc.cdp.dom.resolve_node(backend_node_id=backend_id))
            if not resolve or not hasattr(resolve, 'object_id'):
                return False
            obj_id = resolve.object_id
            center = await self._get_element_center(index)
            if center is not None:
                await self._page.mouse_click(center[0], center[1])
                await asyncio.sleep(0.2)
            await self._page.send(
                uc.cdp.runtime.call_function_on(
                    function_declaration=f"""
                        function() {{
                            this.value = '';
                            this.focus();
                            this.value = `{text}`;
                            this.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            this.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            return true;
                        }}
                    """,
                    object_id=obj_id,
                    return_by_value=True
                )
            )
            return True
        except Exception as e:
            print(f"CDP 输入失败: {e}")
            return False

    async def _input_by_coordinates(self, index: int, text: str) -> bool:
        center = await self._get_element_center(index)
        if not center:
            return False
        await self._page.mouse_click(center[0], center[1])
        await asyncio.sleep(0.2)
        await self._page.send_keys("^a")
        await self._page.send_keys("\b")
        await self._page.send_keys(text)
        return True

    async def _cmd_type(self, index: int, text: str):
        if not await self._ensure_element_visible(index):
            return await self._build_response(False, "无法确保元素可见", None)
        success = False
        if await self._input_by_css_selector(index, text):
            success = True
        elif await self._input_by_cdp(index, text):
            success = True
        elif await self._input_by_coordinates(index, text):
            success = True
        return await self._build_response(success, f"输入 '{text}' 完成" if success else "输入失败", {"success": success})

    async def _cmd_view(self):
        vp = await self._get_viewport_info()
        return await self._build_response(True, "视口信息", vp)

    async def _cmd_refresh(self):
        await self._refresh_snapshot()
        return await self._build_response(True, "手动刷新完成", None)

    async def _cmd_back(self):
        """智能后退：正确处理浏览器历史和页面栈，不增加栈大小"""
        hist_len = await self._evaluate("window.history.length") or 0

        # 情况1：浏览器历史后退（同标签页后退）
        if hist_len > 1:
            try:
                before_url = await self._evaluate("window.location.href")
                await self._page.back()
                await asyncio.sleep(1)
                await self._wait_loading()
                after_url = await self._evaluate("window.location.href")
                if before_url != after_url:
                    await self._refresh_snapshot()
                    # 同步页面栈：在栈中查找后退后的 URL
                    found_idx = -1
                    for i, rec in enumerate(self._page_stack):
                        if rec['url'] == after_url:
                            found_idx = i
                            break
                    if found_idx >= 0:
                        self._page_stack = self._page_stack[:found_idx + 1]
                        self._stack_index = found_idx
                    else:
                        await self._record_page_visit(self._page)
                    return await self._build_response(True, "浏览器历史后退", {"method": "history_back"})
                else:
                    return await self._build_response(False, "后退失败：URL未变化", None)
            except Exception as e:
                print(f"浏览器后退异常: {e}")

        # 情况2：无浏览器历史，通过页面栈切换标签页（关闭当前页）
        await self._clean_page_stack()
        if self._stack_index > 0:
            prev_record = self._page_stack[self._stack_index - 1]
            prev_url = prev_record['url']
            current_page = self._page

            if prev_record.get('page') and prev_record['page'] != current_page:
                try:
                    await prev_record['page'].evaluate("1")
                    self._page = prev_record['page']
                    await self._page.activate()
                except Exception as e:
                    print(f"切换到页面对象失败，将使用导航: {e}")
                    await self._navigate_to(prev_url)
            else:
                await self._navigate_to(prev_url)

            # 关闭当前标签页
            if current_page != self._page:
                try:
                    await current_page.close()
                    print("✓ 已关闭后退前的标签页")
                except Exception as e:
                    print(f"关闭标签页失败: {e}")

            # 更新栈：丢弃当前索引及之后的所有记录
            self._page_stack = self._page_stack[:self._stack_index]
            self._stack_index = len(self._page_stack) - 1

            await self._refresh_snapshot()
            return await self._build_response(True, "切换到上一个标签页并关闭当前页", {"method": "tab_switch"})

        return await self._build_response(False, "无法后退：无浏览器历史且无上一个页面", None)

    async def _cmd_forward(self):
        try:
            current_url = await self._evaluate("window.location.href")
            await self._page.send(uc.cdp.runtime.evaluate("window.history.forward()"))
            await asyncio.sleep(0.1)
            after_url = await self._evaluate("window.location.href")
            if current_url != after_url:
                await self._refresh_snapshot()
                await self._record_page_visit(self._page)
                return await self._build_response(True, "前进成功", None)
            else:
                return await self._build_response(False, "无法前进", None)
        except Exception as e:
            print(f"前进操作异常: {e}")
            return await self._build_response(False, "无法前进", None)

    async def _cmd_history(self):
        await self._clean_page_stack()
        stack_size = len(self._page_stack)
        current_idx = self._stack_index
        hist_len = await self._evaluate("window.history.length") or 0
        return await self._build_response(True, "页面栈状态", {
            "stack_size": stack_size,
            "current_index": current_idx,
            "can_back": current_idx > 0,
            "can_forward": current_idx < stack_size - 1,
            "browser_history_length": hist_len
        })

    async def _cmd_tabs(self):
        await self._browser.update_targets()
        tabs_info = []
        for i, tab in enumerate(self._browser.tabs):
            url = getattr(tab, 'url', 'loading...')
            tabs_info.append({"index": i, "url": url, "current": (tab == self._page)})
        return await self._build_response(True, "标签页列表", tabs_info)

    async def _cmd_switch(self, index: int):
        await self._browser.update_targets()
        tabs = self._browser.tabs
        if 0 <= index < len(tabs):
            self._page = tabs[index]
            await self._page.activate()
            await self._record_page_visit(self._page)
            return await self._build_response(True, f"已切换到标签页 {index}", None)
        return await self._build_response(False, f"索引 {index} 超出范围", None)

    async def _cmd_page(self):
        hist = await self._cmd_history()
        extra = hist.get('result', {}) if hist.get('success') else {}
        return await self._build_response(True, "当前页面信息", extra)

    async def _cmd_reset(self):
        await self._browser.update_targets()
        tabs = self._browser.tabs
        for i in range(len(tabs) - 1, 0, -1):
            try:
                await tabs[i].close()
            except Exception as e:
                print(f"关闭标签页 {i} 失败: {e}")
        await self._browser.update_targets()
        self._page = self._browser.tabs[0]
        await self._page.activate()
        await self._navigate_to(self._initial_url)
        self._page_stack = []
        self._stack_index = -1
        await self._record_page_visit(self._page)
        return await self._build_response(True, "重置到初始状态", None)

    async def _cmd_close(self):
        if self._browser:
            await self._browser.aclose()
        self._initialized = False
        return {"success": True, "message": "浏览器已关闭", "pageinfo": None, "result": None}

    async def _cmd_dump(self, filename: str = "elements_dump.json"):
        await self._ensure_initialized()
        await self._refresh_snapshot()
        # 构建带索引的临时元素列表（与 list 命令中的格式一致）
        temp_elements = []
        for i, elem in enumerate(self._elements):
            temp_elements.append({
                "index": i,
                "tag": elem.get("tag", ""),
                "id": elem.get("id", ""),
                "name": elem.get("name", ""),
                "text": elem.get("text", ""),
            })
        # 复用格式化方法，生成紧凑列表
        formatted_elements = self._format_elements_for_llm(temp_elements)
        data = {
            "url": await self._evaluate("window.location.href"),
            "title": await self._evaluate("document.title"),
            "timestamp": asyncio.get_event_loop().time(),
            "elements_count": len(self._elements),
            "links_count": len(self._links),
            "codes_count": len(self._code_blocks),
            "elements": formatted_elements,
            "links": self._links,
            "code_blocks": self._code_blocks,
        }
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            print(f"✓ 元素信息已导出到 {filename}")
            return await self._build_response(True, f"已导出到 {filename}", {"filename": filename})
        except Exception as e:
            print(f"导出失败: {e}")
            return await self._build_response(False, f"导出失败: {e}", None)

    async def _debug_highlight_and_wait(self, backend_id: int):
        """高亮元素并等待用户按键后清除（用于调试命令 t）"""
        await self._highlight_by_backend_id(backend_id)
        print("\n已添加红框")
        input("按回车继续...")
        await self._clear_highlight()

    async def _cmd_test(self, index: int):
        await self._ensure_initialized()
        if index >= len(self._elements):
            print(f"索引 {index} 超出范围")
            return await self._build_response(False, f"索引 {index} 无效", None)
        elem = self._elements[index]
        backend_id = self._backend_ids[index] if index < len(self._backend_ids) else None
        print("\n" + "=" * 80)
        print("CDP 坐标调试")
        print("=" * 80)
        print(f"索引: {index}, 标签: {elem.get('tag')}, ID: {elem.get('id')}")
        vp = await self._get_viewport_info()
        # 拆分长行，避免重复代码段警告
        print(
            f"\n视口: scroll=({vp['scrollX']:.0f},{vp['scrollY']:.0f}), "
            f"size={vp['viewportWidth']:.0f}x{vp['viewportHeight']:.0f}, "
            f"dpr={vp['devicePixelRatio']}"
        )
        if index < len(self._bounds) and self._bounds[index]:
            b = self._bounds[index]
            print(f"Snapshot bounds: x={b['x']:.1f}, y={b['y']:.1f}, w={b['width']:.1f}, h={b['height']:.1f}")
        if backend_id is not None and isinstance(backend_id, int) and backend_id > 0:
            center = await self._get_element_center(index)
            if center:
                print(f"\n实时 rect 中心: ({center[0]:.1f}, {center[1]:.1f})")
            await self._debug_highlight_and_wait(backend_id)
        else:
            print("没有有效的 backend_id，无法高亮")
        print("\n调试结束")
        return await self._build_response(True, "调试完成", None)

    async def _cmd_hh(self):
        before = await self._page.evaluate("!!document.getElementById('__DEBUG_HIGHLIGHT__')")
        await self._clear_highlight()
        after = await self._page.evaluate("!!document.getElementById('__DEBUG_HIGHLIGHT__')")
        print(f"高亮清除前存在: {before}, 清除后存在: {after}")
        return await self._build_response(True, "高亮框已清除", {"before": before, "after": after})

    async def _cmd_force(self):
        print("force 命令：在当前版本中无实际作用（保留用于兼容）")
        return await self._build_response(True, "force 占位命令", None)

    async def _highlight_by_backend_id(self, backend_id: int, color: str = "red", width: int = 3):
        if not isinstance(backend_id, int) or backend_id <= 0:
            print(f"高亮失败: 无效的 backend_id: {backend_id}")
            return
        try:
            resolve = await self._page.send(uc.cdp.dom.resolve_node(backend_node_id=backend_id))  # type: ignore
            if not resolve or not hasattr(resolve, 'object_id'):
                print("无法解析节点")
                return
            obj_id = resolve.object_id
            await self._page.send(
                uc.cdp.runtime.call_function_on(
                    function_declaration=f"""
                    function() {{
                        const old = document.getElementById('__DEBUG_HIGHLIGHT__');
                        if(old) old.remove();
                        const r = this.getBoundingClientRect();
                        const div = document.createElement('div');
                        div.id = '__DEBUG_HIGHLIGHT__';
                        div.style.cssText = `
                            position: fixed;
                            left: ${{r.left}}px;
                            top: ${{r.top}}px;
                            width: ${{r.width}}px;
                            height: ${{r.height}}px;
                            border: {width}px solid {color};
                            pointer-events: none;
                            z-index: 99999999;
                            box-sizing: border-box;
                        `;
                        document.body.appendChild(div);
                        return true;
                    }}
                    """,
                    object_id=obj_id
                )
            )
        except Exception as e:
            print(f"高亮失败: {e}")

    async def _clear_highlight(self):
        try:
            await self._page.evaluate("""
                () => {
                    const el = document.getElementById('__DEBUG_HIGHLIGHT__');
                    if(el) el.remove();
                }
            """)
        except Exception as e:
            # 清除高亮失败不影响主流程，仅记录日志
            print(f"清除高亮失败: {e}")

    @staticmethod
    def _print_sep(length: int = 60):
        """打印分隔线（默认长度60，可指定）"""
        print("\n" + "=" * length)
    # ==================== 统一入口 ====================

    async def execute(self, cmd: str, **params) -> Dict[str, Any]:
        # 命令别名
        alias = {
            "init": self.CMD_INIT, "go": self.CMD_GO, "list": self.CMD_LIST, "detail": self.CMD_DETAIL,
            "show": self.CMD_SHOW, "scroll": self.CMD_SCROLL, "move": self.CMD_MOVE, "click": self.CMD_CLICK,
            "type": self.CMD_TYPE, "view": self.CMD_VIEW, "refresh": self.CMD_REFRESH, "back": self.CMD_BACK,
            "forward": self.CMD_FORWARD, "history": self.CMD_HISTORY, "tabs": self.CMD_TABS, "switch": self.CMD_SWITCH,
            "page": self.CMD_PAGE, "reset": self.CMD_RESET, "close": self.CMD_CLOSE, "dump": self.CMD_DUMP,
            "t": self.CMD_TEST, "hh": self.CMD_HH, "force": self.CMD_FORCE, "h": self.CMD_HELP, "q": self.CMD_QUIT
        }
        normalized = alias.get(cmd, cmd)

        if self.auto_init and not self._initialized and normalized not in (self.CMD_INIT, self.CMD_CLOSE):
            await self._ensure_initialized(params.get("url"))

        # 路由
        if normalized == self.CMD_INIT:
            return await self._cmd_init(params.get("url"), params.get("headless"))
        elif normalized == self.CMD_GO:
            return await self._cmd_go(params["url"])
        elif normalized == self.CMD_LIST:
            return await self._cmd_list(
                limit=params.get("limit"), tag_filter=params.get("tag_filter"),
                save_to_file=params.get("save", False), filename=params.get("filename", "elements_list.txt")
            )
        elif normalized == self.CMD_DETAIL:
            return await self._cmd_detail(params["index"])
        elif normalized == self.CMD_SHOW:
            return await self._cmd_show(params["index"])
        elif normalized == self.CMD_SCROLL:
            return await self._cmd_scroll(params["index"])
        elif normalized == self.CMD_MOVE:
            return await self._cmd_move(params["index"], params.get("highlight", False))
        elif normalized == self.CMD_CLICK:
            return await self._cmd_click(params["index"], params.get("auto_switch", True))
        elif normalized == self.CMD_TYPE:
            return await self._cmd_type(params["index"], params["text"])
        elif normalized == self.CMD_VIEW:
            return await self._cmd_view()
        elif normalized == self.CMD_REFRESH:
            return await self._cmd_refresh()
        elif normalized == self.CMD_BACK:
            return await self._cmd_back()
        elif normalized == self.CMD_FORWARD:
            return await self._cmd_forward()
        elif normalized == self.CMD_HISTORY:
            return await self._cmd_history()
        elif normalized == self.CMD_TABS:
            return await self._cmd_tabs()
        elif normalized == self.CMD_SWITCH:
            return await self._cmd_switch(params["index"])
        elif normalized == self.CMD_PAGE:
            return await self._cmd_page()
        elif normalized == self.CMD_RESET:
            return await self._cmd_reset()
        elif normalized == self.CMD_CLOSE:
            return await self._cmd_close()
        elif normalized == self.CMD_DUMP:
            return await self._cmd_dump(params.get("filename", "elements_dump.json"))
        elif normalized == self.CMD_TEST:
            return await self._cmd_test(params["index"])
        elif normalized == self.CMD_HH:
            return await self._cmd_hh()
        elif normalized == self.CMD_FORCE:
            return await self._cmd_force()
        elif normalized == self.CMD_HELP:
            print(self.HELP_TEXT)
            return await self._build_response(True, "帮助信息已显示", None)
        elif normalized == self.CMD_QUIT:
            return {"success": True, "message": "退出", "pageinfo": None, "result": None}
        else:
            return await self._build_response(False, f"未知命令: {cmd}", None)

    # ==================== 交互式循环 ====================

    async def interactive_loop(self):
        self._print_sep(80)
        print("BrowserAutomator 交互式调试模式")
        print("=" * 80)
        print(self.SHORT_HELP)
        print(f"自动刷新: {'开启' if self.auto_refresh else '关闭'}")
        print("-" * 80)

        alias = {
            'list': 'l', 'detail': 'd', 'show': 'ge', 'scroll': 's',
            'move': 'm', 'click': 'c', 'type': 'i', 'view': 'v',
            'refresh': 'r', 'back': 'back', 'forward': 'forward',
            'history': 'history', 'tabs': 'tabs', 'switch': 'switch',
            'page': 'page', 'reset': 'reset', 'rst': 'reset',
            'init': 'init', 'go': 'go', 'help': 'h', 'quit': 'q',
            'dump': 'dump', 't': 't', 'hh': 'hh', 'force': 'force'
        }

        while True:
            try:
                raw = input("\n请输入命令: ").strip()
                if not raw:
                    continue
                parts = raw.split()
                raw_cmd = parts[0].lower()
                cmd = alias.get(raw_cmd, raw_cmd)

                if cmd == 'q':
                    print("退出程序...")
                    break
                if cmd == 'h':
                    print(self.HELP_TEXT)
                    continue

                if cmd == 'r':
                    res = await self.execute("refresh")
                    print(f"刷新结果: {res['message']}")
                    continue

                if cmd == 'l':
                    # 解析参数：支持 limit 和 tag_filter（不支持 save）
                    limit = None
                    tag_filter = None
                    i = 1
                    while i < len(parts):
                        p = parts[i]
                        if p.isdigit():
                            limit = int(p)
                        else:
                            tag_filter = p
                        i += 1
                    res = await self.execute("list", limit=limit, tag_filter=tag_filter)
                    if not res['success']:
                        print(f"错误: {res['message']}")
                        continue
                    elements = res['result']['elements']
                    total = res['result']['total']
                    import json
                    # 格式化输出，带缩进（制表符）
                    json_str = json.dumps(elements, ensure_ascii=False, indent='\t')
                    newline_count = json_str.count('\n')
                    tab_count = json_str.count('\t')
                    print(f"\n<<<EL>>>\n{json_str}\n<<</EL>>>")
                    print(f"共 {total} 个元素。JSON 中包含换行符: {newline_count}，制表符: {tab_count}。")
                    continue

                if cmd == 'd':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    try:
                        idx = int(parts[1])
                    except ValueError:
                        print("错误: 索引必须是数字")
                        continue
                    res = await self.execute("detail", index=idx)
                    if not res['success']:
                        print(f"错误: {res['message']}")
                        continue
                    det = res['result']
                    self._print_sep(60)
                    print(f"元素详细信息 [索引: {idx}]")
                    print("=" * 60)
                    for k in ['tag', 'id', 'type', 'name', 'value', 'placeholder']:
                        if det.get(k):
                            print(f"{k}: {det[k]}")
                    if det.get('text'):
                        print(f"文本: {det['text'][:200]}")
                    if det.get('linkId'):
                        print(f"链接ID: {det['linkId']}")
                    print(f"backend_node_id: {det.get('backend_id')}")
                    if det.get('center_x'):
                        print(f"中心点: ({det['center_x']:.0f}, {det['center_y']:.0f})")
                    continue

                if cmd == 'ge':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    res = await self.execute("show", index=idx)
                    print(f"{'✓' if res['success'] else '❌'} 执行{'成功' if res['success'] else '失败'}")
                    continue

                if cmd == 's':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    res = await self.execute("scroll", index=idx)
                    print(f"滚动结果: {res['message']}")
                    continue

                if cmd == 'm':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    highlight = len(parts) >= 3 and parts[2] == 'h'
                    res = await self.execute("move", index=idx, highlight=highlight)
                    print(f"移动结果: {res['message']}")
                    continue

                if cmd == 'c':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    auto_switch = True
                    if len(parts) >= 3:
                        auto_switch = parts[2].lower() != 'false'
                    res = await self.execute("click", index=idx, auto_switch=auto_switch)
                    if res['success']:
                        click_res = res.get('result', {})
                        if click_res.get('new_page_opened'):
                            print("\n✓ 点击成功，已自动切换到新标签页")
                        elif click_res.get('url_changed'):
                            print("\n✓ 点击成功，当前页面已跳转")
                        else:
                            print("\n✓ 点击成功")
                    else:
                        print(f"\n❌ 点击失败: {res['message']}")
                    continue

                if cmd == 'i':
                    if len(parts) < 3:
                        print("错误: 格式: i <索引> <文本>")
                        continue
                    idx = int(parts[1])
                    text = ' '.join(parts[2:])
                    res = await self.execute("type", index=idx, text=text)
                    print(f"输入结果: {res['message']}")
                    continue

                if cmd == 'v':
                    res = await self.execute("view")
                    if res['success'] and res['result']:
                        vp = res['result']
                        print(f"\n=== 视口信息 ===")
                        print(f"  滚动偏移: ({vp['scrollX']:.0f}, {vp['scrollY']:.0f})")
                        print(f"  视口尺寸: {vp['viewportWidth']:.0f} x {vp['viewportHeight']:.0f}")
                        print(f"  设备像素比: {vp['devicePixelRatio']}")
                    continue

                if cmd == 'back':
                    res = await self.execute("back")
                    print(f"\n后退结果: {'成功' if res['success'] else '失败'}")
                    if res.get('result'):
                        print(f"  方法: {res['result'].get('method', 'unknown')}")
                    if res['pageinfo']:
                        print(f"  当前URL: {res['pageinfo']['url'][:80]}")
                    continue

                if cmd == 'forward':
                    res = await self.execute("forward")
                    print(f"\n前进结果: {'成功' if res['success'] else '失败'}")
                    if res['pageinfo']:
                        print(f"  当前URL: {res['pageinfo']['url'][:80]}")
                    continue

                if cmd == 'history':
                    res = await self.execute("history")
                    if res['success']:
                        st = res['result']
                        print(f"\n=== 页面栈状态 ===")
                        print(f"  栈大小: {st.get('stack_size', 0)}")
                        print(f"  当前索引: {st.get('current_index', -1)}")
                        print(f"  可后退(栈): {st.get('can_back', False)}")
                        print(f"  可前进(栈): {st.get('can_forward', False)}")
                        print(f"  浏览器历史长度(参考): {st.get('browser_history_length', 0)}")
                    continue

                if cmd == 'tabs':
                    res = await self.execute("tabs")
                    if res['success']:
                        tabs = res['result']
                        print(f"\n=== 标签页列表 (共 {len(tabs)} 个) ===")
                        for tab in tabs:
                            is_main = " [MAIN]" if tab['index'] == 0 else ""
                            is_current = " 👈 CURRENT" if tab.get('current') else ""
                            url = tab['url'][:80]
                            print(f"[{tab['index']}]{is_main}{is_current} {url}")
                    continue

                if cmd == 'switch':
                    if len(parts) < 2:
                        print("错误: 请提供标签页索引")
                        continue
                    try:
                        idx = int(parts[1])
                    except ValueError:
                        print("错误: 索引必须是数字")
                        continue
                    res = await self.execute("switch", index=idx)
                    print(f"切换结果: {res['message']}")
                    continue

                if cmd == 'page':
                    res = await self.execute("page")
                    if res['success'] and res['pageinfo']:
                        pi = res['pageinfo']
                        print(f"\n=== 当前页面信息 ===")
                        print(f"  URL: {pi['url'][:80]}")
                        print(f"  标题: {pi['title'][:80]}")
                        extra = res.get('result', {})
                        print(
                            f"  栈可后退: {extra.get('can_back', False)} | 栈可前进: {extra.get('can_forward', False)}")
                    else:
                        print("无法获取页面信息")
                    continue

                if cmd in ('reset', 'rst'):
                    res = await self.execute("reset")
                    print(f"重置结果: {res['message']}")
                    continue

                if cmd == 'init':
                    url = parts[1] if len(parts) > 1 else None
                    headless = len(parts) > 2 and parts[2] == 'headless'
                    res = await self.execute("init", url=url, headless=headless)
                    print(f"初始化结果: {res['message']}")
                    continue

                if cmd == 'go':
                    if len(parts) < 2:
                        print("错误: 请提供 URL")
                        continue
                    url = parts[1]
                    if not url or url.isspace():
                        print("错误: URL 不能为空")
                        continue
                    res = await self.execute("go", url=url)
                    print(f"导航结果: {res['message']}")
                    continue

                if cmd == 'dump':
                    filename = parts[1] if len(parts) > 1 else "elements_dump.json"
                    res = await self.execute("dump", filename=filename)
                    print(f"导出结果: {res['message']}")
                    continue

                if cmd == 't':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    await self.execute("t", index=idx)
                    continue

                if cmd == 'hh':
                    res = await self.execute("hh")
                    print(f"高亮清除结果: {res['message']}")
                    continue

                if cmd == 'force':
                    res = await self.execute("force")
                    print(f"force 命令: {res['message']}")
                    continue

                print(f"未知命令: {raw_cmd}")
                print(self.SHORT_HELP)

            except ValueError as e:
                print(f"输入错误: {e}")
            except KeyboardInterrupt:
                print("\n用户中断")
                break
            except Exception as e:
                print(f"执行错误: {e}")
                import traceback
                traceback.print_exc()

    async def close(self):
        await self.execute("close")

async def __runtest():
    global _TARGET_INTERACTIVE_AND_TEXT
    automator = BrowserAutomator(auto_init=True, default_url="www.baidu.com", target_tags=_TARGET_INTERACTIVE_AND_TEXT)
    await automator.execute("init")
    '''
    # 列出页面元素（自动触发初始化）
    res = await automator.execute("list")
    print(res["pageinfo"]["elements_count"])

    # 点击搜索框（假设索引为 4）
    res = await automator.execute("click", index=4, auto_switch=False)

    # 输入关键词
    res = await automator.execute("type", index=4, text="人工智能")

    # 导航到搜索结果页（假设点击搜索按钮后）
    res = await automator.execute("go", url="https://www.baidu.com/s?wd=AI")

    # 后退
    res = await automator.execute("back")
    '''

    await automator.interactive_loop()
    # 关闭
    await automator.close()

if __name__ == "__main__":
    asyncio.run(__runtest())


