"""Typed gdi32.dll and gdiplus.dll bindings for offscreen DIBs, PrintWindow, and layered HUD."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.types import BITMAPINFO, ULONG_PTR

gdi32 = ctypes.WinDLL("gdi32", use_last_error=True) if IS_WINDOWS else None
gdiplus = None
if IS_WINDOWS:
    try:
        gdiplus = ctypes.WinDLL("gdiplus", use_last_error=True)
    except OSError:
        gdiplus = None

if gdi32 is not None:
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC

    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ

    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP

    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL


class GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", wintypes.UINT),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundThread", wintypes.BOOL),
        ("SuppressExternalCodecs", wintypes.BOOL),
    ]


class GpPointF(ctypes.Structure):
    _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float)]


class GpRectF(ctypes.Structure):
    _fields_ = [
        ("X", ctypes.c_float),
        ("Y", ctypes.c_float),
        ("Width", ctypes.c_float),
        ("Height", ctypes.c_float),
    ]


if gdiplus is not None:
    gdiplus.GdiplusStartup.argtypes = [
        ctypes.POINTER(ULONG_PTR),
        ctypes.POINTER(GdiplusStartupInput),
        ctypes.c_void_p,
    ]
    gdiplus.GdiplusStartup.restype = ctypes.c_int

    gdiplus.GdiplusShutdown.argtypes = [ULONG_PTR]
    gdiplus.GdiplusShutdown.restype = None

    gdiplus.GdipCreateFromHDC.argtypes = [wintypes.HDC, ctypes.POINTER(ctypes.c_void_p)]
    gdiplus.GdipCreateFromHDC.restype = ctypes.c_int

    gdiplus.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
    gdiplus.GdipDeleteGraphics.restype = ctypes.c_int

    gdiplus.GdipGraphicsClear.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    gdiplus.GdipGraphicsClear.restype = ctypes.c_int

    gdiplus.GdipSetSmoothingMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdiplus.GdipSetSmoothingMode.restype = ctypes.c_int

    gdiplus.GdipSetTextRenderingHint.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdiplus.GdipSetTextRenderingHint.restype = ctypes.c_int

    gdiplus.GdipCreateSolidFill.argtypes = [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    gdiplus.GdipCreateSolidFill.restype = ctypes.c_int

    gdiplus.GdipDeleteBrush.argtypes = [ctypes.c_void_p]
    gdiplus.GdipDeleteBrush.restype = ctypes.c_int

    gdiplus.GdipCreatePen1.argtypes = [wintypes.DWORD, ctypes.c_float, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    gdiplus.GdipCreatePen1.restype = ctypes.c_int

    gdiplus.GdipSetPenDashStyle.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdiplus.GdipSetPenDashStyle.restype = ctypes.c_int

    gdiplus.GdipDeletePen.argtypes = [ctypes.c_void_p]
    gdiplus.GdipDeletePen.restype = ctypes.c_int

    gdiplus.GdipFillPolygon.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GpPointF), ctypes.c_int, ctypes.c_int]
    gdiplus.GdipFillPolygon.restype = ctypes.c_int

    gdiplus.GdipDrawPolygon.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GpPointF), ctypes.c_int]
    gdiplus.GdipDrawPolygon.restype = ctypes.c_int

    gdiplus.GdipFillRectangle.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_float,
    ]
    gdiplus.GdipFillRectangle.restype = ctypes.c_int

    gdiplus.GdipDrawRectangle.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_float,
    ]
    gdiplus.GdipDrawRectangle.restype = ctypes.c_int

    gdiplus.GdipFillEllipse.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_float,
    ]
    gdiplus.GdipFillEllipse.restype = ctypes.c_int

    gdiplus.GdipCreateFontFamilyFromName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    gdiplus.GdipCreateFontFamilyFromName.restype = ctypes.c_int

    gdiplus.GdipGetGenericFontFamilySansSerif.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    gdiplus.GdipGetGenericFontFamilySansSerif.restype = ctypes.c_int

    gdiplus.GdipDeleteFontFamily.argtypes = [ctypes.c_void_p]
    gdiplus.GdipDeleteFontFamily.restype = ctypes.c_int

    gdiplus.GdipCreateFont.argtypes = [
        ctypes.c_void_p,
        ctypes.c_float,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    gdiplus.GdipCreateFont.restype = ctypes.c_int

    gdiplus.GdipDeleteFont.argtypes = [ctypes.c_void_p]
    gdiplus.GdipDeleteFont.restype = ctypes.c_int

    gdiplus.GdipCreateStringFormat.argtypes = [ctypes.c_int, wintypes.WORD, ctypes.POINTER(ctypes.c_void_p)]
    gdiplus.GdipCreateStringFormat.restype = ctypes.c_int

    gdiplus.GdipSetStringFormatAlign.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdiplus.GdipSetStringFormatAlign.restype = ctypes.c_int

    gdiplus.GdipSetStringFormatLineAlign.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdiplus.GdipSetStringFormatLineAlign.restype = ctypes.c_int

    gdiplus.GdipSetStringFormatTrimming.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdiplus.GdipSetStringFormatTrimming.restype = ctypes.c_int

    gdiplus.GdipDeleteStringFormat.argtypes = [ctypes.c_void_p]
    gdiplus.GdipDeleteStringFormat.restype = ctypes.c_int

    gdiplus.GdipDrawString.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.POINTER(GpRectF),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    gdiplus.GdipDrawString.restype = ctypes.c_int
