"""Strict 64-bit typed Win32 / COM / GDI+ / WinMM ctypes bindings for Skydyve."""

from __future__ import annotations

import ctypes
import sys

IS_WINDOWS = sys.platform == "win32"


def is_wine() -> bool:
    """Return True when running under Wine (via ntdll.wine_get_version probe)."""
    if not IS_WINDOWS:
        return False
    try:
        ntdll = ctypes.WinDLL("ntdll")
        return hasattr(ntdll, "wine_get_version")
    except Exception:
        return False


def wine_version() -> str | None:
    """Return Wine version string if running under Wine, else None."""
    if not IS_WINDOWS:
        return None
    try:
        ntdll = ctypes.WinDLL("ntdll")
        fn = getattr(ntdll, "wine_get_version", None)
        if fn is None:
            return None
        fn.restype = ctypes.c_char_p
        raw = fn()
        return raw.decode("ascii", errors="replace") if raw else None
    except Exception:
        return None
