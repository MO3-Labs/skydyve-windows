"""Native Win32 WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_NOACTIVATE 8-hexagon B&W honeycomb HUD."""

from __future__ import annotations

import ctypes
import struct
import threading
import zlib
from ctypes import wintypes
from typing import Any, Callable

from skydyve.overlay import (
    DEFAULT_HUD_OPACITY,
    HUD_DRAG_THRESHOLD,
    HUD_HEIGHT,
    HUD_WIDTH,
    clamp_hud_position,
    control_button_rects,
    get_hex_layout,
    hex_vertices,
    hit_test_control_button,
    hit_test_hud,
    inset_triangle,
)
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.gdi import GdiplusStartupInput, GpPointF, GpRectF, gdi32, gdiplus
from skydyve.win32.kernel32 import kernel32
from skydyve.win32.types import (
    AC_SRC_ALPHA,
    AC_SRC_OVER,
    BI_RGB,
    BITMAPINFO,
    BLENDFUNCTION,
    DIB_RGB_COLORS,
    HTCLIENT,
    HTTRANSPARENT,
    HWND_TOPMOST,
    MA_NOACTIVATE,
    SW_SHOWNOACTIVATE,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    ULW_ALPHA,
    ULONG_PTR,
    WM_DESTROY,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MOUSEACTIVATE,
    WM_MOUSEMOVE,
    WM_NCHITTEST,
    WM_QUIT,
    WM_TIMER,
    WM_USER,
    WNDCLASSEXW,
    WNDPROC,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_POPUP,
    hi_word,
    lo_word,
)
from skydyve.win32.user32 import ensure_dpi_awareness, get_work_area, user32

WM_HUD_REDRAW = WM_USER + 42
_HUD_CLASS = "SkydyveHudWindow"


