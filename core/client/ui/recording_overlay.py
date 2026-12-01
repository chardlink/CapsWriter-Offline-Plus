"""录音时的桌面悬浮反馈：胶囊外形 + 柔和光晕 + 声波动画 + 逐字打字字幕。

渲染方式：每帧用 Pillow 绘制 RGBA 画面，再通过 Win32 UpdateLayeredWindow 提交，
从而得到真正的逐像素半透明、抗锯齿圆角与外发光。Tk 只作为窗口宿主和事件循环。
所有 Tk / GDI 操作都在窗口线程内执行，外部只通过队列投递事件。
"""

import bisect
import ctypes
import logging
import math
import os
import threading
import time
import tkinter as tk
from ctypes import wintypes
from difflib import SequenceMatcher
from itertools import accumulate
from queue import Empty, Queue

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 外观参数
VISIBLE_CHARS = 20          # 字幕区域可容纳的汉字数（始终显示最后这些字）
FONT_PX = 22                # 字幕字号（96 DPI 下像素）
TEXT_COLOR = (246, 248, 255)
BODY_COLOR = (14, 18, 30, 150)   # 玻璃底色，alpha 越小越透明
CHAR_FADE = 0.24            # 单字淡入时长（秒）

THEMES = {
    #            主色 c1           辅色 c2
    'recording': ((56, 189, 248), (139, 92, 246)),
    'processing': ((99, 102, 241), (236, 72, 153)),
    'done': ((52, 211, 153), (34, 211, 238)),
    'error': ((251, 113, 133), (249, 115, 22)),
}

# 悬浮球免按住录音态：底部字幕条右侧「流光声波停止胶囊」配色
STOP_BTN_COLORS = ((251, 113, 133), (236, 72, 153))
STOP_RING_C2 = (139, 92, 246)

GWL_EXSTYLE = -20
GWLP_WNDPROC = -4
WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000
WS_EX_TOOLWINDOW = 0x80
WS_EX_TOPMOST = 0x8
WS_EX_NOACTIVATE = 0x08000000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_CAPTURECHANGED = 0x0215
MA_NOACTIVATE = 3
IDC_HAND = 32649
IDC_ARROW = 32512

_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
)


def _clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def _ease_out(t):
    t = _clamp(t)
    return 1 - (1 - t) ** 3


def _mix(c1, c2, t):
    return tuple(int(round(a + (b - a) * t)) for a, b in zip(c1, c2))


def _hgrad(width, height, c1, c2):
    """水平渐变 RGBA 图（不透明）。"""
    t = np.linspace(0.0, 1.0, max(width, 1), dtype=np.float32)[None, :, None]
    rgb = np.asarray(c1, np.float32) * (1 - t) + np.asarray(c2, np.float32) * t
    arr = np.empty((height, width, 4), np.uint8)
    arr[..., :3] = np.broadcast_to(rgb, (height, width, 3)).astype(np.uint8)
    arr[..., 3] = 255
    return Image.fromarray(arr, 'RGBA')


def _scale_alpha(img, k):
    if k >= 0.999:
        return img
    out = img.copy()
    out.putalpha(ImageChops.multiply(img.getchannel('A'),
                                     Image.new('L', img.size, int(255 * _clamp(k)))))
    return out


def _load_font(px):
    fonts_dir = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')
    for name in ('msyh.ttc', 'msyh.ttf', 'simhei.ttf', 'simsun.ttc', 'segoeui.ttf'):
        try:
            return ImageFont.truetype(os.path.join(fonts_dir, name), px)
        except OSError:
            continue
    return ImageFont.load_default(px)


# ---------------------------------------------------------------- Win32 分层窗口
class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [('biSize', wintypes.DWORD), ('biWidth', wintypes.LONG),
                ('biHeight', wintypes.LONG), ('biPlanes', wintypes.WORD),
                ('biBitCount', wintypes.WORD), ('biCompression', wintypes.DWORD),
                ('biSizeImage', wintypes.DWORD), ('biXPelsPerMeter', wintypes.LONG),
                ('biYPelsPerMeter', wintypes.LONG), ('biClrUsed', wintypes.DWORD),
                ('biClrImportant', wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [('bmiHeader', _BITMAPINFOHEADER), ('bmiColors', wintypes.DWORD * 3)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [('BlendOp', ctypes.c_ubyte), ('BlendFlags', ctypes.c_ubyte),
                ('SourceConstantAlpha', ctypes.c_ubyte), ('AlphaFormat', ctypes.c_ubyte)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', wintypes.RECT),
                ('rcWork', wintypes.RECT), ('dwFlags', wintypes.DWORD)]


# 使用独立的 WinDLL 实例，避免与其他模块（如 tray_panel）冲突 argtypes
user32 = ctypes.WinDLL('user32')
gdi32 = ctypes.WinDLL('gdi32')
user32.GetParent.restype = ctypes.c_void_p
user32.GetParent.argtypes = [ctypes.c_void_p]
user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
if ctypes.sizeof(ctypes.c_void_p) == 8:
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    _set_wndproc_fn = user32.SetWindowLongPtrW
else:
    user32.SetWindowLongW.restype = ctypes.c_void_p
    _set_wndproc_fn = user32.SetWindowLongW
user32.CallWindowProcW.restype = ctypes.c_ssize_t
user32.CallWindowProcW.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.LoadCursorW.restype = ctypes.c_void_p
user32.SetCursor.argtypes = [ctypes.c_void_p]
user32.SetCursor.restype = ctypes.c_void_p
user32.SetCapture.argtypes = [ctypes.c_void_p]
user32.SetCapture.restype = ctypes.c_void_p
user32.ReleaseCapture.argtypes = []
user32.ReleaseCapture.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetDC.restype = ctypes.c_void_p
user32.GetDC.argtypes = [ctypes.c_void_p]
user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.MonitorFromWindow.restype = ctypes.c_void_p
user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, wintypes.DWORD]
user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
user32.UpdateLayeredWindow.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE), ctypes.c_void_p, ctypes.POINTER(wintypes.POINT),
    wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD]
gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
gdi32.CreateDIBSection.restype = ctypes.c_void_p
gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), ctypes.c_uint,
                                   ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                   wintypes.DWORD]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteDC.argtypes = [ctypes.c_void_p]


