"""
Mobilerun Portal 控制模块
内部自动初始化，外部直接调用函数
"""

import base64
import json
import os
import time
from datetime import datetime
from typing import Optional, Dict, Any, Callable, List
import requests
import adbutils
try:
    from .common import BaseSkill, SkillResult
except ImportError:  # 兼容直接运行本文件(__main__)场景
    from common import BaseSkill, SkillResult

# ============================================================
# 配置
# ============================================================

CONFIG = {
    "ip": "192.168.1.100",
    "token": "d373dc90-0048-4d26-92c6-8395a9b90658",
    "adb_port": 37627,
    "http_port": 8080,
    "max_retries": 3,
    "retry_delay": 1.0,
}

# ============================================================
# 截图保存目录（模块同级目录下的 screenshots）
# ============================================================

_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_SCREENSHOT_DIR = os.path.join(_MODULE_DIR, "screenshots")
os.makedirs(_SCREENSHOT_DIR, exist_ok=True)

# ============================================================
# Android KeyCode 常量（方便使用）
# ============================================================

class KeyCode:
    """Android 标准 KeyCode 常量"""
    HOME = 3
    BACK = 4
    ENTER = 66
    DEL = 67
    TAB = 61
    ESCAPE = 111
    SPACE = 62
    MENU = 82
    APP_SWITCH = 187
    VOLUME_UP = 24
    VOLUME_DOWN = 25
    POWER = 26
    CAMERA = 27
    DPAD_UP = 19
    DPAD_DOWN = 20
    DPAD_LEFT = 21
    DPAD_RIGHT = 22
    DPAD_CENTER = 23
    PAGE_UP = 92
    PAGE_DOWN = 93
    MOVE_HOME = 122
    MOVE_END = 123


# ============================================================
# 内部服务类（单例）
# ============================================================

