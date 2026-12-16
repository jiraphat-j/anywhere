"""Cross-platform opt-in desktop vision & GUI control (Windows Win32 ctypes + Linux/Kali X11/Wayland)."""

from __future__ import annotations

import base64
import ctypes
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .media import sniff_image_dimensions

_DPI_INITIALIZED = False
_DPI_LOCK = threading.Lock()


def encode_rgb_png(width: int, height: int, bgr_bytes: bytes, stride: int) -> bytes:
    """Encode top-down 24-bit BGR pixel buffer into a PNG byte stream using stdlib zlib."""
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive.")
    row_bytes = width * 3
    if stride < row_bytes or len(bgr_bytes) < stride * height:
        raise ValueError("BGR buffer is smaller than expected for the given dimensions and stride.")

    rows: list[bytes] = []
    for y in range(height):
        row = bgr_bytes[y * stride : y * stride + row_bytes]
        rgb = bytearray(row_bytes)
        rgb[0::3] = row[2::3]
        rgb[1::3] = row[1::3]
        rgb[2::3] = row[0::3]
        rows.append(b"\x00" + bytes(rgb))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


@dataclass(frozen=True)
class CaptureTransform:
    """Coordinate mapping between a captured screenshot image and host screen coordinates."""

    origin_x: int
    origin_y: int
    src_width: int
    src_height: int
    img_width: int
    img_height: int
    screen_width: int
    screen_height: int

    def map_point(self, x: float, y: float, coord_space: str = "image") -> tuple[int, int]:
        space = (coord_space or "image").strip().lower()
        if space == "screen":
            return int(round(x)), int(round(y))
        if space != "image":
            raise ValueError(f"Unsupported coord_space {coord_space!r}. Expected 'image' or 'screen'.")
        sx = self.origin_x + (float(x) / max(1, self.img_width)) * self.src_width
        sy = self.origin_y + (float(y) / max(1, self.img_height)) * self.src_height
        return int(round(sx)), int(round(sy))


# ---------------------------------------------------------------------------
# Windows native Win32 ctypes backend
# ---------------------------------------------------------------------------

if os.name == "nt":
    import ctypes.wintypes as _wt

    _ULONG_PTR = ctypes.c_size_t

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", _wt.DWORD),
            ("biWidth", _wt.LONG),
            ("biHeight", _wt.LONG),
            ("biPlanes", _wt.WORD),
            ("biBitCount", _wt.WORD),
            ("biCompression", _wt.DWORD),
            ("biSizeImage", _wt.DWORD),
            ("biXPelsPerMeter", _wt.LONG),
            ("biYPelsPerMeter", _wt.LONG),
            ("biClrUsed", _wt.DWORD),
            ("biClrImportant", _wt.DWORD),
        ]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", _wt.LONG),
            ("dy", _wt.LONG),
            ("mouseData", _wt.DWORD),
            ("dwFlags", _wt.DWORD),
            ("time", _wt.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", _wt.WORD),
            ("wScan", _wt.WORD),
            ("dwFlags", _wt.DWORD),
            ("time", _wt.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", _wt.DWORD),
            ("wParamL", _wt.WORD),
            ("wParamH", _wt.WORD),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", _wt.DWORD), ("union", _INPUTUNION)]

    _ENUM_WINDOWS_PROC = ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)

    _WIN_VK_MAP: dict[str, int] = {
        "ctrl": 0x11,
        "control": 0x11,
        "alt": 0x12,
        "menu": 0x12,
        "shift": 0x10,
        "win": 0x5B,
        "super": 0x5B,
        "meta": 0x5B,
        "enter": 0x0D,
        "return": 0x0D,
        "tab": 0x09,
        "esc": 0x1B,
        "escape": 0x1B,
        "space": 0x20,
        "backspace": 0x08,
        "bs": 0x08,
        "del": 0x2E,
        "delete": 0x2E,
        "insert": 0x2D,
        "home": 0x24,
        "end": 0x23,
        "pageup": 0x21,
        "pgup": 0x21,
        "pagedown": 0x22,
        "pgdn": 0x22,
        "left": 0x25,
        "up": 0x26,
        "right": 0x27,
        "down": 0x28,
        "capslock": 0x14,
        "printscreen": 0x2C,
        "prtsc": 0x2C,
        **{f"f{i}": 0x6F + i for i in range(1, 13)},
        **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
        **{chr(c): c for c in range(ord("0"), ord("9") + 1)},
    }


def _win_libs() -> tuple[Any, Any]:
    global _DPI_INITIALIZED
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]

    with _DPI_LOCK:
        if not _DPI_INITIALIZED:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
            except Exception:
                try:
                    user32.SetProcessDPIAware()
                except Exception:
                    pass
            _DPI_INITIALIZED = True

    import ctypes.wintypes as wt

    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetDC.argtypes = [wt.HWND]
    user32.GetDC.restype = wt.HDC
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.EnumWindows.argtypes = [_ENUM_WINDOWS_PROC, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wt.HWND
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wt.BOOL
    user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wt.UINT

    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteObject.restype = wt.BOOL
    gdi32.DeleteDC.argtypes = [wt.HDC]
    gdi32.DeleteDC.restype = wt.BOOL
    gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
    gdi32.SetStretchBltMode.restype = ctypes.c_int
    gdi32.StretchBlt.argtypes = [
        wt.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wt.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wt.DWORD,
    ]
    gdi32.StretchBlt.restype = wt.BOOL
    gdi32.GetDIBits.argtypes = [
        wt.HDC,
        wt.HBITMAP,
        wt.UINT,
        wt.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFOHEADER),
        wt.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    return user32, gdi32


def _win_list_windows() -> list[dict[str, Any]]:
    import ctypes.wintypes as wt

    user32, _ = _win_libs()
    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    windows: list[dict[str, Any]] = []

    def _cb(hwnd: Any, _lparam: Any) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        rect = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w <= 0 or h <= 0:
            return True
        windows.append(
            {
                "id": int(hwnd),
                "title": title,
                "x": int(rect.left),
                "y": int(rect.top),
                "width": w,
                "height": h,
                "active": int(hwnd) == fg_hwnd,
            }
        )
        return True

    user32.EnumWindows(_ENUM_WINDOWS_PROC(_cb), 0)
    return windows


def _win_focus_window(target: str) -> dict[str, Any]:
    needle = target.strip().lower()
    windows = _win_list_windows()
    match = next((w for w in windows if needle in w["title"].lower()), None)
    if match is None:
        raise ValueError(f"No visible window matching {target!r}.")
    user32, _ = _win_libs()
    hwnd = match["id"]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.15)
    # Refresh coordinates in case window was restored from minimized.
    refreshed = next((w for w in _win_list_windows() if w["id"] == hwnd), match)
    return refreshed


