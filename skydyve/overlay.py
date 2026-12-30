"""Skydyve desktop HUD geometry, state contract, and Windows overlay service facade."""

from __future__ import annotations

import math
from typing import Any, Callable

OVERLAY_ACTIONS = ("mute", "unmute", "pushToTalk", "replayGreeting", "dismissGreeting")

GREETING_TITLE = "SKYDYVE // ONLINE"
GREETING_LINES = (
    "Voice Mode & talk-back are model-powered by the AI agent using Skydyve.",
    'Say "Skydyve..." or press TALK; MUTE/UNMUTE persists across restarts.',
    "Live dictation (YOU) and model replies (SKYDYVE) print in the open bay.",
    "I see through Windows UI Automation, browser CDP, and geometry - never screenshots.",
    "Input runs in the background without stealing your focus, pointer, or clipboard.",
    "If an app blocks background input, I say so and wait for idle or handoff.",
)

# Exact 8-hexagon honeycomb constants matching Skydyve v0.2.0
HEX_RADIUS = 68.0
HEX_GAP = 8.0
HEX_HALF_W = (math.sqrt(3.0) / 2.0) * HEX_RADIUS
HEX_DX = math.sqrt(3.0) * HEX_RADIUS + HEX_GAP
HEX_DY = 1.5 * HEX_RADIUS + HEX_GAP * 0.866
DEFAULT_HUD_OPACITY = 0.50
MARGIN_TOP = 0
MARGIN_RIGHT = 0
HUD_WIDTH = int(math.ceil(2.5 * HEX_DX + 2.0 * HEX_HALF_W + 2.0))   # 434
HUD_HEIGHT = int(math.ceil(2.0 * HEX_DY + 2.0 * HEX_RADIUS + 2.0))  # 356
HUD_DRAG_THRESHOLD = 4


def get_hex_layout(width: int = HUD_WIDTH) -> list[dict[str, Any]]:
    """Return exact center coordinates (cx, cy, r) for the 8 point-top hexagons."""
    w = float(width or HUD_WIDTH)
    x0 = w - HEX_HALF_W - 1.0 - 2.0 * HEX_DX
    y0 = HEX_RADIUS + 1.0

    def _at(hid: str, col: float, row: float) -> dict[str, Any]:
        return {
            "id": hid,
            "col": col,
            "row": row,
            "cx": x0 + col * HEX_DX,
            "cy": y0 + row * HEX_DY,
            "r": HEX_RADIUS,
        }

    return [
        _at("target", 0.0, 0.0),
        _at("model", 1.0, 0.0),
        _at("identity", 2.0, 0.0),
        _at("you", -0.5, 1.0),
        _at("mic", 0.5, 1.0),
        _at("controls", 1.5, 1.0),
        _at("skydyve", 1.0, 2.0),
        _at("action", 2.0, 2.0),
    ]


def hex_vertices(cx: float, cy: float, r: float) -> list[tuple[float, float]]:
    """Return the 6 vertices of a point-top regular hexagon."""
    pts: list[tuple[float, float]] = []
    for i in range(6):
        ang = math.radians(-90.0 + i * 60.0)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return pts


def inset_triangle(pts: list[tuple[float, float]], gap: float = 6.5) -> list[tuple[float, float]]:
    """Offset a triangle's edges inward along their normals for crisp uniform seam gaps."""
    p0, p1, p2 = pts
    cx = (p0[0] + p1[0] + p2[0]) / 3.0
    cy = (p0[1] + p1[1] + p2[1]) / 3.0
    lines: list[tuple[float, float, float, float]] = []
    for a, b in ((p0, p1), (p1, p2), (p2, p0)):
        dx = b[0] - a[0]
        dy = b[1] - a[1]
        length = math.hypot(dx, dy) or 1.0
        nx = -dy / length
        ny = dx / length
        if (cx - (a[0] + b[0]) / 2.0) * nx + (cy - (a[1] + b[1]) / 2.0) * ny < 0:
            nx, ny = -nx, -ny
        lines.append((a[0] + nx * gap, a[1] + ny * gap, dx, dy))

    def _intersect(
        l1: tuple[float, float, float, float],
        l2: tuple[float, float, float, float],
    ) -> tuple[float, float]:
        det = l1[2] * l2[3] - l1[3] * l2[2]
        if abs(det) < 1e-6:
            return (l1[0], l1[1])
        t = ((l2[0] - l1[0]) * l2[3] - (l2[1] - l1[1]) * l2[2]) / det
        return (l1[0] + t * l1[2], l1[1] + t * l1[3])

    return [_intersect(lines[2], lines[0]), _intersect(lines[0], lines[1]), _intersect(lines[1], lines[2])]


