"""Windows UI Automation + Win32 child-control fallback tree, WindowInfo, and focus-free actions."""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any

from skydyve.a11y.uia_com import (
    get_uia_worker,
    uia_invoke,
    uia_scroll_into_view,
    uia_select_item,
    uia_set_range_value,
    uia_set_value,
    uia_walk_hwnd,
)
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.types import (
    BM_CLICK,
    BM_GETCHECK,
    CB_GETCURSEL,
    CB_SETCURSEL,
    EM_REPLACESEL,
    EM_SETSEL,
    ENUMWINDOWSPROC,
    GWL_STYLE,
    LB_GETCOUNT,
    LB_GETCURSEL,
    LB_GETTEXT,
    LB_GETTEXTLEN,
    LB_SETCURSEL,
    TBM_GETPOS,
    TBM_SETPOS,
    TCM_SETCURSEL,
    WM_CHAR,
    WM_GETTEXT,
    WM_GETTEXTLENGTH,
    WM_SETTEXT,
)
from skydyve.win32.user32 import get_class_name, get_window_text, user32
from skydyve.wm.win32_wm import Win32WmProvider, parse_hwnd

CHROMIUM_ELECTRON_TOKENS: tuple[str, ...] = (
    "chrome",
    "chromium",
    "brave",
    "msedge",
    "edge",
    "vivaldi",
    "opera",
    "discord",
    "slack",
    "spotify",
    "obsidian",
    "notion",
    "postman",
    "electron",
    "vscode",
    "visual studio code",
    "codium",
    "cursor",
)

CHROMIUM_ELECTRON_BASENAMES: set[str] = {
    "code",
    "code.exe",
    "cursor",
    "cursor.exe",
    "chrome",
    "chrome.exe",
    "msedge",
    "msedge.exe",
    "brave",
    "brave.exe",
    "chromium",
    "chromium.exe",
    "discord",
    "discord.exe",
    "slack",
    "slack.exe",
    "obsidian",
    "obsidian.exe",
    "electron",
    "electron.exe",
}

# Win32 button style masks
_BS_TYPEMASK = 0x0F
_BS_CHECKBOX = 0x02
_BS_AUTOCHECKBOX = 0x03
_BS_RADIOBUTTON = 0x04
_BS_AUTORADIOBUTTON = 0x09
_ES_PASSWORD = 0x0020
_ES_READONLY = 0x0800


def is_atspi_available() -> bool:
    """Compatibility helper reporting whether Windows UI Automation / Win32 a11y is available."""
    return IS_WINDOWS and user32 is not None


def is_uia_available() -> bool:
    if not IS_WINDOWS:
        return False
    return bool(get_uia_worker().available)


def get_a11y_status() -> dict[str, Any]:
    if not IS_WINDOWS:
        return {"available": False, "uiaAvailable": False, "win32Fallback": False}
    worker = get_uia_worker()
    return {
        "available": True,
        "uiaAvailable": worker.available,
        "uiaError": worker.error,
        "win32Fallback": True,
    }


def is_chromium_or_electron(name: str, exe: str = "", cmdline: str = "") -> bool:
    if exe:
        base = os.path.basename(exe).lower()
        if base in CHROMIUM_ELECTRON_BASENAMES:
            return True
    name_low = (name or "").strip().lower()
    if name_low in CHROMIUM_ELECTRON_BASENAMES:
        return True
    haystack = " ".join((name_low, (exe or "").lower(), (cmdline or "").lower()))
    return any(tok in haystack for tok in CHROMIUM_ELECTRON_TOKENS)


