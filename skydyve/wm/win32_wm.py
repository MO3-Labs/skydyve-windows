"""Native Win32 WindowManagerProvider with exact Z-order, keep-below watch, and WinEventHook."""

from __future__ import annotations

import ctypes
import os
import threading
import time
from collections import deque
from ctypes import wintypes
from typing import Any

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.dwm import get_extended_frame_bounds, is_window_cloaked
from skydyve.win32.kernel32 import kernel32, query_process_image
from skydyve.win32.types import (
    ENUMWINDOWSPROC,
    EVENT_OBJECT_CREATE,
    EVENT_OBJECT_DESTROY,
    EVENT_OBJECT_NAMECHANGE,
    EVENT_OBJECT_SHOW,
    EVENT_SYSTEM_DIALOGEND,
    EVENT_SYSTEM_DIALOGSTART,
    EVENT_SYSTEM_FOREGROUND,
    GWL_EXSTYLE,
    HWND_BOTTOM,
    LPARAM,
    SW_MAXIMIZE,
    SW_MINIMIZE,
    SW_RESTORE,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    WINEVENT_OUTOFCONTEXT,
    WINEVENT_SKIPOWNPROCESS,
    WINEVENTPROC,
    WM_CLOSE,
    WM_QUIT,
    WS_EX_APPWINDOW,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
)
from skydyve.win32.user32 import ensure_dpi_awareness, get_class_name, get_window_text, user32
from skydyve.wm.base import WindowManagerProvider, WmWindow

_SHELL_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "ApplicationFrameWindow",  # included only if visible with non-empty title
    "EdgeUiInputTopWndClass",
    "DummyDwmListenerWindow",
    "SkydyveHudWindow",
    "SkydyveMsgWindow",
}

_EXCLUDED_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "SkydyveHudWindow",
    "SkydyveMsgWindow",
    "IME",
    "MSCTFIME UI",
    "tooltips_class32",
}


def parse_hwnd(wm_id: str | int | None) -> int:
    if wm_id is None:
        return 0
    if isinstance(wm_id, int):
        return wm_id
    s = str(wm_id).strip().lower()
    if not s:
        return 0
    try:
        return int(s, 16) if s.startswith("0x") else int(s)
    except ValueError:
        return 0


def format_hwnd(hwnd: int) -> str:
    return f"0x{int(hwnd):x}"


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    ext = get_extended_frame_bounds(hwnd)
    if ext is not None:
        return ext
    if user32 is None:
        return None
    rc = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
        return None
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        return None
    return (int(rc.left), int(rc.top), w, h)


def _is_candidate_toplevel(hwnd: int, *, exclude_hwnds: set[int] | None = None) -> bool:
    if user32 is None or not hwnd:
        return False
    if exclude_hwnds and hwnd in exclude_hwnds:
        return False
    if not user32.IsWindow(wintypes.HWND(hwnd)) or not user32.IsWindowVisible(wintypes.HWND(hwnd)):
        return False
    if is_window_cloaked(hwnd):
        return False
    cls = get_class_name(hwnd)
    if cls in _EXCLUDED_CLASSES:
        return False
    ex_style = int(user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE))
    if (ex_style & WS_EX_TOOLWINDOW) and not (ex_style & WS_EX_APPWINDOW):
        return False
    owner = user32.GetWindow(wintypes.HWND(hwnd), 4)  # GW_OWNER
    if owner and not (ex_style & WS_EX_APPWINDOW):
        # Allow owned dialogs only if they have a visible title
        if not get_window_text(hwnd).strip():
            return False
    iconic = bool(user32.IsIconic(wintypes.HWND(hwnd)))
    title = get_window_text(hwnd).strip()
    if not iconic:
        rect = _window_rect(hwnd)
        if rect is None or rect[2] < 24 or rect[3] < 24:
            return False
    if not title and cls in ("", "Button", "Static"):
        return False
    return True