class _LayeredSurface:
    """把 RGBA 图像提交到分层窗口（逐像素 alpha）。"""

    def __init__(self, hwnd, width, height):
        self.hwnd, self.width, self.height = hwnd, width, height
        self.screen_dc = user32.GetDC(None)
        self.mem_dc = gdi32.CreateCompatibleDC(self.screen_dc)
        bmi = _BITMAPINFO()
        hdr = bmi.bmiHeader
        hdr.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        hdr.biWidth, hdr.biHeight = width, -height      # 负高度 = 自上而下
        hdr.biPlanes, hdr.biBitCount, hdr.biCompression = 1, 32, 0
        self.bits = ctypes.c_void_p()
        self.bitmap = gdi32.CreateDIBSection(self.mem_dc, ctypes.byref(bmi), 0,
                                             ctypes.byref(self.bits), None, 0)
        self.old_bitmap = gdi32.SelectObject(self.mem_dc, self.bitmap)
        self.buffer = np.empty((height, width, 4), np.uint8)

    def present(self, img, x, y, alpha=255, clickable=False):
        arr = np.asarray(img, dtype=np.uint8)
        a = arr[..., 3:4].astype(np.uint16)
        # RGBA -> 预乘 BGRA
        self.buffer[..., :3] = ((arr[..., 2::-1].astype(np.uint16) * a + 127) // 255)
        self.buffer[..., 3] = arr[..., 3]
        ctypes.memmove(self.bits, self.buffer.ctypes.data, self.buffer.nbytes)
        blend = _BLENDFUNCTION(0, 0, int(_clamp(alpha, 0, 255)), 1)
        ok = user32.UpdateLayeredWindow(
            self.hwnd, self.screen_dc, ctypes.byref(wintypes.POINT(int(x), int(y))),
            ctypes.byref(wintypes.SIZE(self.width, self.height)), self.mem_dc,
            ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), 2)
        if not ok:
            # 长时间待机/锁屏/显示器休眠唤醒后，缓存的桌面 DC 或 WS_EX_LAYERED 可能失效，刷新后重试
            if self.screen_dc:
                user32.ReleaseDC(None, self.screen_dc)
            self.screen_dc = user32.GetDC(None)
            ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
            base_ex = (ex & ~WS_EX_TRANSPARENT) | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
            if not clickable:
                base_ex |= WS_EX_TRANSPARENT
            user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, base_ex)
            user32.UpdateLayeredWindow(
                self.hwnd, self.screen_dc, ctypes.byref(wintypes.POINT(int(x), int(y))),
                ctypes.byref(wintypes.SIZE(self.width, self.height)), self.mem_dc,
                ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), 2)

    def close(self):
        gdi32.SelectObject(self.mem_dc, self.old_bitmap)
        gdi32.DeleteObject(self.bitmap)
        gdi32.DeleteDC(self.mem_dc)
        user32.ReleaseDC(None, self.screen_dc)