@dataclass
class WindowInfo:
    id: str
    app: str
    title: str
    pid: int
    role: str
    active: bool
    exe: str = ""
    cmdline: str = ""
    extents: tuple[int, int, int, int] | None = None
    accessible: Any = field(default=None, repr=False)
    app_accessible: Any = field(default=None, repr=False)
    stack_index: int | None = None
    occluded: bool = False
    focused: bool | None = None
    minimized: bool = False
    workspace: int | None = None
    wm_id: str | None = None
    wm_provider: str | None = None
    stack_known: bool = False
    stable_seq: int | None = None
    atspi_key: str = ""
    hidden_workspace: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "app": self.app,
            "title": self.title,
            "pid": self.pid,
            "role": self.role,
            "active": self.active,
            "exe": self.exe,
            "cmdline": self.cmdline,
            "extents": list(self.extents) if self.extents else None,
            "stackIndex": self.stack_index,
            "occluded": self.occluded,
            "focused": bool(self.focused if self.focused is not None else self.active),
            "focusedByUser": bool(self.focused if self.focused is not None else self.active),
            "minimized": self.minimized,
            "workspace": self.workspace,
            "rect": list(self.extents) if self.extents else None,
            "wmId": self.wm_id,
            "wmProvider": self.wm_provider,
            "stableSeq": self.stable_seq,
            "stackKnown": self.stack_known,
            "hiddenWorkspace": bool(self.hidden_workspace),
        }


@dataclass
class Win32Node:
    """Unified semantic UI node backed by UI Automation or a Win32 child HWND."""

    role: str
    name: str
    text: str = ""
    states: set[str] = field(default_factory=lambda: {"showing", "enabled"})
    actions: list[str] = field(default_factory=list)
    extents: tuple[int, int, int, int] | None = None
    editable: bool = False
    hwnd: int = 0
    root_hwnd: int = 0
    class_name: str = ""
    automation_id: str = ""
    uia_path: tuple[int, ...] | None = None
    source: str = "win32"  # "uia" | "win32"
    item_index: int | None = None
    children: list["Win32Node"] = field(default_factory=list)

    def get_child_count(self) -> int:
        return len(self.children)

    def get_child_at_index(self, index: int) -> "Win32Node | None":
        if 0 <= index < len(self.children):
            return self.children[index]
        return None


def _hwnd_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if user32 is None or not hwnd:
        return None
    rc = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
        return None
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        return None
    return (int(rc.left), int(rc.top), w, h)


def _send_text_get(hwnd: int, max_chars: int = 4096) -> str:
    if user32 is None or not hwnd:
        return ""
    res = ctypes.c_size_t(0)
    ok = user32.SendMessageTimeoutW(
        wintypes.HWND(hwnd), WM_GETTEXTLENGTH, 0, 0, 0x0002, 500, ctypes.byref(res)
    )
    length = int(res.value) if ok else 0
    cap = min(max_chars, max(0, length) + 1)
    if cap <= 1:
        return get_window_text(hwnd, max_chars=max_chars)
    buf = ctypes.create_unicode_buffer(cap)
    got = ctypes.c_size_t(0)
    user32.SendMessageTimeoutW(
        wintypes.HWND(hwnd), WM_GETTEXT, cap, ctypes.addressof(buf), 0x0002, 500, ctypes.byref(got)
    )
    return buf.value