class _MobilerunPortalService:
    """内部服务类（单例模式）"""

    _instance = None
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True

        # 从配置读取
        self.ip = CONFIG["ip"]
        self.token = CONFIG["token"]
        self.adb_port = CONFIG["adb_port"]
        self.http_port = CONFIG["http_port"]
        self._serial = f"{self.ip}:{self.adb_port}"
        self._max_retries = CONFIG["max_retries"]
        self._retry_delay = CONFIG["retry_delay"]

        # 内部状态
        self._adb = adbutils.AdbClient()
        self._device: Optional[adbutils.AdbDevice] = None
        self._is_connected = False
        self._http_ready = False

        # 事件回调
        self._on_connect: Optional[Callable] = None
        self._on_disconnect: Optional[Callable] = None
        self._on_error: Optional[Callable] = None

        # 启动时自动初始化（静默失败，不影响模块加载）
        try:
            self._auto_init()
        except Exception as e:
            # 只在调试时打印，正式环境可关闭
            # print(f"[Portal] ⚠️ 自动初始化失败: {e}")
            pass

    def _auto_init(self):
        """自动初始化（同步方式）"""
        # 尝试连接 ADB
        self._adb.connect(self._serial)
        self._device = self._adb.device(self._serial)
        self._device.shell("echo test", timeout=2)
        self._is_connected = True
        print(f"[Portal] ✅ ADB 已自动连接: {self._serial}")

        # 尝试拉起 HTTP 服务
        self._ensure_http_sync()

    def _ensure_http_sync(self) -> bool:
        """确保 HTTP 服务已启动（同步）"""
        # 检查服务
        try:
            resp = requests.get(f"http://{self.ip}:{self.http_port}/ping", timeout=2)
            if resp.status_code == 200 and resp.json().get("result") == "pong":
                self._http_ready = True
                return True
        except:
            pass

        # 服务未运行，用 ADB 拉起
        if not self._ensure_adb_sync():
            return False

        self._device.shell(
            "content insert --uri content://com.mobilerun.portal/toggle_socket_server "
            "--bind enabled:b:true"
        )
        time.sleep(1.5)

        resp = requests.get(f"http://{self.ip}:{self.http_port}/ping", timeout=3)
        if resp.status_code == 200 and resp.json().get("result") == "pong":
            self._http_ready = True
            print("[Portal] ✅ HTTP 服务已自动拉起")
            return True

        return False

    def _ensure_adb_sync(self) -> bool:
        """确保 ADB 已连接（同步）"""
        # 先检查是否已连接
        if self._is_connected and self._device is not None:
            try:
                self._device.shell("echo test", timeout=2)
                return True
            except:
                self._is_connected = False
                self._device = None

        # 尝试重新连接
        last_error = None
        for attempt in range(self._max_retries):
            try:
                self._adb.connect(self._serial)
                time.sleep(0.3)
                self._device = self._adb.device(self._serial)
                self._device.shell("echo test", timeout=2)
                self._is_connected = True
                print(f"[Portal] ✅ ADB 已连接: {self._serial}")
                if self._on_connect:
                    self._on_connect()
                return True
            except Exception as e:
                last_error = e
                print(f"[Portal] ADB 连接尝试 {attempt + 1}/{self._max_retries} 失败: {e}")
                time.sleep(self._retry_delay)

        # 所有重试失败，抛出异常
        raise RuntimeError(f"ADB 连接失败: {last_error}")

    def _ensure_ready(self) -> bool:
        """确保一切就绪，失败时抛出异常"""
        # 如果 HTTP 已就绪，直接返回
        if self._http_ready:
            return True

        # 尝试确保 HTTP 服务
        if self._ensure_http_sync():
            return True

        # 如果还是失败，尝试重新初始化
        try:
            self._auto_init()
            return self._http_ready
        except Exception as e:
            raise RuntimeError(f"服务未就绪: {e}")

    def _http_request(self, method: str, endpoint: str, data: Optional[Dict] = None) -> Optional[Any]:
        """发送 HTTP 请求"""
        try:
            self._ensure_ready()
        except RuntimeError as e:
            print(f"[Portal] ❌ {e}")
            return None

        url = f"http://{self.ip}:{self.http_port}{endpoint}"
        headers = {"Authorization": f"Bearer {self.token}"}

        for attempt in range(self._max_retries):
            try:
                if method.upper() == "GET":
                    resp = requests.get(url, headers=headers, timeout=10)
                else:
                    headers["Content-Type"] = "application/json"
                    resp = requests.post(url, headers=headers, json=data, timeout=10)

                if resp.status_code == 200:
                    result = resp.json()
                    if result.get("status") == "success":
                        return result.get("result")
                    else:
                        error_msg = result.get("error", "未知错误")
                        print(f"[Portal] API 错误: {error_msg}")
                        return None
                else:
                    print(f"[Portal] HTTP {resp.status_code}")
                    return None

            except requests.exceptions.ConnectionError:
                print(f"[Portal] 连接失败，重试 {attempt + 1}/{self._max_retries}")
                self._http_ready = False
                time.sleep(self._retry_delay)
                # 重新确保服务
                try:
                    self._ensure_ready()
                except:
                    pass

            except Exception as e:
                print(f"[Portal] 请求异常: {e}")
                time.sleep(self._retry_delay)

        return None

    # ============================================================
    # 管理/保活接口（内部使用，不对外暴露）
    # ============================================================

    def _get_status(self) -> Dict[str, Any]:
        """获取连接状态（内部使用）"""
        return {
            "connected": self._is_connected,
            "http_ready": self._http_ready,
            "serial": self._serial,
            "ip": self.ip,
            "adb_port": self.adb_port,
        }

    def _ping(self) -> bool:
        """测试连接（内部使用）"""
        try:
            resp = requests.get(f"http://{self.ip}:{self.http_port}/ping", timeout=2)
            return resp.status_code == 200 and resp.json().get("result") == "pong"
        except:
            return False

    def get_version(self) -> Optional[str]:
        """获取 App 版本"""
        return self._http_request("GET", "/version")

    def get_time(self) -> Optional[int]:
        """获取设备时间戳（Unix ms）"""
        result = self._http_request("GET", "/time")
        if result:
            try:
                return int(result)
            except:
                return result
        return None

    # ============================================================
    # UI 树/状态查询
    # ============================================================

    def get_state(self, filter_small: bool = True) -> Optional[Dict]:
        """
        获取 UI 树 + 手机状态

        Args:
            filter_small: 是否过滤小元素（<1% 可见区域）
        """
        endpoint = "/state" if filter_small else "/state_full"
        result = self._http_request("GET", endpoint)
        if isinstance(result, str):
            try:
                return json.loads(result)
            except:
                return result
        return result

    def get_state_full(self, filter_small: bool = True) -> Optional[Dict]:
        """获取完整 UI 树（含所有属性）"""
        endpoint = f"/state_full?filter={'true' if filter_small else 'false'}"
        result = self._http_request("GET", endpoint)
        if isinstance(result, str):
            try:
                return json.loads(result)
            except:
                return result
        return result

    def get_phone_state(self) -> Optional[Dict]:
        """获取手机状态（当前应用、包名、键盘状态等）"""
        result = self._http_request("GET", "/phone_state")
        if isinstance(result, str):
            try:
                return json.loads(result)
            except:
                return result
        return result

    def get_packages(self) -> Optional[List[Dict]]:
        """获取已安装应用列表"""
        result = self._http_request("GET", "/packages")
        if isinstance(result, str):
            try:
                return json.loads(result)
            except:
                return result
        return result

    # ============================================================
    # 截图
    # ============================================================

    def get_screenshot(self, hide_overlay: bool = True) -> Optional[str]:
        """
        截图保存到模块同级目录下的 screenshots/ 文件夹，返回文件名

        Returns:
            文件名，如 "screenshot_2024-01-15_14-30-25.png"
            失败返回 None
        """
        try:
            self._ensure_ready()
        except RuntimeError as e:
            print(f"[Portal] ❌ {e}")
            return None

        url = f"http://{self.ip}:{self.http_port}/screenshot?hideOverlay={'false' if not hide_overlay else 'true'}"
        headers = {"Authorization": f"Bearer {self.token}"}

        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                print(f"[Portal] 截图失败: HTTP {resp.status_code}")
                return None

            data = resp.json()
            if data.get("status") != "success":
                error_msg = data.get("error", "未知错误")
                print(f"[Portal] 截图 API 错误: {error_msg}")
                return None

            result = data.get("result", "")
            if not result:
                print("[Portal] 截图返回为空")
                return None

            # 解码 Base64
            if "," in result:
                base64_data = result.split(",")[-1]
            else:
                base64_data = result

            image_bytes = base64.b64decode(base64_data)

            # 生成文件名（时间戳）
            timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            filename = f"screenshot_{timestamp}.png"

            # 保存到模块同级目录下的 screenshots/
            filepath = os.path.join(_SCREENSHOT_DIR, filename)
            with open(filepath, "wb") as f:
                f.write(image_bytes)

            print(f"[Portal] 截图已保存: {filepath} ({len(image_bytes)} 字节)")
            return filename

        except requests.exceptions.Timeout:
            print("[Portal] 截图超时，请检查无障碍服务是否开启")
            return None
        except Exception as e:
            print(f"[Portal] 截图异常: {e}")
            return None

    # ============================================================
    # 点击/滑动
    # ============================================================

    def tap(self, x: int, y: int) -> bool:
        # ============================================================
        # TalkBack 三击模式开关
        # 单击 → 等待 → 双击（共 3 次点击）
        # ============================================================
        _TALKBACK_TRIPLE = True  # ← 改这里切换
        _TALKBACK_INTERVAL = 1000  # 单击后等待时间（毫秒）
        _DOUBLE_CLICK_INTERVAL = 50  # 双击内部间隔（毫秒）
        # ============================================================

        if _TALKBACK_TRIPLE:
            # 第1次：单击（选中/聚焦）
            self._device.shell(f"input tap {x} {y}")

            # 等待 TalkBack 朗读
            time.sleep(_TALKBACK_INTERVAL / 1000.0)

            # 第2次：双击的第1下
            self._device.shell(f"input tap {x} {y}")
            time.sleep(_DOUBLE_CLICK_INTERVAL / 1000.0)

            # 第3次：双击的第2下（激活）
            self._device.shell(f"input tap {x} {y}")
            return True
        else:
            result = self._http_request("POST", "/tap", {"x": x, "y": y})
            return result is not None

    def tap_by_text(self, text: str) -> bool:
        """通过文本自动查找并点击元素"""
        state = self.get_state()
        if not state:
            return False

        def find_by_text(obj, target):
            if isinstance(obj, dict):
                if obj.get("text") == target:
                    bounds = obj.get("bounds", "")
                    if bounds:
                        parts = bounds.replace(" ", "").split(",")
                        if len(parts) == 4:
                            x1, y1, x2, y2 = map(int, parts)
                            return (x1 + x2) // 2, (y1 + y2) // 2
                for val in obj.values():
                    if isinstance(val, (dict, list)):
                        result = find_by_text(val, target)
                        if result:
                            return result
            elif isinstance(obj, list):
                for item in obj:
                    result = find_by_text(item, target)
                    if result:
                        return result
            return None

        a11y_tree = state.get("a11y_tree", [])
        coords = find_by_text(a11y_tree, text)
        if coords:
            x, y = coords
            print(f"[Portal] 点击 '{text}' 在 ({x}, {y})")
            return self.tap(x, y)
        else:
            print(f"[Portal] 未找到: '{text}'")
            return False

    def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int, duration: int = 300) -> bool:
        """从起点滑动到终点"""
        result = self._http_request("POST", "/swipe", {
            "start_x": start_x,
            "start_y": start_y,
            "end_x": end_x,
            "end_y": end_y,
            "duration": duration
        })
        return result is not None

    def swipe_up(self, duration: int = 300) -> bool:
        """向上滑动（屏幕中部）"""
        return self.swipe(720, 2000, 720, 500, duration)

    def swipe_down(self, duration: int = 300) -> bool:
        """向下滑动（屏幕中部）"""
        return self.swipe(720, 500, 720, 2000, duration)

    # ============================================================
    # 按键（通过 keyboard/key）
    # ============================================================

    def press_key(self, key_code: int) -> bool:
        """发送任意按键事件"""
        result = self._http_request("POST", "/keyboard/key", {"key_code": key_code})
        return result is not None

    def press_back(self) -> bool:
        """返回键 (KEYCODE_BACK = 4)"""
        return self.press_key(KeyCode.BACK)

    def press_home(self) -> bool:
        """Home 键 (KEYCODE_HOME = 3)"""
        return self.press_key(KeyCode.HOME)

    def press_recent(self) -> bool:
        """最近任务键 (KEYCODE_APP_SWITCH = 187)"""
        return self.press_key(KeyCode.APP_SWITCH)

    def press_enter(self) -> bool:
        """回车/搜索键 (KEYCODE_ENTER = 66)"""
        return self.press_key(KeyCode.ENTER)

    def press_del(self) -> bool:
        """退格键 (KEYCODE_DEL = 67)"""
        return self.press_key(KeyCode.DEL)

    def press_tab(self) -> bool:
        """Tab 键 (KEYCODE_TAB = 61)"""
        return self.press_key(KeyCode.TAB)

    def press_escape(self) -> bool:
        """ESC 键 (KEYCODE_ESCAPE = 111)"""
        return self.press_key(KeyCode.ESCAPE)

    def press_menu(self) -> bool:
        """菜单键 (KEYCODE_MENU = 82)"""
        return self.press_key(KeyCode.MENU)

    def press_space(self) -> bool:
        """空格键 (KEYCODE_SPACE = 62)"""
        return self.press_key(KeyCode.SPACE)

    def press_dpad_up(self) -> bool:
        """方向上 (KEYCODE_DPAD_UP = 19)"""
        return self.press_key(KeyCode.DPAD_UP)

    def press_dpad_down(self) -> bool:
        """方向下 (KEYCODE_DPAD_DOWN = 20)"""
        return self.press_key(KeyCode.DPAD_DOWN)

    def press_dpad_left(self) -> bool:
        """方向左 (KEYCODE_DPAD_LEFT = 21)"""
        return self.press_key(KeyCode.DPAD_LEFT)

    def press_dpad_right(self) -> bool:
        """方向右 (KEYCODE_DPAD_RIGHT = 22)"""
        return self.press_key(KeyCode.DPAD_RIGHT)

    def press_dpad_center(self) -> bool:
        """方向中心确认 (KEYCODE_DPAD_CENTER = 23)"""
        return self.press_key(KeyCode.DPAD_CENTER)

    # ============================================================
    # 键盘输入
    # ============================================================

    def input_text(self, text: str, clear_first: bool = True) -> bool:
        """在当前焦点输入框输入文本"""
        text_b64 = base64.b64encode(text.encode()).decode()
        result = self._http_request("POST", "/keyboard/input", {
            "base64_text": text_b64,
            "clear": clear_first
        })
        return result is not None

    def clear_input(self) -> bool:
        """清空当前焦点输入框"""
        result = self._http_request("POST", "/keyboard/clear")
        return result is not None

    # ============================================================
    # 剪贴板
    # ============================================================

    def get_clipboard(self) -> Optional[str]:
        """获取剪贴板内容（需要 Mobilerun Keyboard 为当前输入法）"""
        return self._http_request("GET", "/clipboard/get")

    def set_clipboard(self, text: str) -> bool:
        """设置剪贴板内容"""
        text_b64 = base64.b64encode(text.encode()).decode()
        result = self._http_request("POST", "/clipboard/set", {"text_base64": text_b64})
        return result is not None

    # ============================================================
    # 应用控制
    # ============================================================

    def launch_app(self, package: str, activity: str = None, stop_before_launch: bool = False) -> bool:
        """启动应用"""
        data = {"package": package, "stopBeforeLaunch": stop_before_launch}
        if activity:
            data["activity"] = activity
        result = self._http_request("POST", "/app", data)
        return result is not None

    def stop_app(self, package: str) -> bool:
        """停止应用（非特权应用）"""
        result = self._http_request("POST", "/app/stop", {"package": package})
        return result is not None

    def deep_link(self, deep_link: str, package: str = None, display_id: int = 0) -> bool:
        """通过深层链接打开应用页面"""
        data = {"deepLink": deep_link, "displayId": display_id}
        if package:
            data["package"] = package
        result = self._http_request("POST", "/app/deep-link", data)
        return result is not None

    # ============================================================
    # 无障碍全局动作
    # ============================================================

    def global_action(self, action: int) -> bool:
        """
        执行无障碍全局动作

        Args:
            action: 无障碍全局动作 ID
                - 1: GLOBAL_ACTION_BACK
                - 2: GLOBAL_ACTION_HOME
                - 3: GLOBAL_ACTION_NOTIFICATIONS
                - 4: GLOBAL_ACTION_QUICK_SETTINGS
                - 5: GLOBAL_ACTION_POWER_DIALOG
                - 6: GLOBAL_ACTION_LOCK_SCREEN
                - 7: GLOBAL_ACTION_TOGGLE_SPLIT_SCREEN
        """
        result = self._http_request("POST", "/global", {"action": action})
        return result is not None

    # ============================================================
    # 覆盖层/配置
    # ============================================================

    def set_overlay_offset(self, offset: int) -> bool:
        """设置覆盖层垂直偏移（像素）"""
        result = self._http_request("POST", "/overlay_offset", {"offset": offset})
        return result is not None

    def set_socket_port(self, port: int) -> bool:
        """修改 HTTP 服务器端口"""
        result = self._http_request("POST", "/socket_port", {"port": port})
        return result is not None


