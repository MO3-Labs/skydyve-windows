"""Thread-safe live desktop world model with sequenced event ring buffer and condition wakeups."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "cookies",
        "headers",
        "header",
        "body",
        "postdata",
        "post_data",
        "credential",
        "passphrase",
    }
)
_MAX_STR = 200
_MAX_DEPTH = 4


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clip(value: str, limit: int = _MAX_STR) -> str:
    return value if len(value) <= limit else value[: limit - 3] + "..."


def sanitize_value(key: str, value: Any, *, depth: int = 0, role_hint: str = "") -> Any:
    """Redact sensitive fields, clip strings, and bound nesting depth."""
    low = key.lower()
    if low in _SENSITIVE_KEYS or any(tok in low for tok in ("password", "passwd", "secret", "token", "cookie")):
        return "<redacted>"
    if low == "clipboard":
        return "<hash:" + hashlib.sha256(str(value).encode("utf-8", errors="replace")).hexdigest()[:12] + ">"
    if depth > _MAX_DEPTH:
        return "<max-depth>"
    if isinstance(value, str):
        if role_hint == "password" and low in ("value", "text", "name"):
            return "<redacted>"
        return _clip(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        new_role = str(value.get("role") or value.get("tag") or role_hint or "").lower()
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:40]:
            out[str(k)] = sanitize_value(str(k), v, depth=depth + 1, role_hint=new_role)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_value(key, v, depth=depth + 1, role_hint=role_hint) for v in list(value)[:60]]
    return _clip(str(value))


class WorldModel:
    """Shared live desktop state plus ordered event log used by `context` and `wait_for`."""

    def __init__(
        self,
        *,
        max_events: int = 1000,
        coalesce_ms: int = 100,
        clock: Any = time.monotonic,
    ) -> None:
        self.max_events = max(50, int(max_events or 1000))
        self.coalesce_ms = max(0, int(coalesce_ms))
        self._clock = clock
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._events: deque[dict[str, Any]] = deque(maxlen=self.max_events)
        self._coalesced: dict[tuple[str, str], tuple[float, int]] = {}
        self.seq = 0
        self._state: dict[str, Any] = {
            "target": None,
            "focused": None,
            "windows": [],
            "dialogs": [],
            "busy": [],
            "browser": {"tabs": []},
            "system": {},
        }
        self._health: dict[str, dict[str, Any]] = {}
        self._tracked_pids: set[int] = set()
        self._last_event_at: float | None = None
        self._last_activity_mono: float = float(clock())

    # ------------------------------------------------------------------ activity
    def touch(self) -> None:
        with self._lock:
            self._last_activity_mono = float(self._clock())

    def last_activity_mono(self) -> float:
        with self._lock:
            return self._last_activity_mono

    # ------------------------------------------------------------------ state
    def update_state(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                self._state[k] = sanitize_value(k, v)
            self._last_activity_mono = float(self._clock())
            self._cond.notify_all()

    def get_state(self, key: str | None = None) -> Any:
        with self._lock:
            if key is None:
                return {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v) for k, v in self._state.items()}
            val = self._state.get(key)
            if isinstance(val, list):
                return list(val)
            if isinstance(val, dict):
                return dict(val)
            return val

    def set_target(self, target: dict[str, Any] | None) -> None:
        with self._lock:
            self._state["target"] = sanitize_value("target", target) if target else None
            self._last_activity_mono = float(self._clock())
            self._cond.notify_all()

    def set_source_health(self, source: str, healthy: bool, detail: str = "") -> None:
        with self._lock:
            self._health[source] = {
                "healthy": bool(healthy),
                "detail": _clip(detail, 120),
                "ts": _utc_now(),
            }
            self._last_activity_mono = float(self._clock())
            self._cond.notify_all()

    def source_health(self) -> dict[str, Any]:
        with self._lock:
            return {k: dict(v) for k, v in self._health.items()}

    def health(self) -> dict[str, Any]:
        with self._lock:
            sources = {k: dict(v) for k, v in self._health.items()}
            return {"sources": sources}

    def set_dialogs(self, dialogs: list[dict[str, Any]]) -> None:
        with self._lock:
            self._state["dialogs"] = sanitize_value("dialogs", dialogs)

    def track_pid(self, pid: int) -> None:
        if pid and pid > 0:
            with self._lock:
                self._tracked_pids.add(int(pid))

    def tracked_pids(self) -> list[int]:
        with self._lock:
            return sorted(self._tracked_pids)

    # ------------------------------------------------------------------ events
    def publish(self, source: str, type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = sanitize_value("data", data or {})
        if not isinstance(payload, dict):
            payload = {"value": payload}
        with self._lock:
            self.seq += 1
            seq = self.seq
            now = self._clock()
            event: dict[str, Any] = {
                "seq": seq,
                "ts": _utc_now(),
                "source": source,
                "type": type,
            }
            event.update(payload)
            if "summary" in event and isinstance(event["summary"], str):
                event["summary"] = _clip(event["summary"])
            # Coalesce repeated (window, topic/type) events within coalesce window by
            # mutating the previous matching event and keeping ring size bounded.
            coalesce_key = (
                str(event.get("window") if event.get("window") is not None else event.get("wmId") or ""),
                str(event.get("topic") or type),
            )
            if self.coalesce_ms > 0 and event.get("window") is not None:
                prev_ref = self._coalesced.get(coalesce_key)
                if prev_ref is not None and (now - prev_ref[0]) * 1000.0 <= self.coalesce_ms:
                    prev_seq = prev_ref[1]
                    for e in reversed(self._events):
                        if e.get("seq") == prev_seq:
                            e.update(event)
                            e["coalesced"] = int(e.get("coalesced", 1)) + 1
                            self._coalesced[coalesce_key] = (now, seq)
                            self._last_event_at = now
                            self._cond.notify_all()
                            return dict(e)
                            break
                self._coalesced[coalesce_key] = (now, seq)
            self._events.append(event)
            self._last_event_at = now
            self._last_activity_mono = float(now)
            # Prune coalesce map opportunistically
            if len(self._coalesced) > 500:
                self._coalesced = {
                    k: v for k, v in self._coalesced.items() if (now - v[0]) * 1000.0 <= max(1000, self.coalesce_ms * 10)
                }
            self._cond.notify_all()
            return dict(event)

    def events_since(
        self,
        since: int | None = None,
        *,
        limit: int = 50,
        types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._events)
        if since is not None:
            items = [e for e in items if int(e.get("seq", 0)) > int(since)]
        if types:
            pref = tuple(types)
            items = [e for e in items if str(e.get("type", "")).startswith(pref)]
        if limit and len(items) > limit:
            items = items[-limit:]
        return [dict(e) for e in items]

    def event_count(self) -> int:
        with self._lock:
            return len(self._events)

    def wait_for_change(self, since: int, timeout: float) -> bool:
        """Block until seq advances past `since` or timeout elapses."""
        deadline = self._clock() + max(0.0, timeout)
        with self._lock:
            if self.seq > since:
                return True
            while self.seq <= since:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return self.seq > since
                self._cond.wait(timeout=min(remaining, 0.25))
            return True

    def wake_all(self) -> None:
        with self._lock:
            self._cond.notify_all()

    # ------------------------------------------------------------------ snapshots
    def snapshot(
        self,
        *,
        since: int | None = None,
        include: list[str] | None = None,
        max_events: int = 50,
    ) -> dict[str, Any]:
        inc = set(include) if include else None
        with self._lock:
            cursor = self.seq
            state = self.get_state()
            events = [e for e in self._events if since is None or int(e.get("seq", 0)) > int(since)]
            if len(events) > max_events:
                events = events[-max_events:]
            health_snapshot = self.health()
        return {"cursor": cursor, "state": state, "events": [dict(e) for e in events], "health": health_snapshot, "include": sorted(inc) if inc else None}

    def recent_types(self, since: int = 0, limit: int = 50) -> list[str]:
        return [str(e.get("type")) for e in self.events_since(since, limit=limit)]