def _win32_child_to_node(hwnd: int, root_hwnd: int) -> Win32Node:
    assert user32 is not None
    cls = get_class_name(hwnd)
    cls_low = cls.lower()
    style = int(user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_STYLE))
    visible = bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))
    enabled = bool(user32.IsWindowEnabled(wintypes.HWND(hwnd)))
    states: set[str] = set()
    if visible:
        states.add("showing")
    if enabled:
        states.add("enabled")
    else:
        states.add("disabled")

    text = _send_text_get(hwnd)
    name = text
    role = "panel"
    editable = False
    actions: list[str] = []
    children: list[Win32Node] = []

    if cls_low == "button":
        btype = style & _BS_TYPEMASK
        if btype in (_BS_CHECKBOX, _BS_AUTOCHECKBOX):
            role = "check box"
            actions = ["toggle", "click"]
            chk = user32.SendMessageW(wintypes.HWND(hwnd), BM_GETCHECK, 0, 0)
            if chk == 1:
                states.add("checked")
        elif btype in (_BS_RADIOBUTTON, _BS_AUTORADIOBUTTON):
            role = "radio button"
            actions = ["click"]
            chk = user32.SendMessageW(wintypes.HWND(hwnd), BM_GETCHECK, 0, 0)
            if chk == 1:
                states.add("checked")
        else:
            role = "push button"
            actions = ["click"]
    elif "edit" in cls_low or "richedit" in cls_low or cls_low == "scintilla":
        is_pw = bool(style & _ES_PASSWORD)
        is_ro = bool(style & _ES_READONLY)
        role = "password text" if is_pw else "text"
        editable = not is_ro
        if editable:
            states.add("editable")
        name = "" if is_pw else f"Edit {cls}"
    elif cls_low == "static":
        role = "label"
    elif cls_low == "listbox":
        role = "list"
        actions = ["select"]
        cnt = int(user32.SendMessageW(wintypes.HWND(hwnd), LB_GETCOUNT, 0, 0))
        cur = int(user32.SendMessageW(wintypes.HWND(hwnd), LB_GETCURSEL, 0, 0))
        for i in range(min(max(0, cnt), 64)):
            tlen = int(user32.SendMessageW(wintypes.HWND(hwnd), LB_GETTEXTLEN, i, 0))
            if tlen < 0 or tlen > 1024:
                continue
            buf = ctypes.create_unicode_buffer(tlen + 1)
            user32.SendMessageW(wintypes.HWND(hwnd), LB_GETTEXT, i, ctypes.addressof(buf))
            item_states = set(states)
            if i == cur:
                item_states.add("selected")
            children.append(
                Win32Node(
                    role="list item",
                    name=buf.value,
                    text="",
                    states=item_states,
                    actions=["select"],
                    extents=_hwnd_rect(hwnd),
                    hwnd=hwnd,
                    root_hwnd=root_hwnd,
                    class_name="ListBoxItem",
                    source="win32",
                    item_index=i,
                )
            )
    elif cls_low == "combobox":
        role = "combo box"
        actions = ["select"]
    elif "trackbar" in cls_low:
        role = "slider"
        actions = ["range_value"]
        pos = int(user32.SendMessageW(wintypes.HWND(hwnd), TBM_GETPOS, 0, 0))
        text = str(pos)
    elif "systabcontrol" in cls_low:
        role = "page tab list"
        actions = ["select"]

    return Win32Node(
        role=role,
        name=name,
        text=text if role in ("text", "password text", "slider") else "",
        states=states,
        actions=actions,
        extents=_hwnd_rect(hwnd),
        editable=editable,
        hwnd=hwnd,
        root_hwnd=root_hwnd,
        class_name=cls,
        source="win32",
        children=children,
    )


def _build_win32_child_tree(root_hwnd: int) -> list[Win32Node]:
    if user32 is None or not root_hwnd:
        return []
    child_hwnds: list[int] = []

    def _cb(hwnd: int, _lp: int) -> bool:
        child_hwnds.append(int(hwnd))
        return True

    user32.EnumChildWindows(wintypes.HWND(root_hwnd), ENUMWINDOWSPROC(_cb), 0)
    nodes: list[Win32Node] = []
    for ch in child_hwnds[:250]:
        try:
            nodes.append(_win32_child_to_node(ch, root_hwnd))
        except Exception:
            continue
    return nodes


def _uia_dict_to_node(d: dict[str, Any]) -> Win32Node:
    return Win32Node(
        role=str(d.get("role") or "unknown"),
        name=str(d.get("name") or ""),
        text=str(d.get("text") or ""),
        states=set(d.get("states") or {"showing"}),
        actions=list(d.get("actions") or []),
        extents=d.get("extents"),
        editable=bool(d.get("editable")),
        hwnd=int(d.get("hwnd") or 0),
        root_hwnd=int(d.get("rootHwnd") or 0),
        class_name=str(d.get("className") or ""),
        automation_id=str(d.get("automationId") or ""),
        uia_path=d.get("uiaPath"),
        source="uia",
        children=[_uia_dict_to_node(c) for c in (d.get("children") or [])],
    )


