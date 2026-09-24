import asyncio
import nodriver as uc
from WebPageParser import WebPageParser
from typing import Optional, Tuple, Dict, List
import os

os.environ["no_proxy"] = "127.0.0.1,localhost"

class BrowserTool:
    """
    交互式测试程序
    用于测试 WebPageParser 的解析和鼠标交互功能
    """

    # ========== 静态帮助信息 ==========
    HELP_TEXT = """
╔══════════════════════════════════════════════════════════════════════════════╗
║                              InteractiveTester 命令帮助                        ║
╚══════════════════════════════════════════════════════════════════════════════╝

【基础命令】
  l [n]         - 列出元素（n为显示数量，默认50）
  l save [n] [filename] - 列出元素并保存到文件（默认文件名: elements_list.txt）
  d <索引>      - 显示元素详细信息（实时获取坐标）
  v             - 查看视口信息（滚动偏移、尺寸、像素比）
  r             - 手动刷新页面信息
  q             - 退出程序

【导航命令】
  ge <索引>     - 确保元素可见（独立测试滚动功能）
  s <索引>      - 滚动到元素位置
  m <索引> [h]  - 移动光标到元素（自动滚动，可选高亮）
  c <索引>      - 点击元素（自动滚动，自动检测并切换新标签页）
  i <索引> <文本> - 向元素输入文本（自动滚动、聚焦、输入）

【页面导航命令】
  back          - 返回上一页（自动处理同标签页后退和新标签页关闭）
  forward       - 前进到下一页
  history       - 查看历史记录状态

【标签页管理命令】
  tabs          - 查看所有标签页
  switch <索引> - 切换到指定标签页
  page          - 查看当前页面信息
  reset         - 重置到初始状态（关闭所有额外标签页，回到初始页面）

【调试命令】
  t <索引>      - CDP坐标调试（对比多种坐标获取方式）
  hh            - 查看/清除页面高亮框
  force         - 手动强制当前标签页模式（如未自动生效）

【其他】
  h             - 显示此帮助

════════════════════════════════════════════════════════════════════════════════
【使用示例】
  l 20          - 列出前20个元素
  l save        - 列出元素并保存到默认文件
  l save 100 my_elements.txt - 列出前100个元素并保存到指定文件
  ge 427        - 测试索引427的元素滚动功能
  m 427 h       - 移动鼠标到元素427并高亮显示
  c 427         - 点击元素427（自动滚动并点击）
  i 107 人工智能 - 向搜索框输入"人工智能"
  back          - 返回上一页（同标签页后退或关闭新标签页）
  tabs          - 查看所有打开的标签页
  switch 0      - 切换回第一个标签页
  reset         - 关闭所有额外标签页，回到初始run时的页面

【注意事项】
  🔗 图标表示有 backend_node_id（可精确定位）
  所有操作默认自动滚动到元素
  初始化时设置 force_same_tab=True 可强制在当前标签页打开链接
════════════════════════════════════════════════════════════════════════════════
"""

    SHORT_HELP = "可用命令: l, d, ge, s, m, c, i, v, r, t, hh, back, forward, history, tabs, switch, page, reset, force, h, q | 输入 'h' 查看详细帮助"

    def __init__(self, target_tags: Optional[list] = None, auto_refresh: bool = True, headless=False):
        self.web_page_parser = WebPageParser(verbose=True, filter_css=True, css_threshold=0.5)
        self.target_tags = target_tags
        self.browser = None
        self.page = None
        self.auto_refresh = auto_refresh
        self.elements = []
        self.links = []
        self.codes = []
        self.bounds = []
        self.backend_node_ids = []
        self._last_url = ""
        self._force_same_tab_injected = False
        self._initial_page = None  # 记录初始页面
        self._initial_url = ""  # 记录初始URL
        self._page_stack = []  # 页面访问栈，存储 page 对象
        self._current_stack_index = -1  # 当前在栈中的位置（-1 表示未记录）

    async def wait_loading(self):
        await self.page.evaluate("""
            () => new Promise((resolve) => {
                if (document.readyState === 'complete') {
                    resolve();
                } else {
                    window.addEventListener('load', resolve);
                }
            })
        """)
        await self.page.wait(2)

    async def refresh_page_info(self):
        """重新捕获页面快照并解析"""
        print("\n[刷新] 正在重新捕获页面信息...")
        try:
            current_url = await self.page.evaluate("window.location.href")
            if current_url != self._last_url:
                print(f"[刷新] URL 已变化: {current_url}")
                self._last_url = current_url

            await self.wait_loading()

            snapshot_result = await self.page.feed_cdp(
                uc.cdp.dom_snapshot.capture_snapshot(
                    computed_styles=["display", "visibility"],
                    include_dom_rects=True,
                )
            )

            self.elements, self.links, self.codes, self.bounds, self.backend_node_ids = \
                self.web_page_parser.extract_visible_elements_and_urllist(
                    snapshot_result, target_tags=self.target_tags
                )

            bounds_count = sum(1 for b in self.bounds if b is not None)
            backend_count = sum(1 for bid in self.backend_node_ids if bid is not None)
            print(
                f"[刷新] 完成: {len(self.elements)} 元素, {len(self.links)} 链接, 有坐标: {bounds_count}, 有backend_id: {backend_count}")

        except Exception as e:
            print(f"[刷新] 失败: {e}")

    async def _maybe_refresh(self):
        if self.auto_refresh:
            await self.refresh_page_info()

    async def init_browser(self):
        print("正在启动浏览器...")
        self.browser = await uc.start()
        print("浏览器启动成功")

    async def navigate_to(self, url: str):
        print(f"正在访问: {url}")
        self.page = await self.browser.get(url)
        self._initial_page = self.page  # 记录初始页面
        self._initial_url = url  # 记录初始URL
        self._last_url = url
        await self.wait_loading()
        print("页面加载完成")

        try:
            _, bounds = await self.page.get_window()
            if bounds and hasattr(bounds, 'width') and hasattr(bounds, 'height'):
                await self.page.mouse_move_from_pos(
                    start_x=0, start_y=0,
                    target_x=bounds.width / 2, target_y=bounds.height / 2,
                    flash=True
                )
        except Exception as e:
            print(f"初始化鼠标位置失败: {e}")
            return

        self._page_stack = [self.page]
        self._current_stack_index = 0

    async def capture_and_parse(self):
        print("正在捕获页面快照...")
        snapshot_result = await self.page.feed_cdp(
            uc.cdp.dom_snapshot.capture_snapshot(
                computed_styles=["display", "visibility"],
                include_dom_rects=True,
            )
        )

        print("正在解析页面结构...")
        self.elements, self.links, self.codes, self.bounds, self.backend_node_ids = \
            self.web_page_parser.extract_visible_elements_and_urllist(
                snapshot_result, target_tags=self.target_tags
            )

        bounds_count = sum(1 for b in self.bounds if b is not None)
        backend_count = sum(1 for bid in self.backend_node_ids if bid is not None)
        print(f"解析完成: {len(self.elements)} 元素, {len(self.links)} 链接")
        print(f"  - 有坐标: {bounds_count}, 有backend_id: {backend_count}, 代码块: {len(self.codes)}")

    async def get_viewport_info(self) -> dict:
        try:
            scroll_x = await self.page.evaluate("window.scrollX")
            scroll_y = await self.page.evaluate("window.scrollY")
            viewport_width = await self.page.evaluate("window.innerWidth")
            viewport_height = await self.page.evaluate("window.innerHeight")
            dpr = await self.page.evaluate("window.devicePixelRatio")

            return {
                "scrollX": scroll_x or 0,
                "scrollY": scroll_y or 0,
                "viewportWidth": viewport_width or 0,
                "viewportHeight": viewport_height or 0,
                "devicePixelRatio": dpr or 1
            }
        except Exception as e:
            print(f"获取视口信息失败: {e}")
            return {"scrollX": 0, "scrollY": 0, "viewportWidth": 0, "viewportHeight": 0, "devicePixelRatio": 1}

    # ========== Page 管理方法 ==========
    def _record_page_visit(self, new_page):
        """记录新页面到访问栈（用于跨标签页后退）"""
        # 如果当前不在栈顶，说明之前后退过，需要截断后续
        if self._current_stack_index < len(self._page_stack) - 1:
            self._page_stack = self._page_stack[:self._current_stack_index + 1]
        # 避免重复记录同一个页面对象
        if self._page_stack and self._page_stack[-1] == new_page:
            return
        self._page_stack.append(new_page)
        self._current_stack_index = len(self._page_stack) - 1

    def _get_current_tab_index(self) -> int:
        """获取当前标签页在 tabs 列表中的索引"""
        if not self.browser:
            return -1
        try:
            return self.browser.tabs.index(self.page)
        except ValueError:
            return -1

    async def get_page_history_state(self) -> dict:
        """获取当前页面的历史记录状态（增强健壮性）"""
        try:
            # 分别获取各值，避免复杂对象返回
            history_len = await self.page.evaluate("window.history.length")
            current_url = await self.page.evaluate("window.location.href")
            referrer = await self.page.evaluate("document.referrer")

            can_go_back = history_len > 1
            can_go_forward = False

            # 检查能否前进（谨慎操作，避免影响历史）
            if can_go_back:
                try:
                    # 保存当前 URL
                    before_url = current_url
                    # 尝试前进一小步
                    await self.page.evaluate("window.history.forward()")
                    await asyncio.sleep(0.1)
                    after_url = await self.page.evaluate("window.location.href")
                    if before_url != after_url:
                        can_go_forward = True
                        # 立即后退恢复
                        await self.page.evaluate("window.history.back()")
                        await asyncio.sleep(0.1)
                except Exception as e:
                    print(f"检查能否前进时出错: {e}")

            return {
                "canGoBack": can_go_back,
                "canGoForward": can_go_forward,
                "historyLength": history_len,
                "currentUrl": current_url,
                "referrer": referrer
            }
        except Exception as e:
            print(f"获取历史状态失败: {e}")
            import traceback
            traceback.print_exc()
            return {
                "canGoBack": False,
                "canGoForward": False,
                "historyLength": 0,
                "currentUrl": "unknown",
                "referrer": ""
            }

    async def _navigate_to_url(self, url: str, page=None):
        """安全导航到指定 URL，兼容不同的页面对象 API"""
        target = page or self.page
        try:
            # 尝试多种导航方式
            if hasattr(target, 'goto'):
                await target.goto(url)
            elif hasattr(target, 'navigate'):
                await target.navigate(url)
            else:
                # 使用 CDP 导航
                await target.send(uc.cdp.page.navigate(url=url))
            print(f"✓ 导航成功: {url[:80]}")
        except Exception as e:
            print(f"❌ 导航到 {url} 失败: {e}")
            raise

    async def back(self, wait_time: float = 1.0) -> dict:
        """
        智能返回上一个页面：
          - 若当前标签页有浏览器历史（history.length > 1），执行同标签页后退。
          - 否则，若存在上一个不同的标签页（栈中记录），则关闭当前标签页并切换到上一个标签页。
          - 若栈中上一个页面与当前相同（不可能，但防御），或没有上一个页面，则返回失败。
        """
        print("\n=== 执行后退操作 ===")

        # 1. 获取当前页面信息
        current_url = await self.page.evaluate("window.location.href")
        print(f"当前 URL: {current_url[:80]}")

        try:
            history_len = await self.page.evaluate("window.history.length")
            print(f"当前标签页历史记录长度: {history_len}")
        except Exception:
            history_len = 1  # 异常时按无历史处理

        # 2. 优先使用同标签页后退（有历史记录）
        if history_len > 1:
            try:
                await self.page.back()
                await asyncio.sleep(wait_time)
                await self.wait_loading()
                after_url = await self.page.evaluate("window.location.href")
                if self.auto_refresh:
                    await self.refresh_page_info()
                if current_url != after_url:
                    print(f"✓ 同标签页后退成功 -> {after_url[:80]}")
                    return {"success": True, "method": "history_back", "url": after_url}
                else:
                    print("⚠ URL 未变化，后退可能无效")
                    return {"success": False, "reason": "URL 未变化"}
            except Exception as e:
                print(f"❌ 同标签页后退失败: {e}")
                return {"success": False, "reason": str(e)}

        # 3. 无历史记录，尝试使用页面栈切换到上一个不同标签页
        # 清理栈中已关闭的页面
        await self._clean_page_stack()

        # 检查栈中是否有上一个页面（且与当前页面不同）
        if self._current_stack_index > 0:
            previous_page = self._page_stack[self._current_stack_index - 1]
            # 防御：如果上一个页面就是当前页面（不应该发生），则视为无效
            if previous_page is self.page:
                print("⚠ 栈中上一个页面与当前页面相同，无法后退")
                return {"success": False, "reason": "栈中无不同页面"}
            # 验证上一个页面是否仍然有效
            try:
                await previous_page.evaluate("window.location.href")
            except Exception:
                print("⚠ 栈中上一个页面已关闭，重新清理栈")
                await self._clean_page_stack()
                if self._current_stack_index > 0:
                    previous_page = self._page_stack[self._current_stack_index - 1]
                else:
                    return {"success": False, "reason": "无有效历史页面"}

            # 记录当前页面（将被关闭）
            current_page_to_close = self.page

            print(f"切换到上一个标签页: {await previous_page.evaluate('window.location.href')}")
            self.page = previous_page
            await self.page.activate()
            self._current_stack_index -= 1

            # 关闭当前无法后退的标签页（若尚未关闭且不是目标页面）
            if current_page_to_close != previous_page:
                try:
                    await current_page_to_close.close()
                    print("✓ 已关闭无法后退的标签页")
                    # 可选：从栈中移除已关闭页面（_clean_page_stack 会处理，但立即移除可保持栈干净）
                    # 注意：此时栈中可能仍包含该页面，但 _clean_page_stack 下次调用会清理
                except Exception as e:
                    print(f"⚠ 关闭标签页失败: {e}")

            if self.auto_refresh:
                await self.refresh_page_info()
            print("✓ 已通过切换标签页完成后退")
            return {"success": True, "method": "tab_switch", "page": self.page}
        else:
            print("❌ 无法后退：当前标签页无历史记录，且没有上一个标签页")
            return {"success": False, "reason": "没有可后退的页面"}

    async def _clean_page_stack(self):
        """清理页面栈中已关闭的页面"""
        valid_pages = []
        for page in self._page_stack:
            try:
                await page.evaluate("window.location.href")
                valid_pages.append(page)
            except Exception:
                print(f"  清理已关闭页面: {page}")
        if len(valid_pages) != len(self._page_stack):
            self._page_stack = valid_pages
            # 重新定位当前页面索引
            try:
                self._current_stack_index = self._page_stack.index(self.page)
            except ValueError:
                # 当前页面可能也被清理了（理论上不应发生），回退到栈顶
                if self._page_stack:
                    self.page = self._page_stack[-1]
                    self._current_stack_index = len(self._page_stack) - 1
                else:
                    self._current_stack_index = -1

    async def forward(self, wait_time: float = 1.0) -> dict:
        """前进到下一页"""
        print("\n=== 执行前进操作 ===")

        before_url = await self.page.evaluate("window.location.href")
        history_state = await self.get_page_history_state()

        if not history_state.get('canGoForward', False):
            print("⚠ 无法前进：已经是最后一页")
            return {"success": False, "reason": "已经是最后一页"}

        try:
            await self.page.send(uc.cdp.runtime.evaluate("window.history.forward()"))
            await asyncio.sleep(wait_time)
            await self.wait_loading()

            after_url = await self.page.evaluate("window.location.href")
            if self.auto_refresh:
                await self.refresh_page_info()

            print(f"✓ 前进成功 -> {after_url[:80]}")
            return {"success": True, "url_changed": before_url != after_url, "current_url": after_url}
        except Exception as e:
            print(f"❌ 前进失败: {e}")
            return {"success": False, "reason": str(e)}

    # ========== 核心坐标获取方法 ==========

    async def get_element_rect_by_backend_id(self, backend_node_id):
        try:
            resolve_result = await self.page.send(uc.cdp.dom.resolve_node(backend_node_id=backend_node_id))
            object_id = resolve_result.object_id

            call_result = await self.page.send(
                uc.cdp.runtime.call_function_on(
                    function_declaration="""
                    function() {
                        const rect = this.getBoundingClientRect();
                        return { rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height } };
                    }
                    """,
                    object_id=object_id,
                    return_by_value=True
                )
            )

            remote_obj = call_result[0]
            if not remote_obj:
                return None

            rect = remote_obj.value.get("rect", {})
            if rect.get("width", 0) == 0 or rect.get("height", 0) == 0:
                return None

            return {
                "x": rect["x"], "y": rect["y"],
                "width": rect["width"], "height": rect["height"],
                "centerX": rect["x"] + rect["width"] / 2,
                "centerY": rect["y"] + rect["height"] / 2
            }
        except Exception as e:
            print(f"获取元素坐标失败: {e}")
            return None

    async def get_element_center(self, index: int):
        if not (0 <= index < len(self.elements) and index < len(self.backend_node_ids)):
            return None

        backend_id = self.backend_node_ids[index]
        if backend_id is None:
            return None

        rect = await self.get_element_rect_by_backend_id(backend_id)
        return (rect["centerX"], rect["centerY"]) if rect else None

    # ========== 核心滚动方法 ==========

    async def ensure_element_visible(self, index: int, wait_time: float = 0.5) -> bool:
        """确保元素在视口内可见，如果不在则自动滚动

        优先级：
            1. 通过 CSS 选择器获取 ElementHandle，调用原生 scrollIntoView()
            2. 通过 backend_node_id 调用 CDP scroll_into_view_if_needed
            3. 通过计算中心坐标滚动（最后手段）
        """
        import time
        start_total = time.perf_counter()
        print(f"\n[计时] 开始 ensure_element_visible 索引 {index}")

        if index >= len(self.elements):
            print(f"❌ 索引 {index} 超出范围")
            return False

        element_info = self.elements[index]
        backend_id = self.backend_node_ids[index] if index < len(self.backend_node_ids) else None

        # === 方法1: 原生 scrollIntoView (通过 ElementHandle) ===
        method1_start = time.perf_counter()
        try:
            # 构建 CSS 选择器
            selector = None
            elem_id = element_info.get('id')
            if elem_id:
                selector = f"#{elem_id}"
            elif element_info.get('name'):
                tag = element_info.get('tag', '')
                name = element_info['name']
                safe_name = name.replace("'", "\\'")
                selector = f"{tag}[name='{safe_name}']"
            elif element_info.get('class'):
                tag = element_info.get('tag', '')
                first_class = element_info['class'].split()[0]
                selector = f"{tag}.{first_class}"

            if selector:
                select_start = time.perf_counter()
                element_handle = await self.page.select(selector, timeout=3)
                select_time = time.perf_counter() - select_start
                print(f"[计时] page.select 耗时: {select_time:.3f}s (selector={selector})")

                if element_handle:
                    # 尝试调用原生 scrollIntoView
                    scroll_start = time.perf_counter()
                    if hasattr(element_handle, 'scroll_into_view'):
                        await element_handle.scroll_into_view()
                    else:
                        await element_handle.evaluate("el => el.scrollIntoView({behavior: 'smooth', block: 'center'})")
                    scroll_time = time.perf_counter() - scroll_start
                    print(f"[计时] scrollIntoView 执行耗时: {scroll_time:.3f}s")

                    await asyncio.sleep(wait_time)
                    if self.auto_refresh:
                        refresh_start = time.perf_counter()
                        await self.refresh_page_info()
                        refresh_time = time.perf_counter() - refresh_start
                        print(f"[计时] refresh_page_info 耗时: {refresh_time:.3f}s")

                    method1_total = time.perf_counter() - method1_start
                    print(f"[计时] 方法1 (原生scrollIntoView) 总耗时: {method1_total:.3f}s")
                    print(f"✓ 原生 scrollIntoView 成功 (selector={selector})")
                    return True
        except Exception as e:
            print(f"  原生 scrollIntoView 失败: {e}")

        method1_total = time.perf_counter() - method1_start
        print(f"[计时] 方法1 尝试失败，耗时: {method1_total:.3f}s")

        # === 方法2: CDP scroll_into_view_if_needed (通过 backend_node_id) ===
        method2_start = time.perf_counter()
        if backend_id is not None:
            try:
                cdp_start = time.perf_counter()
                await self.page.send(
                    uc.cdp.dom.scroll_into_view_if_needed(
                        backend_node_id=backend_id,
                        rect=None
                    )
                )
                cdp_time = time.perf_counter() - cdp_start
                print(f"[计时] CDP scroll_into_view_if_needed 执行耗时: {cdp_time:.3f}s")

                await asyncio.sleep(wait_time)
                if self.auto_refresh:
                    refresh_start = time.perf_counter()
                    await self.refresh_page_info()
                    refresh_time = time.perf_counter() - refresh_start
                    print(f"[计时] refresh_page_info 耗时: {refresh_time:.3f}s")

                method2_total = time.perf_counter() - method2_start
                print(f"[计时] 方法2 (CDP) 总耗时: {method2_total:.3f}s")
                print(f"✓ CDP scroll_into_view_if_needed 成功 (backend_id={backend_id})")
                return True
            except Exception as e:
                print(f"  CDP scroll_into_view_if_needed 失败: {e}")

        method2_total = time.perf_counter() - method2_start
        print(f"[计时] 方法2 尝试失败，耗时: {method2_total:.3f}s")

        # === 方法3: 坐标滚动（最后手段，才会获取元素中心坐标）===
        method3_start = time.perf_counter()
        center = await self.get_element_center(index)
        if not center:
            print(f"❌ 无法获取元素 {index} 的坐标，滚动失败")
            total_time = time.perf_counter() - start_total
            print(f"[计时] 总耗时（失败）: {total_time:.3f}s")
            return False

        cx, cy = center
        viewport_start = time.perf_counter()
        viewport = await self.get_viewport_info()
        viewport_time = time.perf_counter() - viewport_start
        print(f"[计时] get_viewport_info 耗时: {viewport_time:.3f}s")

        vh, vw = viewport['viewportHeight'], viewport['viewportWidth']
        scroll_y, scroll_x = viewport['scrollY'], viewport['scrollX']

        target_y = max(0, scroll_y + cy - vh / 2)
        target_x = max(0, scroll_x + cx - vw / 2)

        try:
            scroll_start = time.perf_counter()
            await self.page.evaluate(f"window.scrollTo({{left: {target_x}, top: {target_y}, behavior: 'smooth'}});")
            scroll_time = time.perf_counter() - scroll_start
            print(f"[计时] window.scrollTo 执行耗时: {scroll_time:.3f}s")

            await asyncio.sleep(wait_time)
            if self.auto_refresh:
                refresh_start = time.perf_counter()
                await self.refresh_page_info()
                refresh_time = time.perf_counter() - refresh_start
                print(f"[计时] refresh_page_info 耗时: {refresh_time:.3f}s")

            method3_total = time.perf_counter() - method3_start
            print(f"[计时] 方法3 (坐标滚动) 总耗时: {method3_total:.3f}s")
            print(f"✓ 坐标滚动成功 (target={target_x:.0f}, {target_y:.0f})")
            total_time = time.perf_counter() - start_total
            print(f"[计时] ensure_element_visible 总耗时: {total_time:.3f}s")
            return True
        except Exception as e:
            print(f"❌ 坐标滚动失败: {e}")

        total_time = time.perf_counter() - start_total
        print(f"[计时] 总耗时（失败）: {total_time:.3f}s")
        return False

    async def scroll_to_element(self, index: int, wait_time: float = 0.5):
        await self.ensure_element_visible(index, wait_time)

    # ========== 交互方法 ==========

    async def move_to_element(self, index: int, flash: bool = True, steps: int = 20, highlight: bool = False,
                              auto_scroll: bool = True):
        if auto_scroll and not await self.ensure_element_visible(index):
            print("❌ 无法确保元素可见，取消移动")
            return False

        center = await self.get_element_center(index)
        if not center:
            print("❌ 获取元素坐标失败")
            return False

        # 类型检查打印
        if not isinstance(center, tuple) or len(center) != 2:
            print(f"⚠ 警告: center 不是 (x,y) 元组，实际为 {type(center)}: {center}")
            return False

        cx, cy = center
        # 打印类型和数值
        print(f"坐标类型: cx={type(cx).__name__}, cy={type(cy).__name__}, 值: ({cx:.1f}, {cy:.1f})")

        # 可选：进一步验证是否为数字类型
        if not isinstance(cx, (int, float)) or not isinstance(cy, (int, float)):
            print(f"⚠ 警告: 坐标值不是数字类型，cx={cx}({type(cx).__name__}), cy={cy}({type(cy).__name__})")
            # 尝试转换为 float
            try:
                cx = float(cx)
                cy = float(cy)
                print(f"  已转换为 ({cx:.1f}, {cy:.1f})")
            except:
                print("❌ 无法转换坐标值，取消移动")
                return False

        if highlight and index < len(self.backend_node_ids) and self.backend_node_ids[index]:
            await self.highlight_element_by_backend_id(self.backend_node_ids[index])
        else:
            await self.clear_highlight()

        print(f"移动到 ({cx:.1f}, {cy:.1f})")
        await self.page.mouse_move_from_pos2(target_x=cx, target_y=cy, steps=steps, flash=flash)
        await self._maybe_refresh()
        return True

    async def click_element(self, index: int, flash: bool = True, steps: int = 15, auto_scroll: bool = True,
                            auto_switch: bool = True) -> dict:
        """点击元素，自动检测新标签页并可选切换"""
        # 记录点击前的状态
        before_tabs = self.browser.tabs.copy() if self.browser else []
        before_tabs_count = len(before_tabs)
        before_url = await self.page.evaluate("window.location.href")

        if auto_scroll and not await self.ensure_element_visible(index):
            print("❌ 无法确保元素可见，取消点击")
            return {"success": False}

        center = await self.get_element_center(index)
        if not center:
            print("❌ 获取元素坐标失败")
            return {"success": False}

        cx, cy = center
        print(f"点击 ({cx:.1f}, {cy:.1f})")
        await self.page.mouse_move_from_pos2(target_x=cx, target_y=cy, steps=steps, flash=flash)
        await asyncio.sleep(0.1)
        await self.page.mouse_click(cx, cy)

        # 等待页面变化
        await asyncio.sleep(1.5)

        if self.browser:
            await self.browser.update_targets()

        after_tabs = self.browser.tabs if self.browser else []
        new_page_opened = len(after_tabs) > before_tabs_count

        result = {"success": True, "new_page_opened": new_page_opened, "url_changed": False}

        if new_page_opened:
            old_ids = [id(t) for t in before_tabs]
            new_tab = next((tab for tab in after_tabs if id(tab) not in old_ids), None)

            if new_tab:
                new_url = getattr(new_tab, 'url', 'unknown')
                print(f"✓ 检测到新标签页: {new_url}")
                result["new_page_url"] = new_url

                if auto_switch:
                    self.page = new_tab
                    await new_tab.activate()
                    self._record_page_visit(self.page)
                    result["auto_switched"] = True
                    print(f"✓ 已自动切换到新标签页")
                    await asyncio.sleep(0.5)
                    await self._maybe_refresh()
        else:
            try:
                after_url = await self.page.evaluate("window.location.href")
                if before_url != after_url:
                    result["url_changed"] = True
                    print(f"✓ 当前页面 URL 已变化: {after_url[:80]}")
            except:
                pass

        await self._maybe_refresh()
        return result

    # ========== 输入方法（多层降级策略） ==========

    async def _input_by_css_selector(self, index: int, text: str) -> bool:
        """
        方法1：通过 CSS 选择器输入（最优先，最接近真实用户行为）
        """
        elem = self.elements[index]
        elem_id = elem.get('id', '')
        elem_tag = elem.get('tag', '').lower()

        # 构建 CSS 选择器
        selector = None
        if elem_id:
            selector = f"#{elem_id}"  # 使用 #id 格式
        elif elem.get('name'):
            selector = f"{elem_tag}[name={elem['name']}]"
        elif elem.get('class'):
            first_class = elem['class'].split()[0]
            selector = f"{elem_tag}.{first_class}"
        else:
            # 尝试使用更复杂的选择器（通过文本或属性）
            text_content = elem.get('text', '')[:30]
            if text_content:
                selector = f"{elem_tag}:contains('{text_content}')"

        if not selector:
            print(f"  ❌ CSS选择器: 无法构建选择器")
            return False

        print(f"  🔍 CSS选择器: '{selector}'")

        try:
            input_node = await self.page.select(selector, timeout=3)
            if not input_node:
                print(f"  ❌ CSS选择器: 未找到元素")
                return False

            # 点击聚焦
            await input_node.click()
            await asyncio.sleep(0.2)

            # 清空并输入
            try:
                await input_node.clear()
            except:
                pass

            await input_node.send_keys(text)
            print(f"  ✓ CSS选择器: 输入成功")
            return True

        except Exception as e:
            print(f"  ❌ CSS选择器: {str(e)[:50]}")
            return False

    async def _input_by_cdp(self, index: int, text: str) -> bool:
        """
        方法2：通过 CDP 直接操作元素（可穿透 Shadow DOM）
        """
        if index >= len(self.backend_node_ids):
            print(f"  ❌ CDP: 没有 backend_node_id")
            return False

        backend_id = self.backend_node_ids[index]
        if backend_id is None:
            print(f"  ❌ CDP: backend_node_id 为空")
            return False

        print(f"  🔍 CDP: backend_node_id={backend_id}")

        try:
            # 解析节点
            resolve_result = await self.page.send(
                uc.cdp.dom.resolve_node(backend_node_id=backend_id)
            )
            object_id = resolve_result.object_id

            # 先尝试坐标点击聚焦（可选，增加成功率）
            center = await self.get_element_center(index)
            if center:
                await self.page.mouse_click(center[0], center[1])
                await asyncio.sleep(0.2)

            # 通过 CDP 设置值和触发事件
            await self.page.send(
                uc.cdp.runtime.call_function_on(
                    function_declaration=f"""
                        function() {{
                            this.value = '';
                            this.focus();
                            this.value = `{text}`;
                            this.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            this.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            this.dispatchEvent(new Event('focus', {{ bubbles: true }}));
                            return true;
                        }}
                    """,
                    object_id=object_id,
                    return_by_value=True
                )
            )

            print(f"  ✓ CDP: 输入成功")
            return True

        except Exception as e:
            print(f"  ❌ CDP: {str(e)[:50]}")
            return False

    async def _input_by_coordinates(self, index: int, text: str) -> bool:
        """
        方法3：通过坐标点击 + 键盘输入（最后手段）
        """
        center = await self.get_element_center(index)
        if not center:
            print(f"  ❌ 坐标: 无法获取坐标")
            return False

        print(f"  🔍 坐标: ({center[0]:.1f}, {center[1]:.1f})")

        try:
            # 点击聚焦
            await self.page.mouse_click(center[0], center[1])
            await asyncio.sleep(0.3)

            # 清空（Ctrl+A + Delete）
            await self.page.send_keys("^a")
            await asyncio.sleep(0.05)
            await self.page.send_keys("\b")

            # 输入文本
            await self.page.send_keys(text)
            print(f"  ✓ 坐标: 输入成功")
            return True

        except Exception as e:
            print(f"  ❌ 坐标: {str(e)[:50]}")
            return False

    async def input_to_element(self, index: int, text: str, auto_scroll: bool = True) -> bool:
        """
        向元素输入文本（自动降级策略）

        优先级:
            1. CSS 选择器（最接近真实用户行为）
            2. CDP 直接操作（可穿透 Shadow DOM）
            3. 坐标 + 键盘输入（最后手段）

        Args:
            index: 元素索引
            text: 要输入的文本
            auto_scroll: 是否自动滚动到元素

        Returns:
            bool: 是否输入成功
        """
        if index >= len(self.elements):
            print(f"❌ 索引 {index} 超出范围")
            return False

        print(f"\n=== 输入操作 [索引 {index}] ===")
        print(f"目标文本: '{text}'")

        # 确保元素可见
        if auto_scroll:
            await self.ensure_element_visible(index)

        # 方法1: CSS 选择器
        print("→ 尝试方法1: CSS选择器")
        if await self._input_by_css_selector(index, text):
            await self._maybe_refresh()
            return True

        # 方法2: CDP 直接操作
        print("→ 尝试方法2: CDP直接操作")
        if await self._input_by_cdp(index, text):
            await self._maybe_refresh()
            return True

        # 方法3: 坐标 + 键盘
        print("→ 尝试方法3: 坐标+键盘")
        if await self._input_by_coordinates(index, text):
            await self._maybe_refresh()
            return True

        print(f"❌ 所有输入方法均失败")
        return False

    # ========== 高亮方法 ==========

    async def clear_highlight(self):
        try:
            await self.page.send(
                uc.cdp.runtime.evaluate(
                    expression="""document.getElementById("__NODRIVER_HIGHLIGHT__")?.remove();"""
                )
            )
        except Exception as e:
            print(f"清除高亮失败: {e}")

    async def highlight_element_by_backend_id(self, backend_node_id, color="red", width=4):
        try:
            resolve_result = await self.page.send(uc.cdp.dom.resolve_node(backend_node_id=backend_node_id))
            object_id = resolve_result.object_id

            await self.page.send(
                uc.cdp.runtime.call_function_on(
                    function_declaration=f"""
                    function() {{
                        const oldBox = document.getElementById("__NODRIVER_HIGHLIGHT__");
                        if (oldBox) oldBox.remove();

                        const rect = this.getBoundingClientRect();
                        const div = document.createElement("div");
                        div.id = "__NODRIVER_HIGHLIGHT__";
                        div.style.cssText = `
                            position: fixed;
                            left: ${{rect.left}}px;
                            top: ${{rect.top}}px;
                            width: ${{rect.width}}px;
                            height: ${{rect.height}}px;
                            border: {width}px solid {color};
                            pointer-events: none;
                            z-index: 99999999;
                            box-sizing: border-box;
                        `;
                        document.body.appendChild(div);
                        return true;
                    }}
                    """,
                    object_id=object_id
                )
            )
            return True
        except Exception as e:
            print(f"高亮失败: {e}")
            return False

    async def debug_highlights(self):
        result = await self.page.send(
            uc.cdp.runtime.evaluate(
                expression="""
                    (() => {
                        const box = document.getElementById("__NODRIVER_HIGHLIGHT__");
                        const before = !!box;
                        if (box) box.remove();
                        return { before, after: !!document.getElementById("__NODRIVER_HIGHLIGHT__") };
                    })()
                """,
                return_by_value=True
            )
        )
        print(result)
        await self._maybe_refresh()

    # ========== 重置方法 ==========

    async def reset(self):
        """重置到初始状态：关闭所有额外标签页，回到初始页面，重置访问栈"""
        print("\n=== 执行重置操作 ===")

        if not self.browser:
            print("❌ 浏览器未初始化")
            return False

        try:
            # 1. 更新标签页列表
            await self.browser.update_targets()
            tabs = self.browser.tabs

            # 2. 关闭所有额外标签页（除了第一个）
            closed_count = 0
            for i in range(len(tabs) - 1, 0, -1):  # 从后往前关闭，避免索引问题
                tab = tabs[i]
                try:
                    print(f"  关闭标签页 [{i}]: {getattr(tab, 'url', 'unknown')[:50]}")
                    await tab.close()
                    closed_count += 1
                    await asyncio.sleep(0.3)
                except Exception as e:
                    print(f"  ⚠ 关闭标签页 [{i}] 失败: {e}")

            # 3. 更新标签页列表，获取主标签页
            await self.browser.update_targets()
            if not self.browser.tabs:
                print("❌ 没有可用的标签页")
                return False

            self.page = self.browser.tabs[0]
            await self.page.activate()
            print(f"✓ 已切换到主标签页")

            # 4. 导航到初始 URL（使用安全导航方法）
            await self._navigate_to_url(self._initial_url)
            await self.wait_loading()

            # 5. 重置页面栈
            self._page_stack = [self.page]
            self._current_stack_index = 0
            self._initial_page = self.page
            self._last_url = self._initial_url

            # 6. 刷新页面信息
            if self.auto_refresh:
                await self.refresh_page_info()

            print(f"✓ 重置完成: 关闭了 {closed_count} 个额外标签页，回到初始页面 {self._initial_url}")
            return True

        except Exception as e:
            print(f"❌ 重置失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    # ========== 显示方法 ==========

    async def list_elements(self, limit: int = None, save_to_file: bool = False, filename: str = "elements_list.txt",
                            tag_filter: str = None):
        """列出元素，可选择保存到文件

        Args:
            limit: 显示数量限制（None=全部）
            save_to_file: 是否保存到文件
            filename: 保存的文件名
            tag_filter: 标签筛选（如 'input', 'button', 'a' 等）
        """
        # 筛选元素
        filtered_elements = []
        filtered_indices = []

        for i, elem in enumerate(self.elements):
            tag = elem.get('tag', '').lower()
            if tag_filter is None or tag == tag_filter.lower():
                filtered_elements.append((i, elem))

        if not filtered_elements:
            if tag_filter:
                print(f"\n⚠ 未找到类型为 '{tag_filter}' 的元素")
            else:
                print("\n⚠ 没有元素")
            return

        # 确定显示数量
        total_count = len(filtered_elements)
        display_count = total_count if limit is None else min(limit, total_count)

        # 生成控制台输出
        console_output = []
        console_output.append("\n" + "=" * 80)
        if tag_filter:
            console_output.append(f"元素列表（类型: {tag_filter}，共 {total_count} 个）")
        else:
            console_output.append(f"元素列表（共 {total_count} 个）")
        console_output.append("=" * 80)
        console_output.append("索引 | 标签 | ID | 文本预览")
        console_output.append("-" * 80)

        # 准备文件内容
        file_content = []
        file_content.append("=" * 120)
        file_content.append(f"元素列表导出时间: {asyncio.get_event_loop().time()}")
        if tag_filter:
            file_content.append(f"类型筛选: {tag_filter}")
        file_content.append("=" * 120)
        file_content.append(f"{'索引':<6} | {'标签':<12} | {'ID':<20} | {'后端ID':<12} | 文本预览")
        file_content.append("-" * 120)

        for idx, (original_idx, elem) in enumerate(filtered_elements[:display_count]):
            tag = elem.get('tag', '?')
            elem_id = elem.get('id', '')[:18] if elem.get('id') else ''
            text = elem.get('text', '')[:50]
            text_display = text.replace('\n', ' ').replace('\r', '')
            has_backend = original_idx < len(self.backend_node_ids) and self.backend_node_ids[original_idx] is not None
            backend_id = str(self.backend_node_ids[original_idx])[:10] if has_backend else ''
            mark = "🔗" if has_backend else "  "

            # 控制台输出（简洁版）
            console_output.append(
                f"{mark} {original_idx:4d} | {tag:<10} {elem_id}{' text=' + text_display[:30] if text_display else ''}")

            # 文件输出（详细版）
            file_content.append(f"{original_idx:<6} | {tag:<12} | {elem_id:<20} | {backend_id:<12} | {text_display}")

        # 输出到控制台
        for line in console_output:
            print(line)

        if display_count < total_count:
            remaining = total_count - display_count
            print(f"... 还有 {remaining} 个元素未显示")
            file_content.append(f"\n... 还有 {remaining} 个元素未显示")

        print("\n图例: 🔗 = 有 backend_node_id (可精确定位)")

        # 保存到文件
        if save_to_file:
            try:
                # 添加统计信息
                bounds_count = sum(1 for b in self.bounds if b is not None)
                backend_count = sum(1 for bid in self.backend_node_ids if bid is not None)

                file_content.append("\n" + "=" * 120)
                file_content.append("统计信息")
                file_content.append("=" * 120)
                file_content.append(f"总元素数: {len(self.elements)}")
                file_content.append(f"链接数: {len(self.links)}")
                file_content.append(f"代码块: {len(self.codes)}")
                file_content.append(f"有坐标的元素: {bounds_count}")
                file_content.append(f"有backend_id的元素: {backend_count}")
                if tag_filter:
                    file_content.append(f"筛选后的元素数: {total_count}")

                with open(filename, 'w', encoding='utf-8') as f:
                    f.write('\n'.join(file_content))
                print(f"✓ 元素列表已保存到文件: {filename}")
            except Exception as e:
                print(f"❌ 保存文件失败: {e}")

    async def print_element_detail(self, index: int):
        if index >= len(self.elements):
            print(f"错误: 索引 {index} 超出范围")
            return

        elem = self.elements[index]
        print("\n" + "=" * 60)
        print(f"元素详细信息 [索引: {index}]")
        print("=" * 60)

        for f in ['tag', 'id', 'type', 'name', 'value', 'placeholder']:
            if elem.get(f):
                print(f"{f}: {elem[f]}")

        if elem.get('text'):
            text = elem['text'][:200]
            suffix = '...' if len(elem['text']) > 200 else ''
            print(f"文本: {text}{suffix}")

        if elem.get('linkId'):
            print(f"链接ID: {elem['linkId']} -> {self.web_page_parser.get_link_by_id(elem['linkId'])}")

        if index < len(self.backend_node_ids):
            print(f"backend_node_id: {self.backend_node_ids[index]}")

        center = await self.get_element_center(index)
        print(f"\n中心点: ({center[0]:.0f}, {center[1]:.0f})" if center else "无法获取坐标")

    async def print_viewport_info(self):
        info = await self.get_viewport_info()
        print(f"\n=== 视口信息 ===")
        print(f"  滚动偏移: ({info['scrollX']:.0f}, {info['scrollY']:.0f})")
        print(f"  视口尺寸: {info['viewportWidth']:.0f} x {info['viewportHeight']:.0f}")
        print(f"  设备像素比: {info['devicePixelRatio']}")

    # ========== 调试方法 ==========

    async def test_cdp_click(self, index: int):
        if index >= len(self.backend_node_ids) or self.backend_node_ids[index] is None:
            print(f"索引 {index} 无效或无 backend_node_id")
            return

        element = self.elements[index]
        backend_id = self.backend_node_ids[index]

        print("\n" + "=" * 80)
        print("CDP 坐标调试")
        print("=" * 80)
        print(f"索引: {index}, 标签: {element.get('tag')}, ID: {element.get('id')}")

        viewport = await self.get_viewport_info()
        print(
            f"\n视口: scroll=({viewport['scrollX']:.0f},{viewport['scrollY']:.0f}), size={viewport['viewportWidth']:.0f}x{viewport['viewportHeight']:.0f}, dpr={viewport['devicePixelRatio']}")

        if index < len(self.bounds) and self.bounds[index]:
            b = self.bounds[index]
            print(f"\nSnapshot bounds: x={b['x']:.1f}, y={b['y']:.1f}, w={b['width']:.1f}, h={b['height']:.1f}")

        rect = await self.get_element_rect_by_backend_id(backend_id)
        if rect:
            print(f"\n实时 rect: x={rect['x']:.1f}, y={rect['y']:.1f}, w={rect['width']:.1f}, h={rect['height']:.1f}")

        await self.highlight_element_by_backend_id(backend_id)
        print("\n已添加红框")

        if rect:
            print(f"\n移动鼠标到 rect 中心 ({rect['centerX']:.1f}, {rect['centerY']:.1f})")
            await self.page.mouse_move_from_pos2(target_x=rect['centerX'], target_y=rect['centerY'], steps=20,
                                                 flash=True)
            input("按回车继续...")

        print("\n调试结束")

    # ========== 交互循环 ==========

    async def interactive_loop(self):
        print("\n" + "=" * 80)
        print("交互式测试程序已启动")
        print("=" * 80)
        print(self.SHORT_HELP)
        print(f"自动刷新: {'开启' if self.auto_refresh else '关闭'}")
        print("-" * 80)

        while True:
            try:
                user_input = input("\n请输入命令: ").strip().lower()
                if not user_input:
                    continue

                parts = user_input.split()
                cmd = parts[0]

                if cmd == 'q':
                    print("退出程序...")
                    break
                elif cmd == 'h':
                    print(self.HELP_TEXT)
                elif cmd == 'r':
                    await self.refresh_page_info()
                elif cmd == 'l':
                    # 解析参数: l [筛选条件] 或 l save [筛选条件] [文件名]
                    # 支持格式:
                    #   l                    - 列出所有元素
                    #   l input              - 只列出 input 元素
                    #   l button             - 只列出 button 元素
                    #   l a                  - 只列出链接
                    #   l save [筛选条件] [文件名] - 保存到文件

                    save_to_file = False
                    filename = "elements_list.txt"
                    tag_filter = None
                    limit = None  # None 表示全量

                    # 解析参数
                    i = 1
                    while i < len(parts):
                        part = parts[i]
                        if part == 'save' or part == 's':
                            save_to_file = True
                            i += 1
                        elif part.startswith('limit='):
                            try:
                                limit = int(part.split('=')[1])
                            except:
                                pass
                            i += 1
                        elif i == len(parts) - 1 or (save_to_file and i == len(parts) - 1):
                            # 最后一个参数可能是文件名
                            if save_to_file and not part.endswith('=') and part != 'save':
                                filename = part
                                i += 1
                            else:
                                # 普通筛选条件
                                tag_filter = part
                                i += 1
                        else:
                            # 筛选条件
                            tag_filter = part
                            i += 1

                    # 处理 limit 参数的另一种格式: l 50 input (数量在前)
                    if not tag_filter and len(parts) > 1 and parts[1].isdigit():
                        limit = int(parts[1])
                        if len(parts) > 2:
                            tag_filter = parts[2]

                    await self.list_elements(limit, save_to_file, filename, tag_filter)
                elif cmd == 'd':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    await self.print_element_detail(int(parts[1]))
                elif cmd == 'ge':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    result = await self.ensure_element_visible(int(parts[1]))
                    print(f"{'✓' if result else '❌'} 执行{'成功' if result else '失败'}")
                elif cmd == 's':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    await self.scroll_to_element(int(parts[1]))
                elif cmd == 'm':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    highlight = len(parts) >= 3 and parts[2] == 'h'
                    await self.move_to_element(idx, flash=True, steps=20, highlight=highlight, auto_scroll=True)
                elif cmd == 'c':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    idx = int(parts[1])
                    result = await self.click_element(idx, flash=True, steps=15, auto_scroll=True, auto_switch=True)
                    if result.get("success"):
                        if result.get("new_page_opened"):
                            print(f"\n✓ 点击成功，已自动切换到新标签页")
                        elif result.get("url_changed"):
                            print(f"\n✓ 点击成功，当前页面已跳转")
                        else:
                            print(f"\n✓ 点击成功")
                    else:
                        print(f"\n❌ 点击失败")
                elif cmd == 'i':
                    if len(parts) < 3:
                        print("错误: 格式: i <索引> <文本>")
                        continue
                    idx = int(parts[1])
                    text = ' '.join(parts[2:])
                    await self.input_to_element(idx, text, auto_scroll=True)
                elif cmd == 'v':
                    await self.print_viewport_info()
                elif cmd == 't':
                    if len(parts) < 2:
                        print("错误: 请提供元素索引")
                        continue
                    await self.test_cdp_click(int(parts[1]))
                elif cmd == 'hh':
                    await self.debug_highlights()
                elif cmd == 'back':
                    result = await self.back()
                    print(f"\n后退结果: {'成功' if result['success'] else '失败'}")
                    if result.get('current_url'):
                        print(f"  当前URL: {result['current_url'][:80]}")
                elif cmd == 'forward':
                    result = await self.forward()
                    print(f"\n前进结果: {'成功' if result['success'] else '失败'}")
                    if result.get('current_url'):
                        print(f"  当前URL: {result['current_url'][:80]}")
                elif cmd == 'history':
                    state = await self.get_page_history_state()
                    print(f"\n=== 历史记录状态 ===")
                    print(f"  当前URL: {state.get('currentUrl', 'unknown')[:80]}")
                    print(f"  历史记录长度: {state.get('historyLength', 0)}")
                    print(f"  可返回: {state.get('canGoBack', False)}")
                    print(f"  可前进: {state.get('canGoForward', False)}")
                elif cmd == 'tabs':
                    if not self.browser:
                        print("浏览器未初始化")
                        continue
                    await self.browser.update_targets()
                    print(f"\n=== 标签页列表 (共 {len(self.browser.tabs)} 个) ===")
                    for i, tab in enumerate(self.browser.tabs):
                        is_main = " [MAIN]" if i == 0 else ""
                        is_current = " 👈 CURRENT" if tab == self.page else ""
                        url = getattr(tab, 'url', 'loading...')[:80]
                        print(f"[{i}]{is_main}{is_current} {url}")
                elif cmd == 'switch':
                    if len(parts) < 2:
                        print("错误: 请提供标签页索引")
                        continue
                    idx = int(parts[1])
                    if not self.browser:
                        print("浏览器未初始化")
                        continue
                    await self.browser.update_targets()
                    tabs = self.browser.tabs
                    if 0 <= idx < len(tabs):
                        self.page = tabs[idx]
                        await self.page.activate()
                        self._record_page_visit(self.page)
                        await self._maybe_refresh()
                        print(f"✓ 已切换到标签页 [{idx}]")
                    else:
                        print(f"错误: 索引 {idx} 超出范围")
                elif cmd == 'page':
                    if not self.page:
                        print("当前没有激活的页面")
                        continue
                    try:
                        url = await self.page.evaluate("window.location.href")
                        title = await self.page.evaluate("document.title")
                    except:
                        url = getattr(self.page, 'url', 'unknown')
                        title = 'unknown'
                    print(f"\n=== 当前页面信息 ===")
                    print(f"  URL: {url[:80]}")
                    print(f"  标题: {title[:80]}")
                    history = await self.get_page_history_state()
                    print(f"  可返回: {history.get('canGoBack', False)} | 可前进: {history.get('canGoForward', False)}")
                elif cmd == 'reset' or cmd == 'rst':
                    await self.reset()
                else:
                    print(f"未知命令: {cmd}")
                    print(self.SHORT_HELP)

            except ValueError:
                print("输入错误: 请确保索引是数字")
            except KeyboardInterrupt:
                print("\n用户中断")
                break
            except Exception as e:
                print(f"执行错误: {e}")
                import traceback
                traceback.print_exc()

    async def run(self, url: str = "https://www.baidu.com", target_tags: Optional[list] = None):
        try:
            await self.init_browser()
            await self.navigate_to(url)
            await asyncio.sleep(2)
            await self.capture_and_parse()
            await self.interactive_loop()
        finally:
            if self.browser:
                print("\n关闭浏览器...")
                await self.browser.aclose()
                print("浏览器已关闭")

# 运行入口
async def main():
    # 目标标签：只保留可交互和有文本的元素
    TARGET_INTERACTIVE_AND_TEXT = [
        'A', 'BUTTON', 'INPUT', 'TEXTAREA', 'SELECT',
        'DIV', 'SPAN', 'P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6',
        'LI', 'TD', 'TH', 'LABEL', 'TITLE','B'
    ]

    tester = BrowserTool(target_tags=TARGET_INTERACTIVE_AND_TEXT)
    await tester.run(url="https://www.baidu.com")


if __name__ == "__main__":
    asyncio.run(main())