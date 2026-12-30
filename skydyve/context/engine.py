"""ContextEngine: owns WorldModel, Windows sources, health, and event-driven waits."""

from __future__ import annotations

import threading
import time
from typing import Any

from skydyve.config import load_settings
from skydyve.context.sources.browser_source import BrowserSource
from skydyve.context.sources.procs_source import ProcsSource
from skydyve.context.sources.uia_source import UiaSource
from skydyve.context.sources.win32_system_source import Win32SystemSource
from skydyve.context.sources.wm_source import WmSource
from skydyve.context.world import WorldModel


class ContextEngine:
    """Coordinates live Windows desktop event sources and exposes snapshot/status helpers."""

    def __init__(
        self,
        *,
        wm_provider: Any = None,
        registration: Any = None,
        browser: Any = None,
        workspace: Any = None,
        settings: dict[str, Any] | None = None,
        start_sources: bool = True,
    ) -> None:
        self.settings = dict(settings) if settings is not None else load_settings()
        self.wm_provider = wm_provider
        self.registration = registration
        self.browser = browser
        self.workspace = workspace
        self._start_sources = start_sources
        self._max_events = int(self.settings.get("contextMaxEvents", 1000) or 1000)
        reconcile_ms = int(self.settings.get("contextReconcileMs", 1000) or 1000)
        procs_ms = int(self.settings.get("contextProcsIntervalMs", 500) or 500)
        self.world = WorldModel(max_events=self._max_events)
        self.wm_source: WmSource | None = None
        self.uia_source: UiaSource | None = None
        self.browser_source: BrowserSource | None = None
        self.procs_source: ProcsSource | None = None
        self.system_source: Win32SystemSource | None = None
        self._started = False
        self._lock = threading.RLock()
        self._last_publish_mono = time.monotonic()
        if self.wm_provider is not None:
            self.wm_source = WmSource(
                self.wm_provider,
                self.world,
                self.registration,
                interval=max(0.1, reconcile_ms / 1000.0),
                extra_providers=self._extra_wm_providers,
            )
        self.procs_source = ProcsSource(self.world, interval=max(0.1, procs_ms / 1000.0))
        self.uia_source = UiaSource(self.world)
        self.system_source = Win32SystemSource(self.world)
        if browser is not None:
            self.browser_source = BrowserSource(browser, self.world)

    def _extra_wm_providers(self) -> list[tuple[str, Any]]:
        if self.workspace is None:
            return []
        try:
            prov = self.workspace.provider()
        except Exception:
            prov = None
        if prov is None:
            return []
        return [("workspace:win32", prov)]

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        if not self._start_sources:
            return
        if self.wm_source is not None:
            try:
                self.wm_source.reconcile()
            except Exception as exc:
                self.world.set_source_health("wm", False, str(exc))
            self.wm_source.start()
        for name, src in (
            ("procs", self.procs_source),
            ("uia", self.uia_source),
            ("system", self.system_source),
            ("browser", self.browser_source),
        ):
            if src is not None:
                try:
                    src.start()
                except Exception as exc:
                    self.world.set_source_health(name, False, str(exc))

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
        for src in (self.wm_source, self.procs_source, self.uia_source, self.system_source, self.browser_source):
            if src is not None:
                try:
                    src.stop()
                except Exception:
                    pass

    @property
    def started(self) -> bool:
        return self._started

    def publish(self, source: str, event_type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        self._last_publish_mono = time.monotonic()
        return self.world.publish(source, event_type, data or {})

    def set_target(self, target: dict[str, Any] | None) -> None:
        self.world.set_target(target)
        if target and target.get("pid"):
            try:
                self.world.track_pid(int(target["pid"]))
            except (TypeError, ValueError):
                pass

    def track_pid(self, pid: int) -> None:
        self.world.track_pid(pid)

    def refresh(self) -> list[Any]:
        if self.wm_source is not None:
            try:
                return self.wm_source.reconcile()
            except Exception:
                return []
        return []

    def status(self) -> dict[str, Any]:
        health = self.world.health()
        sources = {name: bool(info.get("healthy")) for name, info in (health.get("sources") or {}).items()}
        wm_info: dict[str, Any] = {"provider": None, "connected": False, "stackKnown": False}
        if self.wm_provider is not None:
            try:
                st = self.wm_provider.status()
                wm_info = {
                    "provider": st.get("provider"),
                    "connected": bool(st.get("connected")),
                    "stackKnown": bool(st.get("stackKnown")),
                }
            except Exception:
                pass
        last_activity = max(self._last_publish_mono, self.world.last_activity_mono())
        lag_ms = max(0.0, (time.monotonic() - last_activity) * 1000.0)
        return {
            "cursor": self.world.seq,
            "started": self._started,
            "eventCount": self.world.event_count(),
            "maxEvents": self.world.max_events,
            "lagMs": round(lag_ms, 1),
            "health": {
                "wm": wm_info,
                "sources": sources,
                "details": health.get("sources") or {},
            },
        }

    def context_snapshot(
        self,
        *,
        since: int | None = None,
        include: list[str] | None = None,
        max_events: int = 50,
        target: dict[str, Any] | None = None,
        window_filter: str | None = None,
    ) -> dict[str, Any]:
        max_events = max(1, min(200, int(max_events or 50)))
        include_set = {str(i).strip().lower() for i in (include or []) if str(i).strip()}
        want = lambda name: not include_set or name in include_set  # noqa: E731
        if self.wm_source is not None and not self._started:
            self.refresh()
        snap = self.world.snapshot(since=since, max_events=max_events)
        state = self.world.get_state()
        write_cursor = snap["cursor"]
        focus = state.get("focused")
        eff_target = target if target is not None else state.get("target")
        if isinstance(eff_target, dict):
            wins = state.get("windows") or []
            match = next((w for w in wins if isinstance(w, dict) and w.get("id") == eff_target.get("id")), None)
            if match is not None:
                eff_target = {
                    **eff_target,
                    "app": match.get("app") or eff_target.get("app"),
                    "title": match.get("title") or eff_target.get("title"),
                    "focusedByUser": bool(match.get("focused")),
                    "stackIndex": match.get("stackIndex"),
                    "occluded": bool(match.get("occluded")),
                    "minimized": bool(match.get("minimized")),
                    "hiddenWorkspace": bool(match.get("hiddenWorkspace")),
                    "wmId": match.get("wmId"),
                    "pid": match.get("pid"),
                    "gone": False,
                }
            else:
                eff_target = {**eff_target, "gone": True}
        events = snap["events"]
        if window_filter:
            wf = str(window_filter).lower()
            events = [
                e
                for e in events
                if wf in str(e.get("window", "")).lower()
                or wf in str(e.get("type", "")).lower()
                or wf in str(e.get("summary", "")).lower()
            ]
        ctx: dict[str, Any] = {"ok": True, "cursor": write_cursor}
        ctx["target"] = eff_target
        if want("focus"):
            ctx["focused"] = focus
        if want("stack") or "window" in include_set or "windows" in include_set:
            wins = state.get("windows") or []
            stack = [
                {
                    "id": w.get("id"),
                    "app": w.get("app"),
                    "title": w.get("title"),
                    "stackIndex": w.get("stackIndex"),
                    "focused": bool(w.get("focused")),
                    "focusedByUser": bool(w.get("focused")),
                    "occluded": bool(w.get("occluded")),
                    "minimized": bool(w.get("minimized")),
                    "hiddenWorkspace": bool(w.get("hiddenWorkspace")),
                    "workspace": w.get("workspace"),
                    "wmId": w.get("wmId"),
                    "capabilities": w.get("capabilities"),
                }
                for w in wins
                if isinstance(w, dict)
            ]
            stack.sort(key=lambda w: (w.get("stackIndex") is None, w.get("stackIndex") if w.get("stackIndex") is not None else 999999))
            ctx["stack"] = stack
        if want("dialogs"):
            ctx["dialogs"] = state.get("dialogs") or []
        if want("busy"):
            ctx["busy"] = state.get("busy") or []
        if want("browser"):
            ctx["browser"] = state.get("browser") or {"tabs": []}
        if want("system"):
            ctx["system"] = state.get("system") or {}
        if not include_set or "events" in include_set:
            ctx["events"] = events
        status = self.status()
        health = status.get("health") or {}
        ctx["health"] = {"wm": health.get("wm"), "sources": health.get("sources")}
        return ctx