# ============================================================
# 全局服务实例（模块加载时自动创建）
# ============================================================

_service = _MobilerunPortalService()


# ============================================================
# 外部调用的公开函数（全部保留，供内部/测试使用）
# ============================================================

# ---- 管理/保活（内部使用，不对外暴露为 action） ----
def _get_status() -> Dict[str, Any]:
    return _service._get_status()

def _ping() -> bool:
    return _service._ping()

# ---- 查询 ----
def get_state(filter_small: bool = True) -> Optional[Dict]:
    return _service.get_state(filter_small)

def get_state_full(filter_small: bool = True) -> Optional[Dict]:
    return _service.get_state_full(filter_small)

def get_phone_state() -> Optional[Dict]:
    return _service.get_phone_state()

def get_packages() -> Optional[List[Dict]]:
    return _service.get_packages()

def get_version() -> Optional[str]:
    return _service.get_version()

def get_time() -> Optional[int]:
    return _service.get_time()

# ---- 截图 ----
def get_screenshot(hide_overlay: bool = True) -> Optional[str]:
    return _service.get_screenshot(hide_overlay)

# ---- 点击/滑动 ----
def tap(x: int, y: int) -> bool:
    return _service.tap(x, y)

def tap_by_text(text: str) -> bool:
    return _service.tap_by_text(text)

