"""Abstract desktop backend interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator


class BackendError(RuntimeError):
    """Raised when a desktop backend operation fails or requires pairing."""


class DesktopBackend(ABC):
    """Backend interface for desktop input, screenshots, clipboard, and notifications."""

    session_type: str = "unknown"

    @abstractmethod
    def connect(self, interactive: bool = False) -> dict[str, Any]:
        """Connect to the desktop backend. Non-interactive calls must not show prompts."""

    @abstractmethod
    def disconnect(self) -> None:
        """Disconnect and release backend resources."""

    @abstractmethod
    def status(self) -> dict[str, Any]:
        """Return current connection status and display metadata."""

    @contextmanager
    def session_lease(self) -> Iterator[None]:
        """Hold an active remote session for the duration of an operation or batch."""
        yield

    def release_session(self) -> bool:
        """Release any active remote session immediately if supported (keeps pairing token)."""
        return False

    @abstractmethod
    def pointer_move(self, x: float, y: float) -> None:
        """Move pointer to absolute screen coordinates."""

    def pointer_move_relative(self, dx: float, dy: float) -> None:
        """Move pointer by a relative (dx, dy) pixel offset."""
        raise BackendError("Relative pointer movement is not supported by this backend.")

    def pointer_move_smooth(
        self,
        x: float,
        y: float,
        steps: int = 12,
        duration_ms: int = 180,
    ) -> None:
        """Smoothly glide pointer to (x, y) (default falls back to instant move)."""
        self.pointer_move(x, y)

    @abstractmethod
    def pointer_button(self, button: str, pressed: bool) -> None:
        """Press or release a pointer button ('left', 'right', 'middle')."""

    def pointer_click(
        self,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        count: int = 1,
    ) -> None:
        """Move (if coords given) and click the pointer button `count` times."""
        if x is not None and y is not None:
            self.pointer_move(x, y)
        for _ in range(max(1, count)):
            self.pointer_button(button, True)
            self.pointer_button(button, False)

    @abstractmethod
    def pointer_scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
    ) -> None:
        """Scroll pointer wheel horizontally/vertically (optional target coords)."""

    @abstractmethod
    def pointer_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        steps: int = 10,
    ) -> None:
        """Drag from (x1, y1) to (x2, y2)."""

    @abstractmethod
    def key_combo(self, combo: str) -> None:
        """Press and release a key or shortcut combo such as 'Control+Shift+T'."""

    @abstractmethod
    def type_text(self, text: str, *, delay_ms: float | None = None) -> None:
        """Type literal text sequentially using keyboard events."""

    @abstractmethod
    def screenshot(
        self,
        output_path: Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        """Capture a PNG screenshot and return path + dimension/scale metadata."""

    @abstractmethod
    def clipboard_get(self) -> str:
        """Read current clipboard text."""

    @abstractmethod
    def clipboard_set(self, text: str) -> None:
        """Write text to the clipboard."""

    @abstractmethod
    def notify_handoff(
        self,
        handoff_id: str,
        message: str,
        on_continue: Callable[[], None],
    ) -> bool:
        """Display a desktop notification allowing the user to resume a handoff."""

    def remove_handoff_notification(self, handoff_id: str) -> None:
        """Dismiss a previously sent handoff notification if supported."""
