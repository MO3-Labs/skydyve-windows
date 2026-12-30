"""Dedicated COM MTA worker for Windows UI Automation (UIAutomationCore.dll)."""

from __future__ import annotations

import ctypes
import queue
import threading
from ctypes import wintypes
from typing import Any, Callable

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.com import (
    CLSCTX_INPROC_SERVER,
    COINIT_MULTITHREADED,
    alloc_bstr,
    bstr_to_str,
    co_create_instance,
    com_release,
    com_vtable_fn,
    free_bstr,
    guid_from_str,
    ole32,
)
from skydyve.win32.types import GUID, HRESULT

CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
IID_IUIAUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"

# Pattern IDs (UIAutomationClient.h)
UIA_INVOKE_PATTERN_ID = 10000
UIA_SELECTION_PATTERN_ID = 10001
UIA_VALUE_PATTERN_ID = 10002
UIA_RANGE_VALUE_PATTERN_ID = 10003
UIA_EXPAND_COLLAPSE_PATTERN_ID = 10005
UIA_SELECTION_ITEM_PATTERN_ID = 10010
UIA_TOGGLE_PATTERN_ID = 10015
UIA_SCROLL_ITEM_PATTERN_ID = 10017

# Pattern IIDs
IID_INVOKE_PATTERN = "{FB377FBE-8EA6-46D5-9C73-6499642D3059}"
IID_VALUE_PATTERN = "{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}"
IID_RANGE_VALUE_PATTERN = "{59213F4F-7346-49E5-B120-80555987A148}"
IID_EXPAND_COLLAPSE_PATTERN = "{619BE086-1F4E-4EE4-BAFA-210128738730}"
IID_SELECTION_ITEM_PATTERN = "{A8EFA66A-0FDA-421A-9194-38021F3578EA}"
IID_TOGGLE_PATTERN = "{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}"
IID_SCROLL_ITEM_PATTERN = "{B488300F-D015-4F19-9C29-BB595E3645EF}"

UIA_CONTROL_TYPE_ROLES: dict[int, str] = {
    50000: "push button",
    50001: "calendar",
    50002: "check box",
    50003: "combo box",
    50004: "text",
    50005: "link",
    50006: "image",
    50007: "list item",
    50008: "list",
    50009: "menu",
    50010: "menu bar",
    50011: "menu item",
    50012: "progress bar",
    50013: "radio button",
    50014: "scroll bar",
    50015: "slider",
    50016: "spin button",
    50017: "status bar",
    50018: "page tab list",
    50019: "page tab",
    50020: "label",
    50021: "tool bar",
    50022: "tool tip",
    50023: "tree",
    50024: "tree item",
    50025: "panel",
    50026: "grouping",
    50027: "thumb",
    50028: "table",
    50029: "table cell",
    50030: "document frame",
    50031: "split button",
    50032: "window",
    50033: "panel",
    50034: "header",
    50035: "header item",
    50036: "table",
    50037: "title bar",
    50038: "separator",
}


