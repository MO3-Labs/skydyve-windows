"""Windows UI Automation / Win32 accessibility health source for ContextEngine."""

from __future__ import annotations

from typing import Any

from skydyve.a11y.tree import get_a11y_status


class UiaSource:
    """Reports UIA/Win32 accessibility availability into WorldModel."""

    def __init__(self, world: Any) -> None:
        self.world = world
        self._started = False

    def start(self) -> None:
        self._started = True
        st = get_a11y_status()
        detail = "uia+win32" if st.get("uiaAvailable") else "win32-fallback"
        self.world.set_source_health("uia", bool(st.get("available")), detail)

    def stop(self) -> None:
        self._started = False