def swipe(start_x: int, start_y: int, end_x: int, end_y: int, duration: int = 300) -> bool:
    return _service.swipe(start_x, start_y, end_x, end_y, duration)

def swipe_up(duration: int = 300) -> bool:
    return _service.swipe_up(duration)

def swipe_down(duration: int = 300) -> bool:
    return _service.swipe_down(duration)

# ---- 按键 ----
def press_key(key_code: int) -> bool:
    return _service.press_key(key_code)

def press_back() -> bool:
    return _service.press_back()

def press_home() -> bool:
    return _service.press_home()

def press_recent() -> bool:
    return _service.press_recent()

def press_enter() -> bool:
    return _service.press_enter()

def press_del() -> bool:
    return _service.press_del()

def press_tab() -> bool:
    return _service.press_tab()

def press_escape() -> bool:
    return _service.press_escape()

def press_menu() -> bool:
    return _service.press_menu()

def press_space() -> bool:
    return _service.press_space()

def press_dpad_up() -> bool:
    return _service.press_dpad_up()

def press_dpad_down() -> bool:
    return _service.press_dpad_down()

def press_dpad_left() -> bool:
    return _service.press_dpad_left()

def press_dpad_right() -> bool:
    return _service.press_dpad_right()

def press_dpad_center() -> bool:
    return _service.press_dpad_center()

