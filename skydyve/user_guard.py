"""User-priority input guard using Win32 GetLastInputInfo."""

from __future__ import annotations

import ctypes
import time
from typing import Any, Callable

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import kernel32
from skydyve.win32.types import LASTINPUTINFO
from skydyve.win32.user32 import user32


class UserActiveError(RuntimeError):
    """Raised when Skydyve yields shared pointer/keyboard input to an active user."""

    def __init__(self, message: str, idle_ms: int | None = None) -> None:
        super().__init__(message)
        self.idle_ms = idle_ms


def get_seat_idle_ms() -> int | None:
    """Return milliseconds since the last hardware input event via Win32 GetLastInputInfo."""
    if not IS_WINDOWS or user32 is None or kernel32 is None:
        return None
    try:
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        now_tick = int(kernel32.GetTickCount()) & 0xFFFFFFFF
        last_tick = int(lii.dwTime) & 0xFFFFFFFF
        return int((now_tick - last_tick) & 0xFFFFFFFF)
    except Exception:
        return None


class UserPriorityGuard:
    """Yields shared mouse/keyboard/focus control whenever the user is actively interacting."""

    def __init__(
        self,
        *,
        idle_provider: Callable[[], int | None] = get_seat_idle_ms,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        enabled: bool = True,
        idle_threshold_ms: int = 2000,
        yield_wait_seconds: float = 0.8,
    ) -> None:
        self._idle_provider = idle_provider
        self._clock = clock
        self._sleeper = sleeper
        self.enabled = bool(enabled)
        self.idle_threshold_ms = int(idle_threshold_ms)
        self.yield_wait_seconds = float(yield_wait_seconds)
        self._last_skydyve_input_ts: float = 0.0

    def mark_skydyve_input(self) -> None:
        """Record that Skydyve just injected input so it does not mistake its own events for user activity."""
        self._last_skydyve_input_ts = self._clock()

    def is_user_active(self) -> tuple[bool, int | None]:
        """Return (active, idle_ms) for real user input."""
        idle_ms = self._idle_provider()
        if idle_ms is None:
            return False, None
        now = self._clock()
        last_input_ts = now - (idle_ms / 1000.0)
        if idle_ms < self.idle_threshold_ms and last_input_ts > self._last_skydyve_input_ts + 0.15:
            return True, idle_ms
        return False, idle_ms

    def ensure_user_idle(self, force: bool = False) -> None:
        """Wait briefly for user input to pause, or raise UserActiveError to yield control."""
        if not self.enabled or force:
            return
        deadline = self._clock() + max(0.0, self.yield_wait_seconds)
        while True:
            active, idle_ms = self.is_user_active()
            if not active:
                return
            if self._clock() >= deadline:
                raise UserActiveError(
                    f"User is actively using the desktop (idle {idle_ms}ms); Skydyve yielded input priority.",
                    idle_ms=idle_ms,
                )
            self._sleeper(0.1)

    def wait_until_idle(
        self,
        required_idle_ms: int,
        *,
        timeout_seconds: float = 15.0,
        poll_seconds: float = 0.1,
    ) -> tuple[bool, int | None, bool]:
        """Wait until the real user has been idle for `required_idle_ms`."""
        required = max(0, int(required_idle_ms))
        deadline = self._clock() + max(0.0, float(timeout_seconds))
        prev_idle: int | None = None
        while True:
            idle_ms = self._idle_provider()
            active, effective_idle = self.is_user_active()
            if idle_ms is None:
                idle_ms = effective_idle
            cur = int(idle_ms) if idle_ms is not None else None
            if cur is not None and cur >= required:
                return True, cur, active
            if prev_idle is not None and cur is not None and cur + 50 < prev_idle:
                return False, cur, True
            if cur is not None:
                prev_idle = cur
            if self._clock() >= deadline:
                return False, cur, active
            self._sleeper(max(0.02, float(poll_seconds)))

    def status(self) -> dict[str, Any]:
        active, idle_ms = self.is_user_active()
        return {
            "enabled": self.enabled,
            "idleMs": idle_ms,
            "userActive": active,
            "idleThresholdMs": self.idle_threshold_ms,
            "yieldWaitSeconds": self.yield_wait_seconds,
        }
