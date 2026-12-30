"""Layer 4: Live Win32 8-Hexagon Layered HUD verification under Wine 10.0 + Xvfb."""

from __future__ import annotations

import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows/Wine live HUD test")


def test_win32_layered_hud_live_and_hittest(tmp_path: Path) -> None:
    from skydyve.overlay import HUD_WIDTH, get_hex_layout
    from skydyve.overlay_win32 import Win32HoneycombHud
    from skydyve.win32.types import (
        GWL_EXSTYLE,
        HTCLIENT,
        HTTRANSPARENT,
        MA_NOACTIVATE,
        WM_MOUSEACTIVATE,
        WM_NCHITTEST,
        WS_EX_LAYERED,
        WS_EX_NOACTIVATE,
        WS_EX_TOOLWINDOW,
        WS_EX_TOPMOST,
        make_lparam,
    )
    from skydyve.win32.user32 import user32

    assert user32 is not None
    actions_called: list[str] = []
    state = {
        "online": True,
        "hudOpacity": 0.50,
        "target": "w2",
        "targetApp": "notepad",
        "modelConnected": True,
        "connectedModel": "Gemini",
        "voiceListening": True,
        "voiceLevel": 0.65,
        "voiceOutputMode": "local-neural",
        "userDictation": "Skydyve check status",
        "skydyveReply": "All systems focus-free.",
        "lastAction": "fill",
        "recentLogs": ["Daemon online", "fill: ok", "click: ok"],
    }

    hud = Win32HoneycombHud(
        state_provider=lambda: state,
        action_handler=lambda act: (actions_called.append(act) or {"ok": True}),
    )
    assert hud.start() is True
    try:
        time.sleep(0.2)
        hwnd = hud.hwnd
        assert hwnd != 0

        # 1. Verify exact non-activating layered topmost styles
        ex = int(user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE))
        assert (ex & WS_EX_LAYERED) != 0
        assert (ex & WS_EX_TOPMOST) != 0
        assert (ex & WS_EX_NOACTIVATE) != 0
        assert (ex & WS_EX_TOOLWINDOW) != 0

        # 2. Verify WM_MOUSEACTIVATE always returns MA_NOACTIVATE (never steals focus!)
        ma = int(user32.SendMessageW(wintypes.HWND(hwnd), WM_MOUSEACTIVATE, 0, 0))
        assert ma == MA_NOACTIVATE

        # 3. Verify WM_NCHITTEST returns HTCLIENT on all 8 hexagons and HTTRANSPARENT in empty gap
        hx, hy = hud.position
        for h in get_hex_layout(HUD_WIDTH):
            sx = hx + int(round(h["cx"]))
            sy = hy + int(round(h["cy"]))
            res = int(user32.SendMessageW(wintypes.HWND(hwnd), WM_NCHITTEST, 0, make_lparam(sx, sy)))
            assert res == HTCLIENT, f"Expected HTCLIENT on hex {h['id']}, got {res}"

        gap_res = int(user32.SendMessageW(wintypes.HWND(hwnd), WM_NCHITTEST, 0, make_lparam(hx + 2, hy + 2)))
        assert gap_res == HTTRANSPARENT, f"Expected HTTRANSPARENT in gap, got {gap_res}"

        # 4. Verify rendered BGRA -> PNG dump is valid and non-empty
        png = hud.dump_png_bytes()
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 2000
        out_png = os.environ.get("SKYDYVE_HUD_DUMP_PNG")
        if out_png:
            Path(out_png).write_bytes(png)
    finally:
        hud.stop()
        assert hud.hwnd == 0