def build_window_accessible(hwnd: int, *, title: str = "", max_depth: int = 8) -> Win32Node:
    """Build the semantic root Win32Node for `hwnd` using UIA COM first, with seamless Win32 fallback."""
    children: list[Win32Node] = []
    source = "win32"
    if IS_WINDOWS and is_uia_available():
        try:
            raw_uia = uia_walk_hwnd(get_uia_worker(), hwnd, max_depth=max_depth)
            if raw_uia:
                children = [_uia_dict_to_node(item) for item in raw_uia]
                source = "uia"
        except Exception:
            children = []
    # Merge/fallback to Win32 EnumChildWindows when UIA returned no interactive children
    # (critical for classic Win32 dialogs & Wine 10.0 partial UIA coverage)
    win32_children = _build_win32_child_tree(hwnd)
    if not children:
        children = win32_children
        source = "win32"
    elif win32_children:
        seen_hwnds = {c.hwnd for c in children if c.hwnd}
        for wc in win32_children:
            if wc.hwnd and wc.hwnd not in seen_hwnds and (wc.actions or wc.editable or wc.role in ("list", "slider", "push button", "text")):
                children.append(wc)

    return Win32Node(
        role="window",
        name=title or get_window_text(hwnd),
        states={"showing", "enabled"},
        extents=_hwnd_rect(hwnd),
        hwnd=hwnd,
        root_hwnd=hwnd,
        source=source,
        children=children,
    )


def _enable_app_cache(_app: Any) -> None:
    return None


def wake_up_accessible_tree(_win: Any, *_args: Any, **_kwargs: Any) -> bool:
    return True


def _safe_extents(node: Any) -> tuple[int, int, int, int] | None:
    if isinstance(node, Win32Node):
        if node.extents is not None:
            return node.extents
        if node.hwnd:
            return _hwnd_rect(node.hwnd)
        return None
    ext = getattr(node, "extents", None)
    if isinstance(ext, (tuple, list)) and len(ext) == 4:
        return (int(ext[0]), int(ext[1]), int(ext[2]), int(ext[3]))
    return None


def extract_node_info(
    node: Any,
    *,
    skip_hidden: bool = True,
    need_extents: bool = False,
    interactive_only: bool = False,
) -> dict[str, Any]:
    del skip_hidden, interactive_only
    if isinstance(node, Win32Node):
        return {
            "role": node.role,
            "name": node.name,
            "text": node.text,
            "states": set(node.states),
            "actions": list(node.actions),
            "extents": node.extents if need_extents else node.extents,
            "editable": bool(node.editable),
        }
    # Support mock nodes in unit tests
    role = getattr(node, "role", None)
    if callable(role):
        role = role()
    elif role is None and hasattr(node, "get_role_name"):
        role = node.get_role_name()
    name = getattr(node, "name", None)
    if callable(name):
        name = name()
    elif name is None and hasattr(node, "get_name"):
        name = node.get_name()
    return {
        "role": str(role or "unknown").lower(),
        "name": str(name or ""),
        "text": str(getattr(node, "text", "") or ""),
        "states": set(getattr(node, "states", {"showing"}) or {"showing"}),
        "actions": list(getattr(node, "actions", []) or []),
        "extents": _safe_extents(node),
        "editable": bool(getattr(node, "editable", False)),
    }