def _win_capture_png(
    region: dict[str, int] | None = None,
    max_width: int = 1280,
) -> tuple[bytes, CaptureTransform]:
    user32, gdi32 = _win_libs()
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
    if vw <= 0 or vh <= 0:
        vx, vy = 0, 0
        vw = int(user32.GetSystemMetrics(0))
        vh = int(user32.GetSystemMetrics(1))
    if vw <= 0 or vh <= 0:
        raise RuntimeError(
            "Screen capture unavailable (0x0 desktop). On Windows, run Anywhere inside an interactive desktop/RDP session, not Session 0."
        )

    if region is not None:
        origin_x = int(region["x"])
        origin_y = int(region["y"])
        src_w = max(1, int(region["width"]))
        src_h = max(1, int(region["height"]))
    else:
        origin_x, origin_y, src_w, src_h = vx, vy, vw, vh

    cap_w = max(64, int(max_width))
    if src_w > cap_w:
        out_w = cap_w
        out_h = max(1, int(round(src_h * (cap_w / src_w))))
    else:
        out_w, out_h = src_w, src_h

    hdc_screen = user32.GetDC(0)
    if not hdc_screen:
        raise RuntimeError("GetDC(0) failed. Desktop session may be locked or non-interactive.")
    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, out_w, out_h)
        if not hdc_mem or not hbmp:
            raise RuntimeError("Failed to allocate GDI bitmap for screen capture.")
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        gdi32.SetStretchBltMode(hdc_mem, 4)  # HALFTONE
        ok = gdi32.StretchBlt(
            hdc_mem,
            0,
            0,
            out_w,
            out_h,
            hdc_screen,
            origin_x,
            origin_y,
            src_w,
            src_h,
            0x00CC0020,  # SRCCOPY
        )
        if not ok:
            raise RuntimeError("StretchBlt failed. Desktop may be locked or running in Session 0.")

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = out_w
        bmi.biHeight = -out_h
        bmi.biPlanes = 1
        bmi.biBitCount = 24
        bmi.biCompression = 0  # BI_RGB

        stride = ((out_w * 3 + 3) // 4) * 4
        buf = ctypes.create_string_buffer(stride * out_h)
        lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, out_h, buf, ctypes.byref(bmi), 0)
        if lines <= 0:
            raise RuntimeError("GetDIBits failed during screen capture.")
        png_bytes = encode_rgb_png(out_w, out_h, buf.raw, stride)
    finally:
        if hdc_mem and old_obj:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(0, hdc_screen)

    transform = CaptureTransform(
        origin_x=origin_x,
        origin_y=origin_y,
        src_width=src_w,
        src_height=src_h,
        img_width=out_w,
        img_height=out_h,
        screen_width=vw,
        screen_height=vh,
    )
    return png_bytes, transform


