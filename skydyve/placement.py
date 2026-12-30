"""z-order placement policy, meter, and measured before/after comparison."""

from __future__ import annotations

from typing import Any

from skydyve.config import load_settings

_STRIP_ENV = ("XDG_ACTIVATION_TOKEN", "DESKTOP_STARTUP_ID")


def strip_activation_env(env: dict[str, str]) -> dict[str, str]:
    """Remove activation tokens/startup ids so launches do not steal focus."""
    out = dict(env)
    for key in _STRIP_ENV:
        out.pop(key, None)
    return out


class PlacementPolicy:
    """Reads z-order policy settings and produces structured refusals."""

    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = dict(settings) if settings is not None else load_settings()
        self.z_order_policy = str(self.settings.get("zOrderPolicy") or "background").strip().lower()
        if self.z_order_policy not in ("background", "foreground"):
            self.z_order_policy = "background"
        placement = str(self.settings.get("backgroundPlacement") or "below").strip().lower()
        self.background_placement = placement if placement in ("below", "hidden", "foreground") else "below"
        self.focus_lease_idle_ms = int(self.settings.get("focusLeaseIdleMs", 1500) or 1500)
        self.focus_lease_max_ms = int(self.settings.get("focusLeaseMaxMs", 3000) or 3000)
        self.resume_foreground_after_idle = bool(self.settings.get("resumeForegroundAfterIdle", True))
        self.resume_foreground_idle_ms = max(1000, int(self.settings.get("resumeForegroundIdleMs", 10000) or 10000))
        self.resume_foreground_max_wait_ms = max(
            self.resume_foreground_idle_ms,
            int(self.settings.get("resumeForegroundMaxWaitMs", 15000) or 15000),
        )
        self.keep_below_watch = bool(self.settings.get("keepBelowWatch", True))
        self.z_order_settle_ms = max(0, min(250, int(self.settings.get("zOrderSettleMs", 200) or 0)))

    @property
    def background(self) -> bool:
        return self.z_order_policy == "background"

    def allows_explicit_raise(self, args: dict[str, Any] | None) -> bool:
        params = args or {}
        return bool(params.get("raise") or params.get("foreground"))

    def raise_refusal(self, action: str, window: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "refused": "zOrderPolicy=background",
            "needsForeground": True,
            "action": action,
            "window": window,
            "hint": "pass raise:true only with user permission, or use handoff",
        }

    def gate_raise(self, action: str, args: dict[str, Any] | None, window: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Return a refusal dict if raising is not permitted, else None."""
        if not self.background:
            return None
        if self.allows_explicit_raise(args):
            return None
        return self.raise_refusal(action, window)

    def allows_idle_resume(self, args: dict[str, Any] | None) -> bool:
        """Idle-resumed foreground work is opt-in per call and must be enabled by policy."""
        params = args or {}
        return bool(self.resume_foreground_after_idle and params.get("resumeWhenIdle"))

    def idle_resume_info(self, idle_ms: int | None = None, *, user_active: bool | None = None) -> dict[str, Any]:
        required = self.resume_foreground_idle_ms
        current = max(0, int(idle_ms)) if idle_ms is not None else None
        remaining = max(0, required - current) if current is not None else required
        return {
            "allowed": bool(self.resume_foreground_after_idle),
            "eligible": bool(self.resume_foreground_after_idle and current is not None),
            "idleRequiredMs": required,
            "maxWaitMs": self.resume_foreground_max_wait_ms,
            "currentIdleMs": current,
            "waitMs": remaining,
            "ready": bool(current is not None and current >= required),
            "userActive": bool(user_active) if user_active is not None else None,
            "instruction": (
                "Retry with resumeWhenIdle:true to let Skydyve wait until the user has been idle "
                f"for {required}ms, then resume foreground input while aborting if the user returns."
            ),
        }

    def resolve_launch_placement(self, args: dict[str, Any] | None) -> str:
        params = args or {}
        if params.get("workspace"):
            return "hidden"
        raw = str(params.get("placement") or "").strip().lower()
        if raw in ("below", "hidden", "foreground"):
            return raw
        if params.get("background"):
            return self.background_placement
        return self.background_placement if self.background else "foreground"


class ZOrderMeter:
    """Captures provider stack/focus before and after an operation and measures changes."""

    def snapshot(self, provider: Any, target_id: str | None = None) -> dict[str, Any]:
        wins: list[Any] = []
        caps: dict[str, Any] = {}
        if provider is not None:
            try:
                caps = provider.capabilities()
                if provider.available():
                    wins = list(provider.list_windows())
            except Exception:
                wins = []
        # Order by stack_index when available; keep raw provider order fallback.
        with_idx = [w for w in wins if getattr(w, "stack_index", None) is not None]
        stack_known = bool(caps.get("stacking", False) and with_idx)
        if stack_known:
            ordered = sorted(with_idx, key=lambda w: w.stack_index)
        else:
            ordered = list(wins)
        stack = [str(w.wm_id) for w in ordered] if stack_known else []
        target_index: int | None = None
        if target_id is not None and stack_known:
            tid = str(target_id)
            for i, wid in enumerate(stack):
                if wid == tid:
                    target_index = i
                    break
        focused_id: str | None = None
        for w in wins:
            if getattr(w, "focused", False):
                focused_id = str(w.wm_id)
                break
        return {
            "stackKnown": stack_known,
            "stack": stack,
            "targetId": str(target_id) if target_id is not None else None,
            "targetIndex": target_index,
            "focused": focused_id,
            "windows": {
                str(w.wm_id): {
                    "wmId": str(w.wm_id),
                    "pid": getattr(w, "pid", 0),
                    "app": getattr(w, "app", ""),
                    "title": getattr(w, "title", ""),
                    "rect": list(getattr(w, "rect", None) or []) or None,
                    "stackIndex": getattr(w, "stack_index", None),
                    "focused": bool(getattr(w, "focused", False)),
                    "minimized": bool(getattr(w, "minimized", False)),
                    "below": bool(getattr(w, "below", False)),
                    "above": bool(getattr(w, "above", False)),
                }
                for w in wins
            },
        }

    def diff(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        target_id: str | None = None,
        *,
        raised_override: bool | None = None,
    ) -> dict[str, Any]:
        tid = str(target_id) if target_id is not None else None
        raised = False
        if raised_override is not None:
            raised = bool(raised_override)
        elif tid and before.get("stackKnown") and after.get("stackKnown"):
            bstack = [str(x) for x in before.get("stack") or []]
            astack = [str(x) for x in after.get("stack") or []]
            if tid in bstack and tid in astack:
                bi = bstack.index(tid)
                ai = astack.index(tid)
                if ai < bi:
                    raised = True
                else:
                    above_before = set(bstack[:bi])
                    for wid in above_before:
                        if wid in astack and astack.index(wid) > ai:
                            raised = True
                            break
        focus_changed = before.get("focused") != after.get("focused")
        target_index = after.get("targetIndex")
        focused = after.get("focused")
        return {
            "raised": bool(raised),
            "focusChanged": bool(focus_changed),
            "targetStackIndex": target_index,
            "focusedByUser": bool(tid and focused == tid),
            "focusWindow": focused,
            "stackKnown": bool(after.get("stackKnown")),
        }


def compute_occluded(windows: list[Any], target_wm_id: str | None) -> bool:
    """Compute occlusion for a target wm window from stack_index + rect overlap."""
    if not target_wm_id:
        return False
    target = None
    for w in windows:
        if str(getattr(w, "wm_id", "")) == str(target_wm_id):
            target = w
            break
    if target is None:
        return False
    t_idx = getattr(target, "stack_index", None)
    if t_idx is None or getattr(target, "minimized", False):
        return False
    trect = getattr(target, "rect", None)
    if not trect:
        return False
    tx, ty, tw, th = trect
    for w in windows:
        if w is target:
            continue
        idx = getattr(w, "stack_index", None)
        if idx is None or idx >= t_idx:
            continue
        if getattr(w, "minimized", False):
            continue
        r = getattr(w, "rect", None)
        if not r:
            continue
        ox, oy, ow, oh = r
        if ox < tx + tw and tx < ox + ow and oy < ty + th and ty < oy + oh:
            return True
    return False
