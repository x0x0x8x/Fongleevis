import json
import re
from typing import Tuple, List, Dict, Any, Set, Optional
import unicodedata

# ============================================================================
# Nodriver / CDP 坐标系统说明（实验结论）
# ============================================================================
#
# 实验环境：
#   DOMSnapshot.capture_snapshot(include_dom_rects=True)
#   DOM.resolveNode()
#   Element.getBoundingClientRect()
#   page.mouse_move_from_pos2()
#
# ----------------------------------------------------------------------------
# 1. Snapshot bounds 坐标系
# ----------------------------------------------------------------------------
#
# documents[0].layout.bounds
#
# 来源：
#   DOMSnapshot.capture_snapshot(include_dom_rects=True)
#
# 特征：
#   - CSS Pixel 坐标
#   - 已包含 devicePixelRatio(DPR) 缩放
#   - 与浏览器渲染尺寸一致
#   - 不可直接用于 nodriver 鼠标移动
#
# 示例：
#
#   snapshot:
#       x = 212.08
#
#   backend rect:
#       x = 141.38
#
#   ratio:
#       212.08 / 141.38 ≈ 1.5
#
#   其中：
#       1.5 == window.devicePixelRatio
#
# 结论：
#
#   snapshot_x ≈ rect_x * DPR
#   snapshot_y ≈ rect_y * DPR
#
#
# ----------------------------------------------------------------------------
# 2. getBoundingClientRect() 坐标系
# ----------------------------------------------------------------------------
#
# 来源：
#
#   element.getBoundingClientRect()
#
# 获取方式：
#
#   DOM.resolveNode()
#   Runtime.callFunctionOn()
#
# 特征：
#
#   - Viewport 坐标
#   - 未乘 DPR
#   - 与鼠标事件坐标一致
#   - 与 DevTools Elements 面板一致
#
# 结论：
#
#   getBoundingClientRect()
#   是最可靠的点击定位坐标。
#
#
# ----------------------------------------------------------------------------
# 3. nodriver 鼠标接口坐标系
# ----------------------------------------------------------------------------
#
# page.mouse_move_from_pos2()
# page.mouse_click()
#
# 使用：
#
#   viewport 坐标
#
# 实验：
#
#   await page.mouse_move_from_pos2(
#       target_x=rect["centerX"],
#       target_y=rect["centerY"]
#   )
#
# 鼠标准确移动到目标元素中心。
#
# 结论：
#
#   nodriver 鼠标接口
#   == getBoundingClientRect() 坐标系
#
#
# ----------------------------------------------------------------------------
# 4. 为什么点击偏移
# ----------------------------------------------------------------------------
#
# 原因：
#
#   Snapshot bounds
#   与
#   Mouse viewport
#
# 使用了不同坐标系。
#
# Snapshot:
#
#   CSS Pixel (乘DPR)
#
# Mouse:
#
#   Viewport Pixel (未乘DPR)
#
# 因此直接点击会出现：
#
#   偏移倍率 ≈ devicePixelRatio
#
#
# ----------------------------------------------------------------------------
# 5. Snapshot 转 Mouse 坐标
# ----------------------------------------------------------------------------
#
# 已验证：
#
#   mouse_x = snapshot_x / DPR
#   mouse_y = snapshot_y / DPR
#
# 示例：
#
#   snapshot_x = 212.08
#   DPR = 1.5
#
#   mouse_x = 141.39
#
# 与 getBoundingClientRect() 一致。
#
#
# ----------------------------------------------------------------------------
# 6. 推荐定位方案
# ----------------------------------------------------------------------------
#
# 优先级：
#
#   backend_node_id
#       ↓
#   DOM.resolveNode()
#       ↓
#   getBoundingClientRect()
#       ↓
#   mouse_move / click
#
# 不推荐：
#
#   Snapshot bounds 直接点击
#
# 推荐：
#
#   rect = getBoundingClientRect()
#
#   click_x = rect.centerX
#   click_y = rect.centerY
#
#
# ----------------------------------------------------------------------------
# 7. resolve_node 返回值说明
# ----------------------------------------------------------------------------
#
# 调用：
#
#   DOM.resolveNode(
#       backend_node_id=xxx
#   )
#
# 返回：
#
#   RemoteObject
#
# 重要字段：
#
#   resolve_result.object_id
#
# 可直接用于：
#
#   Runtime.callFunctionOn()
#
# 注意：
#
#   没有：
#
#       resolve_result.object
#
# 正确写法：
#
#       object_id = resolve_result.object_id
#
#
# ----------------------------------------------------------------------------
# 8. callFunctionOn 返回值说明
# ----------------------------------------------------------------------------
#
# nodriver 返回：
#
#   (RemoteObject, ExceptionDetails)
#
# 示例：
#
#   result = await page.send(
#       cdp.runtime.call_function_on(...)
#   )
#
#   remote_obj = result[0]
#
#   value = remote_obj.value
#
# 注意：
#
#   result 本身是 tuple
#
#   不是：
#
#       result.value
#
#
# ----------------------------------------------------------------------------
# 9. viewport 信息获取异常
# ----------------------------------------------------------------------------
#
# 实验发现：
#
#   window.innerWidth
#   window.innerHeight
#
# 有时返回：
#
#       0
#
# 因此：
#
#   viewportWidth = 0
#   viewportHeight = 0
#
# 不适合作为点击定位依据。
#
# 应优先依赖：
#
#   getBoundingClientRect()
#
#
# ----------------------------------------------------------------------------
# 10. 最终结论
# ----------------------------------------------------------------------------
#
# Snapshot.bounds
#     ≠ Mouse 坐标
#
# Snapshot.bounds
#     = Mouse 坐标 × DPR
#
# getBoundingClientRect()
#     = Mouse 坐标
#
# nodriver.mouse_move()
#     = Mouse 坐标
#
# backend_node_id
#     → resolveNode()
#     → getBoundingClientRect()
#     → click
#
# 是当前最稳定、最准确的定位方案。
#
# ============================================================================