def point_in_hex(px: float, py: float, cx: float, cy: float, r: float) -> bool:
    """Exact point-in-point-top-hexagon hit test."""
    ax = abs(px - cx)
    ay = abs(py - cy)
    half_w = (math.sqrt(3.0) / 2.0) * r
    if ax > half_w or ay > r:
        return False
    return (r - ay) * math.sqrt(3.0) >= ax or ay <= r * 0.5


def clamp_hud_position(
    x: float,
    y: float,
    work_area: tuple[int, int, int, int],
    width: int = HUD_WIDTH,
    height: int = HUD_HEIGHT,
) -> tuple[int, int]:
    ax, ay, aw, ah = work_area
    max_x = ax + max(0, aw - width)
    max_y = ay + max(0, ah - height)
    nx = int(round(min(max_x, max(ax, x))))
    ny = int(round(min(max_y, max(ay, y))))
    return nx, ny


def hit_test_hud(
    local_x: float,
    local_y: float,
    *,
    collapsed: bool = False,
    width: int = HUD_WIDTH,
) -> str | None:
    """Return hit hexagon id ('target', 'controls', ...) or 'collapsed' or None (gap)."""
    layout = get_hex_layout(width)
    if collapsed:
        ident = next(h for h in layout if h["id"] == "identity")
        if point_in_hex(local_x, local_y, ident["cx"], ident["cy"], ident["r"]):
            return "collapsed"
        return None
    for h in layout:
        if point_in_hex(local_x, local_y, h["cx"], h["cy"], h["r"]):
            return str(h["id"])
    return None


def control_button_rects(width: int = HUD_WIDTH) -> dict[str, tuple[float, float, float, float]]:
    """Return (x, y, w, h) hit boxes for MUTE, TALK, and REPLAY pills inside the controls hex."""
    ctrl = next(h for h in get_hex_layout(width) if h["id"] == "controls")
    cx, cy = ctrl["cx"], ctrl["cy"]
    bw = 82.0
    bh = 20.0
    return {
        "mute_toggle": (cx - bw / 2.0, cy - 33.0, bw, bh),
        "pushToTalk": (cx - bw / 2.0, cy - 10.0, bw, bh),
        "replayGreeting": (cx - bw / 2.0, cy + 13.0, bw, bh),
    }


def hit_test_control_button(
    local_x: float,
    local_y: float,
    *,
    voice_listening: bool = True,
    width: int = HUD_WIDTH,
) -> str | None:
    for key, (bx, by, bw, bh) in control_button_rects(width).items():
        if bx <= local_x <= bx + bw and by <= local_y <= by + bh:
            if key == "mute_toggle":
                return "mute" if voice_listening else "unmute"
            return key
    return None


class OverlayService:
    """Manages the native Win32 8-hexagon layered HUD window."""

    def __init__(
        self,
        state_provider: Callable[[], dict[str, Any]],
        action_handler: Callable[[str], dict[str, Any]],
        position_handler: Callable[[int, int], dict[str, Any]] | None = None,
    ) -> None:
        self._state_provider = state_provider
        self._action_handler = action_handler
        self._position_handler = position_handler
        self._window: Any = None

    @property
    def connected(self) -> bool:
        return bool(self._window is not None and self._window.running)

    @property
    def hwnd(self) -> int:
        return int(self._window.hwnd) if self._window is not None else 0

    def start(self) -> bool:
        from skydyve.overlay_win32 import Win32HoneycombHud

        win = Win32HoneycombHud(
            state_provider=self._state_provider,
            action_handler=self._action_handler,
            position_handler=self._position_handler,
        )
        ok = win.start()
        if ok:
            self._window = win
        return ok

    def publish(self, _state: dict[str, Any] | None = None) -> None:
        if self._window is not None:
            self._window.request_redraw()

    def stop(self) -> None:
        if self._window is not None:
            self._window.stop()
            self._window = None