def _win_send_inputs(inputs: list[Any]) -> None:
    if not inputs:
        return
    user32, _ = _win_libs()
    arr = (_INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    if sent != len(inputs):
        raise RuntimeError(
            f"SendInput delivered {sent}/{len(inputs)} event(s). Target window may require elevation (UIPI) or desktop is locked."
        )


def _win_mouse_event(flags: int, data: int = 0) -> Any:
    inp = _INPUT()
    inp.type = 0  # INPUT_MOUSE
    inp.union.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _win_key_event(vk: int = 0, scan: int = 0, flags: int = 0) -> Any:
    inp = _INPUT()
    inp.type = 1  # INPUT_KEYBOARD
    inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _win_perform_action(
    *,
    action: str,
    sx: int | None,
    sy: int | None,
    to_sx: int | None,
    to_sy: int | None,
    button: str,
    text: str | None,
    keys: str | None,
    delta: int,
) -> str:
    user32, _ = _win_libs()
    btn = (button or "left").strip().lower()
    btn_flags = {
        "left": (0x0002, 0x0004),
        "right": (0x0008, 0x0010),
        "middle": (0x0020, 0x0040),
    }

    if action == "move":
        assert sx is not None and sy is not None
        user32.SetCursorPos(sx, sy)
        return f"Moved cursor to ({sx}, {sy})"

    if action in {"click", "double_click", "right_click"}:
        assert sx is not None and sy is not None
        use_btn = "right" if action == "right_click" else btn
        if use_btn not in btn_flags:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        down_f, up_f = btn_flags[use_btn]
        user32.SetCursorPos(sx, sy)
        time.sleep(0.02)
        clicks = 2 if action == "double_click" else 1
        events = [_win_mouse_event(down_f), _win_mouse_event(up_f)] * clicks
        _win_send_inputs(events)
        return f"{action} ({use_btn}) at ({sx}, {sy})"

    if action == "drag":
        assert sx is not None and sy is not None and to_sx is not None and to_sy is not None
        if btn not in btn_flags:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        down_f, up_f = btn_flags[btn]
        user32.SetCursorPos(sx, sy)
        time.sleep(0.03)
        _win_send_inputs([_win_mouse_event(down_f)])
        steps = 8
        for i in range(1, steps + 1):
            ix = int(round(sx + (to_sx - sx) * (i / steps)))
            iy = int(round(sy + (to_sy - sy) * (i / steps)))
            user32.SetCursorPos(ix, iy)
            time.sleep(0.015)
        _win_send_inputs([_win_mouse_event(up_f)])
        return f"Dragged ({btn}) from ({sx}, {sy}) to ({to_sx}, {to_sy})"

    if action == "scroll":
        if sx is not None and sy is not None:
            user32.SetCursorPos(sx, sy)
        _win_send_inputs([_win_mouse_event(0x0800, data=int(delta) * 120)])
        return f"Scrolled delta={delta}" + (f" at ({sx}, {sy})" if sx is not None and sy is not None else "")

    if action == "type_text":
        assert text is not None
        events: list[Any] = []
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                events.append(_win_key_event(vk=0x0D, flags=0))
                events.append(_win_key_event(vk=0x0D, flags=0x0002))
            elif ch == "\t":
                events.append(_win_key_event(vk=0x09, flags=0))
                events.append(_win_key_event(vk=0x09, flags=0x0002))
            else:
                code = ord(ch)
                if code <= 0xFFFF:
                    events.append(_win_key_event(vk=0, scan=code, flags=0x0004))
                    events.append(_win_key_event(vk=0, scan=code, flags=0x0004 | 0x0002))
                else:
                    u16 = ch.encode("utf-16-le")
                    hi, lo = struct.unpack("<HH", u16)
                    events.append(_win_key_event(vk=0, scan=hi, flags=0x0004))
                    events.append(_win_key_event(vk=0, scan=hi, flags=0x0004 | 0x0002))
                    events.append(_win_key_event(vk=0, scan=lo, flags=0x0004))
                    events.append(_win_key_event(vk=0, scan=lo, flags=0x0004 | 0x0002))
        _win_send_inputs(events)
        return f"Typed {len(text)} character(s)"

    if action == "hotkey":
        assert keys is not None
        parts = [p.strip() for p in keys.split("+") if p.strip()]
        if not parts:
            raise ValueError("keys must be non-empty (e.g. 'ctrl+s', 'alt+tab').")
        vks: list[int] = []
        for p in parts:
            vk = _WIN_VK_MAP.get(p.upper()) or _WIN_VK_MAP.get(p.lower())
            if vk is None and len(p) == 1:
                vk = _WIN_VK_MAP.get(p.upper())
            if vk is None:
                raise ValueError(f"Unsupported hotkey token {p!r} on Windows.")
            vks.append(vk)
        events = [_win_key_event(vk=vk, flags=0) for vk in vks]
        events.extend(_win_key_event(vk=vk, flags=0x0002) for vk in reversed(vks))
        _win_send_inputs(events)
        return f"Pressed hotkey {'+'.join(parts)}"

    raise ValueError(f"Unsupported action: {action!r}")


# ---------------------------------------------------------------------------
# Linux / Kali X11 & Wayland backend
# ---------------------------------------------------------------------------

_XDOTOOL_KEY_MAP: dict[str, str] = {
    "ctrl": "Control_L",
    "control": "Control_L",
    "alt": "Alt_L",
    "shift": "Shift_L",
    "win": "Super_L",
    "super": "Super_L",
    "meta": "Super_L",
    "enter": "Return",
    "return": "Return",
    "tab": "Tab",
    "esc": "Escape",
    "escape": "Escape",
    "space": "space",
    "backspace": "BackSpace",
    "bs": "BackSpace",
    "del": "Delete",
    "delete": "Delete",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pgup": "Prior",
    "pagedown": "Next",
    "pgdn": "Next",
    "left": "Left",
    "up": "Up",
    "right": "Right",
    "down": "Down",
}


def _linux_require_display() -> tuple[bool, bool]:
    has_x11 = bool(os.environ.get("DISPLAY"))
    has_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    if not has_x11 and not has_wayland:
        raise RuntimeError(
            "No GUI display detected (DISPLAY and WAYLAND_DISPLAY are unset). "
            "On Kali/Linux, run inside your XFCE/xrdp/VNC session or start `Xvfb :99 -screen 0 1280x720x24` and export DISPLAY=:99."
        )
    return has_x11, has_wayland


def _linux_screen_size(fallback_w: int, fallback_h: int) -> tuple[int, int]:
    xdotool = shutil.which("xdotool")
    if xdotool and os.environ.get("DISPLAY"):
        res = subprocess.run([xdotool, "getdisplaygeometry"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0:
            parts = res.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]), int(parts[1])
    return fallback_w, fallback_h


def _linux_capture_png(region: dict[str, int] | None = None) -> tuple[bytes, CaptureTransform]:
    has_x11, has_wayland = _linux_require_display()
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        captured = False
        if has_wayland and shutil.which("grim"):
            cmd = ["grim"]
            if region is not None:
                cmd.extend(["-g", f"{int(region['x'])},{int(region['y'])} {int(region['width'])}x{int(region['height'])}"])
            cmd.append(str(tmp_path))
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            captured = res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0

        if not captured and has_x11:
            scrot = shutil.which("scrot")
            if scrot:
                cmd = [scrot, "--overwrite"]
                if region is not None:
                    cmd.extend(["-a", f"{int(region['x'])},{int(region['y'])},{int(region['width'])},{int(region['height'])}"])
                cmd.append(str(tmp_path))
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                captured = res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0

        if not captured and has_x11:
            magick_import = shutil.which("import")
            if magick_import:
                cmd = [magick_import, "-window", "root"]
                if region is not None:
                    cmd.extend(["-crop", f"{int(region['width'])}x{int(region['height'])}+{int(region['x'])}+{int(region['y'])}"])
                cmd.append(str(tmp_path))
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                captured = res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0

        if not captured:
            for tool_cmd in (
                ["gnome-screenshot", "-f", str(tmp_path)],
                ["spectacle", "-b", "-n", "-o", str(tmp_path)],
                *(
                    (["xfce4-screenshooter", "-f", "-s", str(tmp_path)],)
                    if has_x11 and region is None
                    else ()
                ),
            ):
                if region is not None and tool_cmd[0] in {"gnome-screenshot", "spectacle"}:
                    continue
                if shutil.which(tool_cmd[0]):
                    res = subprocess.run(tool_cmd, capture_output=True, text=True, timeout=10)
                    if res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                        captured = True
                        break

        if not captured:
            raise RuntimeError(
                "No supported screenshot utility succeeded. Install screenshot tools for your distro:\n"
                "  Debian/Ubuntu/Kali: sudo apt install -y scrot xdotool wmctrl\n"
                "  Fedora/RHEL:        sudo dnf install -y scrot xdotool wmctrl\n"
                "  Arch/Manjaro:       sudo pacman -S --needed scrot xdotool wmctrl\n"
                "  Wayland compositors: install `grim` (wlroots), `spectacle` (KDE), or `gnome-screenshot` (GNOME)."
            )

        png_bytes = tmp_path.read_bytes()
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    dims = sniff_image_dimensions(png_bytes, "image/png")
    if not dims:
        raise RuntimeError("Captured Linux screenshot was not a valid PNG.")
    img_w, img_h = dims
    sw, sh = _linux_screen_size(img_w, img_h)
    ox = int(region["x"]) if region else 0
    oy = int(region["y"]) if region else 0
    src_w = int(region["width"]) if region else sw
    src_h = int(region["height"]) if region else sh
    return png_bytes, CaptureTransform(
        origin_x=ox,
        origin_y=oy,
        src_width=src_w,
        src_height=src_h,
        img_width=img_w,
        img_height=img_h,
        screen_width=sw,
        screen_height=sh,
    )


def _linux_list_windows() -> list[dict[str, Any]]:
    _linux_require_display()
    wmctrl = shutil.which("wmctrl")
    windows: list[dict[str, Any]] = []
    if wmctrl:
        res = subprocess.run([wmctrl, "-l", "-G"], capture_output=True, text=True, timeout=5)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split(None, 7)
                if len(parts) < 8:
                    continue
                wid, _, x_s, y_s, w_s, h_s, _, title = parts
                try:
                    windows.append(
                        {
                            "id": wid,
                            "title": title.strip(),
                            "x": int(x_s),
                            "y": int(y_s),
                            "width": int(w_s),
                            "height": int(h_s),
                            "active": False,
                        }
                    )
                except ValueError:
                    continue
            return windows

    xdotool = shutil.which("xdotool")
    if xdotool:
        res = subprocess.run([xdotool, "search", "--onlyvisible", "--name", ".*"], capture_output=True, text=True, timeout=5)
        if res.returncode == 0:
            for wid in res.stdout.splitlines():
                wid = wid.strip()
                if not wid:
                    continue
                name_res = subprocess.run([xdotool, "getwindowname", wid], capture_output=True, text=True, timeout=3)
                title = name_res.stdout.strip()
                if title:
                    windows.append({"id": wid, "title": title, "x": 0, "y": 0, "width": 0, "height": 0, "active": False})
        return windows

    raise RuntimeError("Install `wmctrl` or `xdotool` on Linux/Kali (`sudo apt install -y wmctrl xdotool`).")


def _linux_focus_window(target: str) -> dict[str, Any]:
    needle = target.strip().lower()
    windows = _linux_list_windows()
    match = next((w for w in windows if needle in w["title"].lower()), None)
    if match is None:
        raise ValueError(f"No visible window matching {target!r}.")
    wmctrl = shutil.which("wmctrl")
    if wmctrl:
        subprocess.run([wmctrl, "-i", "-a", str(match["id"])], capture_output=True, timeout=5)
    elif shutil.which("xdotool"):
        subprocess.run(["xdotool", "windowactivate", "--sync", str(match["id"])], capture_output=True, timeout=5)
    time.sleep(0.15)
    return match


def _linux_perform_action(
    *,
    action: str,
    sx: int | None,
    sy: int | None,
    to_sx: int | None,
    to_sy: int | None,
    button: str,
    text: str | None,
    keys: str | None,
    delta: int,
) -> str:
    has_x11, has_wayland = _linux_require_display()
    xdotool = shutil.which("xdotool")
    if not xdotool:
        if has_wayland and not has_x11:
            raise RuntimeError(
                "GUI input on Linux uses `xdotool` (X11/XWayland), which is unavailable on a pure Wayland session without DISPLAY. "
                "Log into an X11 desktop session or start `Xvfb :99 -screen 0 1280x720x24`."
            )
        raise RuntimeError(
            "`xdotool` is required on Linux for mouse/keyboard input "
            "(Debian/Kali: `sudo apt install -y xdotool` | Fedora: `sudo dnf install -y xdotool` | Arch: `sudo pacman -S xdotool`)."
        )
    if has_wayland and not has_x11:
        raise RuntimeError(
            "Wayland session detected without X11 DISPLAY. `xdotool` requires X11/XWayland; "
            "switch to an X11 session or run under Xvfb (`DISPLAY=:99`)."
        )

    btn_num = {"left": "1", "middle": "2", "right": "3"}.get((button or "left").lower())
    if btn_num is None:
        raise ValueError(f"Unsupported mouse button: {button!r}")

    if action == "move":
        assert sx is not None and sy is not None
        subprocess.run([xdotool, "mousemove", "--sync", str(sx), str(sy)], check=True, timeout=5)
        return f"Moved cursor to ({sx}, {sy})"

    if action in {"click", "double_click", "right_click"}:
        assert sx is not None and sy is not None
        use_btn = "3" if action == "right_click" else btn_num
        cmd = [xdotool, "mousemove", "--sync", str(sx), str(sy), "click"]
        if action == "double_click":
            cmd.extend(["--repeat", "2", "--delay", "60"])
        cmd.append(use_btn)
        subprocess.run(cmd, check=True, timeout=5)
        return f"{action} at ({sx}, {sy})"

    if action == "drag":
        assert sx is not None and sy is not None and to_sx is not None and to_sy is not None
        subprocess.run(
            [
                xdotool,
                "mousemove",
                "--sync",
                str(sx),
                str(sy),
                "mousedown",
                btn_num,
                "mousemove",
                "--sync",
                str(to_sx),
                str(to_sy),
                "mouseup",
                btn_num,
            ],
            check=True,
            timeout=10,
        )
        return f"Dragged from ({sx}, {sy}) to ({to_sx}, {to_sy})"

    if action == "scroll":
        if sx is not None and sy is not None:
            subprocess.run([xdotool, "mousemove", "--sync", str(sx), str(sy)], check=True, timeout=5)
        if delta != 0:
            wheel_btn = "4" if delta > 0 else "5"
            subprocess.run(
                [xdotool, "click", "--repeat", str(abs(int(delta))), wheel_btn],
                check=True,
                timeout=5,
            )
        return f"Scrolled delta={delta}"

    if action == "type_text":
        assert text is not None
        subprocess.run([xdotool, "type", "--clearmodifiers", "--delay", "12", "--", text], check=True, timeout=15)
        return f"Typed {len(text)} character(s)"

    if action == "hotkey":
        assert keys is not None
        parts = [p.strip() for p in keys.split("+") if p.strip()]
        mapped = [_XDOTOOL_KEY_MAP.get(p.lower(), p) for p in parts]
        subprocess.run([xdotool, "key", "--clearmodifiers", "+".join(mapped)], check=True, timeout=5)
        return f"Pressed hotkey {'+'.join(parts)}"

    raise ValueError(f"Unsupported action: {action!r}")


# ---------------------------------------------------------------------------
# macOS native CoreGraphics + screencapture + System Events backend
# ---------------------------------------------------------------------------

class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


def _load_coregraphics() -> Any:
    cg_path = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    cg = ctypes.CDLL(cg_path)
    cg.CGMainDisplayID.restype = ctypes.c_uint32
    cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
    cg.CGDisplayPixelsWide.restype = ctypes.c_size_t
    cg.CGDisplayPixelsHigh.argtypes = [ctypes.c_uint32]
    cg.CGDisplayPixelsHigh.restype = ctypes.c_size_t
    cg.CGEventCreateMouseEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        _CGPoint,
        ctypes.c_uint32,
    ]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
    cg.CGEventSetIntegerValueField.restype = None
    cg.CGEventCreateScrollWheelEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_int32,
    ]
    cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CGEventPost.restype = None
    cg.CFRelease.argtypes = [ctypes.c_void_p]
    cg.CFRelease.restype = None
    return cg


