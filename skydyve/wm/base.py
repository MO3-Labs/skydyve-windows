"""Window-manager provider abstractions and data types."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class ProviderError(RuntimeError):
    """Raised when a WM provider operation fails."""


class ProviderUnavailable(ProviderError):
    """Raised when a provider is not available on the current desktop."""


@dataclass
class WmWindow:
    wm_id: str
    provider: str = "base"
    pid: int = 0
    app: str = ""
    title: str = ""
    rect: tuple[int, int, int, int] | None = None
    workspace: int | None = None
    minimized: bool = False
    fullscreen: bool = False
    above: bool = False
    below: bool = False
    window_type: str = ""
    stack_index: int | None = None
    focused: bool = False
    stable_seq: int | None = None
    app_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["rect"] = list(self.rect) if self.rect else None
        return d


@dataclass
class PlacementResult:
    ok: bool = False
    provider: str = ""
    mode: str = ""
    stackIndex: int | None = None
    focusPreserved: bool | None = None
    verified: bool = False
    degraded: bool = False
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_CAP_KEYS = (
    "list",
    "stacking",
    "lower",
    "focus",
    "focus_no_raise",
    "restore_focus",
    "events",
    "arm_launch",
    "keep_below",
)


class WindowManagerProvider:
    """Abstract window-manager provider (EOH/compositor) contract."""

    name = "base"
    is_native = False

    def capabilities(self) -> dict[str, bool]:
        return {k: False for k in _CAP_KEYS}

    def available(self) -> bool:
        return False

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "available": self.available(),
            "capabilities": self.capabilities(),
            "connected": self.available(),
            "stackKnown": bool(self.available() and self.capabilities().get("stacking")),
            "bridge": None,
        }

    # --- window enumeration
    def list_windows(self) -> list[WmWindow]:
        raise ProviderUnavailable(f"{self.name}: list_windows not supported")

    def focused_window(self) -> WmWindow | None:
        for w in self.list_windows():
            if w.focused:
                return w
        return None

    def current_stack(self) -> list[str]:
        return [w.wm_id for w in sorted(self.list_windows(), key=lambda x: x.stack_index if x.stack_index is not None else 1_000_000)]

    # --- z-order / focus
    def lower(self, wm_id: str) -> bool:
        raise ProviderUnavailable(f"{self.name}: lower not supported")

    def focus(self, wm_id: str) -> bool:
        raise ProviderUnavailable(f"{self.name}: focus not supported")

    def focus_no_raise(self, wm_id: str, ttl_ms: int = 0) -> tuple[bool, str]:
        return False, "unsupported"

    def restore_focus(self, wm_id: str) -> bool:
        raise ProviderUnavailable(f"{self.name}: restore_focus not supported")

    # --- background launch / keep-below watch
    def arm_background_launch(
        self,
        pid: int,
        ttl_ms: int = 3000,
        restore_focus_id: str | None = None,
    ) -> str | None:
        return None

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str | None:
        return None

    def release_below(self, token: str) -> bool:
        return False

    def cancel(self, token: str) -> bool:
        return self.release_below(token)

    # --- events
    def drain_events(self) -> list[dict[str, Any]]:
        return []
