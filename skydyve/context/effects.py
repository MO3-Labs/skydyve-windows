"""Measured before/after effect recorder wrapping mutating tool executions."""

from __future__ import annotations

import time
from typing import Any

from skydyve.context.world import WorldModel
from skydyve.placement import ZOrderMeter


class EffectRecorder:
    """Captures z-order/focus + recent context events around a mutating action."""

    def __init__(
        self,
        world: WorldModel,
        *,
        meter: ZOrderMeter | None = None,
        settle_ms: int = 200,
        sleep: Any = time.sleep,
    ) -> None:
        self.world = world
        self.meter = meter or ZOrderMeter()
        self.settle_ms = max(0, min(250, int(settle_ms or 0)))
        self._sleep = sleep

    def begin(self, provider: Any, target_id: str | None) -> dict[str, Any]:
        return {
            "seq": self.world.seq,
            "before": self.meter.snapshot(provider, target_id),
            "targetId": target_id,
        }

    def finish(
        self,
        before: dict[str, Any],
        provider: Any,
        target_id: str | None,
        result: dict[str, Any] | None = None,
        *,
        raised_override: bool | None = None,
        settle_ms: int | None = None,
    ) -> dict[str, Any]:
        settle = self.settle_ms if settle_ms is None else max(0, min(250, int(settle_ms)))
        if settle > 0:
            try:
                self._sleep(settle / 1000.0)
            except Exception:
                pass
        after = self.meter.snapshot(provider, target_id)
        diff = self.meter.diff(before.get("before") or {}, after, target_id, raised_override=raised_override)
        events = self.world.events_since(before.get("seq"), limit=8)
        summary = self._summarize(result or {}, diff, events)
        effect = {
            "summary": summary,
            "events": [
                {
                    "seq": e.get("seq"),
                    "type": e.get("type"),
                    "window": e.get("window"),
                    "summary": e.get("summary") or e.get("type"),
                }
                for e in events
            ],
            "eventSeqs": [e.get("seq") for e in events if e.get("seq") is not None],
            "zOrder": {
                **diff,
                "targetId": str(target_id) if target_id is not None else None,
            },
        }
        res = result or {}
        method = str(res.get("method", "")).lower()
        allowed = (
            method in ("raise", "focus", "window-action")
            or bool(res.get("explicitRaise"))
            or bool(res.get("allowedRaise"))
        )
        if raised_override is None and diff.get("raised") and not allowed:
            effect["policyViolation"] = True
        return effect

    @staticmethod
    def _summarize(result: dict[str, Any], diff: dict[str, Any], events: list[dict[str, Any]]) -> str:
        bits: list[str] = []
        method = result.get("method") or result.get("action")
        if method:
            bits.append(str(method))
        if diff.get("raised"):
            bits.append("window raised")
        if diff.get("focusChanged"):
            bits.append("focus changed")
        if events:
            types = []
            for e in events[-3:]:
                t = str(e.get("type") or "")
                if t and t not in types:
                    types.append(t)
            if types:
                bits.append("events: " + ",".join(types))
        if not bits:
            bits.append("no visible change")
        return "; ".join(bits)[:200]
