"""Typed dwmapi.dll bindings for cloaked window filtering and true visual bounds."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.types import DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS, HRESULT

dwmapi = None
if IS_WINDOWS:
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = HRESULT
    except OSError:
        dwmapi = None


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if DWM reports the window is cloaked (hidden UWP/virtual desktop)."""
    if dwmapi is None or not hwnd:
        return False
    cloaked = wintypes.DWORD(0)
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and int(cloaked.value) != 0
    except Exception:
        return False


def get_extended_frame_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return (x, y, width, height) excluding DWM invisible resize borders, or None."""
    if dwmapi is None or not hwnd:
        return None
    rc = wintypes.RECT()
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rc),
            ctypes.sizeof(rc),
        )
        if hr != 0:
            return None
        w = int(rc.right - rc.left)
        h = int(rc.bottom - rc.top)
        if w <= 0 or h <= 0:
            return None
        return (int(rc.left), int(rc.top), w, h)
    except Exception:
        return None
