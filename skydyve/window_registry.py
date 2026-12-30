"""Persistent stable window identity registry (monotonic w<n> ids + tombstones)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from skydyve.config import WINDOW_REGISTRY_PATH, _atomic_write_text


@dataclass
class WindowRecord:
    id: str
    provider: str | None = None
    wm_id: str | None = None
    stable_seq: int | None = None
    atspi_key: str | None = None
    pid: int = 0
    app: str = ""
    title: str = ""
    first_seen: float = 0.0
    last_seen: float = 0.0
    closed_at: float | None = None
    tombstone: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WindowRecord":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


class StableWindowRegistry:
    """Thread-safe persistent registry that allocates never-reused ``w<n>`` ids."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else WINDOW_REGISTRY_PATH
        self._lock = threading.RLock()
        self._next_id = 1
        self._records: dict[str, WindowRecord] = {}
        self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        with self._lock:
            try:
                if self.path.is_file():
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        nxt = raw.get("next_id")
                        if isinstance(nxt, int) and nxt >= 1:
                            self._next_id = nxt
                        for rid, rec in (raw.get("records") or {}).items():
                            if isinstance(rec, dict):
                                rec.setdefault("id", rid)
                                self._records[str(rid)] = WindowRecord.from_dict(rec)
                        # Guard against a corrupted next_id lower than any allocated id
                        for rid in self._records:
                            if rid.startswith("w") and rid[1:].isdigit():
                                self._next_id = max(self._next_id, int(rid[1:]) + 1)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                pass

    def _save(self) -> None:
        data = {
            "next_id": self._next_id,
            "records": {rid: rec.to_dict() for rid, rec in self._records.items()},
        }
        try:
            _atomic_write_text(self.path, json.dumps(data, indent=2) + "\n", mode=0o600)
        except OSError:
            pass

    # ------------------------------------------------------------------ queries
    def get(self, window_id: str) -> WindowRecord | None:
        with self._lock:
            rec = self._records.get(str(window_id))
            return WindowRecord.from_dict(rec.to_dict()) if rec else None

    def is_gone(self, window_id: str) -> bool:
        with self._lock:
            rec = self._records.get(str(window_id))
            return bool(rec and rec.tombstone)

    def all_records(self, *, include_tombstones: bool = False) -> list[WindowRecord]:
        with self._lock:
            out = [
                WindowRecord.from_dict(r.to_dict())
                for r in self._records.values()
                if include_tombstones or not r.tombstone
            ]
            return out

    # ------------------------------------------------------------------ mutation
    def _find_existing(
        self,
        *,
        provider: str | None,
        wm_id: str | None,
        stable_seq: int | None,
        atspi_key: str | None,
    ) -> WindowRecord | None:
        active = [r for r in self._records.values() if not r.tombstone]
        if provider and wm_id:
            for r in active:
                if r.provider == provider and r.wm_id == wm_id:
                    return r
        if provider and stable_seq is not None:
            for r in active:
                if r.provider == provider and r.stable_seq == stable_seq:
                    return r
        if wm_id and not provider:
            for r in active:
                if r.wm_id == wm_id:
                    return r
        if atspi_key:
            for r in active:
                if r.atspi_key == atspi_key:
                    return r
        return None

    def resolve_or_create(
        self,
        *,
        provider: str | None = None,
        wm_id: str | None = None,
        stable_seq: int | None = None,
        atspi_key: str | None = None,
        pid: int = 0,
        app: str = "",
        title: str = "",
    ) -> WindowRecord:
        """Find an existing active record by resolution keys or allocate a new monotonic id."""
        now = time.time()
        with self._lock:
            rec = self._find_existing(
                provider=provider, wm_id=wm_id, stable_seq=stable_seq, atspi_key=atspi_key
            )
            if rec is not None:
                changed = False
                if provider and rec.provider != provider:
                    rec.provider = provider
                    changed = True
                if wm_id and rec.wm_id != wm_id:
                    rec.wm_id = wm_id
                    changed = True
                if stable_seq is not None and rec.stable_seq != stable_seq:
                    rec.stable_seq = stable_seq
                    changed = True
                if atspi_key and not rec.atspi_key:
                    rec.atspi_key = atspi_key
                    changed = True
                if pid and rec.pid != pid:
                    rec.pid = pid
                    changed = True
                if app and rec.app != app:
                    rec.app = app
                    changed = True
                if title and rec.title != title:
                    rec.title = title
                    changed = True
                rec.last_seen = now
                if changed or True:
                    self._save()
                return WindowRecord.from_dict(rec.to_dict())

            rid = f"w{self._next_id}"
            self._next_id += 1
            rec = WindowRecord(
                id=rid,
                provider=provider,
                wm_id=wm_id,
                stable_seq=stable_seq,
                atspi_key=atspi_key,
                pid=int(pid or 0),
                app=app or "",
                title=title or "",
                first_seen=now,
                last_seen=now,
            )
            self._records[rid] = rec
            self._save()
            return WindowRecord.from_dict(rec.to_dict())

    def update(self, window_id: str, **fields: Any) -> WindowRecord | None:
        with self._lock:
            rec = self._records.get(str(window_id))
            if rec is None:
                return None
            for k, v in fields.items():
                if hasattr(rec, k) and k != "id":
                    setattr(rec, k, v)
            rec.last_seen = time.time()
            self._save()
            return WindowRecord.from_dict(rec.to_dict())

    def mark_gone(self, window_id: str) -> WindowRecord | None:
        """Tombstone a window id; the id is never reused."""
        with self._lock:
            rec = self._records.get(str(window_id))
            if rec is None:
                return None
            if not rec.tombstone:
                rec.tombstone = True
                rec.closed_at = time.time()
                self._save()
            return WindowRecord.from_dict(rec.to_dict())

    def clear(self) -> None:
        """Explicit uninstall reset barrier (never called during normal operation)."""
        with self._lock:
            self._records.clear()
            self._next_id = max(self._next_id, 1)
            self._save()