# ============================================================
# 独立检测器模块
# ============================================================

class JSONDetector:
    """JSON数据检测器"""

    @classmethod
    def is_json(cls, text: str) -> Tuple[bool, float]:
        """检测文本是否为有效的JSON"""
        if not text:
            return False, 0.0

        text_stripped = text.strip()

        # 快速检查：JSON必须以 { 或 [ 开头
        if not (text_stripped.startswith('{') or text_stripped.startswith('[')):
            return False, 0.0

        # 尝试解析JSON
        try:
            json.loads(text_stripped)
            return True, 1.0
        except json.JSONDecodeError:
            return False, 0.0


class CSSTextDetector:
    """高精度CSS文本检测器"""

    # CSS属性特征
    CSS_PROPERTIES = {
        'color', 'background', 'background-color', 'background-image', 'background-size',
        'font', 'font-size', 'font-weight', 'font-family', 'line-height',
        'margin', 'padding', 'border', 'border-radius', 'box-shadow',
        'width', 'height', 'min-width', 'max-width', 'min-height', 'max-height',
        'display', 'position', 'top', 'right', 'bottom', 'left',
        'flex', 'grid', 'justify-content', 'align-items', 'gap',
        'opacity', 'visibility', 'z-index', 'overflow', 'cursor',
        'transform', 'transition', 'animation', 'filter', 'backdrop-filter',
        'text-align', 'text-decoration', 'white-space', 'box-sizing',
        'pointer-events', 'user-select', 'caret-color'
    }

    # CSS单位
    CSS_UNITS = {'px', 'em', 'rem', 'vh', 'vw', 'vmin', 'vmax', '%', 'dvh', 'dvw'}

    # CSS @规则
    CSS_AT_RULES = {'media', 'keyframes', 'import', 'font-face', 'supports'}

    # 哈希类名模式
    HASHED_CLASS_PATTERN = re.compile(r'\.[a-zA-Z0-9_-]+_[a-zA-Z0-9]{4,}\s*\{')

    # 选择器模式
    SELECTOR_PATTERN = re.compile(
        r'^[\s\n]*([\#\.]?[a-zA-Z_][a-zA-Z0-9_-]*(\[[^\]]+\])?(\s*[,>+~]\s*[\#\.]?[a-zA-Z_][a-zA-Z0-9_-]*)*)\s*\{',
        re.MULTILINE)

    # 属性声明模式
    PROPERTY_PATTERN = re.compile(r'^\s*[a-zA-Z-]+:\s*[^;]+;', re.MULTILINE)

    # CSS变量模式
    VAR_PATTERN = re.compile(r'--[a-zA-Z-]+:\s*[^;]+;')

    # URL模式
    URL_PATTERN = re.compile(r'url\([\'"][^)]+[\'"]\)')

    @classmethod
    def is_css(cls, text: str, min_length: int = 30) -> Tuple[bool, float]:
        """检测文本是否为CSS代码"""
        if not text or len(text) < min_length:
            return False, 0.0

        text_stripped = text.strip()

        if cls._is_likely_normal_text(text_stripped):
            return False, 0.0

        syntax_score = cls._check_syntax_features(text_stripped)
        density_score = cls._check_property_density(text_stripped)
        structure_score = cls._check_structure(text_stripped)

        total_score = (syntax_score * 0.4 + density_score * 0.3 + structure_score * 0.3)
        return total_score >= 0.5, total_score

    @classmethod
    def _is_likely_normal_text(cls, text: str) -> bool:
        """检测是否更像普通文本而非CSS"""
        chinese_punct = '，。；！“”‘’？、【】《》'
        if any(p in text for p in chinese_punct):
            if '{' not in text and '}' not in text:
                return True
            if text.count('{') < 2 and ':' not in text:
                return True

        if re.search(r'[。！？\.\!\?]\s*$', text) and '{' not in text:
            return True

        if re.search(r'\d+年\d+月\d+日', text) and '{' not in text:
            return True

        return False

    @classmethod
    def _check_syntax_features(cls, text: str) -> float:
        """检查CSS语法特征"""
        score = 0.0

        if cls.SELECTOR_PATTERN.search(text):
            score += 0.3

        if cls.HASHED_CLASS_PATTERN.search(text):
            score += 0.3

        at_rule_matches = sum(1 for rule in cls.CSS_AT_RULES if f'@{rule}' in text.lower())
        if at_rule_matches > 0:
            score += min(0.3, at_rule_matches * 0.1)

        if cls.VAR_PATTERN.search(text):
            score += 0.2

        if cls.URL_PATTERN.search(text):
            score += 0.15

        return min(1.0, score)

    @classmethod
    def _check_property_density(cls, text: str) -> float:
        """检查CSS属性密度"""
        property_matches = cls.PROPERTY_PATTERN.findall(text)

        if not property_matches:
            prop_keywords = sum(1 for prop in cls.CSS_PROPERTIES if f'{prop}:' in text.lower())
            if prop_keywords > 0:
                density = prop_keywords / (len(text) / 100)
                return min(0.8, density / 2)
            return 0.0

        prop_count = len(property_matches)
        density = prop_count / (len(text) / 100)

        if density >= 5:
            return 1.0
        elif density >= 2:
            return 0.7
        elif density >= 1:
            return 0.4
        else:
            return 0.2

    @classmethod
    def _check_structure(cls, text: str) -> float:
        """检查CSS结构完整性"""
        score = 0.0

        open_braces = text.count('{')
        close_braces = text.count('}')
        semicolons = text.count(';')

        if open_braces > 0 and close_braces > 0:
            brace_ratio = min(open_braces, close_braces) / max(open_braces, close_braces)
            if brace_ratio > 0.9:
                score += 0.4
            elif brace_ratio > 0.7:
                score += 0.25

        if semicolons > 0:
            semicolon_density = semicolons / max(1, len(text) / 100)
            if semicolon_density >= 2:
                score += 0.3
            elif semicolon_density >= 1:
                score += 0.15

        if open_braces >= 2:
            score += 0.3
        elif open_braces >= 1:
            score += 0.15

        return min(1.0, score)