class UiaComWorker:
    """Persistent COM MTA thread executing all IUIAutomation calls safely."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[Callable[[int, int], Any], list[Any], threading.Event] | None] = queue.Queue()
        self._ready = threading.Event()
        self._available = False
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        if IS_WINDOWS and ole32 is not None:
            self._thread = threading.Thread(target=self._run, name="skydyve-uia-mta", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=3.0)

    @property
    def available(self) -> bool:
        return self._available

    @property
    def error(self) -> str | None:
        return self._error

    def _run(self) -> None:
        assert ole32 is not None
        ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        uia_ptr = ctypes.c_void_p(0)
        walker_ptr = ctypes.c_void_p(0)
        try:
            uia_ptr = co_create_instance(CLSID_CUIAUTOMATION, IID_IUIAUTOMATION, CLSCTX_INPROC_SERVER)
            get_walker = com_vtable_fn(uia_ptr, 14, HRESULT, ctypes.POINTER(ctypes.c_void_p))
            hr = get_walker(uia_ptr, ctypes.byref(walker_ptr))
            if hr == 0 and walker_ptr.value:
                self._available = True
            else:
                self._error = f"get_ControlViewWalker failed: hr=0x{hr & 0xFFFFFFFF:08x}"
        except Exception as exc:
            self._error = str(exc)
        finally:
            self._ready.set()

        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                fn, box, done = item
                try:
                    box.append((True, fn(int(uia_ptr.value or 0), int(walker_ptr.value or 0))))
                except Exception as exc:
                    box.append((False, exc))
                finally:
                    done.set()
        finally:
            com_release(walker_ptr)
            com_release(uia_ptr)
            ole32.CoUninitialize()

    def call(self, fn: Callable[[int, int], Any], *, timeout: float = 5.0) -> Any:
        if not self._available:
            raise OSError(self._error or "UI Automation unavailable")
        box: list[Any] = []
        done = threading.Event()
        self._queue.put((fn, box, done))
        if not done.wait(timeout=timeout):
            raise TimeoutError("UI Automation COM call timed out")
        ok, payload = box[0]
        if not ok:
            raise payload
        return payload

    def stop(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._queue.put(None)
            self._thread.join(timeout=1.5)


def _get_element_pattern(elem_ptr: int, pattern_id: int, iid_str: str) -> int:
    iid = guid_from_str(iid_str)
    pat_ptr = ctypes.c_void_p(0)
    fn = com_vtable_fn(elem_ptr, 14, HRESULT, ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
    hr = fn(ctypes.c_void_p(elem_ptr), int(pattern_id), ctypes.byref(iid), ctypes.byref(pat_ptr))
    if hr == 0 and pat_ptr.value:
        return int(pat_ptr.value)
    return 0


def _read_element_props(elem_ptr: int) -> dict[str, Any]:
    p = ctypes.c_void_p(elem_ptr)
    ct = ctypes.c_int(0)
    try:
        com_vtable_fn(p, 22, HRESULT, ctypes.POINTER(ctypes.c_int))(p, ctypes.byref(ct))
    except Exception:
        pass
    role = UIA_CONTROL_TYPE_ROLES.get(int(ct.value), "unknown")

    name = ""
    b_name = ctypes.c_void_p(0)
    try:
        if com_vtable_fn(p, 24, HRESULT, ctypes.POINTER(ctypes.c_void_p))(p, ctypes.byref(b_name)) == 0:
            name = bstr_to_str(b_name)
    except Exception:
        pass

    auto_id = ""
    b_aid = ctypes.c_void_p(0)
    try:
        if com_vtable_fn(p, 30, HRESULT, ctypes.POINTER(ctypes.c_void_p))(p, ctypes.byref(b_aid)) == 0:
            auto_id = bstr_to_str(b_aid)
    except Exception:
        pass

    cls_name = ""
    b_cls = ctypes.c_void_p(0)
    try:
        if com_vtable_fn(p, 31, HRESULT, ctypes.POINTER(ctypes.c_void_p))(p, ctypes.byref(b_cls)) == 0:
            cls_name = bstr_to_str(b_cls)
    except Exception:
        pass

    enabled = wintypes.BOOL(True)
    offscreen = wintypes.BOOL(False)
    focused = wintypes.BOOL(False)
    try:
        com_vtable_fn(p, 29, HRESULT, ctypes.POINTER(wintypes.BOOL))(p, ctypes.byref(enabled))
        com_vtable_fn(p, 37, HRESULT, ctypes.POINTER(wintypes.BOOL))(p, ctypes.byref(offscreen))
        com_vtable_fn(p, 27, HRESULT, ctypes.POINTER(wintypes.BOOL))(p, ctypes.byref(focused))
    except Exception:
        pass

    native_hwnd = ctypes.c_void_p(0)
    try:
        com_vtable_fn(p, 42, HRESULT, ctypes.POINTER(ctypes.c_void_p))(p, ctypes.byref(native_hwnd))
    except Exception:
        pass

    extents: tuple[int, int, int, int] | None = None
    rc = wintypes.RECT()
    try:
        if com_vtable_fn(p, 43, HRESULT, ctypes.POINTER(wintypes.RECT))(p, ctypes.byref(rc)) == 0:
            w = int(rc.right - rc.left)
            h = int(rc.bottom - rc.top)
            if w > 0 and h > 0:
                extents = (int(rc.left), int(rc.top), w, h)
    except Exception:
        pass

    actions: list[str] = []
    text = ""
    editable = False
    states: set[str] = set()
    if not offscreen.value:
        states.add("showing")
    if enabled.value:
        states.add("enabled")
    else:
        states.add("disabled")
    if focused.value:
        states.add("focused")

    inv = _get_element_pattern(elem_ptr, UIA_INVOKE_PATTERN_ID, IID_INVOKE_PATTERN)
    if inv:
        actions.append("invoke")
        com_release(inv)

    val_pat = _get_element_pattern(elem_ptr, UIA_VALUE_PATTERN_ID, IID_VALUE_PATTERN)
    if val_pat:
        try:
            ro = wintypes.BOOL(False)
            com_vtable_fn(val_pat, 5, HRESULT, ctypes.POINTER(wintypes.BOOL))(
                ctypes.c_void_p(val_pat), ctypes.byref(ro)
            )
            if not ro.value:
                editable = True
                states.add("editable")
            b_val = ctypes.c_void_p(0)
            if com_vtable_fn(val_pat, 4, HRESULT, ctypes.POINTER(ctypes.c_void_p))(
                ctypes.c_void_p(val_pat), ctypes.byref(b_val)
            ) == 0:
                text = bstr_to_str(b_val)
        finally:
            com_release(val_pat)

    tog = _get_element_pattern(elem_ptr, UIA_TOGGLE_PATTERN_ID, IID_TOGGLE_PATTERN)
    if tog:
        try:
            actions.append("toggle")
            st = ctypes.c_int(0)
            if com_vtable_fn(tog, 4, HRESULT, ctypes.POINTER(ctypes.c_int))(ctypes.c_void_p(tog), ctypes.byref(st)) == 0:
                if st.value == 1:
                    states.add("checked")
        finally:
            com_release(tog)

    sel = _get_element_pattern(elem_ptr, UIA_SELECTION_ITEM_PATTERN_ID, IID_SELECTION_ITEM_PATTERN)
    if sel:
        try:
            actions.append("select")
            is_sel = wintypes.BOOL(False)
            if com_vtable_fn(sel, 6, HRESULT, ctypes.POINTER(wintypes.BOOL))(
                ctypes.c_void_p(sel), ctypes.byref(is_sel)
            ) == 0:
                if is_sel.value:
                    states.add("selected")
        finally:
            com_release(sel)

    rng = _get_element_pattern(elem_ptr, UIA_RANGE_VALUE_PATTERN_ID, IID_RANGE_VALUE_PATTERN)
    if rng:
        actions.append("range_value")
        com_release(rng)

    return {
        "role": role,
        "name": name,
        "text": text,
        "states": states,
        "actions": actions,
        "extents": extents,
        "editable": editable,
        "automationId": auto_id,
        "className": cls_name,
        "hwnd": int(native_hwnd.value or 0),
        "controlTypeId": int(ct.value),
    }


def uia_walk_hwnd(worker: UiaComWorker, hwnd: int, *, max_depth: int = 8, max_nodes: int = 300) -> list[dict[str, Any]]:
    """Walk UIA ControlView tree for `hwnd` and return nested lightweight dicts (COM refs released immediately)."""

    def _op(uia_ptr: int, walker_ptr: int) -> list[dict[str, Any]]:
        root_elem = ctypes.c_void_p(0)
        efh = com_vtable_fn(uia_ptr, 6, HRESULT, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))
        hr = efh(ctypes.c_void_p(uia_ptr), wintypes.HWND(hwnd), ctypes.byref(root_elem))
        if hr != 0 or not root_elem.value:
            return []

        visited = 0
        get_first = com_vtable_fn(walker_ptr, 4, HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        get_next = com_vtable_fn(walker_ptr, 6, HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))

        def _walk_children(parent_ptr: int, depth: int, path: tuple[int, ...]) -> list[dict[str, Any]]:
            nonlocal visited
            if depth > max_depth or visited >= max_nodes:
                return []
            children: list[dict[str, Any]] = []
            child_ptr = ctypes.c_void_p(0)
            if get_first(ctypes.c_void_p(walker_ptr), ctypes.c_void_p(parent_ptr), ctypes.byref(child_ptr)) != 0:
                return []
            idx = 0
            while child_ptr.value and visited < max_nodes:
                cur_addr = int(child_ptr.value)
                visited += 1
                try:
                    props = _read_element_props(cur_addr)
                    child_path = (*path, idx)
                    props["uiaPath"] = child_path
                    props["rootHwnd"] = hwnd
                    props["children"] = _walk_children(cur_addr, depth + 1, child_path)
                    children.append(props)
                finally:
                    nxt_ptr = ctypes.c_void_p(0)
                    get_next(ctypes.c_void_p(walker_ptr), ctypes.c_void_p(cur_addr), ctypes.byref(nxt_ptr))
                    com_release(cur_addr)
                    child_ptr = nxt_ptr
                    idx += 1
            return children

        try:
            return _walk_children(int(root_elem.value), 1, ())
        finally:
            com_release(root_elem)

    return worker.call(_op, timeout=4.0)


def _resolve_uia_element_by_path(uia_ptr: int, walker_ptr: int, root_hwnd: int, path: tuple[int, ...]) -> int:
    root_elem = ctypes.c_void_p(0)
    efh = com_vtable_fn(uia_ptr, 6, HRESULT, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))
    if efh(ctypes.c_void_p(uia_ptr), wintypes.HWND(root_hwnd), ctypes.byref(root_elem)) != 0 or not root_elem.value:
        return 0
    cur = int(root_elem.value)
    get_first = com_vtable_fn(walker_ptr, 4, HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    get_next = com_vtable_fn(walker_ptr, 6, HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    for target_idx in path:
        child = ctypes.c_void_p(0)
        if get_first(ctypes.c_void_p(walker_ptr), ctypes.c_void_p(cur), ctypes.byref(child)) != 0 or not child.value:
            com_release(cur)
            return 0
        com_release(cur)
        step = 0
        cur_child = int(child.value)
        while step < target_idx:
            nxt = ctypes.c_void_p(0)
            if get_next(ctypes.c_void_p(walker_ptr), ctypes.c_void_p(cur_child), ctypes.byref(nxt)) != 0 or not nxt.value:
                com_release(cur_child)
                return 0
            com_release(cur_child)
            cur_child = int(nxt.value)
            step += 1
        cur = cur_child
    return cur


def uia_invoke(worker: UiaComWorker, root_hwnd: int, path: tuple[int, ...]) -> bool:
    def _op(uia_ptr: int, walker_ptr: int) -> bool:
        elem = _resolve_uia_element_by_path(uia_ptr, walker_ptr, root_hwnd, path)
        if not elem:
            return False
        try:
            inv = _get_element_pattern(elem, UIA_INVOKE_PATTERN_ID, IID_INVOKE_PATTERN)
            if inv:
                try:
                    return com_vtable_fn(inv, 3, HRESULT)(ctypes.c_void_p(inv)) == 0
                finally:
                    com_release(inv)
            tog = _get_element_pattern(elem, UIA_TOGGLE_PATTERN_ID, IID_TOGGLE_PATTERN)
            if tog:
                try:
                    return com_vtable_fn(tog, 3, HRESULT)(ctypes.c_void_p(tog)) == 0
                finally:
                    com_release(tog)
            sel = _get_element_pattern(elem, UIA_SELECTION_ITEM_PATTERN_ID, IID_SELECTION_ITEM_PATTERN)
            if sel:
                try:
                    return com_vtable_fn(sel, 3, HRESULT)(ctypes.c_void_p(sel)) == 0
                finally:
                    com_release(sel)
            return False
        finally:
            com_release(elem)

    return bool(worker.call(_op, timeout=3.0))


def uia_set_value(worker: UiaComWorker, root_hwnd: int, path: tuple[int, ...], text: str) -> tuple[bool, str]:
    def _op(uia_ptr: int, walker_ptr: int) -> tuple[bool, str]:
        elem = _resolve_uia_element_by_path(uia_ptr, walker_ptr, root_hwnd, path)
        if not elem:
            return False, ""
        try:
            val_pat = _get_element_pattern(elem, UIA_VALUE_PATTERN_ID, IID_VALUE_PATTERN)
            if not val_pat:
                return False, ""
            try:
                b = alloc_bstr(text)
                try:
                    hr = com_vtable_fn(val_pat, 3, HRESULT, ctypes.c_void_p)(ctypes.c_void_p(val_pat), b)
                finally:
                    free_bstr(b)
                if hr != 0:
                    return False, ""
                b_read = ctypes.c_void_p(0)
                readback = ""
                if com_vtable_fn(val_pat, 4, HRESULT, ctypes.POINTER(ctypes.c_void_p))(
                    ctypes.c_void_p(val_pat), ctypes.byref(b_read)
                ) == 0:
                    readback = bstr_to_str(b_read)
                return True, readback
            finally:
                com_release(val_pat)
        finally:
            com_release(elem)

    return worker.call(_op, timeout=3.0)


def uia_select_item(worker: UiaComWorker, root_hwnd: int, path: tuple[int, ...]) -> bool:
    def _op(uia_ptr: int, walker_ptr: int) -> bool:
        elem = _resolve_uia_element_by_path(uia_ptr, walker_ptr, root_hwnd, path)
        if not elem:
            return False
        try:
            sel = _get_element_pattern(elem, UIA_SELECTION_ITEM_PATTERN_ID, IID_SELECTION_ITEM_PATTERN)
            if not sel:
                return False
            try:
                return com_vtable_fn(sel, 3, HRESULT)(ctypes.c_void_p(sel)) == 0
            finally:
                com_release(sel)
        finally:
            com_release(elem)

    return bool(worker.call(_op, timeout=3.0))


def uia_set_range_value(worker: UiaComWorker, root_hwnd: int, path: tuple[int, ...], value: float) -> bool:
    def _op(uia_ptr: int, walker_ptr: int) -> bool:
        elem = _resolve_uia_element_by_path(uia_ptr, walker_ptr, root_hwnd, path)
        if not elem:
            return False
        try:
            rng = _get_element_pattern(elem, UIA_RANGE_VALUE_PATTERN_ID, IID_RANGE_VALUE_PATTERN)
            if not rng:
                return False
            try:
                return com_vtable_fn(rng, 3, HRESULT, ctypes.c_double)(ctypes.c_void_p(rng), float(value)) == 0
            finally:
                com_release(rng)
        finally:
            com_release(elem)

    return bool(worker.call(_op, timeout=3.0))


def uia_scroll_into_view(worker: UiaComWorker, root_hwnd: int, path: tuple[int, ...]) -> bool:
    def _op(uia_ptr: int, walker_ptr: int) -> bool:
        elem = _resolve_uia_element_by_path(uia_ptr, walker_ptr, root_hwnd, path)
        if not elem:
            return False
        try:
            scr = _get_element_pattern(elem, UIA_SCROLL_ITEM_PATTERN_ID, IID_SCROLL_ITEM_PATTERN)
            if not scr:
                return False
            try:
                return com_vtable_fn(scr, 3, HRESULT)(ctypes.c_void_p(scr)) == 0
            finally:
                com_release(scr)
        finally:
            com_release(elem)

    return bool(worker.call(_op, timeout=3.0))


_worker_lock = threading.Lock()
_default_worker: UiaComWorker | None = None


def get_uia_worker() -> UiaComWorker:
    global _default_worker
    with _worker_lock:
        if _default_worker is None:
            _default_worker = UiaComWorker()
        return _default_worker