def _argb(a: int, r: int, g: int, b: int) -> int:
    return ((a & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def _clip(text: Any, limit: int = 16) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: max(1, limit - 1)] + "…"


def encode_png_from_premul_bgra(bgra: bytes, width: int, height: int) -> bytes:
    """Pure-stdlib PNG encoder for premultiplied 32-bit BGRA HUD verification dumps."""

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack("!I", len(payload)) + tag + payload + struct.pack("!I", crc)

    raw = bytearray()
    for y in range(height):
        raw.append(0)
        base = y * width * 4
        for x in range(width):
            p = base + x * 4
            b, g, r, a = bgra[p], bgra[p + 1], bgra[p + 2], bgra[p + 3]
            if a > 0 and a < 255:
                r = min(255, int(r * 255 / a))
                g = min(255, int(g * 255 / a))
                b = min(255, int(b * 255 / a))
            raw.extend((r, g, b, a))
    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def render_hud_bitmap(
    hdc: Any,
    state: dict[str, Any],
    *,
    collapsed: bool = False,
    width: int = HUD_WIDTH,
    height: int = HUD_HEIGHT,
) -> None:
    """Render the exact 50% B&W 8-hexagon honeycomb HUD via GDI+ onto `hdc`."""
    if gdiplus is None:
        return
    gfx = ctypes.c_void_p(0)
    if gdiplus.GdipCreateFromHDC(hdc, ctypes.byref(gfx)) != 0 or not gfx.value:
        return

    fam = ctypes.c_void_p(0)
    font_title = ctypes.c_void_p(0)
    font_body = ctypes.c_void_p(0)
    font_btn = ctypes.c_void_p(0)
    fmt_center = ctypes.c_void_p(0)
    brush_glass = ctypes.c_void_p(0)
    brush_white = ctypes.c_void_p(0)
    brush_black = ctypes.c_void_p(0)
    pen_white = ctypes.c_void_p(0)
    pen_dashed = ctypes.c_void_p(0)

    try:
        gdiplus.GdipGraphicsClear(gfx, 0x00000000)
        gdiplus.GdipSetSmoothingMode(gfx, 4)  # SmoothingModeAntiAlias
        gdiplus.GdipSetTextRenderingHint(gfx, 4)  # AntiAliasGridFit

        opacity = float(state.get("hudOpacity", DEFAULT_HUD_OPACITY) or DEFAULT_HUD_OPACITY)
        glass_alpha = max(40, min(230, int(round(opacity * 255.0))))

        gdiplus.GdipCreateSolidFill(_argb(glass_alpha, 0, 0, 0), ctypes.byref(brush_glass))
        gdiplus.GdipCreateSolidFill(_argb(255, 255, 255, 255), ctypes.byref(brush_white))
        gdiplus.GdipCreateSolidFill(_argb(255, 0, 0, 0), ctypes.byref(brush_black))
        gdiplus.GdipCreatePen1(_argb(240, 255, 255, 255), 1.6, 2, ctypes.byref(pen_white))
        gdiplus.GdipCreatePen1(_argb(240, 255, 255, 255), 1.5, 2, ctypes.byref(pen_dashed))
        gdiplus.GdipSetPenDashStyle(pen_dashed, 1)  # DashStyleDash

        if gdiplus.GdipCreateFontFamilyFromName("Segoe UI", None, ctypes.byref(fam)) != 0 or not fam.value:
            gdiplus.GdipGetGenericFontFamilySansSerif(ctypes.byref(fam))
        gdiplus.GdipCreateFont(fam, 8.5, 1, 2, ctypes.byref(font_title))   # Bold, px
        gdiplus.GdipCreateFont(fam, 8.0, 0, 2, ctypes.byref(font_body))
        gdiplus.GdipCreateFont(fam, 7.8, 1, 2, ctypes.byref(font_btn))
        gdiplus.GdipCreateStringFormat(0, 0, ctypes.byref(fmt_center))
        gdiplus.GdipSetStringFormatAlign(fmt_center, 1)      # Center
        gdiplus.GdipSetStringFormatLineAlign(fmt_center, 1)  # Center
        gdiplus.GdipSetStringFormatTrimming(fmt_center, 3)   # EllipsisCharacter

        def _draw_poly(pts: list[tuple[float, float]], fill: Any = None, pen: Any = None) -> None:
            arr = (GpPointF * len(pts))(*(GpPointF(float(x), float(y)) for x, y in pts))
            if fill is not None:
                gdiplus.GdipFillPolygon(gfx, fill, arr, len(pts), 0)
            if pen is not None:
                gdiplus.GdipDrawPolygon(gfx, pen, arr, len(pts))

        def _draw_text(txt: str, x: float, y: float, w: float, h: float, font: Any, brush: Any) -> None:
            if not txt:
                return
            rc = GpRectF(float(x), float(y), float(w), float(h))
            gdiplus.GdipDrawString(gfx, txt, -1, font, ctypes.byref(rc), fmt_center, brush)

        layout = get_hex_layout(width)

        if collapsed:
            ident = next(h for h in layout if h["id"] == "identity")
            cx, cy, r = ident["cx"], ident["cy"], ident["r"]
            for dx, dy, a_scale in ((-10.0, 11.0, 0.35), (-6.0, 7.0, 0.55), (-3.0, 3.5, 0.75)):
                p_sub = ctypes.c_void_p(0)
                gdiplus.GdipCreatePen1(_argb(int(255 * a_scale), 255, 255, 255), 1.2, 2, ctypes.byref(p_sub))
                try:
                    _draw_poly(hex_vertices(cx + dx, cy + dy, r), fill=brush_glass, pen=p_sub)
                finally:
                    gdiplus.GdipDeletePen(p_sub)
            _draw_poly(hex_vertices(cx, cy, r), fill=brush_glass, pen=pen_white)
            _draw_text("SKYDYVE LOGS", cx - 48, cy - 42, 96, 16, font_title, brush_white)
            logs = state.get("recentLogs") or ["Daemon online", "Click to expand"]
            for i, line in enumerate(logs[-3:]):
                _draw_text(_clip(line, 18), cx - 48, cy - 20 + i * 16, 96, 15, font_body, brush_white)
            return

        for h in layout:
            hid = h["id"]
            cx, cy, r = h["cx"], h["cy"], h["r"]
            pts = hex_vertices(cx, cy, r)
            border = pen_dashed if hid == "you" else pen_white
            _draw_poly(pts, fill=brush_glass, pen=border)
            if hid == "skydyve":
                _draw_poly(hex_vertices(cx, cy, r - 4.0), fill=None, pen=pen_white)

            if hid == "identity":
                # 6-triangle B&W Skydyve hexagon logo
                logo_r = 22.0
                lcy = cy - 12.0
                lverts = hex_vertices(cx, lcy, logo_r)
                _draw_poly(lverts, fill=brush_black, pen=pen_white)
                for i in range(6):
                    tri = inset_triangle([lverts[i], lverts[(i + 1) % 6], (cx, lcy)], 1.4)
                    _draw_poly(tri, fill=brush_white, pen=None)
                gdiplus.GdipFillEllipse(gfx, brush_black, cx - 3.0, lcy - 3.0, 6.0, 6.0)
                # Inverted status pill
                gdiplus.GdipFillRectangle(gfx, brush_white, cx - 36.0, cy + 16.0, 72.0, 17.0)
                pill = "ONLINE" if state.get("online", True) else "OFFLINE"
                _draw_text(pill, cx - 36.0, cy + 16.0, 72.0, 17.0, font_btn, brush_black)
                _draw_text("SKYDYVE", cx - 44.0, cy + 35.0, 88.0, 14.0, font_title, brush_white)

            elif hid == "target":
                _draw_text("TARGET", cx - 44, cy - 38, 88, 14, font_title, brush_white)
                _draw_text(_clip(state.get("target") or "unbound", 15), cx - 46, cy - 18, 92, 16, font_body, brush_white)
                _draw_text(_clip(state.get("targetApp") or state.get("task") or "idle", 16), cx - 46, cy + 2, 92, 16, font_body, brush_white)

            elif hid == "model":
                _draw_text("MODEL", cx - 44, cy - 38, 88, 14, font_title, brush_white)
                conn = state.get("connectedModel") or ("MCP READY" if state.get("modelConnected") else "STANDALONE")
                _draw_text(_clip(conn, 15), cx - 46, cy - 16, 92, 16, font_body, brush_white)
                _draw_text(_clip(state.get("voiceOutputMode") or "local-tts", 15), cx - 46, cy + 6, 92, 16, font_body, brush_white)

            elif hid == "you":
                _draw_text("YOU >", cx - 44, cy - 38, 88, 14, font_title, brush_white)
                dictation = state.get("userDictation") or state.get("lastTranscript") or "Say Skydyve..."
                _draw_text(_clip(dictation, 28), cx - 46, cy - 18, 92, 44, font_body, brush_white)

            elif hid == "mic":
                listening = bool(state.get("voiceListening"))
                _draw_text("MIC LIVE" if listening else "MIC MUTED", cx - 46, cy - 38, 92, 14, font_title, brush_white)
                level = max(0.0, min(1.0, float(state.get("voiceLevel", 0.0) or 0.0)))
                bars = 7
                bar_w = 6.0
                gap = 4.0
                total_w = bars * bar_w + (bars - 1) * gap
                bx0 = cx - total_w / 2.0
                for bi in range(bars):
                    weight = 1.0 - abs(bi - 3) * 0.2
                    bh = max(4.0, (6.0 + 34.0 * level * weight) if listening else 4.0)
                    gdiplus.GdipFillRectangle(gfx, brush_white, bx0 + bi * (bar_w + gap), cy + 16.0 - bh / 2.0, bar_w, bh)

            elif hid == "controls":
                listening = bool(state.get("voiceListening"))
                rects = control_button_rects(width)
                labels = {
                    "mute_toggle": "MUTE" if listening else "UNMUTE",
                    "pushToTalk": "TALK",
                    "replayGreeting": "REPLAY",
                }
                for key, (bx, by, bw, bh) in rects.items():
                    if key == "pushToTalk":
                        gdiplus.GdipFillRectangle(gfx, brush_white, bx, by, bw, bh)
                        _draw_text(labels[key], bx, by, bw, bh, font_btn, brush_black)
                    else:
                        gdiplus.GdipDrawRectangle(gfx, pen_white, bx, by, bw, bh)
                        _draw_text(labels[key], bx, by, bw, bh, font_btn, brush_white)

            elif hid == "skydyve":
                gdiplus.GdipFillRectangle(gfx, brush_white, cx - 36.0, cy - 38.0, 72.0, 15.0)
                _draw_text("SKYDYVE <", cx - 36.0, cy - 38.0, 72.0, 15.0, font_btn, brush_black)
                reply = state.get("skydyveReply") or state.get("lastReply") or "Focus-free ready"
                _draw_text(_clip(reply, 30), cx - 46, cy - 16, 92, 46, font_body, brush_white)

            elif hid == "action":
                _draw_text("LAST / MODE", cx - 46, cy - 38, 92, 14, font_title, brush_white)
                _draw_text(_clip(state.get("lastAction") or "ready", 15), cx - 46, cy - 14, 92, 16, font_body, brush_white)
                _draw_text("BG / UIA+WIN32", cx - 46, cy + 8, 92, 16, font_body, brush_white)
    finally:
        for fn, obj in (
            (gdiplus.GdipDeletePen, pen_dashed),
            (gdiplus.GdipDeletePen, pen_white),
            (gdiplus.GdipDeleteBrush, brush_black),
            (gdiplus.GdipDeleteBrush, brush_white),
            (gdiplus.GdipDeleteBrush, brush_glass),
            (gdiplus.GdipDeleteStringFormat, fmt_center),
            (gdiplus.GdipDeleteFont, font_btn),
            (gdiplus.GdipDeleteFont, font_body),
            (gdiplus.GdipDeleteFont, font_title),
            (gdiplus.GdipDeleteFontFamily, fam),
            (gdiplus.GdipDeleteGraphics, gfx),
        ):
            if obj.value:
                try:
                    fn(obj)
                except Exception:
                    pass


class Win32HoneycombHud:
    """Dedicated Win32 message-loop thread hosting the layered non-activating honeycomb HUD."""

    def __init__(
        self,
        *,
        state_provider: Callable[[], dict[str, Any]],
        action_handler: Callable[[str], dict[str, Any]],
        position_handler: Callable[[int, int], dict[str, Any]] | None = None,
    ) -> None:
        self._state_provider = state_provider
        self._action_handler = action_handler
        self._position_handler = position_handler
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._hwnd: int = 0
        self._tid: int = 0
        self._collapsed = False
        self._x = 0
        self._y = 0
        self._dragging = False
        self._drag_moved = False
        self._drag_start_screen = (0, 0)
        self._drag_start_win = (0, 0)
        self._wndproc_ref: Any = None
        self._last_bgra: bytes = b""
        self._lock = threading.RLock()

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def running(self) -> bool:
        return bool(self._hwnd and self._thread is not None and self._thread.is_alive())

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    @property
    def position(self) -> tuple[int, int]:
        return (self._x, self._y)

    def start(self) -> bool:
        if not IS_WINDOWS or user32 is None or gdi32 is None or gdiplus is None:
            return False
        if self.running:
            return True
        ensure_dpi_awareness()
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="skydyve-win32-hud", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd != 0

    def request_redraw(self) -> None:
        if user32 is not None and self._hwnd:
            try:
                user32.PostMessageW(wintypes.HWND(self._hwnd), WM_HUD_REDRAW, 0, 0)
            except Exception:
                pass

    def dump_png_bytes(self) -> bytes:
        with self._lock:
            if not self._last_bgra:
                return b""
            return encode_png_from_premul_bgra(self._last_bgra, HUD_WIDTH, HUD_HEIGHT)

    def stop(self) -> None:
        self._stop.set()
        if user32 is not None:
            if self._hwnd:
                try:
                    user32.PostMessageW(wintypes.HWND(self._hwnd), WM_DESTROY, 0, 0)
                except Exception:
                    pass
            if self._tid:
                try:
                    user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
                except Exception:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._hwnd = 0

    def _paint_layered(self) -> None:
        assert user32 is not None and gdi32 is not None
        if not self._hwnd:
            return
        state = {}
        try:
            state = dict(self._state_provider() or {})
        except Exception:
            state = {}

        scr_dc = user32.GetDC(None)
        if not scr_dc:
            return
        mem_dc = gdi32.CreateCompatibleDC(scr_dc)
        if not mem_dc:
            user32.ReleaseDC(None, scr_dc)
            return

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(bmi.bmiHeader)
        bmi.bmiHeader.biWidth = HUD_WIDTH
        bmi.bmiHeader.biHeight = -HUD_HEIGHT  # top-down 32-bit premultiplied BGRA
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits = ctypes.c_void_p(0)
        hbmp = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, scr_dc)
            return
        old = gdi32.SelectObject(mem_dc, hbmp)
        try:
            render_hud_bitmap(mem_dc, state, collapsed=self._collapsed, width=HUD_WIDTH, height=HUD_HEIGHT)
            raw = ctypes.string_at(bits.value, HUD_WIDTH * HUD_HEIGHT * 4)
            with self._lock:
                self._last_bgra = raw
            pt_dst = wintypes.POINT(int(self._x), int(self._y))
            sz = wintypes.SIZE(HUD_WIDTH, HUD_HEIGHT)
            pt_src = wintypes.POINT(0, 0)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            user32.UpdateLayeredWindow(
                wintypes.HWND(self._hwnd),
                scr_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        finally:
            gdi32.SelectObject(mem_dc, old)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, scr_dc)

    def _run(self) -> None:
        assert user32 is not None and kernel32 is not None and gdiplus is not None
        self._tid = int(kernel32.GetCurrentThreadId())
        gdip_token = ULONG_PTR(0)
        startup = GdiplusStartupInput(GdiplusVersion=1)
        gdip_ok = gdiplus.GdiplusStartup(ctypes.byref(gdip_token), ctypes.byref(startup), None) == 0

        hinst = kernel32.GetModuleHandleW(None)
        work = get_work_area()
        state = {}
        try:
            state = dict(self._state_provider() or {})
        except Exception:
            pass
        if state.get("hudX") is not None and state.get("hudY") is not None:
            self._x, self._y = clamp_hud_position(float(state["hudX"]), float(state["hudY"]), work)
        else:
            self._x, self._y = clamp_hud_position(work[0] + work[2] - HUD_WIDTH, work[1], work)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_NCHITTEST:
                sx = lo_word(lparam)
                sy = hi_word(lparam)
                lx = sx - self._x
                ly = sy - self._y
                hit = hit_test_hud(lx, ly, collapsed=self._collapsed, width=HUD_WIDTH)
                return HTCLIENT if hit is not None else HTTRANSPARENT
            if msg == WM_LBUTTONDOWN:
                lx = lo_word(lparam)
                ly = hi_word(lparam)
                cur_state = self._state_provider() or {}
                if not self._collapsed:
                    btn = hit_test_control_button(
                        lx,
                        ly,
                        voice_listening=bool(cur_state.get("voiceListening")),
                        width=HUD_WIDTH,
                    )
                    if btn:
                        try:
                            self._action_handler(btn)
                        except Exception:
                            pass
                        self._paint_layered()
                        return 0
                self._dragging = True
                self._drag_moved = False
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                self._drag_start_screen = (int(pt.x), int(pt.y))
                self._drag_start_win = (self._x, self._y)
                user32.SetCapture(wintypes.HWND(hwnd))
                return 0
            if msg == WM_MOUSEMOVE and self._dragging:
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                dx = int(pt.x) - self._drag_start_screen[0]
                dy = int(pt.y) - self._drag_start_screen[1]
                if abs(dx) >= HUD_DRAG_THRESHOLD or abs(dy) >= HUD_DRAG_THRESHOLD:
                    self._drag_moved = True
                    nx, ny = clamp_hud_position(
                        self._drag_start_win[0] + dx,
                        self._drag_start_win[1] + dy,
                        get_work_area(),
                    )
                    self._x, self._y = nx, ny
                    self._paint_layered()
                return 0
            if msg == WM_LBUTTONUP and self._dragging:
                self._dragging = False
                user32.ReleaseCapture()
                if self._drag_moved:
                    if self._position_handler is not None:
                        try:
                            self._position_handler(self._x, self._y)
                        except Exception:
                            pass
                else:
                    self._collapsed = not self._collapsed
                    self._paint_layered()
                return 0
            if msg in (WM_HUD_REDRAW, WM_TIMER):
                self._paint_layered()
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0) if hasattr(user32, "PostQuitMessage") else None
                return 0
            return int(user32.DefWindowProcW(wintypes.HWND(hwnd), msg, wparam, lparam))

        self._wndproc_ref = WNDPROC(_wndproc)
        cls_name = f"{_HUD_CLASS}_{self._tid}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        hwnd = user32.CreateWindowExW(
            ex_style,
            cls_name,
            "Skydyve HUD",
            WS_POPUP,
            self._x,
            self._y,
            HUD_WIDTH,
            HUD_HEIGHT,
            None,
            None,
            hinst,
            None,
        )
        self._hwnd = int(hwnd or 0)
        if self._hwnd:
            user32.SetWindowPos(
                wintypes.HWND(self._hwnd),
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
            user32.ShowWindow(wintypes.HWND(self._hwnd), SW_SHOWNOACTIVATE)
            self._paint_layered()
            user32.SetTimer(wintypes.HWND(self._hwnd), 1, 500, None)
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while not self._stop.is_set() and self._hwnd:
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hwnd:
                try:
                    user32.KillTimer(wintypes.HWND(self._hwnd), 1)
                    user32.DestroyWindow(wintypes.HWND(self._hwnd))
                except Exception:
                    pass
                self._hwnd = 0
            try:
                user32.UnregisterClassW(cls_name, hinst)
            except Exception:
                pass
            if gdip_ok:
                try:
                    gdiplus.GdiplusShutdown(gdip_token)
                except Exception:
                    pass