# ---- 键盘输入 ----
def input_text(text: str, clear_first: bool = True) -> bool:
    return _service.input_text(text, clear_first)

def clear_input() -> bool:
    return _service.clear_input()

# ---- 剪贴板 ----
def get_clipboard() -> Optional[str]:
    return _service.get_clipboard()

def set_clipboard(text: str) -> bool:
    return _service.set_clipboard(text)

# ---- 应用控制 ----
def launch_app(package: str, activity: str = None, stop_before_launch: bool = False) -> bool:
    return _service.launch_app(package, activity, stop_before_launch)

def stop_app(package: str) -> bool:
    return _service.stop_app(package)

def deep_link(deep_link: str, package: str = None, display_id: int = 0) -> bool:
    return _service.deep_link(deep_link, package, display_id)

# ---- 无障碍全局动作 ----
def global_action(action: int) -> bool:
    return _service.global_action(action)

# ---- 覆盖层/配置 ----
def set_overlay_offset(offset: int) -> bool:
    return _service.set_overlay_offset(offset)

def set_socket_port(port: int) -> bool:
    return _service.set_socket_port(port)

# ---- 配置更新 ----
def update_config(**kwargs):
    global _service
    CONFIG.update(kwargs)
    _service = _MobilerunPortalService()


# ============================================================
# Skill 封装（供 SkillManager 动态注册使用）
# ============================================================