def _macos_screen_size(fallback_w: int, fallback_h: int) -> tuple[int, int]:
    try:
        cg = _load_coregraphics()
        did = cg.CGMainDisplayID()
        w = int(cg.CGDisplayPixelsWide(did))
        h = int(cg.CGDisplayPixelsHigh(did))
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return fallback_w, fallback_h


def _macos_capture_png(region: dict[str, int] | None = None) -> tuple[bytes, CaptureTransform]:
    screencapture = shutil.which("screencapture") or "/usr/sbin/screencapture"
    if not Path(screencapture).exists() and not shutil.which("screencapture"):
        raise RuntimeError("macOS `screencapture` utility not found.")

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        cmd = [screencapture, "-x"]
        if region is not None:
            cmd.extend(
                [
                    "-R",
                    f"{int(region['x'])},{int(region['y'])},{int(region['width'])},{int(region['height'])}",
                ]
            )
        cmd.append(str(tmp_path))
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(
                "macOS screen capture failed"
                + (f": {detail}. " if detail else ". ")
                + "Grant Screen Recording permission to your terminal/Python in "
                "System Settings -> Privacy & Security -> Screen & System Audio Recording."
            )
        png_bytes = tmp_path.read_bytes()
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    dims = sniff_image_dimensions(png_bytes, "image/png")
    if not dims:
        raise RuntimeError("Captured macOS screenshot was not a valid PNG.")
    img_w, img_h = dims
    sw, sh = _macos_screen_size(img_w, img_h)
    ox = int(region["x"]) if region else 0
    oy = int(region["y"]) if region else 0
    src_w = int(region["width"]) if region else sw
    src_h = int(region["height"]) if region else sh
    return png_bytes, CaptureTransform(
        origin_x=ox,
        origin_y=oy,
        src_width=src_w,
        src_height=src_h,
        img_width=img_w,
        img_height=img_h,
        screen_width=sw,
        screen_height=sh,
    )