def list_windows(wm_provider: Any = None) -> list[WindowInfo]:
    """List open Windows top-level windows enriched with Win32 Z-order and semantic root handles."""
    prov = wm_provider if wm_provider is not None else Win32WmProvider()
    wm_wins = prov.list_windows() if prov is not None and prov.available() else []
    out: list[WindowInfo] = []
    for i, w in enumerate(wm_wins, start=1):
        hwnd = parse_hwnd(w.wm_id)
        out.append(
            WindowInfo(
                id=f"w{i}",
                app=w.app,
                title=w.title,
                pid=w.pid,
                role="window",
                active=w.focused,
                exe=w.app_id,
                cmdline=w.app_id,
                extents=w.rect,
                accessible=None,
                stack_index=w.stack_index,
                occluded=False,
                focused=w.focused,
                minimized=w.minimized,
                workspace=w.workspace,
                wm_id=w.wm_id,
                wm_provider=w.provider,
                stack_known=w.stack_index is not None,
                stable_seq=w.stable_seq or hwnd,
            )
        )
    return out


# ------------------------------------------------------------------ Focus-free semantic actions

def perform_node_action(node: Win32Node, preferred: tuple[str, ...] = ("invoke", "click", "toggle")) -> tuple[bool, str]:
    """Execute a focus-free action via UIA pattern or Win32 control message."""
    del preferred
    if not isinstance(node, Win32Node):
        return False, "unsupported-node"
    if node.source == "uia" and node.uia_path is not None and node.root_hwnd and is_uia_available():
        try:
            if uia_invoke(get_uia_worker(), node.root_hwnd, node.uia_path):
                return True, "uia-pattern"
        except Exception:
            pass
    if node.hwnd and user32 is not None:
        if node.role in ("push button", "check box", "radio button", "button"):
            # BM_CLICK uses SendMessage/PostMessage without raising or activating parent window
            if user32.PostMessageW(wintypes.HWND(node.hwnd), BM_CLICK, 0, 0):
                return True, "win32-bm-click"
        if node.role == "list item" and node.item_index is not None:
            user32.SendMessageW(wintypes.HWND(node.hwnd), LB_SETCURSEL, int(node.item_index), 0)
            return True, "win32-lb-select"
    return False, "no-focus-free-action"


def set_node_text(
    node: Win32Node,
    text: str,
    *,
    clear: bool = True,
    sequential: bool = True,
    delay_ms: float = 20.0,
) -> tuple[bool, str, str]:
    """Set text focus-free via UIA ValuePattern or Win32 WM_CHAR/EM_REPLACESEL with readback."""
    if not isinstance(node, Win32Node):
        return False, "unsupported-node", ""

    # 1. Direct Win32 Edit control: supports true sequential WM_CHAR typing + exact WM_GETTEXT readback
    if node.hwnd and user32 is not None and ("edit" in node.class_name.lower() or node.role in ("text", "password text")):
        h = wintypes.HWND(node.hwnd)
        if clear:
            empty_buf = ctypes.create_unicode_buffer("")
            user32.SendMessageTimeoutW(h, WM_SETTEXT, 0, ctypes.addressof(empty_buf), 0x0002, 500, None)
        if sequential and delay_ms >= 0:
            pause = max(0.0, float(delay_ms)) / 1000.0
            for ch in text:
                if ch == "\n":
                    user32.PostMessageW(h, WM_CHAR, 0x0D, 1)
                else:
                    user32.PostMessageW(h, WM_CHAR, ord(ch), 1)
                if pause > 0:
                    time.sleep(pause)
            time.sleep(0.03)
            readback = _send_text_get(node.hwnd)
            if readback == text or (not clear and readback.endswith(text)):
                return True, "win32-wm-char", readback
            # Fallback to EM_REPLACESEL / WM_SETTEXT if WM_CHAR was filtered by control style
            buf = ctypes.create_unicode_buffer(text)
            if clear:
                user32.SendMessageTimeoutW(h, WM_SETTEXT, 0, ctypes.addressof(buf), 0x0002, 500, None)
            else:
                user32.SendMessageTimeoutW(h, EM_SETSEL, 0x7FFFFFFF, 0x7FFFFFFF, 0x0002, 500, None)
                user32.SendMessageTimeoutW(h, EM_REPLACESEL, 1, ctypes.addressof(buf), 0x0002, 500, None)
            readback2 = _send_text_get(node.hwnd)
            if readback2 == text or (not clear and readback2.endswith(text)):
                return True, "win32-settext", readback2
        else:
            buf = ctypes.create_unicode_buffer(text)
            user32.SendMessageTimeoutW(h, WM_SETTEXT, 0, ctypes.addressof(buf), 0x0002, 500, None)
            readback = _send_text_get(node.hwnd)
            if readback == text:
                return True, "win32-settext", readback

    # 2. UIA ValuePattern (focus-free across WPF, UWP, WinUI, Electron, Qt, Chrome)
    if node.uia_path is not None and node.root_hwnd and is_uia_available():
        try:
            if sequential and delay_ms > 0 and len(text) <= 200:
                pause = float(delay_ms) / 1000.0
                acc = "" if clear else (node.text or "")
                for ch in text:
                    acc += ch
                    ok, _ = uia_set_value(get_uia_worker(), node.root_hwnd, node.uia_path, acc)
                    if not ok:
                        return False, "uia-value-failed", ""
                    time.sleep(pause)
                return True, "uia-value-sequential", acc
            ok, rb = uia_set_value(get_uia_worker(), node.root_hwnd, node.uia_path, text)
            if ok:
                return True, "uia-value", rb
        except Exception:
            pass

    return False, "no-editable-route", ""


