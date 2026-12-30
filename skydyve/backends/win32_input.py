"""Focus-free Win32 window message input injector (PostMessageW / ChildWindowFromPointEx)."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Any

from skydyve.backends.win32_keys import make_key_lparam, parse_combo
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.types import (
    APPCOMMAND_MEDIA_NEXTTRACK,
    APPCOMMAND_MEDIA_PAUSE,
    APPCOMMAND_MEDIA_PLAY,
    APPCOMMAND_MEDIA_PLAY_PAUSE,
    APPCOMMAND_MEDIA_PREVIOUSTRACK,
    APPCOMMAND_MEDIA_STOP,
    APPCOMMAND_VOLUME_DOWN,
    APPCOMMAND_VOLUME_MUTE,
    APPCOMMAND_VOLUME_UP,
    WM_APPCOMMAND,
    WM_CHAR,
    WM_COMMAND,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDBLCLK,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MBUTTONDOWN,
    WM_MBUTTONUP,
    WM_MOUSEHWHEEL,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
    WM_RBUTTONDOWN,
    WM_RBUTTONUP,
    WHEEL_DELTA,
    make_lparam,
)
from skydyve.win32.user32 import user32

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

APPCOMMAND_MAP: dict[str, int] = {
    "play_pause": APPCOMMAND_MEDIA_PLAY_PAUSE,
    "playpause": APPCOMMAND_MEDIA_PLAY_PAUSE,
    "play": APPCOMMAND_MEDIA_PLAY,
    "pause": APPCOMMAND_MEDIA_PAUSE,
    "stop": APPCOMMAND_MEDIA_STOP,
    "next": APPCOMMAND_MEDIA_NEXTTRACK,
    "previous": APPCOMMAND_MEDIA_PREVIOUSTRACK,
    "prev": APPCOMMAND_MEDIA_PREVIOUSTRACK,
    "mute": APPCOMMAND_VOLUME_MUTE,
    "volume_up": APPCOMMAND_VOLUME_UP,
    "volume_down": APPCOMMAND_VOLUME_DOWN,
}


def can_post_message(hwnd: int) -> bool:
    if not IS_WINDOWS or user32 is None or not hwnd:
        return False
    return bool(user32.IsWindow(wintypes.HWND(hwnd)))


def resolve_child_target(root_hwnd: int, x: int, y: int, *, window_relative: bool = True) -> tuple[int, int, int]:
    """Map (x, y) to the deepest child HWND and its client-relative (cx, cy)."""
    assert user32 is not None
    rc = wintypes.RECT()
    user32.GetWindowRect(wintypes.HWND(root_hwnd), ctypes.byref(rc))
    sx = int(rc.left + x) if window_relative else int(x)
    sy = int(rc.top + y) if window_relative else int(y)

    cur = root_hwnd
    for _ in range(12):
        pt = wintypes.POINT(sx, sy)
        user32.ScreenToClient(wintypes.HWND(cur), ctypes.byref(pt))
        child = user32.ChildWindowFromPointEx(
            wintypes.HWND(cur), pt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED
        )
        if not child or int(child) == cur:
            return cur, int(pt.x), int(pt.y)
        cur = int(child)
    pt = wintypes.POINT(sx, sy)
    user32.ScreenToClient(wintypes.HWND(cur), ctypes.byref(pt))
    return cur, int(pt.x), int(pt.y)


def _post_checked(hwnd: int, msg: int, wparam: int, lparam: int) -> tuple[bool, int]:
    assert user32 is not None
    ctypes.set_last_error(0)
    ok = bool(user32.PostMessageW(wintypes.HWND(hwnd), msg, wparam, lparam))
    return ok, (0 if ok else int(ctypes.get_last_error()))


def win32_bg_click(
    hwnd: int,
    x: int,
    y: int,
    *,
    button: str = "left",
    double: bool = False,
    window_relative: bool = True,
) -> dict[str, Any]:
    if not can_post_message(hwnd):
        return {"ok": False, "reason": "invalid-hwnd"}
    target, cx, cy = resolve_child_target(hwnd, x, y, window_relative=window_relative)
    lp = make_lparam(cx, cy)
    btn = button.lower()
    if btn == "right":
        down, up, mk = WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON
    elif btn == "middle":
        down, up, mk = WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON
    else:
        down, up, mk = WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON

    ok_m, err = _post_checked(target, WM_MOUSEMOVE, 0, lp)
    if not ok_m:
        return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    ok_d, err = _post_checked(target, down, mk, lp)
    if not ok_d:
        return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    time.sleep(0.015)
    ok_u, err = _post_checked(target, up, 0, lp)
    if double and ok_u and btn == "left":
        time.sleep(0.02)
        _post_checked(target, WM_LBUTTONDBLCLK, mk, lp)
        _post_checked(target, up, 0, lp)
    return {"ok": bool(ok_u), "method": "win32-postmessage", "targetHwnd": f"0x{target:x}", "cx": cx, "cy": cy}


def win32_bg_hover(hwnd: int, x: int, y: int, *, window_relative: bool = True) -> dict[str, Any]:
    if not can_post_message(hwnd):
        return {"ok": False, "reason": "invalid-hwnd"}
    target, cx, cy = resolve_child_target(hwnd, x, y, window_relative=window_relative)
    ok, err = _post_checked(target, WM_MOUSEMOVE, 0, make_lparam(cx, cy))
    if not ok:
        return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    return {"ok": True, "method": "win32-postmessage", "targetHwnd": f"0x{target:x}", "cx": cx, "cy": cy}


def win32_bg_scroll(
    hwnd: int,
    dx: float = 0.0,
    dy: float = 0.0,
    *,
    x: int | None = None,
    y: int | None = None,
    window_relative: bool = True,
) -> dict[str, Any]:
    if not can_post_message(hwnd) or user32 is None:
        return {"ok": False, "reason": "invalid-hwnd"}
    rc = wintypes.RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc))
    if x is None or y is None:
        sx = (rc.left + rc.right) // 2
        sy = (rc.top + rc.bottom) // 2
    else:
        sx = int(rc.left + x) if window_relative else int(x)
        sy = int(rc.top + y) if window_relative else int(y)
    target, _, _ = resolve_child_target(hwnd, sx, sy, window_relative=False)
    lp = make_lparam(sx, sy)
    ok = True
    if dy:
        delta = int(-round(float(dy) * WHEEL_DELTA))
        wp = ((delta & 0xFFFF) << 16)
        ok, err = _post_checked(target, WM_MOUSEWHEEL, wp, lp)
        if not ok:
            return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    if dx:
        delta = int(round(float(dx) * WHEEL_DELTA))
        wp = ((delta & 0xFFFF) << 16)
        ok, err = _post_checked(target, WM_MOUSEHWHEEL, wp, lp)
        if not ok:
            return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    return {"ok": ok, "method": "win32-postmessage", "targetHwnd": f"0x{target:x}"}


def win32_bg_drag(
    hwnd: int,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    button: str = "left",
    steps: int = 8,
    window_relative: bool = True,
) -> dict[str, Any]:
    if not can_post_message(hwnd):
        return {"ok": False, "reason": "invalid-hwnd"}
    target, cx1, cy1 = resolve_child_target(hwnd, x1, y1, window_relative=window_relative)
    _, cx2, cy2 = resolve_child_target(hwnd, x2, y2, window_relative=window_relative)
    down, up, mk = (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON) if button == "right" else (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON)
    ok, err = _post_checked(target, WM_MOUSEMOVE, 0, make_lparam(cx1, cy1))
    if not ok:
        return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    _post_checked(target, down, mk, make_lparam(cx1, cy1))
    n = max(2, int(steps))
    for i in range(1, n + 1):
        ix = int(round(cx1 + (cx2 - cx1) * (i / n)))
        iy = int(round(cy1 + (cy2 - cy1) * (i / n)))
        _post_checked(target, WM_MOUSEMOVE, mk, make_lparam(ix, iy))
        time.sleep(0.01)
    ok_u, _ = _post_checked(target, up, 0, make_lparam(cx2, cy2))
    return {"ok": bool(ok_u), "method": "win32-postmessage", "targetHwnd": f"0x{target:x}"}


def win32_bg_type_text(hwnd: int, text: str, *, delay_ms: float = 20.0) -> dict[str, Any]:
    if not can_post_message(hwnd):
        return {"ok": False, "reason": "invalid-hwnd"}
    pause = max(0.0, float(delay_ms)) / 1000.0
    for ch in text:
        code = 0x0D if ch == "\n" else ord(ch)
        ok, err = _post_checked(hwnd, WM_CHAR, code, 1)
        if not ok:
            return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
        if pause > 0:
            time.sleep(pause)
    return {"ok": True, "method": "win32-wm-char", "chars": len(text)}


def win32_bg_key_combo(hwnd: int, combo: str) -> dict[str, Any]:
    if not can_post_message(hwnd):
        return {"ok": False, "reason": "invalid-hwnd"}
    mods, main_vk = parse_combo(combo)
    for m in mods:
        ok, err = _post_checked(hwnd, WM_KEYDOWN, m, make_key_lparam(m, keyup=False))
        if not ok:
            return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    ok, err = _post_checked(hwnd, WM_KEYDOWN, main_vk, make_key_lparam(main_vk, keyup=False))
    if not ok:
        return {"ok": False, "reason": "uipi-or-post-denied" if err == 5 else f"post-failed-{err}"}
    time.sleep(0.015)
    _post_checked(hwnd, WM_KEYUP, main_vk, make_key_lparam(main_vk, keyup=True))
    for m in reversed(mods):
        _post_checked(hwnd, WM_KEYUP, m, make_key_lparam(m, keyup=True))
    return {"ok": True, "method": "win32-postmessage", "combo": combo}


def win32_send_appcommand(hwnd: int, action: str) -> bool:
    """Invoke a background-safe Windows media/volume WM_APPCOMMAND."""
    if not IS_WINDOWS or user32 is None:
        return False
    code = APPCOMMAND_MAP.get(action.strip().lower().replace("-", "_"))
    if code is None:
        return False
    target = hwnd if hwnd and user32.IsWindow(wintypes.HWND(hwnd)) else int(user32.GetForegroundWindow() or 0)
    if not target:
        return False
    return bool(user32.PostMessageW(wintypes.HWND(target), WM_APPCOMMAND, target, (code << 16)))


def list_window_menu_actions(hwnd: int) -> list[dict[str, Any]]:
    """List top-level and submenu Win32 menu actions for `hwnd` (focus-free)."""
    if not IS_WINDOWS or user32 is None or not hwnd:
        return []
    hmenu = user32.GetMenu(wintypes.HWND(hwnd))
    if not hmenu:
        return []
    out: list[dict[str, Any]] = []
    MF_BYPOSITION = 0x00000400

    def _walk(menu_h: Any, prefix: str, depth: int) -> None:
        if depth > 3 or len(out) >= 100:
            return
        count = int(user32.GetMenuItemCount(menu_h))
        for i in range(max(0, min(count, 40))):
            buf = ctypes.create_unicode_buffer(128)
            user32.GetMenuStringW(menu_h, i, buf, len(buf), MF_BYPOSITION)
            label = buf.value.replace("&", "").strip()
            sub = user32.GetSubMenu(menu_h, i)
            if sub:
                _walk(sub, f"{prefix}{label}/" if label else prefix, depth + 1)
            else:
                cmd_id = int(user32.GetMenuItemID(menu_h, i))
                if cmd_id > 0 and cmd_id != 0xFFFFFFFF and label:
                    out.append({"name": f"{prefix}{label}", "commandId": cmd_id, "scope": "win32-menu"})

    _walk(hmenu, "", 0)
    return out


def invoke_window_menu_action(hwnd: int, command_id: int) -> bool:
    if not can_post_message(hwnd) or user32 is None:
        return False
    return bool(user32.PostMessageW(wintypes.HWND(hwnd), WM_COMMAND, int(command_id) & 0xFFFF, 0))