class Win32WmProvider(WindowManagerProvider):
    """Native Win32 window manager provider with Z-order stacking, keep-below, and WinEventHook."""

    name = "win32"
    is_native = True

    def __init__(self, *, desktop_handle: int | None = None) -> None:
        ensure_dpi_awareness()
        self._desktop_handle = desktop_handle
        self._lock = threading.RLock()
        self._events: deque[dict[str, Any]] = deque(maxlen=512)
        self._armed_launches: dict[str, dict[str, Any]] = {}
        self._below_watches: dict[str, dict[str, Any]] = {}
        self._excluded_hwnds: set[int] = set()
        self._seq = 0
        self._stop = threading.Event()
        self._hook_thread: threading.Thread | None = None
        self._hook_tid: int = 0
        self._watch_thread: threading.Thread | None = None
        self._hook_refs: list[Any] = []
        if IS_WINDOWS and desktop_handle is None:
            self._start_event_hook()

    def register_excluded_hwnd(self, hwnd: int) -> None:
        if hwnd:
            with self._lock:
                self._excluded_hwnds.add(int(hwnd))

    def unregister_excluded_hwnd(self, hwnd: int) -> None:
        with self._lock:
            self._excluded_hwnds.discard(int(hwnd))

    def available(self) -> bool:
        return IS_WINDOWS and user32 is not None

    def capabilities(self) -> dict[str, bool]:
        ok = self.available()
        return {
            "list": ok,
            "stacking": ok,
            "lower": ok,
            "focus": ok,
            "focus_no_raise": False,
            "restore_focus": ok,
            "events": ok,
            "arm_launch": ok,
            "keep_below": ok,
        }

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "available": self.available(),
            "connected": self.available(),
            "capabilities": self.capabilities(),
            "stackKnown": self.available(),
            "bridge": None,
        }

    def _start_event_hook(self) -> None:
        if self._hook_thread is not None or not self.available():
            return
        self._hook_thread = threading.Thread(
            target=self._hook_loop,
            name="skydyve-win32-events",
            daemon=True,
        )
        self._hook_thread.start()

    def _hook_loop(self) -> None:
        if user32 is None or kernel32 is None:
            return
        self._hook_tid = int(kernel32.GetCurrentThreadId())

        def _cb(
            _hook: Any,
            event: int,
            hwnd: int,
            id_object: int,
            id_child: int,
            _tid: int,
            _ms: int,
        ) -> None:
            if not hwnd or id_object != 0 or id_child != 0:
                return
            h = int(hwnd)
            with self._lock:
                if h in self._excluded_hwnds:
                    return
            wm_id = format_hwnd(h)
            pid = wintypes.DWORD(0)
            try:
                user32.GetWindowThreadProcessId(wintypes.HWND(h), ctypes.byref(pid))
            except Exception:
                pass
            pid_val = int(pid.value)

            # Enforce armed background launches & keep-below watches immediately
            self._enforce_below_on_event(h, pid_val, event)

            ev_map = {
                EVENT_SYSTEM_FOREGROUND: "wm.focus",
                EVENT_OBJECT_CREATE: "wm.created",
                EVENT_OBJECT_SHOW: "wm.created",
                EVENT_OBJECT_DESTROY: "wm.destroyed",
                EVENT_OBJECT_NAMECHANGE: "wm.title",
                EVENT_SYSTEM_DIALOGSTART: "dialog.opened",
                EVENT_SYSTEM_DIALOGEND: "dialog.closed",
            }
            ev_name = ev_map.get(int(event))
            if ev_name:
                title = get_window_text(h) if event != EVENT_OBJECT_DESTROY else ""
                with self._lock:
                    self._events.append(
                        {
                            "type": ev_name,
                            "wmId": wm_id,
                            "pid": pid_val,
                            "title": title,
                            "ts": time.time(),
                        }
                    )

        proc = WINEVENTPROC(_cb)
        self._hook_refs.append(proc)
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        hooks: list[int] = []
        for ev_min, ev_max in (
            (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
            (EVENT_SYSTEM_DIALOGSTART, EVENT_SYSTEM_DIALOGEND),
            (EVENT_OBJECT_CREATE, EVENT_OBJECT_SHOW),
            (EVENT_OBJECT_NAMECHANGE, EVENT_OBJECT_NAMECHANGE),
        ):
            hk = user32.SetWinEventHook(ev_min, ev_max, None, proc, 0, 0, flags)
            if hk:
                hooks.append(int(hk))

        msg = wintypes.MSG()
        try:
            while not self._stop.is_set():
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hk in hooks:
                try:
                    user32.UnhookWinEvent(wintypes.HANDLE(hk))
                except Exception:
                    pass

    def _enforce_below_on_event(self, hwnd: int, pid: int, event: int) -> None:
        now = time.monotonic()
        wm_id = format_hwnd(hwnd)
        restore_id: str | None = None
        should_lower = False
        with self._lock:
            for tok, arm in list(self._armed_launches.items()):
                if now > arm["expires"]:
                    del self._armed_launches[tok]
                    continue
                if pid > 0 and pid == arm["pid"]:
                    should_lower = True
                    restore_id = arm.get("restore_focus_id")
            for tok, watch in list(self._below_watches.items()):
                if watch["expires"] and now > watch["expires"]:
                    del self._below_watches[tok]
                    continue
                if wm_id in watch["wm_ids"]:
                    should_lower = True
        if should_lower and event in (EVENT_OBJECT_CREATE, EVENT_OBJECT_SHOW, EVENT_SYSTEM_FOREGROUND):
            self.lower(wm_id)
            if restore_id and restore_id != wm_id and event == EVENT_SYSTEM_FOREGROUND:
                self.restore_focus(restore_id)

    def stop(self) -> None:
        self._stop.set()
        if user32 is not None and self._hook_tid:
            try:
                user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
            except Exception:
                pass

    # --- Window enumeration in exact top-to-bottom Z-order
    def list_windows(self) -> list[WmWindow]:
        if not self.available() or user32 is None:
            return []
        hwnds: list[int] = []
        with self._lock:
            excluded = set(self._excluded_hwnds)

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            h = int(hwnd)
            if _is_candidate_toplevel(h, exclude_hwnds=excluded):
                hwnds.append(h)
            return True

        cb = ENUMWINDOWSPROC(_enum_cb)
        if self._desktop_handle is not None:
            user32.EnumDesktopWindows(wintypes.HANDLE(self._desktop_handle), cb, 0)
        else:
            user32.EnumWindows(cb, 0)

        fg_hwnd = int(user32.GetForegroundWindow() or 0) if self._desktop_handle is None else 0
        out: list[WmWindow] = []
        for idx, hwnd in enumerate(hwnds):
            pid_dw = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid_dw))
            pid = int(pid_dw.value)
            title = get_window_text(hwnd)
            cls = get_class_name(hwnd)
            exe = query_process_image(pid)
            app_name = os.path.splitext(os.path.basename(exe))[0] if exe else (cls or "window")
            rect = _window_rect(hwnd)
            ex_style = int(user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE))
            minimized = bool(user32.IsIconic(wintypes.HWND(hwnd)))
            maximized = bool(user32.IsZoomed(wintypes.HWND(hwnd)))
            focused = bool(fg_hwnd and hwnd == fg_hwnd and not minimized)
            out.append(
                WmWindow(
                    wm_id=format_hwnd(hwnd),
                    provider=self.name,
                    pid=pid,
                    app=app_name,
                    title=title,
                    rect=rect,
                    workspace=0,
                    minimized=minimized,
                    fullscreen=maximized,
                    above=bool(ex_style & WS_EX_TOPMOST),
                    below=False,
                    window_type=cls,
                    stack_index=idx,
                    focused=focused,
                    stable_seq=hwnd,
                    app_id=exe or cls,
                )
            )
        return out

    # --- Z-order & focus operations
    def lower(self, wm_id: str) -> bool:
        if not self.available() or user32 is None:
            return False
        hwnd = parse_hwnd(wm_id)
        if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
            return False
        return bool(
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                HWND_BOTTOM,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        )

    def focus(self, wm_id: str) -> bool:
        if not self.available() or user32 is None:
            return False
        hwnd = parse_hwnd(wm_id)
        if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
            return False
        if user32.IsIconic(wintypes.HWND(hwnd)):
            user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
        if user32.SetForegroundWindow(wintypes.HWND(hwnd)):
            return True
        # Safe AttachThreadInput fallback only when explicitly authorized by focus()
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId() if kernel32 is not None else 0
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and cur_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and cur_tid and tgt_tid != cur_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
            user32.BringWindowToTop(wintypes.HWND(hwnd))
            return bool(user32.SetForegroundWindow(wintypes.HWND(hwnd)))
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

    def restore_focus(self, wm_id: str) -> bool:
        return self.focus(wm_id)

    def close_window(self, wm_id: str) -> bool:
        if not self.available() or user32 is None:
            return False
        hwnd = parse_hwnd(wm_id)
        if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
            return False
        return bool(user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0))

    def minimize_window(self, wm_id: str) -> bool:
        if not self.available() or user32 is None:
            return False
        hwnd = parse_hwnd(wm_id)
        if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
            return False
        return bool(user32.ShowWindowAsync(wintypes.HWND(hwnd), SW_MINIMIZE))

    def maximize_window(self, wm_id: str) -> bool:
        if not self.available() or user32 is None:
            return False
        hwnd = parse_hwnd(wm_id)
        if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
            return False
        return bool(user32.ShowWindowAsync(wintypes.HWND(hwnd), SW_MAXIMIZE))

    def arm_background_launch(
        self,
        pid: int,
        ttl_ms: int = 3000,
        restore_focus_id: str | None = None,
    ) -> str | None:
        if not self.available() or pid <= 0:
            return None
        with self._lock:
            self._seq += 1
            tok = f"arm-{self._seq}"
            self._armed_launches[tok] = {
                "pid": int(pid),
                "expires": time.monotonic() + max(0.5, ttl_ms / 1000.0),
                "restore_focus_id": restore_focus_id,
            }
            return tok

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str | None:
        if not self.available() or not wm_ids:
            return None
        norm = {format_hwnd(parse_hwnd(w)) for w in wm_ids if parse_hwnd(w)}
        if not norm:
            return None
        for wid in norm:
            self.lower(wid)
        with self._lock:
            self._seq += 1
            tok = f"below-{self._seq}"
            self._below_watches[tok] = {
                "wm_ids": norm,
                "expires": (time.monotonic() + ttl_ms / 1000.0) if ttl_ms > 0 else 0.0,
            }
            return tok

    def release_below(self, token: str) -> bool:
        with self._lock:
            removed_arm = self._armed_launches.pop(token, None) is not None
            removed_watch = self._below_watches.pop(token, None) is not None
            return removed_arm or removed_watch

    def drain_events(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._events)
            self._events.clear()
            return items