class ContentFilter:
    """内容过滤器 - 统一管理各种检测和过滤逻辑"""

    def __init__(self, verbose: bool = False, filter_css: bool = True, css_threshold: float = 0.5):
        self.verbose = verbose
        self.filter_css = filter_css
        self.css_threshold = css_threshold
        self.filtered_count = 0

    def should_filter_text(self, text: str, tag_name: str = None) -> bool:
        """判断文本是否应该被过滤，返回 True 表示应该过滤（丢弃），False 表示保留"""
        if not text or not self.filter_css:
            return False

        if len(text) < 30:
            return False

        # JSON 检测（JSON 应该保留）
        is_json, _ = JSONDetector.is_json(text)
        if is_json:
            if self.verbose:
                print(f"  [保留JSON] 长度={len(text)}")
            return False

        # CSS 检测（CSS 应该过滤）
        is_css, confidence = CSSTextDetector.is_css(text)
        if is_css and confidence >= self.css_threshold:
            if self.verbose:
                #print(f"  [过滤CSS] 长度={len(text)}, 置信度={confidence:.2f}")
                pass
            self.filtered_count += 1
            return True

        return False

    def get_filtered_count(self) -> int:
        return self.filtered_count

    def reset_count(self):
        self.filtered_count = 0


class VisibilityFilter:
    """可见性过滤器 - 判断元素是否对用户可见"""

    @classmethod
    def is_visible(cls, attrs: Dict) -> bool:
        """判断元素是否对用户可见"""
        if attrs.get('type') == 'hidden':
            return False

        if 'hidden' in attrs:
            return False

        style = attrs.get('style', '').replace(' ', '')
        if 'display:none' in style or 'visibility:hidden' in style:
            return False

        return True