# ---------------------------------------------------------------- 悬浮窗
class RecordingOverlay:
    def __init__(self):
        self._events = Queue()
        self._level_in = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True, name='RecordingOverlay')
        self._thread.start()

    # ---- 线程安全的外部接口 ----
    def recording(self, started_at, on_stop=None):
        self._events.put(('recording', started_at, on_stop))

    def processing(self, started_at):
        self._events.put(('processing', started_at, ''))

    def text(self, started_at, value, final=False):
        self._events.put(('final' if final else 'text', started_at, value))

    def cancel(self, started_at):
        self._events.put(('cancel', started_at, ''))

    def error(self, started_at, message):
        self._events.put(('error', started_at, message))

    def notify(self, message, theme='done', duration=2.4):
        """在底部胶囊悬浮窗中显示一段简短通知（如开机自启、清除记忆、保留天数等）。"""
        self._events.put(('notify', duration, (theme, message)))

    def level(self, rms):
        """输入当前音量（RMS，float32 音频幅度），驱动声波动画。"""
        db = 20 * math.log10(max(float(rms), 1e-6))
        self._level_in = _clamp((db + 52) / 38)

    def stop(self):
        self._events.put(('stop', None, ''))
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=1)

    # ---- 窗口线程 ----
    def _run(self):
        try:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # Per-Monitor V2
        except Exception:
            pass
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.geometry('1x1+-200+-200')
        self.root.update_idletasks()
        self.root.deiconify()
        self.root.update_idletasks()
        self.child_hwnd = self.root.winfo_id()
        self.hwnd = user32.GetParent(self.child_hwnd)
        style = user32.GetWindowLongW(self.hwnd, -20)
        # 先清除 Tk 预设的 WS_EX_LAYERED（它绑定了 SetLayeredWindowAttributes 模式），
        # 再重新开启，使窗口进入支持 UpdateLayeredWindow 的逐像素 Alpha 模式。
        user32.SetWindowLongW(self.hwnd, -20, style & ~0x80000)
        # 分层 + 点击穿透 + 不抢焦点 + 不出现在任务栏 + 置顶
        user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE,
                              style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
        user32.ShowWindow(self.hwnd, 0)

        # 同时子类化顶层窗口 (self.hwnd) 与 Tk 子客户区窗口 (self.child_hwnd)：
        # Windows 实际鼠标命中会落到 TkChild (child_hwnd)，同时拦截两者才能确保真机点击 100% 生效且绝不抢占原活动窗口焦点
        self._clickable = False
        self._stop_cb = None
        self._stop_hover = False
        self._stop_pressed = False
        self._hover_t = 0.0
        self._rim_phase = 0.0
        self._old_wndproc = None
        self._old_child_wndproc = None
        self._wndproc_ref = _WNDPROC(self._wndproc)
        self._child_wndproc_ref = _WNDPROC(self._child_wndproc)
        try:
            self._old_wndproc = _set_wndproc_fn(
                self.hwnd, GWLP_WNDPROC, ctypes.cast(self._wndproc_ref, ctypes.c_void_p)
            )
            if self.child_hwnd and self.child_hwnd != self.hwnd:
                self._old_child_wndproc = _set_wndproc_fn(
                    self.child_hwnd, GWLP_WNDPROC, ctypes.cast(self._child_wndproc_ref, ctypes.c_void_p)
                )
        except Exception:
            logger.exception('注册 RecordingOverlay 窗口消息钩子失败')

        try:
            dpi = user32.GetDpiForWindow(ctypes.c_void_p(self.hwnd)) or 96
        except Exception:
            dpi = 96
        self.s = dpi / 96
        self._build_assets()
        self.surface = _LayeredSurface(self.hwnd, self.win_w, self.win_h)

        self._reset_session(None)
        self.visible = False
        self.show_at = 0.0
        self.hide_from = None
        self.last_tick = time.monotonic()
        self.root.after(15, self._tick)
        self.root.mainloop()
        if self._old_child_wndproc and self.child_hwnd:
            try:
                _set_wndproc_fn(self.child_hwnd, GWLP_WNDPROC, self._old_child_wndproc)
            except Exception:
                pass
        if self._old_wndproc and self.hwnd:
            try:
                _set_wndproc_fn(self.hwnd, GWLP_WNDPROC, self._old_wndproc)
            except Exception:
                pass
        self.surface.close()
        self.root = None

    def _set_clickable(self, clickable: bool):
        """切换窗口是否接收鼠标点击（仅在悬浮球免按住录音时关闭点击穿透，平时完全穿透）"""
        clickable = bool(clickable)
        if clickable == self._clickable:
            return
        self._clickable = clickable
        if not clickable:
            self._stop_hover = False
            self._stop_pressed = False
            self._hover_t = 0.0
        if not getattr(self, 'hwnd', None):
            return
        ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
        if clickable:
            new_ex = (ex & ~WS_EX_TRANSPARENT) | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        else:
            new_ex = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        if new_ex != ex:
            user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, new_ex)
            user32.SetWindowPos(
                self.hwnd, None, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )

    def _local_cursor_pos(self, hwnd=None, lparam=None):
        """将鼠标事件或当前指针坐标精准换算为顶层窗口局部坐标（对父/子 HWND 完全一致）"""
        if hwnd is not None and lparam is not None:
            pt = wintypes.POINT(
                ctypes.c_short(lparam & 0xFFFF).value,
                ctypes.c_short((lparam >> 16) & 0xFFFF).value,
            )
            if user32.ClientToScreen(hwnd, ctypes.byref(pt)):
                return int(pt.x - self.pos_x), int(pt.y - self.pos_y)
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x - self.pos_x), int(pt.y - self.pos_y)
        return -9999, -9999

    def _hit_stop_btn(self, lx: int, ly: int, extra_pad: float = 4.0) -> bool:
        """判断窗口局部坐标 (lx, ly) 是否落在右侧「流光停止胶囊」点击热区内"""
        if not (self._stop_cb is not None and self.phase == 'recording'):
            return False
        pad = extra_pad * self.s
        x0, y0, x1, y1 = self.pill_rect
        return (x0 - pad) <= lx <= (x1 + pad) and (y0 - pad) <= ly <= (y1 + pad)

    def _trigger_stop_cb(self):
        """点击右侧「流光停止胶囊」后立即结束录音并恢复点击穿透"""
        cb = self._stop_cb
        self._stop_cb = None
        self._stop_hover = False
        self._stop_pressed = False
        self._hover_t = 0.0
        self._set_clickable(False)
        if cb:
            threading.Thread(target=cb, daemon=True).start()

    def _handle_mouse_msg(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            # 关键：点击停止按钮时绝不激活窗口，保持原输入框光标焦点
            return MA_NOACTIVATE

        if msg == WM_SETCURSOR and self._clickable:
            lx, ly = self._local_cursor_pos()
            over = self._hit_stop_btn(lx, ly)
            self._stop_hover = over
            cur_id = IDC_HAND if over else IDC_ARROW
            user32.SetCursor(user32.LoadCursorW(None, ctypes.c_void_p(cur_id)))
            return 1

        if msg == WM_MOUSEMOVE and self._clickable:
            lx, ly = self._local_cursor_pos(hwnd, lparam)
            self._stop_hover = self._hit_stop_btn(lx, ly)
            return 0

        if msg == WM_LBUTTONDOWN and self._clickable:
            lx, ly = self._local_cursor_pos(hwnd, lparam)
            if self._hit_stop_btn(lx, ly):
                self._stop_pressed = True
                self._stop_hover = True
                user32.SetCapture(hwnd)
            return 0

        if msg == WM_LBUTTONUP and self._clickable:
            if self._stop_pressed:
                self._stop_pressed = False
                user32.ReleaseCapture()
                lx, ly = self._local_cursor_pos(hwnd, lparam)
                # 稍微放宽松手判定容差，防止轻微手抖导致点击无效
                if self._hit_stop_btn(lx, ly, extra_pad=12.0):
                    self._trigger_stop_cb()
            else:
                # 兜底：若某些环境下按下消息未命中捕获但松手精准落在停止胶囊内，也立即响应
                lx, ly = self._local_cursor_pos(hwnd, lparam)
                if self._hit_stop_btn(lx, ly):
                    self._trigger_stop_cb()
            return 0

        if msg == WM_CAPTURECHANGED:
            self._stop_pressed = False
        return None

    def _wndproc(self, hwnd, msg, wparam, lparam):
        res = self._handle_mouse_msg(hwnd, msg, wparam, lparam)
        if res is not None:
            return res
        if self._old_wndproc:
            return user32.CallWindowProcW(self._old_wndproc, hwnd, msg, wparam, lparam)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _child_wndproc(self, hwnd, msg, wparam, lparam):
        res = self._handle_mouse_msg(hwnd, msg, wparam, lparam)
        if res is not None:
            return res
        if self._old_child_wndproc:
            return user32.CallWindowProcW(self._old_child_wndproc, hwnd, msg, wparam, lparam)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------------------------------------------------- 资源预渲染
    def _build_assets(self):
        s = self.s
        self.font = _load_font(int(round(FONT_PX * s)))
        self._char_w = {}
        self.m = int(30 * s)                      # 光晕外边距
        self.cap_h = int(62 * s)
        self.orb_box = self.cap_h                 # 左侧圆形图标区
        self.bars_w = int(104 * s)                # 右侧声波 / 流光停止胶囊区
        self.text_w = int(self.font.getlength('国') * VISIBLE_CHARS)
        self.cap_w = self.orb_box + int(4 * s) + self.text_w + int(12 * s) + self.bars_w
        self.win_w = self.cap_w + 2 * self.m
        self.win_h = self.cap_h + 2 * self.m
        self.text_x = self.m + self.orb_box + int(4 * s)
        self.tpad = int(14 * s)
        self.orb_r = 19 * s

        # 右侧「流光声波停止胶囊」同心几何（与外层 62*s 胶囊保持精确 12*s 同心圆角留白）
        self.pill_h = int(round(38 * s))
        self.pill_w = int(round(88 * s))
        self.pill_pad = int(round(10 * s))
        self.pill_margin = (self.cap_h - self.pill_h) // 2
        self.pill_x0 = self.m + self.cap_w - self.pill_margin - self.pill_w
        self.pill_y0 = self.m + self.pill_margin
        self.pill_rect = (
            self.pill_x0,
            self.pill_y0,
            self.pill_x0 + self.pill_w,
            self.pill_y0 + self.pill_h,
        )
        self.stop_cx = (self.pill_rect[0] + self.pill_rect[2]) / 2.0
        self.stop_cy = (self.pill_rect[1] + self.pill_rect[3]) / 2.0

        self.capsule_mask = self._capsule_mask(4)
        self.body = self._make_body()
        self.glows = {k: self._make_glow(*v) for k, v in THEMES.items()}
        self.orbs = {k: self._make_orb(k) for k in THEMES}
        self._build_stop_pill_assets()

        fade_w = int(40 * s)
        w = self.text_w + 2 * self.tpad
        ramp = np.clip((np.arange(w) - self.tpad) / fade_w, 0, 1)
        ramp = (ramp * ramp * (3 - 2 * ramp) * 255).astype(np.uint8)
        self.fade_mask = Image.fromarray(np.broadcast_to(ramp, (self.cap_h, w)).copy(), 'L')
        self.glow_lut = [int(v * 0.5) for v in range(256)]

    def _capsule_mask(self, ss):
        """胶囊形状的抗锯齿蒙版（窗口尺寸）。"""
        big = Image.new('L', (self.win_w * ss, self.win_h * ss), 0)
        m = self.m * ss
        ImageDraw.Draw(big).rounded_rectangle(
            (m, m, m + self.cap_w * ss - 1, m + self.cap_h * ss - 1),
            radius=self.cap_h * ss // 2, fill=255)
        return big.resize((self.win_w, self.win_h), Image.LANCZOS)

    def _make_body(self):
        s, ss = self.s, 4
        size = (self.win_w, self.win_h)
        body = Image.new('RGBA', size, BODY_COLOR[:3] + (0,))
        body.putalpha(ImageChops.multiply(self.capsule_mask,
                                          Image.new('L', size, BODY_COLOR[3])))
        # 顶部玻璃高光
        g = np.zeros((self.win_h, 1), np.float32)
        top, mid = self.m, self.m + self.cap_h * 0.55
        ys = np.arange(self.win_h)
        g[:, 0] = np.clip(1 - (ys - top) / (mid - top), 0, 1) ** 1.6 * 26
        sheen = Image.new('RGBA', size, (255, 255, 255, 0))
        sheen.putalpha(ImageChops.multiply(
            Image.fromarray(np.broadcast_to(g, (self.win_h, self.win_w)).astype(np.uint8), 'L'),
            self.capsule_mask))
        body = Image.alpha_composite(body, sheen)
        # 细描边
        big = Image.new('RGBA', (self.win_w * ss, self.win_h * ss), (0, 0, 0, 0))
        m = self.m * ss
        ImageDraw.Draw(big).rounded_rectangle(
            (m, m, m + self.cap_w * ss - 1, m + self.cap_h * ss - 1),
            radius=self.cap_h * ss // 2, outline=(255, 255, 255, 52),
            width=max(ss, int(1.2 * s * ss)))
        return Image.alpha_composite(body, big.resize(size, Image.LANCZOS))

    def _make_glow(self, c1, c2):
        s = self.s
        size = (self.win_w, self.win_h)
        grad = _hgrad(self.win_w, self.win_h, c1, c2)
        spread = self.capsule_mask.filter(ImageFilter.GaussianBlur(14 * s))
        spread = spread.point(lambda v: min(255, int(v * 1.25)))
        # 内部只保留少量色彩，保证字幕对比度
        inner = self.capsule_mask.point(lambda v: 255 - int(v * 0.78))
        grad.putalpha(ImageChops.multiply(spread, inner))
        return grad

    def _make_orb(self, kind):
        ss = 4
        box = self.orb_box * ss
        r = self.orb_r * ss
        c = box / 2
        c1, c2 = THEMES[kind]
        img = Image.new('RGBA', (box, box), (0, 0, 0, 0))
        # 对角线渐变球体
        yy, xx = np.mgrid[0:box, 0:box].astype(np.float32)
        t = np.clip(((xx - c + r) + (yy - c + r)) / (4 * r), 0, 1)[..., None]
        rgb = np.asarray(c1, np.float32) * (1 - t) + np.asarray(c2, np.float32) * t
        arr = np.zeros((box, box, 4), np.uint8)
        arr[..., :3] = rgb.astype(np.uint8)
        mask = Image.new('L', (box, box), 0)
        ImageDraw.Draw(mask).ellipse((c - r, c - r, c + r, c + r), fill=255)
        arr[..., 3] = np.asarray(mask)
        img = Image.fromarray(arr, 'RGBA')
        # 顶部高光
        hl = Image.new('RGBA', (box, box), (255, 255, 255, 0))
        hm = Image.new('L', (box, box), 0)
        ImageDraw.Draw(hm).ellipse((c - r * 0.72, c - r * 0.92, c + r * 0.72, c - r * 0.05),
                                   fill=46)
        hl.putalpha(ImageChops.multiply(hm.filter(ImageFilter.GaussianBlur(r * 0.12)), mask))
        img = Image.alpha_composite(img, hl)

        d = ImageDraw.Draw(img)
        white = (255, 255, 255, 255)
        lw = max(2, int(r * 0.1))
        if kind == 'done':
            d.line([(c - r * 0.36, c + r * 0.02), (c - r * 0.1, c + r * 0.28),
                    (c + r * 0.38, c - r * 0.26)], fill=white, width=int(r * 0.13), joint='curve')
        elif kind == 'error':
            d.rounded_rectangle((c - r * 0.07, c - r * 0.5, c + r * 0.07, c + r * 0.12),
                                radius=r * 0.07, fill=white)
            d.ellipse((c - r * 0.085, c + r * 0.26, c + r * 0.085, c + r * 0.43), fill=white)
        else:  # 麦克风
            d.rounded_rectangle((c - r * 0.19, c - r * 0.56, c + r * 0.19, c + r * 0.12),
                                radius=r * 0.19, fill=white)
            d.arc((c - r * 0.37, c - r * 0.3, c + r * 0.37, c + r * 0.36),
                  start=0, end=180, fill=white, width=lw)
            d.rounded_rectangle((c - lw / 2, c + r * 0.34, c + lw / 2, c + r * 0.54),
                                radius=lw / 2, fill=white)
            d.rounded_rectangle((c - r * 0.22, c + r * 0.5, c + r * 0.22, c + r * 0.5 + lw),
                                radius=lw / 2, fill=white)
        return img.resize((self.orb_box, self.orb_box), Image.LANCZOS)

    def _build_stop_pill_assets(self):
        """预渲染右侧「流光声波停止胶囊」的同心玻璃底、旋转流光边框蒙版与发光停止图标"""
        s, ss = self.s, 4
        pw, ph, pad = self.pill_w, self.pill_h, self.pill_pad
        bw, bh = pw + pad * 2, ph + pad * 2
        self._pill_box_w, self._pill_box_h = bw, bh

        # 1. 胶囊本体蒙版（带外发光留白）
        big_m = Image.new('L', (bw * ss, bh * ss), 0)
        ImageDraw.Draw(big_m).rounded_rectangle(
            (pad * ss, pad * ss, (pad + pw) * ss - 1, (pad + ph) * ss - 1),
            radius=(ph * ss) // 2,
            fill=255,
        )
        pill_mask = big_m.resize((bw, bh), Image.LANCZOS)

        # 2. 顶部曲面玻璃反光层
        g = np.zeros((bh, 1), np.float32)
        ys = np.arange(bh)
        g[:, 0] = np.clip(1.0 - (ys - pad) / max(1.0, ph * 0.56), 0.0, 1.0) ** 1.6 * 30.0
        sheen_a = ImageChops.multiply(
            Image.fromarray(np.broadcast_to(g, (bh, bw)).astype(np.uint8), 'L'),
            pill_mask,
        )

        # 常态深空流体玻璃底
        glass_idle = Image.new('RGBA', (bw, bh), (20, 26, 46, 0))
        glass_idle.putalpha(ImageChops.multiply(pill_mask, Image.new('L', (bw, bh), 118)))
        sheen_img = Image.new('RGBA', (bw, bh), (255, 255, 255, 0))
        sheen_img.putalpha(sheen_a)
        self._pill_glass_idle = Image.alpha_composite(glass_idle, sheen_img)

        # 悬停态霓虹珊瑚-紫玻璃底（平滑过渡）
        hover_grad = _hgrad(bw, bh, (139, 92, 246), (251, 113, 133))
        hover_grad.putalpha(ImageChops.multiply(pill_mask, Image.new('L', (bw, bh), 68)))
        glass_hover = Image.alpha_composite(self._pill_glass_idle, hover_grad)
        sheen_hi = Image.new('RGBA', (bw, bh), (255, 255, 255, 0))
        sheen_hi.putalpha(sheen_a.point(lambda v: min(255, int(v * 1.35))))
        self._pill_glass_hover = Image.alpha_composite(glass_hover, sheen_hi)

        # 3. 外围柔和霓虹微光（纯彩渐变 + 高斯模糊，零灰边）
        spread = pill_mask.filter(ImageFilter.GaussianBlur(6.5 * s))
        outer_only = pill_mask.point(lambda v: 255 - int(v * 0.82))
        glow_alpha = ImageChops.multiply(spread, outer_only)
        g_idle = _hgrad(bw, bh, (56, 189, 248), (139, 92, 246))
        g_idle.putalpha(glow_alpha.point(lambda v: int(v * 0.75)))
        self._pill_glow_idle = g_idle
        g_hover = _hgrad(bw, bh, (139, 92, 246), (251, 113, 133))
        g_hover.putalpha(glow_alpha.point(lambda v: min(255, int(v * 1.45))))
        self._pill_glow_hover = g_hover

        # 4. 流动能量边框蒙版 + 预计算极角场（支持每帧 <0.2ms 丝滑旋转流光）
        big_b = Image.new('L', (bw * ss, bh * ss), 0)
        ImageDraw.Draw(big_b).rounded_rectangle(
            (pad * ss, pad * ss, (pad + pw) * ss - 1, (pad + ph) * ss - 1),
            radius=(ph * ss) // 2,
            outline=255,
            width=max(ss, int(round(1.45 * s * ss))),
        )
        border_mask = big_b.resize((bw, bh), Image.LANCZOS)
        self._pill_border_a = np.asarray(border_mask, dtype=np.float32) / 255.0
        yy, xx = np.mgrid[0:bh, 0:bw].astype(np.float32)
        cx, cy = bw / 2.0, bh / 2.0
        self._pill_angle = np.arctan2((yy - cy) * (pw / max(1.0, float(ph))), xx - cx)
        self._pill_t_x = np.clip((xx - pad) / max(1.0, float(pw)), 0.0, 1.0)[..., None]

        # 5. 右侧精雕科幻发光停止方块 (⏹)：常态珊瑚流光 / 悬停璀璨珠光白
        def _make_stop_glyph(core_c1, core_c2, bloom_col, bloom_boost):
            gsz = int(round(32 * s))
            G = gsz * ss
            gc = G / 2.0
            half = 5.6 * s * ss
            rad = 2.9 * s * ss
            g_mask = Image.new('L', (G, G), 0)
            ImageDraw.Draw(g_mask).rounded_rectangle(
                (gc - half, gc - half, gc + half, gc + half),
                radius=int(round(rad)),
                fill=255,
            )
            gy, gx = np.mgrid[0:G, 0:G].astype(np.float32)
            gt = np.clip(((gx - gc + half) + (gy - gc + half)) / max(1.0, 4.0 * half), 0.0, 1.0)[..., None]
            rgb = np.asarray(core_c1, np.float32) * (1.0 - gt) + np.asarray(core_c2, np.float32) * gt
            arr = np.zeros((G, G, 4), np.uint8)
            arr[..., :3] = rgb.astype(np.uint8)
            arr[..., 3] = np.asarray(g_mask)
            sq = Image.fromarray(arr, 'RGBA')
            # 顶部微小高光提升晶体质感
            hl_m = Image.new('L', (G, G), 0)
            ImageDraw.Draw(hl_m).rounded_rectangle(
                (gc - half * 0.85, gc - half * 0.88, gc + half * 0.85, gc - half * 0.1),
                radius=int(round(rad * 0.7)),
                fill=72,
            )
            hl = Image.new('RGBA', (G, G), (255, 255, 255, 0))
            hl.putalpha(ImageChops.multiply(hl_m.filter(ImageFilter.GaussianBlur(half * 0.15)), g_mask))
            sq = Image.alpha_composite(sq, hl).resize((gsz, gsz), Image.LANCZOS)

            # 柔和霓虹光晕
            bloom_a = sq.getchannel('A').filter(ImageFilter.GaussianBlur(4.2 * s))
            bloom_a = bloom_a.point(lambda v: min(255, int(v * bloom_boost)))
            bloom = Image.new('RGBA', (gsz, gsz), bloom_col + (0,))
            bloom.putalpha(bloom_a)
            return Image.alpha_composite(bloom, sq)

        self._stop_glyph_idle = _make_stop_glyph((255, 130, 154), (244, 63, 94), (251, 113, 133), 1.15)
        self._stop_glyph_hover = _make_stop_glyph((255, 255, 255), (255, 224, 232), (251, 113, 133), 1.65)

    # ---------------------------------------------------- 状态
    def _reset_session(self, session):
        self.session = session
        self.phase = 'idle'
        self._stop_cb = None
        self._stop_hover = False
        self._stop_pressed = False
        self._set_clickable(False)
        self.target = ''          # 目标字幕（已对齐合并的全部文本）
        self.cum = [0.0]          # 每个字的累计 x 坐标
        self.n = 0                # 已"打"出来的字数
        self.born = []            # 每个字出现的时刻
        self.type_acc = 1.0
        self.offset = 0.0         # 水平滚动偏移（像素）
        self.placeholder = ''
        self.placeholder_color = TEXT_COLOR
        self.hide_at = 0.0
        self.theme = self.prev_theme = 'recording'
        self.theme_at = 0.0
        self.lvl = 0.0
        self.bars = [0.0] * 5
        self.text_cache = None
        self.text_key = None

    def _set_theme(self, name, now):
        if name != self.theme:
            self.prev_theme, self.theme, self.theme_at = self.theme, name, now

    def _width(self, ch):
        w = self._char_w.get(ch)
        if w is None:
            w = self._char_w[ch] = self.font.getlength(ch)
        return w

    def _set_target(self, new):
        p = len(os.path.commonprefix([self.target, new]))
        if self.n > p:            # 修正：回退到公共前缀，再重新"打"出来
            self.n = p
            del self.born[p:]
        self.target = new
        self.cum = list(accumulate((self._width(c) for c in new), initial=0.0))

    def _merge(self, value):
        """把新的识别假设与已有字幕对齐合并，避免整段替换造成的跳动。

        实时预览识别的是最近 8 秒的滑动窗口，新结果不一定以旧结果开头，
        这里在旧字幕尾部寻找与新结果最长的重合片段，从重合处接上。
        """
        old = self.target
        if not old or value.startswith(old):
            return value
        if old.startswith(value) or value in old[-len(value) - 4:]:
            return old
        tail_len = min(len(old), 48)
        tail = old[-tail_len:]
        m = SequenceMatcher(None, tail, value, autojunk=False).find_longest_match(
            0, len(tail), 0, len(value))
        if m.size >= 2 or (m.size == 1 and len(value) <= 2):
            return old[:len(old) - tail_len + m.a] + value[m.b:]
        return old + value

    def _show(self, now):
        self.show_at = now
        self.hide_from = None
        work = wintypes.RECT(0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
        try:
            mon = user32.MonitorFromWindow(user32.GetForegroundWindow(), 2)
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
                work = info.rcWork
        except Exception:
            pass
        self.pos_x = work.left + (work.right - work.left - self.win_w) // 2
        self.pos_y = work.bottom - self.win_h - int(56 * self.s)
        self.visible = True
        self._present(now)
        user32.ShowWindow(self.hwnd, 4)               # SW_SHOWNOACTIVATE（即使之前 visible=True 也强制确保显示）
        user32.SetWindowPos(self.hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x53)  # 置顶

    def _begin_hide(self, now):
        if self.visible and self.hide_from is None:
            self.hide_from = now

    # ---------------------------------------------------- 主循环
    def _tick(self):
        now = time.monotonic()
        dt = min(0.05, now - self.last_tick)
        self.last_tick = now
        try:
            if not self._handle_events(now):
                return
            if self.visible:
                self._update(now, dt)
                self._present(now)
        except Exception:
            logger.exception('录音悬浮窗刷新失败')
        self.root.after(12 if self.visible else 30, self._tick)

    def _handle_events(self, now):
        try:
            while True:
                kind, started_at, value = self._events.get_nowait()
                if kind == 'stop':
                    user32.ShowWindow(self.hwnd, 0)
                    self.root.destroy()
                    return False
                if kind == 'recording':
                    self._reset_session(started_at)
                    self.phase = 'recording'
                    self._stop_cb = value if callable(value) else None
                    self._set_clickable(self._stop_cb is not None)
                    self.placeholder = '正在聆听…'
                    self.theme_at = now
                    self._level_in = 0.0
                    self._show(now)
                    continue
                if kind == 'notify':
                    # 录音或识别进行中时不打断，仅在空闲或已完成状态下展示系统通知
                    if self.phase in ('recording', 'processing'):
                        continue
                    theme, msg = value
                    theme = theme if theme in THEMES else 'done'
                    self._reset_session(f'notify-{now}')
                    self.phase = 'done'
                    self.theme = self.prev_theme = theme
                    self.theme_at = now
                    self._set_target(msg)
                    self.n = len(msg)
                    self.born = [now - 0.08] * self.n
                    self.offset = 0.0
                    self.hide_at = now + max(1.2, float(started_at or 2.4))
                    self._show(now)
                    continue
                if started_at != self.session:
                    continue
                if kind == 'cancel':
                    self.phase = 'idle'
                    self._stop_cb = None
                    self._set_clickable(False)
                    self._begin_hide(now)
                elif kind == 'processing':
                    self.phase = 'processing'
                    self._stop_cb = None
                    self._set_clickable(False)
                    self._level_in = 0.0
                    self._set_theme('processing', now)
                    self.placeholder = '正在识别…'
                    self.hide_at = now + 15.0  # 兜底超时，防止服务端断连或丢任务时悬浮窗永久卡死在桌面上
                elif kind == 'error':
                    self.phase = 'done'
                    self._stop_cb = None
                    self._set_clickable(False)
                    self._set_theme('error', now)
                    self._set_target('')
                    self.placeholder = value
                    self.placeholder_color = (255, 205, 210)
                    self.hide_at = now + 3
                elif kind == 'text':
                    if self.phase in ('done', 'idle') or not value:
                        continue
                    if self.phase == 'processing':
                        self.hide_at = now + 15.0
                    self._set_target(self._merge(value))
                elif kind == 'final':
                    self.phase = 'done'
                    self._stop_cb = None
                    self._set_clickable(False)
                    self._set_theme('done', now)
                    if value:
                        self.hide_at = 0.0
                        self._set_target(value)
                        # 最终结果与已显示差异较大时，直接补齐到只剩最后几个字待打出
                        jump = len(value) - 8
                        if self.n < jump:
                            self.born.extend([now - 1] * (jump - self.n))
                            self.n = jump
                    else:
                        self._set_target('')
                        self.placeholder = '未识别到语音'
                        self.hide_at = now + 1.8
        except Empty:
            pass
        return True

    def _update(self, now, dt):
        # 音量平滑：快起慢落
        target_lvl = self._level_in if self.phase == 'recording' else 0.0
        k = 22 if target_lvl > self.lvl else 5
        self.lvl += (target_lvl - self.lvl) * min(1.0, dt * k)

        # 逐字打出：按待打字数自适应速度，让字幕在两次识别结果之间连续流动
        pending = len(self.target) - self.n
        if pending > 0:
            if self.phase == 'done':
                rate = max(36.0, pending / 0.35)
            else:
                rate = _clamp(pending / 0.55, 10.0, 50.0)
            self.type_acc += rate * dt
            while self.type_acc >= 1 and self.n < len(self.target):
                self.born.append(now)
                self.n += 1
                self.type_acc -= 1
        else:
            self.type_acc = 1.0

        # 水平平滑滚动：最新的字始终贴在右侧
        goal = max(0.0, self.cum[self.n] - self.text_w)
        self.offset += (goal - self.offset) * (1 - math.exp(-dt * 13))
        if abs(goal - self.offset) < 0.3:
            self.offset = goal

        if self.phase == 'done' and not self.hide_at and self.n >= len(self.target):
            self.hide_at = now + 2.2
        if self.hide_at and now >= self.hide_at:
            self._begin_hide(now)
        if self.hide_from is not None and now - self.hide_from > 0.32:
            self.visible = False
            self.hide_from = None
            self.phase = 'idle'
            self.session = None
            self._stop_cb = None
            self._set_clickable(False)
            user32.ShowWindow(self.hwnd, 0)
        elif self._clickable and self.visible and self.phase == 'recording':
            # 实时校验鼠标悬停状态并丝滑插值 hover_t；外圈流光保持恒定优雅匀速旋转，不随音量突变闪烁
            lx, ly = self._local_cursor_pos()
            self._stop_hover = self._hit_stop_btn(lx, ly)
            target_h = 1.0 if self._stop_hover else 0.0
            self._hover_t += (target_h - self._hover_t) * (1.0 - math.exp(-dt * 16.0))
            if abs(target_h - self._hover_t) < 0.01:
                self._hover_t = target_h
            self._rim_phase = (self._rim_phase + dt * 1.9) % (2.0 * math.pi)

    # ---------------------------------------------------- 绘制
    def _theme_colors(self, now):
        t = _ease_out((now - self.theme_at) / 0.35)
        a1, a2 = THEMES[self.prev_theme]
        b1, b2 = THEMES[self.theme]
        return t, _mix(a1, b1, t), _mix(a2, b2, t)

    def _present(self, now):
        if self.hide_from is not None:
            p = 1 - _ease_out((now - self.hide_from) / 0.3)
        else:
            p = _ease_out((now - self.show_at) / 0.24)
        frame = self._render(now)
        self.surface.present(
            frame, self.pos_x, self.pos_y + (1 - p) * 14 * self.s, 255 * p,
            clickable=self._clickable,
        )

    def _render(self, now):
        s = self.s
        t, c1, c2 = self._theme_colors(now)
        if self.phase == 'recording':
            glow_k = 0.5 + 0.5 * self.lvl
        elif self.phase == 'processing':
            glow_k = 0.62 + 0.22 * math.sin(now * 3.2)
        else:
            glow_k = 0.75

        frame = Image.new('RGBA', (self.win_w, self.win_h), (0, 0, 0, 0))
        if t < 1:
            frame.alpha_composite(_scale_alpha(self.glows[self.prev_theme], glow_k * (1 - t)))
        frame.alpha_composite(_scale_alpha(self.glows[self.theme], glow_k * t))
        frame.alpha_composite(self.body)
        frame.alpha_composite(self._render_orb(now, t, c1, c2), (self.m, self.m))
        if self.phase == 'recording' and self._stop_cb is not None:
            frame.alpha_composite(
                self._render_stop_pill(now, c1, c2),
                (self.pill_x0 - self.pill_pad, self.pill_y0 - self.pill_pad),
            )
        else:
            frame.alpha_composite(self._render_bars(now, c1, c2),
                                  (self.m + self.cap_w - self.bars_w, self.m))
        frame.alpha_composite(self._render_text(now, c1),
                              (self.text_x - self.tpad, self.m))
        return frame

    def _render_stop_pill(self, now, c1, c2):
        """绘制悬浮球免按住模式下右侧「科幻流光声波停止胶囊」：
        保留实时语音律动声波 + 旋转流光同心毛玻璃边框 + 精雕发光停止键 (⏹)
        """
        s, ss = self.s, 3
        pw, ph, pad = self.pill_w, self.pill_h, self.pill_pad
        bw, bh = self._pill_box_w, self._pill_box_h
        ht = _clamp(getattr(self, '_hover_t', 1.0 if self._stop_hover else 0.0))
        breath = 0.5 + 0.5 * math.sin(now * 2.4)

        out = Image.new('RGBA', (bw, bh), (0, 0, 0, 0))

        # 1. 外围柔和霓虹流光（恒定轻呼吸，不随音量剧烈闪烁；悬停平滑过渡为紫粉珊瑚柔光）
        g_idle_k = (0.54 + 0.14 * breath) * (1.0 - ht * 0.7)
        if g_idle_k > 0.01:
            out.alpha_composite(_scale_alpha(self._pill_glow_idle, g_idle_k))
        if ht > 0.01:
            out.alpha_composite(_scale_alpha(self._pill_glow_hover, ht * 0.92))

        # 2. 同心流体毛玻璃本体（随 hover_t 丝滑混合）
        if ht <= 0.01:
            glass = self._pill_glass_idle
        elif ht >= 0.99:
            glass = self._pill_glass_hover
        else:
            glass = Image.blend(self._pill_glass_idle, self._pill_glass_hover, ht)
        out.alpha_composite(glass)

        # 3. 流动科幻能量光带边框（无论讲话与否均保持恒定匀速丝滑环绕，彻底消除相位跳变闪烁）
        phase = self._pill_angle - getattr(self, '_rim_phase', (now * 1.9) % (2.0 * math.pi))
        beam1 = np.power(0.5 + 0.5 * np.cos(phase), 3.2)
        beam2 = np.power(0.5 + 0.5 * np.cos(phase + math.pi), 4.0) * 0.65
        base_rim = 0.30 + 0.28 * ht
        rim_intensity = np.clip(base_rim + (0.68 + 0.22 * ht) * (beam1 + beam2), 0.0, 1.0)

        col_l = _mix(c1, (167, 139, 250), ht * 0.55)
        col_r = _mix(c2, (251, 113, 133), 0.45 + 0.55 * ht)
        t_x = self._pill_t_x
        rgb = np.asarray(col_l, np.float32) * (1.0 - t_x) + np.asarray(col_r, np.float32) * t_x
        # 光束波峰处叠加丝滑亮白高光，增强科幻流动质感
        peak = np.clip((beam1 - 0.55) / 0.45, 0.0, 1.0)[..., None] * (0.45 + 0.35 * ht)
        rgb = rgb * (1.0 - peak) + 255.0 * peak
        rim_arr = np.empty((bh, bw, 4), np.uint8)
        rim_arr[..., :3] = np.clip(rgb, 0, 255).astype(np.uint8)
        rim_arr[..., 3] = np.clip(self._pill_border_a * rim_intensity * 255.0, 0, 255).astype(np.uint8)
        out.alpha_composite(Image.fromarray(rim_arr, 'RGBA'))

        # 4. 胶囊内部左半区：4 柱实时声波律动条（保留随语音音调/音量起伏的科技律动）
        n_bars = 4
        weights = (0.65, 1.0, 0.88, 0.6)
        for i in range(n_bars):
            jitter = 0.62 + 0.38 * math.sin(now * (7.2 + i * 1.4) + i * 1.65)
            v = _clamp(
                self.lvl * weights[i] * jitter * 1.35
                + 0.09 * (0.5 + 0.5 * math.sin(now * 3.4 + i * 1.1))
            )
            self.bars[i] += (v - self.bars[i]) * 0.36

        bar_layer = Image.new('RGBA', (bw * ss, bh * ss), (0, 0, 0, 0))
        bd = ImageDraw.Draw(bar_layer)
        bar_w = 3.2 * s
        bar_gap = 3.6 * s
        min_h, max_h = 4.2 * s, 20.5 * s
        bx0 = pad + 14.5 * s
        cy = bh / 2.0
        bc1 = _mix(c1, (251, 113, 133), ht * 0.65)
        bc2 = _mix(c2, (236, 72, 153), ht * 0.75)
        for i in range(n_bars):
            bh_i = min_h + (max_h - min_h) * self.bars[i]
            x = bx0 + i * (bar_w + bar_gap)
            col = _mix(bc1, bc2, i / max(1, n_bars - 1)) + (245,)
            bd.rounded_rectangle(
                (x * ss, (cy - bh_i / 2.0) * ss, (x + bar_w) * ss, (cy + bh_i / 2.0) * ss),
                radius=bar_w * ss / 2.0,
                fill=col,
            )

        # 中间极细毛玻璃光分隔线
        div_x = pad + 47.0 * s
        div_h = 15.0 * s
        bd.rounded_rectangle(
            (div_x * ss, (cy - div_h / 2.0) * ss, (div_x + 1.0 * s) * ss, (cy + div_h / 2.0) * ss),
            radius=0.5 * s * ss,
            fill=(255, 255, 255, int(36 + 34 * ht)),
        )
        bars_small = bar_layer.resize((bw, bh), Image.LANCZOS)
        # 给律动声波加一层柔和微光
        bg_a = bars_small.getchannel('A').filter(ImageFilter.GaussianBlur(2.6 * s)).point(lambda v: int(v * 0.52))
        bars_glow = Image.new('RGBA', (bw, bh), _mix(bc1, bc2, 0.5) + (0,))
        bars_glow.putalpha(bg_a)
        out.alpha_composite(bars_glow)
        out.alpha_composite(bars_small)

        # 5. 胶囊内部右半区：精雕发光科幻停止图标 (⏹) + 呼吸脉冲微缩放
        glyph = self._stop_glyph_idle if ht <= 0.01 else (
            self._stop_glyph_hover if ht >= 0.99 else Image.blend(self._stop_glyph_idle, self._stop_glyph_hover, ht)
        )
        scale_k = 0.86 if self._stop_pressed else (1.0 + 0.11 * ht + 0.04 * breath * (1.0 - ht))
        gw, gh = glyph.size
        if abs(scale_k - 1.0) > 0.008:
            ngw = max(4, int(round(gw * scale_k)))
            ngh = max(4, int(round(gh * scale_k)))
            glyph = glyph.resize((ngw, ngh), Image.BICUBIC)
            gw, gh = ngw, ngh
        gx = int(round(pad + pw - 21.0 * s - gw / 2.0))
        gy = int(round(cy - gh / 2.0))
        out.alpha_composite(glyph, (gx, gy))
        return out

    def _render_orb(self, now, t, c1, c2):
        ss, s = 3, self.s
        box = self.orb_box
        c, r = box * ss / 2, self.orb_r * ss
        halo = Image.new('RGBA', (box * ss, box * ss), (0, 0, 0, 0))
        d = ImageDraw.Draw(halo)
        if self.phase == 'recording':
            rr = r + (2 + 8 * self.lvl) * s * ss
            d.ellipse((c - rr, c - rr, c + rr, c + rr), fill=c1 + (int(45 + 110 * self.lvl),))
            # 周期性扩散波纹
            ph = (now % 1.6) / 1.6
            rr = r + ph * 11 * s * ss
            d.ellipse((c - rr, c - rr, c + rr, c + rr), outline=c2 + (int(170 * (1 - ph)),),
                      width=max(1, int(1.6 * s * ss)))
        elif self.phase == 'processing':
            rr = r + 3.5 * s * ss
            start = (now * 300) % 360
            d.arc((c - rr, c - rr, c + rr, c + rr), start, start + 110,
                  fill=c2 + (235,), width=max(2, int(2.4 * s * ss)))
            d.arc((c - rr, c - rr, c + rr, c + rr), start + 180, start + 230,
                  fill=c1 + (160,), width=max(2, int(2.4 * s * ss)))
        else:
            rr = r + 4 * s * ss
            d.ellipse((c - rr, c - rr, c + rr, c + rr), fill=c1 + (60,))
        halo = halo.resize((box, box), Image.LANCZOS)
        orb = self.orbs[self.theme]
        if t < 1:
            orb = Image.blend(self.orbs[self.prev_theme], orb, t)
        if self.phase == 'recording':     # 随音量轻微"呼吸"
            k = 1 + 0.06 * self.lvl
            size = int(box * k) | 1
            big = orb.resize((size, size), Image.BICUBIC)
            off = (box - size) // 2
            orb = Image.new('RGBA', (box, box), (0, 0, 0, 0))
            orb.alpha_composite(big.crop((-off, -off, -off + box, -off + box)) if off < 0 else big,
                                (max(off, 0), max(off, 0)))
        halo.alpha_composite(orb)
        return halo

    def _render_bars(self, now, c1, c2):
        ss, s = 3, self.s
        n = len(self.bars)
        bw, gap = 4 * s, 5 * s
        min_h, max_h = 4 * s, 28 * s
        weights = (0.55, 0.85, 1.0, 0.85, 0.55)
        for i in range(n):
            if self.phase == 'recording':
                jitter = 0.62 + 0.38 * math.sin(now * (7.0 + i * 1.3) + i * 1.7)
                v = _clamp(self.lvl * weights[i] * jitter * 1.3
                           + 0.07 * (0.5 + 0.5 * math.sin(now * 3 + i)))
            elif self.phase == 'processing':
                v = 0.12 + 0.38 * (0.5 + 0.5 * math.sin(now * 7 - i * 0.9))
            else:
                v = 0.0
            self.bars[i] += (v - self.bars[i]) * 0.35
        img = Image.new('RGBA', (self.bars_w * ss, self.cap_h * ss), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        total = n * bw + (n - 1) * gap
        x0 = self.bars_w - 24 * s - total
        cy = self.cap_h / 2
        for i, v in enumerate(self.bars):
            h = min_h + (max_h - min_h) * v
            x = x0 + i * (bw + gap)
            col = _mix(c1, c2, i / (n - 1)) + (240,)
            d.rounded_rectangle(((x) * ss, (cy - h / 2) * ss, (x + bw) * ss, (cy + h / 2) * ss),
                                radius=bw * ss / 2, fill=col)
        return img.resize((self.bars_w, self.cap_h), Image.LANCZOS)

    def _render_text(self, now, accent):
        s = self.s
        young = self.n > 0 and now - self.born[self.n - 1] < CHAR_FADE
        moving = abs(max(0.0, self.cum[self.n] - self.text_w) - self.offset) > 0.01
        key = (self.target, self.n, round(self.offset, 1), accent, self.placeholder)
        if self.n and not young and not moving and key == self.text_key:
            return self.text_cache

        w, h = self.text_w + 2 * self.tpad, self.cap_h
        layer = Image.new('RGBA', (w, h), TEXT_COLOR + (0,))
        d = ImageDraw.Draw(layer)
        cy = h / 2
        pad = self.tpad
        if self.n == 0:
            if self.placeholder:
                a = int(150 + 70 * math.sin(now * 3.4))
                d.text((pad, cy), self.placeholder, font=self.font,
                       fill=self.placeholder_color + (a,), anchor='lm')
        else:
            cum, off = self.cum, self.offset
            start = max(0, bisect.bisect_right(cum, off - pad) - 1)
            k = self.n
            while k > start and now - self.born[k - 1] < CHAR_FADE:
                k -= 1
            if start < k:
                d.text((pad + cum[start] - off, cy), self.target[start:k], font=self.font,
                       fill=TEXT_COLOR + (255,), anchor='lm')
            for i in range(k, self.n):
                p = _ease_out((now - self.born[i]) / CHAR_FADE)
                d.text((pad + cum[i] - off, cy + (1 - p) * 7 * s), self.target[i],
                       font=self.font, fill=TEXT_COLOR + (int(255 * p),), anchor='lm')
            if off > 0.5:
                layer.putalpha(ImageChops.multiply(layer.getchannel('A'), self.fade_mask))

        # 文字柔光
        glow_a = layer.getchannel('A').filter(ImageFilter.GaussianBlur(7 * s)).point(self.glow_lut)
        glow = Image.new('RGBA', (w, h), _mix(accent, (255, 255, 255), 0.35) + (0,))
        glow.putalpha(glow_a)
        glow.alpha_composite(layer)
        self.text_cache, self.text_key = glow, key
        return glow