def _run_osascript(script: str, args: list[str] | None = None, *, timeout: float = 10.0) -> str:
    osascript = shutil.which("osascript") or "/usr/bin/osascript"
    cmd = [osascript, "-e", script]
    if args:
        cmd.extend(args)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        if "-1719" in err or "not allowed assistive access" in err.lower() or "1002" in err:
            raise RuntimeError(
                "macOS Accessibility permission required: enable your terminal/Python in "
                "System Settings -> Privacy & Security -> Accessibility."
            )
        raise RuntimeError(f"osascript failed: {err or f'exit {res.returncode}'}")
    return res.stdout


def _macos_list_windows() -> list[dict[str, Any]]:
    script = (
        'tell application "System Events"\n'
        "  set outLines to {}\n"
        "  repeat with p in (every application process whose visible is true)\n"
        "    set appName to name of p\n"
        "    set isFront to frontmost of p\n"
        "    try\n"
        "      repeat with w in windows of p\n"
        "        set wName to name of w\n"
        "        set pos to position of w\n"
        "        set sz to size of w\n"
        '        set end of outLines to (appName & " - " & wName & "\\t" & (item 1 of pos) & "\\t" & '
        '(item 2 of pos) & "\\t" & (item 1 of sz) & "\\t" & (item 2 of sz) & "\\t" & isFront)\n'
        "      end repeat\n"
        "    end try\n"
        "  end repeat\n"
        '  set AppleScript\'s text item delimiters to "\\n"\n'
        "  return outLines as text\n"
        "end tell"
    )
    out = _run_osascript(script, timeout=8.0)
    windows: list[dict[str, Any]] = []
    for idx, line in enumerate(out.splitlines(), start=1):
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        title, x_s, y_s, w_s, h_s, front_s = parts[:6]
        try:
            windows.append(
                {
                    "id": str(idx),
                    "title": title.strip(),
                    "x": int(float(x_s)),
                    "y": int(float(y_s)),
                    "width": int(float(w_s)),
                    "height": int(float(h_s)),
                    "active": front_s.strip().lower() == "true",
                }
            )
        except ValueError:
            continue
    return windows