class ElementProcessor:
    """元素处理器 - 负责处理各种特殊标签"""

    @classmethod
    def get_textarea_content(cls, node_idx: int, node_values, strings) -> str:
        """获取 TEXTAREA 的内容（直接从 node_value 读取）"""
        if node_idx < len(node_values):
            val_idx = node_values[node_idx]
            if val_idx is not None and val_idx >= 0 and val_idx < len(strings):
                return strings[val_idx]
        return ''

    @classmethod
    def get_href_from_attrs(cls, node_idx: int, nodes, strings) -> Optional[str]:
        """从节点属性中提取 href"""
        if hasattr(nodes, 'attributes') and nodes.attributes and node_idx < len(nodes.attributes):
            attr_list = nodes.attributes[node_idx]
            if attr_list:
                for j in range(0, len(attr_list), 2):
                    if j + 1 < len(attr_list):
                        key_idx = attr_list[j]
                        val_idx = attr_list[j + 1]
                        if key_idx is not None and key_idx >= 0:
                            key = strings[key_idx] if key_idx < len(strings) else None
                            if key == 'href':
                                if val_idx is not None and val_idx >= 0:
                                    return strings[val_idx] if val_idx < len(strings) else ''
        return None

    @classmethod
    def extract_attributes(cls, node_idx: int, nodes, strings) -> Dict:
        """提取节点属性"""
        attrs = {}
        if hasattr(nodes, 'attributes') and nodes.attributes and node_idx < len(nodes.attributes):
            attr_list = nodes.attributes[node_idx]
            if attr_list:
                for j in range(0, len(attr_list), 2):
                    if j + 1 < len(attr_list):
                        key_idx = attr_list[j]
                        val_idx = attr_list[j + 1]
                        if key_idx is not None and key_idx >= 0:
                            key = strings[key_idx] if key_idx < len(strings) else None
                            if val_idx is not None and val_idx >= 0:
                                val = strings[val_idx] if val_idx < len(strings) else ''
                            else:
                                val = ''
                            if key in (
                            'id', 'href', 'type', 'name', 'value', 'placeholder', 'style', 'class', 'hidden'):
                                attrs[key] = val
        return attrs


class TreeBuilder:
    """DOM树构建器 - 负责构建父子关系"""

    @classmethod
    def build_children_map(cls, parent_indices) -> Dict[int, List[int]]:
        """构建父子关系映射"""
        children_map = {}
        for i, parent in enumerate(parent_indices):
            if parent >= 0:
                children_map.setdefault(parent, []).append(i)
        return children_map

    @classmethod
    def collect_text(cls, node_idx: int, children_map: Dict, node_names, node_values, strings) -> List[str]:
        """收集节点下的所有文本"""
        texts = []
        for child_idx in children_map.get(node_idx, []):
            if child_idx >= len(node_names):
                continue
            child_name_idx = node_names[child_idx]
            if child_name_idx is None or child_name_idx < 0:
                continue
            child_tag = strings[child_name_idx] if child_name_idx < len(strings) else None

            if child_tag == '#text':
                val_idx = node_values[child_idx] if child_idx < len(node_values) else None
                if val_idx is not None and val_idx >= 0:
                    text = strings[val_idx] if val_idx < len(strings) else ''
                    if text.strip():
                        texts.append(text.strip())
            else:
                texts.extend(cls.collect_text(child_idx, children_map, node_names, node_values, strings))
        return texts


class LinkManager:
    """链接管理器 - 负责收集和管理链接"""

    def __init__(self):
        self.links = []
        self.link_set = set()
        self.link_index_map = {}

    def add_link(self, href: str) -> int:
        """添加链接，返回索引"""
        if href and href not in self.link_set:
            self.link_set.add(href)
            self.links.append(href)
            return len(self.links) - 1
        return self.link_index_map.get(href, -1)

    def build_index_map(self):
        """构建链接到索引的映射"""
        self.link_index_map = {href: idx for idx, href in enumerate(self.links)}

    def get_link_id(self, href: str) -> Optional[int]:
        """获取链接ID"""
        return self.link_index_map.get(href)

    def get_links(self):
        return self.links


class CodeManager:
    """代码块管理器 - 负责收集和管理代码块"""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.codes = []
        self.code_set = set()

    def add_code(self, code_text: str, filter_instance=None, tag_name: str = None) -> Optional[int]:
        """添加代码块，返回索引（如果被过滤则返回None）"""
        if not code_text:
            return None

        if filter_instance and filter_instance.should_filter_text(code_text, tag_name):
            return None

        if code_text not in self.code_set:
            self.code_set.add(code_text)
            self.codes.append(code_text)

        return self.codes.index(code_text)

    def get_codes(self):
        return self.codes


# ============================================================
# 主解析器类
# ============================================================

