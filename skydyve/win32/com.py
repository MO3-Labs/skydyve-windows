"""Typed ole32.dll / oleaut32.dll COM helpers for UI Automation and SAPI5."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.types import GUID, HRESULT

COINIT_MULTITHREADED = 0x0
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
CLSCTX_LOCAL_SERVER = 0x4
CLSCTX_ALL = 0x17

VT_EMPTY = 0
VT_NULL = 1
VT_I4 = 3
VT_R8 = 5
VT_BSTR = 8
VT_BOOL = 11
VT_UNKNOWN = 13
VT_ARRAY = 0x2000

ole32 = ctypes.WinDLL("ole32", use_last_error=True) if IS_WINDOWS else None
oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True) if IS_WINDOWS else None


class _VARIANT_UNION(ctypes.Union):
    _fields_ = [
        ("lVal", wintypes.LONG),
        ("dblVal", ctypes.c_double),
        ("boolVal", ctypes.c_short),
        ("bstrVal", ctypes.c_void_p),
        ("punkVal", ctypes.c_void_p),
        ("parray", ctypes.c_void_p),
        ("llVal", ctypes.c_longlong),
    ]


class VARIANT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("u", _VARIANT_UNION),
    ]


if ole32 is not None:
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = HRESULT

    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    ole32.CLSIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(GUID)]
    ole32.CLSIDFromString.restype = HRESULT

    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT

if oleaut32 is not None:
    oleaut32.SysAllocString.argtypes = [wintypes.LPCWSTR]
    oleaut32.SysAllocString.restype = ctypes.c_void_p

    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None

    oleaut32.VariantInit.argtypes = [ctypes.POINTER(VARIANT)]
    oleaut32.VariantInit.restype = None

    oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
    oleaut32.VariantClear.restype = HRESULT

    oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(wintypes.LONG)]
    oleaut32.SafeArrayGetLBound.restype = HRESULT

    oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(wintypes.LONG)]
    oleaut32.SafeArrayGetUBound.restype = HRESULT

    oleaut32.SafeArrayGetElement.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LONG), ctypes.c_void_p]
    oleaut32.SafeArrayGetElement.restype = HRESULT


def guid_from_str(text: str) -> GUID:
    g = GUID()
    if ole32 is None:
        return g
    hr = ole32.CLSIDFromString(text, ctypes.byref(g))
    if hr != 0:
        raise OSError(f"Invalid GUID {text!r}: hr=0x{hr & 0xFFFFFFFF:08x}")
    return g


def com_vtable_fn(ptr: ctypes.c_void_p | int, slot: int, restype: Any, *argtypes: Any) -> Any:
    addr = ptr.value if isinstance(ptr, ctypes.c_void_p) else int(ptr)
    if not addr:
        raise ValueError("Null COM interface pointer")
    vtable = ctypes.cast(ctypes.c_void_p(addr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_ptr = ctypes.cast(ctypes.c_void_p(vtable), ctypes.POINTER(ctypes.c_void_p))[slot]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_ptr)


def com_release(ptr: ctypes.c_void_p | int | None) -> None:
    if ptr is None:
        return
    addr = ptr.value if isinstance(ptr, ctypes.c_void_p) else int(ptr)
    if not addr:
        return
    try:
        release_fn = com_vtable_fn(addr, 2, wintypes.ULONG)
        release_fn(ctypes.c_void_p(addr))
    except Exception:
        pass


def bstr_to_str(bstr_ptr: ctypes.c_void_p | int | None, *, free: bool = True) -> str:
    if not bstr_ptr:
        return ""
    addr = bstr_ptr.value if isinstance(bstr_ptr, ctypes.c_void_p) else int(bstr_ptr)
    if not addr:
        return ""
    try:
        return ctypes.wstring_at(addr)
    finally:
        if free and oleaut32 is not None:
            try:
                oleaut32.SysFreeString(ctypes.c_void_p(addr))
            except Exception:
                pass


def alloc_bstr(text: str) -> ctypes.c_void_p:
    if oleaut32 is None:
        return ctypes.c_void_p(0)
    return ctypes.c_void_p(oleaut32.SysAllocString(text))


def free_bstr(bstr_ptr: ctypes.c_void_p | int | None) -> None:
    if not bstr_ptr or oleaut32 is None:
        return
    addr = bstr_ptr.value if isinstance(bstr_ptr, ctypes.c_void_p) else int(bstr_ptr)
    if addr:
        oleaut32.SysFreeString(ctypes.c_void_p(addr))


def co_create_instance(clsid_str: str, iid_str: str, ctx: int = CLSCTX_INPROC_SERVER) -> ctypes.c_void_p:
    if ole32 is None:
        raise OSError("COM is unavailable on non-Windows platform")
    clsid = guid_from_str(clsid_str)
    iid = guid_from_str(iid_str)
    out = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, ctx, ctypes.byref(iid), ctypes.byref(out))
    if hr != 0 or not out.value:
        raise OSError(f"CoCreateInstance({clsid_str}) failed: hr=0x{hr & 0xFFFFFFFF:08x}")
    return out
