"""Window-manager provider factory for Windows."""

from __future__ import annotations

import threading

from skydyve.wm.base import (
    PlacementResult,
    ProviderError,
    ProviderUnavailable,
    WindowManagerProvider,
    WmWindow,
)
from skydyve.wm.win32_wm import Win32WmProvider

__all__ = [
    "PlacementResult",
    "ProviderError",
    "ProviderUnavailable",
    "WindowManagerProvider",
    "WmWindow",
    "Win32WmProvider",
    "detect_provider",
    "get_default_provider",
    "reset_provider_cache",
]


def detect_provider() -> WindowManagerProvider:
    return Win32WmProvider()


_provider_lock = threading.Lock()
_default_provider: WindowManagerProvider | None = None


def get_default_provider() -> WindowManagerProvider:
    global _default_provider
    with _provider_lock:
        if _default_provider is None:
            _default_provider = detect_provider()
        return _default_provider


def reset_provider_cache() -> None:
    global _default_provider
    with _provider_lock:
        if _default_provider is not None and hasattr(_default_provider, "stop"):
            try:
                _default_provider.stop()
            except Exception:
                pass
        _default_provider = None