class WebPageParser:
    """
    网页信息解析器
    用于从浏览器快照中提取页面元素、链接、代码块等信息
    """

    DEFAULT_TARGET_TAGS = [
        'HTML', 'BODY', 'DIV', 'SPAN', 'HEADER', 'FOOTER', 'ASIDE',
        'SECTION', 'ARTICLE', 'MAIN', 'NAV', 'UL', 'OL', 'LI',
        'DL', 'DT', 'DD', 'TABLE', 'TR', 'TD', 'TH',
        'INPUT', 'TEXTAREA', 'SELECT', 'BUTTON', 'DATALIST',
        'OPTION', 'OPTGROUP', 'LABEL', 'FIELDSET', 'LEGEND',
        'A', 'MENU', 'MENUITEM', 'DETAILS', 'SUMMARY', 'DIALOG',
        'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'P', 'BLOCKQUOTE',
        'STRONG', 'EM', 'MARK', 'CODE', 'PRE', 'Q', 'CITE',
        'ABBR', 'TIME', 'DATA', 'ADDRESS', 'FIGURE', 'FIGCAPTION',
        'IMG', 'TITLE',
    ]

    # 交互标签集合（用于“无id过滤”）
    INTERACTIVE_TAGS = {
        'A', 'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA',
        'OPTION', 'DATALIST', 'MENU', 'MENUITEM', 'DIALOG',
        'DETAILS', 'SUMMARY'
    }

    # 相同文本去重时的标签优先级（数值越小越优先保留）
    TEXT_DEDUP_PRIORITY = {
        'A': 1,
        'BUTTON': 2,
        'INPUT': 3,
        'SELECT': 4,
        'TEXTAREA': 5,
        'OPTION': 6,
        'DATALIST': 7,
        'MENU': 8,
        'MENUITEM': 9,
        'DIALOG': 10,
        'DETAILS': 11,
        'SUMMARY': 12,
        'DIV': 13,
        'SPAN': 14,
        'P': 15,
        'H1': 16, 'H2': 17, 'H3': 18, 'H4': 19, 'H5': 20, 'H6': 21,
        'LI': 22,
        'TD': 23,
        'TH': 24,
        'LABEL': 25,
        'STRONG': 26,
        'EM': 27,
        'MARK': 28,
        'Q': 29,
        'CITE': 30,
        'ABBR': 31,
        'TIME': 32,
        'DATA': 33,
        'ADDRESS': 34,
        'FIGURE': 35,
        'FIGCAPTION': 36,
        'BLOCKQUOTE': 37,
        'PRE': 38,
        'CODE': 39,
    }
    # 未在映射中的标签使用此默认优先级
    DEFAULT_PRIORITY = 100

    def __init__(self, verbose=False, target_tags=None, filter_css=True, css_threshold=0.5,
        enable_filter_no_text_non_input = True,
        enable_filter_interactive_no_id = True,
        enable_filter_duplicate_text = True
    ):
        self.verbose = verbose

        # 初始化各个独立模块
        self.content_filter = ContentFilter(verbose=verbose, filter_css=filter_css, css_threshold=css_threshold)
        self.link_manager = LinkManager()
        self.code_manager = CodeManager(verbose=verbose)

        self.target_tags = target_tags if target_tags is not None else self.DEFAULT_TARGET_TAGS

        #过滤开关
        self.enable_filter_no_text_non_input = enable_filter_no_text_non_input
        self.enable_filter_interactive_no_id = enable_filter_interactive_no_id
        self.enable_filter_duplicate_text = enable_filter_duplicate_text

        # 寄存解析结果
        self.elements = []
        self.links = []
        self.codes = []
        self.bounds = []
        self.backend_node_ids = []  # 与 elements 索引一一对应的 backend_node_id

        # 辅助映射
        self._link_id_to_url = {}
        self._url_to_link_id = {}
        self._element_bounds_map = {}

    def _build_element(self, tag_name: str, attrs: Dict, href_value: str = None, data_value: str = None) -> Dict:
        """构建基础元素字典"""
        element = {'tag': tag_name}

        if 'id' in attrs:
            element['id'] = attrs['id']

        # 处理链接
        if tag_name == 'A' and href_value:
            link_id = self.link_manager.get_link_id(href_value)
            if link_id is not None:
                element['linkId'] = link_id

        # 处理 DATA 标签
        if tag_name == 'DATA' and data_value:
            element['value'] = data_value

        # 处理 INPUT/BUTTON
        if tag_name in ('INPUT', 'BUTTON') and 'type' in attrs:
            element['type'] = attrs['type']
        if tag_name == 'INPUT':
            if 'name' in attrs:
                element['name'] = attrs['name']
            if 'value' in attrs:
                element['value'] = attrs['value']
            if 'placeholder' in attrs:
                element['placeholder'] = attrs['placeholder']

        return element

    #===过滤===
    @staticmethod
    def _normalize_text(text: str) -> str:
        """标准化文本：移除所有图标、控制字符、零宽字符，并规范化 Unicode"""
        if not text:
            return ""
        # 1. Unicode 规范化
        text = unicodedata.normalize('NFKC', text)
        # 2. 移除控制字符和零宽字符
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f]', '', text)
        # 3. 移除常见的特殊图标字符（Unicode 私有区域，扩充范围）
        # 移除 BMP 私有区 (U+E000-U+F8FF) 和补充私有区 (U+100000-U+10FFFD)
        text = re.sub(r'[\ue000-\uf8ff]', '', text)
        # 移除补充私有区 A 和 B 的字符（使用 surrogate pair 范围）
        text = re.sub(r'[\U000e0000-\U000e0fff\U000f0000-\U000fffff]', '', text, flags=re.UNICODE)
        # 4. 将连续空白（包括空格、制表符、换行、不间断空格等）压缩为单个空格
        text = re.sub(r'\s+', ' ', text, flags=re.UNICODE)
        return text.strip()

    def _apply_filters(self, elements, bounds, backend_ids):
        """按顺序应用三个过滤规则，返回过滤后的 (elements, bounds, backend_ids)"""
        # 1. 过滤无文本（或仅空白）的非 INPUT 元素
        if self.enable_filter_no_text_non_input:
            filtered = []
            filtered_bounds = []
            filtered_backend = []
            for elem, b, bid in zip(elements, bounds, backend_ids):
                tag = elem.get('tag', '')
                if tag != 'INPUT':
                    text = elem.get('text')
                    if text is None or not text.strip():
                        continue
                filtered.append(elem)
                filtered_bounds.append(b)
                filtered_backend.append(bid)
            elements, bounds, backend_ids = filtered, filtered_bounds, filtered_backend

        # 2. 过滤无 id 的交互元素（保持原逻辑）
        if self.enable_filter_interactive_no_id:
            filtered = []
            filtered_bounds = []
            filtered_backend = []
            for elem, b, bid in zip(elements, bounds, backend_ids):
                tag = elem.get('tag', '')
                if tag in self.INTERACTIVE_TAGS and 'id' not in elem:
                    continue
                filtered.append(elem)
                filtered_bounds.append(b)
                filtered_backend.append(bid)
            elements, bounds, backend_ids = filtered, filtered_bounds, filtered_backend

        # 3. 相同文本去重（跨标签，但永远不去重表单控件和按钮）
        if self.enable_filter_duplicate_text:
            print(f"[DEBUG] 去重功能已启用，当前处理 {len(elements)} 个元素")
            KEEP_ALL_TAGS = {
                'BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'OPTION', 'DATALIST',
                'MENU', 'MENUITEM', 'DIALOG', 'DETAILS', 'SUMMARY'
            }
            groups = {}
            keep_indices = set()

            for idx, (elem, b, bid) in enumerate(zip(elements, bounds, backend_ids)):
                tag = elem.get('tag', '')
                if tag in KEEP_ALL_TAGS:
                    keep_indices.add(idx)
                    continue
                text = elem.get('text')
                if text and isinstance(text, str) and text.strip():
                    normalized = self._normalize_text(text)
                    # 【关键日志1】打印文本标准化前后的对比
                    if '中国大陆' in text:  # 以特定文本为例进行调试
                        print(f"[DEBUG] 原始文本: {repr(text)}")
                        print(f"[DEBUG] 标准化后: {repr(normalized)}")
                    if normalized:
                        key = normalized  # 这里必须是 `normalized`，而非 `(normalized, tag)`
                        groups.setdefault(key, []).append((idx, elem, b, bid))
                        continue
                keep_indices.add(idx)

            # 打印分组信息，确认 '中国大陆' 是否被分到同一组
            for k, v in groups.items():
                if '中国大陆' in k:
                    print(f"[DEBUG] 分组键: '{k}'，包含 {len(v)} 个元素")

            for key, candidates in groups.items():
                def sort_key(item):
                    idx, elem, _, _ = item
                    tag = elem.get('tag', '')
                    prio = self.TEXT_DEDUP_PRIORITY.get(tag, self.DEFAULT_PRIORITY)
                    return (prio, idx)

                candidates.sort(key=sort_key)
                keep_indices.add(candidates[0][0])

            filtered = []
            filtered_bounds = []
            filtered_backend = []
            for idx, (elem, b, bid) in enumerate(zip(elements, bounds, backend_ids)):
                if idx in keep_indices:
                    filtered.append(elem)
                    filtered_bounds.append(b)
                    filtered_backend.append(bid)
            print(f"[DEBUG] 去重后剩余 {len(filtered)} 个元素")
            return filtered, filtered_bounds, filtered_backend
        return elements, bounds, backend_ids

    def extract_visible_elements_and_urllist(self, snapshot_result, target_tags=None, filter_visible=True):
        """
        提取元素，自动过滤CSS内容

        返回: (elements, links, codes, bounds, backend_node_ids)
            - elements: 元素列表
            - links: 链接列表
            - codes: 代码块列表
            - bounds: 边界框列表，与 elements 索引一一对应，每个元素为 {'x', 'y', 'width', 'height'} 或 None
            - backend_node_ids: backend_node_id 列表，与 elements 索引一一对应
        """
        documents, strings = snapshot_result
        nodes = documents[0].nodes
        node_names = nodes.node_name
        node_values = getattr(nodes, 'node_value', [])
        parent_indices = getattr(nodes, 'parent_index', [])

        # ========== 提取 backend_node_id ==========
        backend_node_ids_raw = getattr(nodes, 'backend_node_id', [])

        # ========== 提取布局信息 ==========
        layout = getattr(documents[0], 'layout', None)
        layout_node_index = []
        layout_bounds = []

        if layout:
            layout_node_index = layout.node_index if hasattr(layout, 'node_index') else []
            layout_bounds = layout.bounds if hasattr(layout, 'bounds') else []

        # 构建 node_index -> bounds 的映射
        node_bounds_map = {}
        for idx, node_i in enumerate(layout_node_index):
            if node_i is not None and node_i >= 0 and idx < len(layout_bounds):
                bound = layout_bounds[idx]
                if bound and len(bound) >= 4:
                    node_bounds_map[node_i] = {
                        'x': bound[0],
                        'y': bound[1],
                        'width': bound[2],
                        'height': bound[3]
                    }

        # 确定目标标签集合
        if target_tags is None:
            target_set = None
        elif isinstance(target_tags, str):
            target_set = {target_tags.upper()}
        else:
            target_set = {t.upper() if not t.startswith('#') else t for t in target_tags}

        # 构建DOM树
        children_map = TreeBuilder.build_children_map(parent_indices)

        # 重置统计
        self.content_filter.reset_count()
        self.link_manager = LinkManager()
        self.code_manager = CodeManager(verbose=self.verbose)

        # ========== 第一遍：收集所有链接 ==========
        for i in range(len(node_names)):
            name_idx = node_names[i]
            if name_idx is None or name_idx < 0:
                continue
            tag_name = strings[name_idx] if name_idx < len(strings) else None
            if tag_name == 'A':
                href_value = ElementProcessor.get_href_from_attrs(i, nodes, strings)
                if href_value:
                    self.link_manager.add_link(href_value)

        self.link_manager.build_index_map()

        # 构建链接映射表
        self._link_id_to_url = {}
        self._url_to_link_id = {}
        for idx, url in enumerate(self.link_manager.get_links()):
            self._link_id_to_url[idx] = url
            self._url_to_link_id[url] = idx

        # ========== 第二遍：构建结果 ==========
        results = []
        bounds_list = []
        backend_ids_list = []
        tag_counts = {}

        for i in range(len(node_names)):
            name_idx = node_names[i]
            if name_idx is None or name_idx < 0:
                continue

            tag_name = strings[name_idx] if name_idx < len(strings) else None

            # 标签过滤
            if target_set is not None and tag_name not in target_set:
                continue

            # 提取属性
            attrs = ElementProcessor.extract_attributes(i, nodes, strings)

            # 提取特殊属性值
            href_value = attrs.get('href')
            data_value = attrs.get('value') if tag_name == 'DATA' else None

            # 可见性过滤
            if filter_visible and not VisibilityFilter.is_visible(attrs):
                continue

            # INPUT type='hidden' 直接过滤
            if tag_name == 'INPUT' and attrs.get('type') == 'hidden':
                continue

            tag_counts[tag_name] = tag_counts.get(tag_name, 0) + 1

            # 构建基础元素
            element = self._build_element(tag_name, attrs, href_value, data_value)

            # 为 INPUT 添加 text 字段（来自 value），便于统一过滤和去重
            if tag_name == 'INPUT' and 'value' in attrs and attrs['value']:
                element['text'] = attrs['value']

            # 获取当前节点的坐标（如果有）
            current_bounds = node_bounds_map.get(i)

            # 获取 backend_node_id
            current_backend_id = None
            if i < len(backend_node_ids_raw):
                current_backend_id = backend_node_ids_raw[i]

            # ========== 处理 CODE 和 PRE（代码块） ==========
            if tag_name in ('CODE', 'PRE'):
                code_text = ' '.join(
                    TreeBuilder.collect_text(i, children_map, node_names, node_values, strings)).strip()
                if code_text:
                    code_id = self.code_manager.add_code(code_text, self.content_filter, tag_name)
                    if code_id is not None:
                        element['codeId'] = code_id
                    else:
                        # 代码被过滤，跳过此元素（不添加任何内容）
                        continue
                results.append(element)
                bounds_list.append(current_bounds)
                backend_ids_list.append(current_backend_id)
                continue

            # ========== 处理 TEXTAREA（特殊处理） ==========
            if tag_name == 'TEXTAREA':
                text_content = ElementProcessor.get_textarea_content(i, node_values, strings)

                if text_content:
                    # 有内容：检测是否为CSS
                    if self.content_filter.should_filter_text(text_content, tag_name):
                        continue  # 是CSS，跳过整个元素
                    element['text'] = text_content
                # 空TEXTAREA：保留（不添加text字段）
                results.append(element)
                bounds_list.append(current_bounds)
                backend_ids_list.append(current_backend_id)
                continue

            # ========== 处理其他所有标签 ==========
            text_parts = TreeBuilder.collect_text(i, children_map, node_names, node_values, strings)
            full_text = ' '.join(text_parts).strip() if text_parts else ''

            if full_text:
                # 检测是否为CSS
                if self.content_filter.should_filter_text(full_text, tag_name):
                    if self.verbose:
                        # print(f"  [跳过元素] tag={tag_name}, 内容被识别为CSS")
                        pass
                    continue
                element['text'] = full_text

            results.append(element)
            bounds_list.append(current_bounds)
            backend_ids_list.append(current_backend_id)

        # ========== 应用可选的过滤规则 ==========
        if self.enable_filter_no_text_non_input or self.enable_filter_interactive_no_id or self.enable_filter_duplicate_text:
            results, bounds_list, backend_ids_list = self._apply_filters(
                results, bounds_list, backend_ids_list
            )

        # ========== 验证索引一致性 ==========
        if len(results) != len(bounds_list) or len(results) != len(backend_ids_list):
            if self.verbose:
                print(
                    f"  [警告] 长度不一致: results={len(results)}, bounds={len(bounds_list)}, backend_ids={len(backend_ids_list)}")

        # 寄存到内部变量
        self.elements = results
        self.links = self.link_manager.get_links()
        self.codes = self.code_manager.get_codes()
        self.bounds = bounds_list
        self.backend_node_ids = backend_ids_list

        # 构建元素索引到坐标的映射
        self._element_bounds_map = {}
        for idx, bound in enumerate(bounds_list):
            if bound is not None:
                self._element_bounds_map[idx] = bound

        # ========== 统计信息（默认关闭） ==========
        # if self.verbose:
        if 0:
            self._print_statistics(tag_counts, self.links, self.codes)
            if self.content_filter.filter_css:
                print(f"\n=== 过滤统计 ===")
                print(f"  过滤CSS/内容: {self.content_filter.get_filtered_count()} 处")
            # 添加坐标统计
            bounds_count = sum(1 for b in bounds_list if b is not None)
            backend_count = sum(1 for bid in backend_ids_list if bid is not None)
            print(f"\n=== 坐标统计 ===")
            print(f"  有坐标信息的元素: {bounds_count}/{len(results)}")
            print(f"  有 backend_node_id 的元素: {backend_count}/{len(results)}")

        return self.elements, self.links, self.codes, self.bounds, self.backend_node_ids

    def get_link_by_id(self, link_id: int) -> Optional[str]:
        """根据 linkId 获取链接 URL"""
        return self._link_id_to_url.get(link_id)

    def get_link_id_by_url(self, url: str) -> Optional[int]:
        """根据 URL 获取 linkId"""
        return self._url_to_link_id.get(url)

    def get_bounds_by_index(self, element_index: int) -> Optional[Dict]:
        """根据元素索引获取坐标信息"""
        return self._element_bounds_map.get(element_index)

    def get_backend_node_id_by_index(self, element_index: int) -> Optional[int]:
        """根据元素索引获取 backend_node_id"""
        if 0 <= element_index < len(self.backend_node_ids):
            return self.backend_node_ids[element_index]
        return None

    def get_element_by_index(self, element_index: int) -> Optional[Dict]:
        """根据索引获取元素"""
        if 0 <= element_index < len(self.elements):
            return self.elements[element_index]
        return None

    def get_links_count(self) -> int:
        """获取链接总数"""
        return len(self.links)

    def get_elements_count(self) -> int:
        """获取元素总数"""
        return len(self.elements)

    def get_codes_count(self) -> int:
        """获取代码块总数"""
        return len(self.codes)

    def get_bounds_count(self) -> int:
        """获取有坐标信息的元素数量"""
        return len(self._element_bounds_map)

    def get_center_point(self, bounds: Dict) -> Tuple[float, float]:
        """
        根据边界框计算中心点坐标

        Args:
            bounds: 边界框字典，包含 'x', 'y', 'width', 'height' 字段

        Returns:
            (center_x, center_y) 中心点坐标
        """
        if not bounds or 'x' not in bounds or 'y' not in bounds or 'width' not in bounds or 'height' not in bounds:
            return None

        center_x = bounds['x'] + bounds['width'] / 2
        center_y = bounds['y'] + bounds['height'] / 2

        return (center_x, center_y)

    def get_center_point_by_index(self, element_index: int) -> Optional[Tuple[float, float]]:
        """根据元素索引获取中心点坐标"""
        bounds = self.get_bounds_by_index(element_index)
        if bounds is None:
            return None
        return self.get_center_point(bounds)

    def clear_results(self):
        """清除所有寄存的结果"""
        self.elements = []
        self.links = []
        self.codes = []
        self.bounds = []
        self.backend_node_ids = []
        self._link_id_to_url = {}
        self._url_to_link_id = {}
        self._element_bounds_map = {}
        self.content_filter.reset_count()

    def _print_statistics(self, tag_counts, links=None, codes=None):
        """打印统计信息"""
        total_nodes = sum(tag_counts.values())
        print(f"\n=== 标签统计（共 {total_nodes} 个节点）===")
        for tag, count in sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:20]:
            print(f"  {tag}: {count}")

        if links is not None:
            print(f"\n=== 链接统计（共 {len(links)} 个链接）===")

        if codes is not None:
            print(f"\n=== 代码块统计（共 {len(codes)} 个代码块）===")