def _macos_focus_window(target: str) -> dict[str, Any]:
    needle = target.strip().lower()
    windows = _macos_list_windows()
    match = next((w for w in windows if needle in w["title"].lower()), None)
    if match is None:
        raise ValueError(f"No visible window matching {target!r}.")
    app_name = match["title"].split(" - ", 1)[0].strip()
    script = (
        "on run argv\n"
        "  set appName to item 1 of argv\n"
        '  tell application "System Events" to set frontmost of process appName to true\n'
        "end run"
    )
    _run_osascript(script, [app_name], timeout=5.0)
    time.sleep(0.15)
    return match


_MACOS_KEYCODES: dict[str, int] = {
    "enter": 36,
    "return": 36,
    "tab": 48,
    "space": 49,
    "backspace": 51,
    "bs": 51,
    "del": 117,
    "delete": 117,
    "esc": 53,
    "escape": 53,
    "left": 123,
    "right": 124,
    "down": 125,
    "up": 126,
    "home": 115,
    "end": 119,
    "pageup": 116,
    "pgup": 116,
    "pagedown": 121,
    "pgdn": 121,
}
_MACOS_MODS: dict[str, str] = {
    "cmd": "command down",
    "command": "command down",
    "win": "command down",
    "super": "command down",
    "meta": "command down",
    "ctrl": "control down",
    "control": "control down",
    "alt": "option down",
    "option": "option down",
    "shift": "shift down",
}