class MobileCtrlSkill(BaseSkill):
    name = "mobile_ctrl"

    def __init__(self):
        super().__init__()

    def init(self):
        return True

    def drop(self):
        return True

    def execute(self, **kwargs) -> SkillResult:
        action = kwargs.get("action", "")
        try:
            result_data = None

            # ====== 查询类（对外暴露） ======
            if action == "get_state":
                result_data = get_state(kwargs.get("filter_small", True))
            elif action == "get_phone_state":
                result_data = get_phone_state()
            elif action == "get_packages":
                result_data = get_packages()
            elif action == "get_clipboard":
                result_data = get_clipboard()

            # ====== 截图（对外暴露） ======
            elif action == "get_screenshot":
                filename = get_screenshot(kwargs.get("hide_overlay", True))
                result_data = {"filename": filename, "saved": filename is not None}

            # ====== 点击/滑动（对外暴露） ======
            elif action == "tap":
                ok = tap(int(kwargs["x"]), int(kwargs["y"]))
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "tap_by_text":
                ok = tap_by_text(kwargs["text"])
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "swipe":
                ok = swipe(
                    int(kwargs["start_x"]), int(kwargs["start_y"]),
                    int(kwargs["end_x"]), int(kwargs["end_y"]),
                    int(kwargs.get("duration", 300))
                )
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "swipe_up":
                ok = swipe_up(int(kwargs.get("duration", 300)))
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "swipe_down":
                ok = swipe_down(int(kwargs.get("duration", 300)))
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            # ====== 按键（对外暴露） ======
            elif action == "press_back":
                ok = press_back()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "press_home":
                ok = press_home()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "press_recent":
                ok = press_recent()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "press_enter":
                ok = press_enter()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "press_del":
                ok = press_del()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "press_tab":
                ok = press_tab()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            # ====== 键盘输入（对外暴露） ======
            elif action == "input_text":
                ok = input_text(kwargs["text"], kwargs.get("clear_first", True))
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "clear_input":
                ok = clear_input()
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            # ====== 剪贴板（对外暴露） ======
            elif action == "set_clipboard":
                ok = set_clipboard(kwargs["text"])
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            # ====== 应用控制（对外暴露） ======
            elif action == "launch_app":
                ok = launch_app(kwargs["package"], kwargs.get("activity"), kwargs.get("stop_before_launch", False))
                time.sleep(1)
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            elif action == "stop_app":
                ok = stop_app(kwargs["package"])
                state = get_phone_state()
                result_data = {"ok": ok, "after_state": state}

            # ====== 隐藏/管理型（不对外暴露，仅内部调试） ======
            # 以下 action 已注释，不对外暴露
            # elif action == "_get_status":
            #     result_data = _get_status()
            # elif action == "_ping":
            #     result_data = {"ok": _ping()}
            # elif action == "get_version":
            #     result_data = get_version()
            # elif action == "get_time":
            #     result_data = get_time()
            # elif action == "get_state_full":
            #     result_data = get_state_full()
            # elif action == "press_key":
            #     result_data = {"ok": press_key(int(kwargs["key_code"]))}
            # elif action == "press_escape":
            #     result_data = {"ok": press_escape()}
            # elif action == "press_menu":
            #     result_data = {"ok": press_menu()}
            # elif action == "press_space":
            #     result_data = {"ok": press_space()}
            # elif action == "press_dpad_up":
            #     result_data = {"ok": press_dpad_up()}
            # elif action == "press_dpad_down":
            #     result_data = {"ok": press_dpad_down()}
            # elif action == "press_dpad_left":
            #     result_data = {"ok": press_dpad_left()}
            # elif action == "press_dpad_right":
            #     result_data = {"ok": press_dpad_right()}
            # elif action == "press_dpad_center":
            #     result_data = {"ok": press_dpad_center()}
            # elif action == "deep_link":
            #     result_data = {"ok": deep_link(kwargs["deep_link"], kwargs.get("package"), kwargs.get("display_id", 0))}
            # elif action == "global_action":
            #     result_data = {"ok": global_action(int(kwargs["action"]))}
            # elif action == "set_overlay_offset":
            #     result_data = {"ok": set_overlay_offset(int(kwargs["offset"]))}
            # elif action == "set_socket_port":
            #     result_data = {"ok": set_socket_port(int(kwargs["port"]))}
            # elif action == "update_config":
            #     # 谨慎使用
            #     update_config(**{k: v for k, v in kwargs.items() if k != "action"})
            #     result_data = {"ok": True}
            else:
                return SkillResult(success=False, error_message=f"未知 action: {action}", data=None)

            return SkillResult(
                success=True,
                error_message=None,
                data=json.dumps(result_data, ensure_ascii=False, default=str)
            )
        except Exception as e:
            return SkillResult(success=False, error_message=str(e), data=None)

    def get_tool_description(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": """操控一台已连接的 Android 手机。支持获取界面信息、截图、点击、滑动、按键、启动应用、输入文本、剪贴板操作等。内部自动管理连接保活，调用者无需关心连接状态。非必要不要使用,除非没有其他可用工具或用户明确要求.如果操作反复失败,直接放弃任务上报失败，不要不停尝试.""",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "get_state", "get_phone_state", "get_packages",
                                "get_screenshot(禁用!)",
                                "tap", "tap_by_text",
                                "swipe", "swipe_up", "swipe_down",
                                "press_back", "press_home", "press_recent", "press_enter",
                                "launch_app", "stop_app",
                                "input_text", "clear_input",
                                "get_clipboard", "set_clipboard"
                            ],
                            "description": """要执行的操作：

【查询界面信息 - 无需额外参数】
- get_state: 获取完整 UI 树 + 手机状态（包含所有可见元素的文本、坐标 bounds、类名等）
- get_phone_state: 获取当前手机状态（前台应用名、包名、键盘是否弹出）
- get_packages: 获取已安装应用列表
- get_clipboard: 获取剪贴板内容

【截图 - 返回文件名(禁用!)】
- get_screenshot: 截图，保存到模块目录下的 screenshots/ 文件夹，返回文件名
  参数: hide_overlay (可选，默认 true)

【点击 - 需坐标或文本】
- tap: 点击指定坐标
  参数: x (必填), y (必填)
- tap_by_text: 自动查找并点击包含指定文本的元素（推荐）
  参数: text (必填)

【滑动】
- swipe: 从起点滑动到终点
  参数: start_x, start_y, end_x, end_y (必填), duration (可选，默认 300ms)
- swipe_up: 向上滑动
- swipe_down: 向下滑动

【按键 - 无需额外参数】
- press_back: 返回键
- press_home: Home 键
- press_recent: 最近任务键
- press_enter: 回车/搜索键（输入完成后确认）

【应用控制 - 需包名】
- launch_app: 启动应用
  参数: package (必填，如 "com.android.chrome"), activity (可选)
- stop_app: 停止应用
  参数: package (必填)

【输入 - 需文本】
- input_text: 在当前焦点输入框输入文本
  参数: text (必填), clear_first (可选，默认 true)
- clear_input: 清空当前焦点输入框

【剪贴板】
- set_clipboard: 设置剪贴板内容
  参数: text (必填)"""
                        },
                        "x": {"type": "integer", "description": "点击横坐标"},
                        "y": {"type": "integer", "description": "点击纵坐标"},
                        "text": {"type": "string", "description": "目标文本"},
                        "start_x": {"type": "integer", "description": "滑动起点 x"},
                        "start_y": {"type": "integer", "description": "滑动起点 y"},
                        "end_x": {"type": "integer", "description": "滑动终点 x"},
                        "end_y": {"type": "integer", "description": "滑动终点 y"},
                        "duration": {"type": "integer", "description": "滑动持续时间（毫秒），默认 300"},
                        "package": {"type": "string", "description": "应用包名，如 com.android.chrome"},
                        "activity": {"type": "string", "description": "Activity 名称，可选"},
                        "clear_first": {"type": "boolean", "description": "输入前是否清空，默认 true"},
                        "hide_overlay": {"type": "boolean", "description": "截图是否隐藏悬浮层，默认 true"},
                        "stop_before_launch": {"type": "boolean", "description": "启动前是否先停止应用，默认 false"},
                    },
                    "required": ["action"]
                }
            }
        }

    def get_tool_info(self) -> str:
        return """mobile_ctrl: 操控一台已连接的 Android 手机(非必要不要使用,除非没有其他可用工具或用户明确要求)
支持动作:
  查询: get_state(含UI树+坐标), get_phone_state, get_packages, get_clipboard
  截图(禁用): get_screenshot (返回文件名)
  点击: tap(x,y) 或 tap_by_text(text)
  滑动: swipe(x1,y1,x2,y2) / swipe_up() / swipe_down()
  按键: press_back, press_home, press_recent, press_enter
  应用: launch_app(package), stop_app(package)
  输入: input_text(text), clear_input()
  剪贴板: set_clipboard(text)"""


if __name__ == "__main__":
    print("=== 测试 ===")

    status = _get_status()
    print("连接状态:", status)

    if status["connected"]:
        state = get_phone_state()
        print("状态:", state)

        # 截图返回文件名
        filename = get_screenshot()
        print("截图文件名:", filename)

        press_back()
    else:
        print("❌ 手机未连接，请检查网络和 ADB 配置")