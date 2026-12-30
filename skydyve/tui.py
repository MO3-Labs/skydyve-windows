"""Windows Console VT/mouse interactive installer TUI with automatic --plain fallback."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Any, Callable

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import is_valid_handle, kernel32

STD_INPUT_HANDLE = 0xFFFFFFF6   # -10
STD_OUTPUT_HANDLE = 0xFFFFFFF5  # -11

ENABLE_PROCESSED_OUTPUT = 0x0001
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
ENABLE_MOUSE_INPUT = 0x0010
ENABLE_WINDOW_INPUT = 0x0008
ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080
ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200


def enable_windows_vt_mode() -> tuple[bool, int | None, int | None]:
    """Enable Windows Virtual Terminal output & mouse input modes; returns (ok, old_in, old_out)."""
    if not IS_WINDOWS or kernel32 is None:
        return False, None, None
    h_out = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
    h_in = kernel32.GetStdHandle(STD_INPUT_HANDLE)
    if not is_valid_handle(h_out) or not is_valid_handle(h_in):
        return False, None, None
    old_out = wintypes.DWORD(0)
    old_in = wintypes.DWORD(0)
    if not kernel32.GetConsoleMode(wintypes.HANDLE(h_out), ctypes.byref(old_out)):
        return False, None, None
    if not kernel32.GetConsoleMode(wintypes.HANDLE(h_in), ctypes.byref(old_in)):
        return False, None, None

    new_out = int(old_out.value) | ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING
    new_in = (int(old_in.value) | ENABLE_VIRTUAL_TERMINAL_INPUT | ENABLE_MOUSE_INPUT | ENABLE_WINDOW_INPUT | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
    ok_out = bool(kernel32.SetConsoleMode(wintypes.HANDLE(h_out), new_out))
    kernel32.SetConsoleMode(wintypes.HANDLE(h_in), new_in)
    return ok_out, int(old_in.value), int(old_out.value)


def restore_windows_console_mode(old_in: int | None, old_out: int | None) -> None:
    if not IS_WINDOWS or kernel32 is None:
        return
    if old_out is not None:
        h_out = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if is_valid_handle(h_out):
            kernel32.SetConsoleMode(wintypes.HANDLE(h_out), int(old_out))
    if old_in is not None:
        h_in = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        if is_valid_handle(h_in):
            kernel32.SetConsoleMode(wintypes.HANDLE(h_in), int(old_in))


def can_run_tui() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def render_tui_frame(title: str, steps: list[dict[str, Any]], *, selected: int = 0) -> str:
    """Render a crisp B&W terminal frame for install/uninstall progress."""
    lines = [
        "\x1b[2J\x1b[H",
        "╔══════════════════════════════════════════════════════════════╗",
        f"║  {title:<58}  ║",
        "╠══════════════════════════════════════════════════════════════╣",
    ]
    for i, st in enumerate(steps):
        marker = "▸" if i == selected else " "
        icon = {"done": "[OK]", "running": "[..]", "fail": "[!!]", "skip": "[--]"}.get(str(st.get("status")), "[  ]")
        label = str(st.get("label") or "")[:48]
        lines.append(f"║ {marker} {icon} {label:<53} ║")
    lines.append("╚══════════════════════════════════════════════════════════════╝")
    lines.append("  Enter: Continue   q: Quit   (SGR-1006 VT Mouse Enabled)")
    return "\n".join(lines) + "\n"


def run_install_tui(
    title: str,
    steps: list[dict[str, Any]],
    runner: Callable[[Callable[[int, str, str], None]], dict[str, Any]],
    *,
    plain: bool = False,
) -> dict[str, Any]:
    """Run an install/uninstall workflow in VT TUI mode or plain text fallback."""
    use_tui = (not plain) and can_run_tui()
    old_in = old_out = None
    if use_tui:
        ok_vt, old_in, old_out = enable_windows_vt_mode()
        use_tui = ok_vt

    def _on_progress(idx: int, status: str, detail: str = "") -> None:
        if 0 <= idx < len(steps):
            steps[idx]["status"] = status
            if detail:
                steps[idx]["detail"] = detail
        if use_tui:
            sys.stdout.write(render_tui_frame(title, steps, selected=idx))
            sys.stdout.flush()
        else:
            lbl = steps[idx]["label"] if 0 <= idx < len(steps) else ""
            sys.stdout.write(f"[{status.upper()}] {lbl}" + (f" — {detail}" if detail else "") + "\n")
            sys.stdout.flush()

    try:
        if use_tui:
            sys.stdout.write("\x1b[?1049h\x1b[?1000h\x1b[?1006h")
            sys.stdout.write(render_tui_frame(title, steps, selected=0))
            sys.stdout.flush()
        return runner(_on_progress)
    finally:
        if use_tui:
            sys.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?1049l")
            sys.stdout.flush()
            restore_windows_console_mode(old_in, old_out)