def _macos_perform_action(
    *,
    action: str,
    sx: int | None,
    sy: int | None,
    to_sx: int | None,
    to_sy: int | None,
    button: str,
    text: str | None,
    keys: str | None,
    delta: int,
) -> str:
    if action == "type_text":
        assert text is not None
        script = (
            "on run argv\n"
            '  tell application "System Events" to keystroke (item 1 of argv)\n'
            "end run"
        )
        _run_osascript(script, [text], timeout=15.0)
        return f"Typed {len(text)} character(s)"

    if action == "hotkey":
        assert keys is not None
        parts = [p.strip() for p in keys.split("+") if p.strip()]
        if not parts:
            raise ValueError("keys must be non-empty.")
        mods: list[str] = []
        key_tokens: list[str] = []
        for p in parts:
            mod = _MACOS_MODS.get(p.lower())
            if mod:
                mods.append(mod)
            else:
                key_tokens.append(p)
        if not key_tokens:
            raise ValueError(f"Unsupported hotkey {keys!r}: missing primary key.")
        main_key = key_tokens[-1]
        using_clause = f" using {{{', '.join(mods)}}}" if mods else ""
        kc = _MACOS_KEYCODES.get(main_key.lower())
        if kc is not None:
            script = f'tell application "System Events" to key code {kc}{using_clause}'
            _run_osascript(script, timeout=5.0)
        else:
            script = (
                "on run argv\n"
                f'  tell application "System Events" to keystroke (item 1 of argv){using_clause}\n'
                "end run"
            )
            _run_osascript(script, [main_key], timeout=5.0)
        return f"Pressed hotkey {'+'.join(parts)}"

    cg = _load_coregraphics()
    kCGHIDEventTap = 0
    kCGMouseEventClickState = 1

    def _post_mouse(ev_type: int, x_pos: int, y_pos: int, btn: int, clicks: int = 1) -> None:
        ev = cg.CGEventCreateMouseEvent(None, ev_type, _CGPoint(float(x_pos), float(y_pos)), btn)
        if not ev:
            raise RuntimeError("CGEventCreateMouseEvent failed (check macOS Accessibility permissions).")
        try:
            if clicks > 1:
                cg.CGEventSetIntegerValueField(ev, kCGMouseEventClickState, clicks)
            cg.CGEventPost(kCGHIDEventTap, ev)
        finally:
            cg.CFRelease(ev)

    btn_norm = (button or "left").lower()
    if action == "right_click":
        btn_norm = "right"
    if btn_norm == "left":
        down_ev, up_ev, drag_ev, btn_code = 1, 2, 6, 0
    elif btn_norm == "right":
        down_ev, up_ev, drag_ev, btn_code = 3, 4, 7, 1
    elif btn_norm == "middle":
        down_ev, up_ev, drag_ev, btn_code = 25, 26, 27, 2
    else:
        raise ValueError(f"Unsupported mouse button: {button!r}")

    if action == "move":
        assert sx is not None and sy is not None
        _post_mouse(5, sx, sy, 0)
        return f"Moved cursor to ({sx}, {sy})"

    if action in {"click", "double_click", "right_click"}:
        assert sx is not None and sy is not None
        _post_mouse(5, sx, sy, 0)
        time.sleep(0.02)
        _post_mouse(down_ev, sx, sy, btn_code, clicks=1)
        _post_mouse(up_ev, sx, sy, btn_code, clicks=1)
        if action == "double_click":
            time.sleep(0.05)
            _post_mouse(down_ev, sx, sy, btn_code, clicks=2)
            _post_mouse(up_ev, sx, sy, btn_code, clicks=2)
        return f"{action} at ({sx}, {sy})"

    if action == "drag":
        assert sx is not None and sy is not None and to_sx is not None and to_sy is not None
        _post_mouse(5, sx, sy, 0)
        time.sleep(0.02)
        _post_mouse(down_ev, sx, sy, btn_code)
        time.sleep(0.05)
        _post_mouse(drag_ev, to_sx, to_sy, btn_code)
        time.sleep(0.05)
        _post_mouse(up_ev, to_sx, to_sy, btn_code)
        return f"Dragged from ({sx}, {sy}) to ({to_sx}, {to_sy})"

    if action == "scroll":
        if sx is not None and sy is not None:
            _post_mouse(5, sx, sy, 0)
        ev = cg.CGEventCreateScrollWheelEvent(None, 0, 1, int(delta) * 3)
        if ev:
            try:
                cg.CGEventPost(kCGHIDEventTap, ev)
            finally:
                cg.CFRelease(ev)
        return f"Scrolled delta={delta}"

    raise ValueError(f"Unsupported action: {action!r}")


# ---------------------------------------------------------------------------
# Public thread-safe controller
# ---------------------------------------------------------------------------


