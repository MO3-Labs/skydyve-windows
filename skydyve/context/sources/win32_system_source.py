"""Windows system power/session state source for ContextEngine."""

from __future__ import annotations

import threading
from typing import Any

from skydyve.win32.system import get_power_status


class Win32SystemSource:
    """Tracks Windows AC/battery state into WorldModel."""

    def __init__(self, world: Any, *, interval: float = 15.0) -> None:
        self.world = world
        self.interval = max(2.0, float(interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.sample_once()
        self._thread = threading.Thread(target=self._loop, name="skydyve-ctx-sys", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def sample_once(self) -> None:
        try:
            pwr = get_power_status()
            if pwr.get("available"):
                self.world.update_system_flags(
                    {
                        "onBattery": pwr.get("onBattery"),
                        "batteryPercent": pwr.get("percentage"),
                        "powerState": pwr.get("state"),
                    }
                )
            self.world.set_source_health("system", True, "win32")
        except Exception as exc:
            self.world.set_source_health("system", False, str(exc))

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.interval)
            if not self._stop.is_set():
                self.sample_once()
