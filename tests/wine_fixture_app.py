"""Real Win32 GUI fixture app (EDIT, BUTTON, LISTBOX, TRACKBAR) for live Wine E2E testing."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from skydyve.win32.kernel32 import kernel32
from skydyve.win32.types import (
    SW_SHOW,
    SW_SHOWNOACTIVATE,
    WM_COMMAND,
    WM_DESTROY,
    WNDCLASSEXW,
    WNDPROC,
    WS_CHILD,
    WS_VISIBLE,
)
from skydyve.win32.user32 import user32

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_BORDER = 0x00800000
ES_AUTOHSCROLL = 0x0080
LBS_NOTIFY = 0x0001
LB_ADDSTRING = 0x0180
TBM_SETRANGE = 0x0406
IDC_BTN = 101
IDC_EDIT = 102
IDC_LIST = 103
IDC_SLIDER = 104
IDC_STATUS = 105


def run_fixture(title: str, x: int = 80, y: int = 80, *, no_activate: bool = False) -> None:
    assert user32 is not None and kernel32 is not None
    # Load comctl32 so msctls_trackbar32 class is registered
    try:
        comctl = ctypes.WinDLL("comctl32")
        if hasattr(comctl, "InitCommonControls"):
            comctl.InitCommonControls()
    except Exception:
        pass

    hinst = kernel32.GetModuleHandleW(None)
    click_count = [0]
    status_hwnd = [0]

    def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_COMMAND:
            ctrl_id = int(wparam) & 0xFFFF
            if ctrl_id == IDC_BTN:
                click_count[0] += 1
                if status_hwnd[0]:
                    user32.SetWindowTextW(wintypes.HWND(status_hwnd[0]), f"Clicks: {click_count[0]}")
                return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(wintypes.HWND(hwnd), msg, wparam, lparam))

    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SetWindowTextW.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None

    proc = WNDPROC(_wndproc)
    cls_name = f"SkydyveFixture_{abs(hash(title)) % 100000}"
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = proc
    wc.hInstance = hinst
    wc.lpszClassName = cls_name
    user32.RegisterClassExW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0,
        cls_name,
        title,
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        x,
        y,
        520,
        360,
        None,
        None,
        hinst,
        None,
    )
    user32.CreateWindowExW(0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_BORDER | ES_AUTOHSCROLL, 20, 20, 320, 28, hwnd, wintypes.HMENU(IDC_EDIT), hinst, None)
    user32.CreateWindowExW(0, "BUTTON", "Run Action", WS_CHILD | WS_VISIBLE, 360, 20, 120, 28, hwnd, wintypes.HMENU(IDC_BTN), hinst, None)
    st_h = user32.CreateWindowExW(0, "STATIC", "Clicks: 0", WS_CHILD | WS_VISIBLE, 20, 60, 240, 24, hwnd, wintypes.HMENU(IDC_STATUS), hinst, None)
    status_hwnd[0] = int(st_h or 0)

    lb_h = user32.CreateWindowExW(0, "LISTBOX", "", WS_CHILD | WS_VISIBLE | WS_BORDER | LBS_NOTIFY, 20, 96, 220, 120, hwnd, wintypes.HMENU(IDC_LIST), hinst, None)
    for item in ("Alpha", "Beta", "Gamma"):
        buf = ctypes.create_unicode_buffer(item)
        user32.SendMessageW(lb_h, LB_ADDSTRING, 0, ctypes.addressof(buf))

    sl_h = user32.CreateWindowExW(0, "msctls_trackbar32", "", WS_CHILD | WS_VISIBLE, 260, 96, 220, 36, hwnd, wintypes.HMENU(IDC_SLIDER), hinst, None)
    if sl_h:
        user32.SendMessageW(sl_h, TBM_SETRANGE, 1, (100 << 16) | 0)

    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE if no_activate else SW_SHOW)

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    ttl = sys.argv[1] if len(sys.argv) > 1 else "Skydyve Fixture Window"
    pos_x = int(sys.argv[2]) if len(sys.argv) > 2 else 80
    pos_y = int(sys.argv[3]) if len(sys.argv) > 3 else 80
    no_act = "--no-activate" in sys.argv
    run_fixture(ttl, pos_x, pos_y, no_activate=no_act)
