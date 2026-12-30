"""Windows process activity source using CreateToolhelp32Snapshot + GetProcessTimes."""

from __future__ import annotations

import threading
import time
from typing import Any

from skydyve.win32.system import snapshot_processes


class ProcsSource:
    """Periodically polls tracked PIDs for busy/exit state via Win32 Toolhelp."""

    def __init__(self, world: Any, *, interval: float = 0.5) -> None:
        self.world = world
        self.interval = max(0.15, float(interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._prev: dict[int, tuple[float, int]] = {}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="skydyve-ctx-procs", daemon=True)
        self._thread.start()
        self.world.set_source_health("procs", True, "win32-toolhelp")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def sample_once(self) -> list[dict[str, Any]]:
        tracked = set(self.world.tracked_pids())
        if not tracked:
            return []
        now = time.monotonic()
        rows = snapshot_processes()
        by_pid = {int(r["pid"]): r for r in rows}
        busy: list[dict[str, Any]] = []
        for pid in list(tracked):
            row = by_pid.get(pid)
            if row is None:
                self._prev.pop(pid, None)
                self.world.publish("procs", "proc.exited", {"pid": pid})
                continue
            cur_ticks = int(row.get("_cpu100ns", 0))
            prev = self._prev.get(pid)
            self._prev[pid] = (now, cur_ticks)
            cpu = 0.0
            if prev is not None and now > prev[0] and cur_ticks >= prev[1]:
                cpu = ((cur_ticks - prev[1]) / 1e7) / (now - prev[0]) * 100.0
            if cpu >= 15.0:
                busy.append({"pid": pid, "comm": row.get("comm", ""), "cpu": round(cpu, 1), "rss": row.get("rss", 0)})
        self.world.set_busy(busy)
        return busy

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample_once()
                self.world.set_source_health("procs", True, "win32-toolhelp")
            except Exception as exc:
                self.world.set_source_health("procs", False, str(exc))
            self._stop.wait(self.interval)
