"""Win32DesktopBackend: SendInput foreground input, CF_UNICODETEXT clipboard, tray handoff, OCR capture."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

from skydyve.a11y.ocr import capture_hwnd_bmp
from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.win32_keys import EXTENDED_VKS, parse_combo, vk_to_scancode
from skydyve.config import SCREENSHOTS_DIR, ensure_dirs
from skydyve.win32 import IS_WINDOWS, is_wine
from skydyve.win32.kernel32 import kernel32
from skydyve.win32.types import (
    CF_UNICODETEXT,
    GMEM_MOVEABLE,
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    NOTIFYICONDATAW,
    SM_CXVIRTUALSCREEN,
    SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
    WHEEL_DELTA,
)
from skydyve.win32.user32 import ensure_dpi_awareness, user32

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_INFO = 0x00000010
NIF_TIP = 0x00000004
NIIF_INFO = 0x00000001

shell32 = None
if IS_WINDOWS:
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    except OSError:
        shell32 = None


def _virtual_screen_rect() -> tuple[int, int, int, int]:
    if user32 is None:
        return (0, 0, 1920, 1080)
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = max(1, int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) or 1920))
    vh = max(1, int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) or 1080))
    return (vx, vy, vw, vh)


def _abs_mouse_coords(x: float, y: float) -> tuple[int, int]:
    vx, vy, vw, vh = _virtual_screen_rect()
    nx = int(round(((float(x) - vx) * 65535.0) / max(1, vw - 1)))
    ny = int(round(((float(y) - vy) * 65535.0) / max(1, vh - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def _send_inputs(items: list[INPUT]) -> None:
    if not IS_WINDOWS or user32 is None:
        raise BackendError("SendInput requires Windows")
    arr = (INPUT * len(items))(*items)
    sent = user32.SendInput(len(items), arr, ctypes.sizeof(INPUT))
    if sent != len(items):
        raise BackendError(f"SendInput sent {sent}/{len(items)} events (winerror={ctypes.get_last_error()})")


class Win32DesktopBackend(DesktopBackend):
    """Native Windows desktop backend using SendInput, Win32 Clipboard, and Shell_NotifyIcon."""

    session_type = "win32"

    def __init__(self) -> None:
        ensure_dpi_awareness()
        self._connected = IS_WINDOWS
        self._active_handoffs: dict[str, Callable[[], None]] = {}

    def connect(self, interactive: bool = False) -> dict[str, Any]:
        del interactive
        self._connected = IS_WINDOWS and user32 is not None
        return self.status()

    def disconnect(self) -> None:
        self._connected = False

    def status(self) -> dict[str, Any]:
        vx, vy, vw, vh = _virtual_screen_rect()
        return {
            "backend": "win32",
            "sessionType": self.session_type,
            "connected": bool(self._connected and user32 is not None),
            "paired": True,
            "wine": is_wine(),
            "virtualScreen": {"x": vx, "y": vy, "width": vw, "height": vh},
        }

    def cursor_pos(self) -> tuple[int, int] | None:
        if user32 is None:
            return None
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
        return None

    def pointer_move(self, x: float, y: float) -> None:
        nx, ny = _abs_mouse_coords(x, y)
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi.dx = nx
        inp.mi.dy = ny
        inp.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        _send_inputs([inp])

    def pointer_move_relative(self, dx: float, dy: float) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi.dx = int(round(dx))
        inp.mi.dy = int(round(dy))
        inp.mi.dwFlags = MOUSEEVENTF_MOVE
        _send_inputs([inp])

    def pointer_move_smooth(
        self,
        x: float,
        y: float,
        steps: int = 12,
        duration_ms: int = 180,
    ) -> None:
        cur = self.cursor_pos()
        if cur is None or steps <= 1:
            self.pointer_move(x, y)
            return
        x0, y0 = cur
        dt = max(0.005, (duration_ms / 1000.0) / max(1, steps))
        for i in range(1, steps + 1):
            t = i / steps
            self.pointer_move(x0 + (x - x0) * t, y0 + (y - y0) * t)
            time.sleep(dt)

    def pointer_button(self, button: str, pressed: bool) -> None:
        b = button.lower()
        if b == "right":
            flag = MOUSEEVENTF_RIGHTDOWN if pressed else MOUSEEVENTF_RIGHTUP
        elif b == "middle":
            flag = MOUSEEVENTF_MIDDLEDOWN if pressed else MOUSEEVENTF_MIDDLEUP
        else:
            flag = MOUSEEVENTF_LEFTDOWN if pressed else MOUSEEVENTF_LEFTUP
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi.dwFlags = flag
        _send_inputs([inp])

    def pointer_scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
    ) -> None:
        if x is not None and y is not None:
            self.pointer_move(x, y)
        events: list[INPUT] = []
        if dy:
            inp = INPUT(type=INPUT_MOUSE)
            inp.mi.dwFlags = MOUSEEVENTF_WHEEL
            inp.mi.mouseData = ctypes.c_uint32(int(-round(dy * WHEEL_DELTA))).value
            events.append(inp)
        if dx:
            inp = INPUT(type=INPUT_MOUSE)
            inp.mi.dwFlags = MOUSEEVENTF_HWHEEL
            inp.mi.mouseData = ctypes.c_uint32(int(round(dx * WHEEL_DELTA))).value
            events.append(inp)
        if events:
            _send_inputs(events)

    def pointer_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        steps: int = 10,
    ) -> None:
        self.pointer_move(x1, y1)
        self.pointer_button(button, True)
        try:
            self.pointer_move_smooth(x2, y2, steps=max(2, steps), duration_ms=160)
        finally:
            self.pointer_button(button, False)

    def key_combo(self, combo: str) -> None:
        mods, main_vk = parse_combo(combo)
        events: list[INPUT] = []

        def _mk(vk: int, up: bool) -> INPUT:
            inp = INPUT(type=INPUT_KEYBOARD)
            inp.ki.wVk = vk
            inp.ki.wScan = vk_to_scancode(vk)
            flags = KEYEVENTF_KEYUP if up else 0
            if vk in EXTENDED_VKS:
                flags |= KEYEVENTF_EXTENDEDKEY
            inp.ki.dwFlags = flags
            return inp

        for m in mods:
            events.append(_mk(m, False))
        events.append(_mk(main_vk, False))
        events.append(_mk(main_vk, True))
        for m in reversed(mods):
            events.append(_mk(m, True))
        _send_inputs(events)

    def type_text(self, text: str, *, delay_ms: float | None = 20.0) -> None:
        pause = max(0.0, float(20.0 if delay_ms is None else delay_ms)) / 1000.0
        for ch in text:
            if ch == "\n":
                self.key_combo("Return")
            else:
                encoded = ch.encode("utf-16-le")
                units = [int.from_bytes(encoded[i : i + 2], "little") for i in range(0, len(encoded), 2)]
                evts: list[INPUT] = []
                for u in units:
                    down = INPUT(type=INPUT_KEYBOARD)
                    down.ki.wScan = u
                    down.ki.dwFlags = KEYEVENTF_UNICODE
                    up = INPUT(type=INPUT_KEYBOARD)
                    up.ki.wScan = u
                    up.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
                    evts.extend((down, up))
                _send_inputs(evts)
            if pause > 0:
                time.sleep(pause)

    def screenshot(
        self,
        output_path: Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        del region, max_width
        if not IS_WINDOWS or user32 is None:
            raise BackendError("Screenshot requires Windows")
        fg = int(user32.GetForegroundWindow() or 0)
        cap = capture_hwnd_bmp(fg)
        if cap is None:
            raise BackendError("Window capture failed")
        bmp, x, y, w, h = cap
        ensure_dirs()
        target = output_path or (SCREENSHOTS_DIR / f"ocr-{int(time.time() * 1000)}.bmp")
        target.write_bytes(bmp)
        return {"path": str(target), "x": x, "y": y, "width": w, "height": h, "scaleX": 1.0, "scaleY": 1.0}

    def _open_clipboard_retry(self, retries: int = 8) -> bool:
        assert user32 is not None
        for i in range(retries):
            if user32.OpenClipboard(None):
                return True
            time.sleep(0.015 * (i + 1))
        return False

    def clipboard_get(self) -> str:
        if not IS_WINDOWS or user32 is None or kernel32 is None:
            raise BackendError("Clipboard requires Windows")
        if not self._open_clipboard_retry():
            raise BackendError("Failed to open Windows clipboard")
        try:
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return ""
            hdata = user32.GetClipboardData(CF_UNICODETEXT)
            if not hdata:
                return ""
            ptr = kernel32.GlobalLock(hdata)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(hdata)
        finally:
            user32.CloseClipboard()

    def clipboard_set(self, text: str) -> None:
        if not IS_WINDOWS or user32 is None or kernel32 is None:
            raise BackendError("Clipboard requires Windows")
        data = (str(text) + "\x00").encode("utf-16-le")
        if not self._open_clipboard_retry():
            raise BackendError("Failed to open Windows clipboard")
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hmem:
                raise BackendError("GlobalAlloc failed for clipboard")
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                raise BackendError("GlobalLock failed for clipboard")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                kernel32.GlobalFree(hmem)
                raise BackendError("SetClipboardData failed")
        finally:
            user32.CloseClipboard()

    def notify_handoff(
        self,
        handoff_id: str,
        message: str,
        on_continue: Callable[[], None],
    ) -> bool:
        self._active_handoffs[handoff_id] = on_continue
        if not IS_WINDOWS or shell32 is None or user32 is None:
            return False
        try:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = user32.GetForegroundWindow() or None
            nid.uID = 0x534B  # 'SK'
            nid.uFlags = NIF_INFO | NIF_TIP
            nid.szTip = "Skydyve"
            nid.szInfoTitle = "Skydyve Handoff Required"
            nid.szInfo = f"{message[:200]} (Run: skydyve resume)"
            nid.dwInfoFlags = NIIF_INFO
            shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
            return True
        except Exception:
            return False

    def remove_handoff_notification(self, handoff_id: str) -> None:
        self._active_handoffs.pop(handoff_id, None)
        if not IS_WINDOWS or shell32 is None or user32 is None:
            return
        try:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = user32.GetForegroundWindow() or None
            nid.uID = 0x534B
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
