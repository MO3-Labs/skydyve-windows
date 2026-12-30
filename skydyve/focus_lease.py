"""Idle-gated, time-bounded keyboard focus lease (never used while the user is active)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any


class LeaseDenied(RuntimeError):
    """Raised when a focus lease cannot be acquired safely."""

    def __init__(self, reason: str, *, code: str = "denied") -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass
class LeaseGrant:
    token: str
    target: str
    previous: str | None
    ttl_ms: int
    method: str
    granted_at: float = field(default_factory=time.monotonic)
    released: bool = False
    aborted: bool = False


class FocusLeaseManager:
    """Acquire a short-lived no-raise keyboard focus lease only when the user is idle."""

    def __init__(
        self,
        provider: Any,
        user_guard: Any,
        *,
        idle_ms: int = 1500,
        max_ms: int = 3000,
        clock: Any = time.monotonic,
    ) -> None:
        self.provider = provider
        self.user_guard = user_guard
        self.idle_ms = max(200, int(idle_ms or 1500))
        self.max_ms = max(300, min(6000, int(max_ms or 3000)))
        self._clock = clock
        self._lock = threading.RLock()
        self._current: LeaseGrant | None = None
        self._seq = 0

    def available(self) -> tuple[bool, str]:
        if self.provider is None:
            return False, "no-wm-provider"
        try:
            if not self.provider.available():
                return False, "wm-provider-unavailable"
            caps = self.provider.capabilities()
        except Exception:
            return False, "wm-provider-error"
        if not caps.get("focus_no_raise"):
            return False, "focus_no_raise-unsupported"
        return True, "ok"

    def acquire(self, target: str, previous: str | None = None) -> LeaseGrant:
        ok, reason = self.available()
        if not ok:
            raise LeaseDenied(f"Focus lease unavailable: {reason}", code="unsupported")
        # Never lease while the user is active; check idle threshold ourselves as well.
        is_active, idle_ms = False, None
        if self.user_guard is not None:
            try:
                is_active, idle_ms = self.user_guard.is_user_active()
            except Exception:
                is_active, idle_ms = True, 0
        if is_active:
            raise LeaseDenied("User is currently active; focus lease denied.", code="user_active")
        if idle_ms is not None and idle_ms < self.idle_ms:
            raise LeaseDenied(
                f"User idle {idle_ms}ms < {self.idle_ms}ms threshold; focus lease denied.",
                code="user_active",
            )
        ttl = self.max_ms
        try:
            granted, method = self.provider.focus_no_raise(str(target), ttl_ms=ttl)
        except Exception as exc:
            raise LeaseDenied(f"FocusNoRaise failed: {exc}", code="failed") from exc
        if not granted:
            raise LeaseDenied(f"FocusNoRaise refused: {method}", code=str(method or "refused"))
        with self._lock:
            self._seq += 1
            grant = LeaseGrant(
                token=f"lease-{self._seq}",
                target=str(target),
                previous=str(previous) if previous else None,
                ttl_ms=ttl,
                method=method,
                granted_at=self._clock(),
            )
            self._current = grant
        return grant

    def validate(self, grant: LeaseGrant) -> bool:
        """Return True while lease remains valid (TTL not expired and user idle)."""
        if grant.released or grant.aborted:
            return False
        elapsed_ms = (self._clock() - grant.granted_at) * 1000.0
        if elapsed_ms >= grant.ttl_ms:
            grant.aborted = True
            return False
        if self.user_guard is not None:
            try:
                active, idle_ms = self.user_guard.is_user_active()
            except Exception:
                active, idle_ms = True, 0
            if active or (idle_ms is not None and idle_ms < 50):
                grant.aborted = True
                return False
        return True

    def release(self, grant: LeaseGrant | None = None) -> bool:
        with self._lock:
            target = grant or self._current
            if target is None or target.released:
                return False
            target.released = True
            if self._current is target:
                self._current = None
        restored = False
        if target.previous and self.provider is not None:
            try:
                restored = bool(self.provider.restore_focus(target.previous))
            except Exception:
                restored = False
        return restored

    def status(self) -> dict[str, Any]:
        ok, reason = self.available()
        with self._lock:
            cur = self._current
            return {
                "available": ok,
                "reason": reason,
                "idleMs": self.idle_ms,
                "maxMs": self.max_ms,
                "active": bool(cur and not cur.released),
                "target": cur.target if cur else None,
            }