class DesktopController:
    """Thread-safe controller for desktop vision (`screen_capture`) and GUI input (`desktop_action`)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_transform: CaptureTransform | None = None

    def _capture_raw(
        self,
        *,
        region: dict[str, int] | None = None,
        window_title: str | None = None,
        max_width: int = 1280,
    ) -> tuple[bytes, CaptureTransform]:
        resolved_region = region
        if window_title:
            if os.name == "nt":
                win = _win_focus_window(window_title)
            elif sys.platform == "darwin":
                win = _macos_focus_window(window_title)
            else:
                win = _linux_focus_window(window_title)
            if win["width"] > 0 and win["height"] > 0:
                resolved_region = {
                    "x": win["x"],
                    "y": win["y"],
                    "width": win["width"],
                    "height": win["height"],
                }

        if os.name == "nt":
            png_bytes, transform = _win_capture_png(region=resolved_region, max_width=max_width)
        elif sys.platform == "darwin":
            png_bytes, transform = _macos_capture_png(region=resolved_region)
        else:
            png_bytes, transform = _linux_capture_png(region=resolved_region)

        with self._lock:
            self._last_transform = transform
        return png_bytes, transform

    def screen_capture(
        self,
        *,
        region: dict[str, int] | None = None,
        window_title: str | None = None,
        max_width: int = 1280,
    ) -> dict[str, Any]:
        png_bytes, t = self._capture_raw(region=region, window_title=window_title, max_width=max_width)
        b64 = base64.b64encode(png_bytes).decode("ascii")
        header = (
            f"[screen_capture | image: {t.img_width}x{t.img_height} | "
            f"origin: ({t.origin_x}, {t.origin_y}) | source: {t.src_width}x{t.src_height} | "
            f"screen: {t.screen_width}x{t.screen_height} | bytes: {len(png_bytes)}]"
        )
        return {
            "text": f"{header}\nUse image pixel coordinates (0..{t.img_width}, 0..{t.img_height}) with desktop_action.",
            "extra_content": [{"type": "image", "data": b64, "mimeType": "image/png"}],
            "transform": t,
        }

    def list_windows(self, *, focus: str | None = None, limit: int = 40) -> dict[str, Any]:
        if focus:
            if os.name == "nt":
                focused = _win_focus_window(focus)
            elif sys.platform == "darwin":
                focused = _macos_focus_window(focus)
            else:
                focused = _linux_focus_window(focus)
            return {
                "text": (
                    f"Focused window: {focused['title']!r} "
                    f"({focused['x']},{focused['y']} {focused['width']}x{focused['height']})"
                ),
                "windows": [focused],
            }

        if os.name == "nt":
            windows = _win_list_windows()
        elif sys.platform == "darwin":
            windows = _macos_list_windows()
        else:
            windows = _linux_list_windows()
        cap = max(1, min(100, int(limit)))
        shown = windows[:cap]
        if not shown:
            return {"text": "[list_windows | 0 visible windows]", "windows": []}
        lines = [f"[list_windows | showing {len(shown)}/{len(windows)} visible window(s)]"]
        for w in shown:
            active_tag = " [ACTIVE]" if w.get("active") else ""
            lines.append(
                f"- {w['title']!r} | pos=({w['x']},{w['y']}) size={w['width']}x{w['height']}{active_tag}"
            )
        return {"text": "\n".join(lines), "windows": shown}

    def _map_point(self, x: float | None, y: float | None, coord_space: str) -> tuple[int | None, int | None]:
        if x is None or y is None:
            return None, None
        with self._lock:
            transform = self._last_transform
        if coord_space == "image" and transform is not None:
            return transform.map_point(x, y, coord_space="image")
        return int(round(x)), int(round(y))

    def desktop_action(
        self,
        *,
        action: str,
        x: float | None = None,
        y: float | None = None,
        to_x: float | None = None,
        to_y: float | None = None,
        button: str = "left",
        text: str | None = None,
        keys: str | None = None,
        delta: int = 0,
        seconds: float = 0.5,
        coord_space: str = "image",
        screenshot_after: bool = False,
        max_width: int = 1280,
    ) -> dict[str, Any]:
        act = (action or "").strip().lower()
        if act == "wait":
            dur = min(15.0, max(0.05, float(seconds)))
            time.sleep(dur)
            summary = f"Waited {dur:.2f}s"
        else:
            if act in {"click", "double_click", "right_click", "move"} and (x is None or y is None):
                raise ValueError(f"x and y are required for action={act!r}.")
            if act == "drag" and (x is None or y is None or to_x is None or to_y is None):
                raise ValueError("x, y, to_x, and to_y are required for action='drag'.")
            if act == "type_text" and not text:
                raise ValueError("text is required for action='type_text'.")
            if act == "hotkey" and not keys:
                raise ValueError("keys is required for action='hotkey'.")

            sx, sy = self._map_point(x, y, coord_space)
            to_sx, to_sy = self._map_point(to_x, to_y, coord_space)

            if os.name == "nt":
                summary = _win_perform_action(
                    action=act,
                    sx=sx,
                    sy=sy,
                    to_sx=to_sx,
                    to_sy=to_sy,
                    button=button,
                    text=text,
                    keys=keys,
                    delta=delta,
                )
            elif sys.platform == "darwin":
                summary = _macos_perform_action(
                    action=act,
                    sx=sx,
                    sy=sy,
                    to_sx=to_sx,
                    to_sy=to_sy,
                    button=button,
                    text=text,
                    keys=keys,
                    delta=delta,
                )
            else:
                summary = _linux_perform_action(
                    action=act,
                    sx=sx,
                    sy=sy,
                    to_sx=to_sx,
                    to_sy=to_sy,
                    button=button,
                    text=text,
                    keys=keys,
                    delta=delta,
                )

        if not screenshot_after:
            return {"text": f"[desktop_action] {summary}", "extra_content": []}

        time.sleep(0.25)
        cap = self.screen_capture(max_width=max_width)
        return {
            "text": f"[desktop_action] {summary}\n{cap['text']}",
            "extra_content": cap["extra_content"],
        }