def select_node(node: Win32Node, index: int | None = None) -> tuple[bool, str]:
    if not isinstance(node, Win32Node):
        return False, "unsupported-node"
    if node.uia_path is not None and node.root_hwnd and is_uia_available():
        try:
            if uia_select_item(get_uia_worker(), node.root_hwnd, node.uia_path):
                return True, "uia-selection-item"
        except Exception:
            pass
    if node.hwnd and user32 is not None:
        idx = node.item_index if index is None else int(index)
        if idx is None:
            idx = 0
        cls = node.class_name.lower()
        if cls in ("listbox", "listboxitem") or node.role in ("list", "list item"):
            user32.SendMessageW(wintypes.HWND(node.hwnd), LB_SETCURSEL, int(idx), 0)
            cur = int(user32.SendMessageW(wintypes.HWND(node.hwnd), LB_GETCURSEL, 0, 0))
            return (cur == int(idx)), "win32-lb-select"
        if cls == "combobox" or node.role == "combo box":
            user32.SendMessageW(wintypes.HWND(node.hwnd), CB_SETCURSEL, int(idx), 0)
            cur = int(user32.SendMessageW(wintypes.HWND(node.hwnd), CB_GETCURSEL, 0, 0))
            return (cur == int(idx)), "win32-cb-select"
        if "systabcontrol" in cls or node.role == "page tab list":
            user32.SendMessageW(wintypes.HWND(node.hwnd), TCM_SETCURSEL, int(idx), 0)
            return True, "win32-tab-select"
    return False, "selection-unsupported"


def set_node_value(node: Win32Node, value: float) -> tuple[bool, str, float | None]:
    if not isinstance(node, Win32Node):
        return False, "unsupported-node", None
    if node.uia_path is not None and node.root_hwnd and is_uia_available():
        try:
            if uia_set_range_value(get_uia_worker(), node.root_hwnd, node.uia_path, float(value)):
                return True, "uia-range-value", float(value)
        except Exception:
            pass
    if node.hwnd and user32 is not None and ("trackbar" in node.class_name.lower() or node.role == "slider"):
        iv = int(round(float(value)))
        user32.SendMessageW(wintypes.HWND(node.hwnd), TBM_SETPOS, 1, iv)
        cur = int(user32.SendMessageW(wintypes.HWND(node.hwnd), TBM_GETPOS, 0, 0))
        return True, "win32-trackbar", float(cur)
    return False, "value-unsupported", None


def scroll_node_into_view(node: Win32Node) -> bool:
    if isinstance(node, Win32Node) and node.uia_path is not None and node.root_hwnd and is_uia_available():
        try:
            return uia_scroll_into_view(get_uia_worker(), node.root_hwnd, node.uia_path)
        except Exception:
            return False
    return False
