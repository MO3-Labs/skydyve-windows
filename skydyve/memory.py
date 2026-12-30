"""Persistent session memory and rolling redacted action journal for Skydyve."""

from __future__ import annotations

import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from skydyve.config import HISTORY_PATH, SESSION_PATH, _atomic_write_text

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
        "credential",
        "passphrase",
    }
)
_PASSWORD_HINTS = ("password", "passwd", "passphrase", "secret", "api_key", "apikey", "bearer ")
_MAX_TEXT_LEN = 120
_MAX_NOTES = 50
DEFAULT_MAX_ENTRIES = 500


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            from skydyve.win32.kernel32 import pid_alive
            return pid_alive(pid)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _looks_sensitive_hint(hint: str | None) -> bool:
    if not hint:
        return False
    low = hint.lower()
    return any(tok in low for tok in _PASSWORD_HINTS)


def redact_value(key: str, value: Any, *, ref_hint: str | None = None) -> Any:
    """Redact sensitive arguments and summarize oversized payloads."""
    low_key = key.lower()
    if low_key in _SENSITIVE_KEYS or any(s in low_key for s in ("password", "secret", "token")):
        return "<redacted>"
    if isinstance(value, str):
        if low_key in ("text", "value") and _looks_sensitive_hint(ref_hint):
            return "<redacted>"
        if low_key == "text" and _looks_sensitive_hint(value):
            return "<redacted>"
        if len(value) > _MAX_TEXT_LEN:
            return f"<{len(value)} chars>"
        return value
    if isinstance(value, dict):
        return {str(k): redact_value(str(k), v, ref_hint=ref_hint) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [redact_value(key, item, ref_hint=ref_hint) for item in value[:20]]
    return value


def redact_args(args: dict[str, Any] | None, *, ref_hint: str | None = None) -> dict[str, Any]:
    """Return a compact redacted copy of tool arguments safe for persistence."""
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in args.items():
        if v is None:
            continue
        out[str(k)] = redact_value(str(k), v, ref_hint=ref_hint)
    return out


def _empty_context(
    key: str = "default",
    agent: str | None = None,
    session: str | None = None,
    run: str | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    return {
        "key": key,
        "agent": agent,
        "session": session,
        "run": run,
        "createdAt": now,
        "updatedAt": now,
        "currentTask": None,
        "tasks": [],
        "notes": [],
        "lastWindow": None,
        "lastTab": None,
        "targetWindow": None,
        "originWindow": None,
        "launchedWindows": {},
        "windows": {},
        "tabs": [],
        "handoffs": [],
        "actionCount": 0,
        "lastActionAt": None,
    }


def _empty_session() -> dict[str, Any]:
    return {"contexts": {"default": _empty_context()}}


def _normalize_context(raw: Any, key: str, agent: str | None = None, session: str | None = None, run: str | None = None) -> dict[str, Any]:
    base = _empty_context(key, agent, session, run)
    if not isinstance(raw, dict):
        return base
    base["agent"] = raw.get("agent") or agent
    base["session"] = raw.get("session") or session
    base["run"] = raw.get("run") or run
    base["createdAt"] = raw.get("createdAt") or base["createdAt"]
    base["updatedAt"] = raw.get("updatedAt") or base["updatedAt"]
    base["currentTask"] = raw.get("currentTask")
    tasks = raw.get("tasks")
    if isinstance(tasks, list):
        base["tasks"] = [dict(t) for t in tasks if isinstance(t, dict)][-200:]
    notes = raw.get("notes")
    if isinstance(notes, list):
        base["notes"] = [str(n) for n in notes[-_MAX_NOTES:]]
    base["lastWindow"] = _compact_window(raw.get("lastWindow"))
    base["lastTab"] = _compact_tab(raw.get("lastTab"))
    base["targetWindow"] = _compact_window(raw.get("targetWindow"))
    base["originWindow"] = _compact_window(raw.get("originWindow"))
    launched = raw.get("launchedWindows")
    if isinstance(launched, dict):
        base["launchedWindows"] = {str(k): dict(v) for k, v in launched.items() if isinstance(v, dict)}
    windows = raw.get("windows")
    if isinstance(windows, dict):
        base["windows"] = {str(k): dict(v) for k, v in windows.items() if isinstance(v, dict)}
    tabs = raw.get("tabs")
    if isinstance(tabs, list):
        base["tabs"] = [dict(t) for t in tabs if isinstance(t, dict)][-20:]
    handoffs = raw.get("handoffs")
    if isinstance(handoffs, list):
        base["handoffs"] = [dict(h) for h in handoffs if isinstance(h, dict)][-50:]
    try:
        base["actionCount"] = int(raw.get("actionCount", 0) or 0)
    except (TypeError, ValueError):
        base["actionCount"] = 0
    base["lastActionAt"] = raw.get("lastActionAt")
    return base


def _compact_window(win: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(win, dict):
        return None
    out: dict[str, Any] = {}
    for key in (
        "id",
        "app",
        "title",
        "pid",
        "inWorkspace",
        "wmId",
        "wmProvider",
        "stackKnown",
        "boundBy",
        "boundAt",
        "focusedByUser",
        "stackIndex",
        "occluded",
        "hiddenWorkspace",
        "minimized",
        "capabilities",
        "gone",
    ):
        if key in win and win[key] is not None:
            out[key] = win[key]
    return out or None


def _compact_tab(tab: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(tab, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("id", "title", "url"):
        if key in tab and tab[key] is not None:
            out[key] = tab[key]
    return out or None


class SessionMemory:
    """Thread-safe persistent per-agent/session/run memory and redacted action journal."""

    def __init__(
        self,
        history_path: Path | None = None,
        session_path: Path | None = None,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        self.history_path = Path(history_path) if history_path is not None else HISTORY_PATH
        self.session_path = Path(session_path) if session_path is not None else SESSION_PATH
        self.max_entries = max(10, int(max_entries))
        self._lock = threading.RLock()
        self._local = threading.local()
        self._events: list[dict[str, Any]] = []
        self._session: dict[str, Any] = _empty_session()
        self._load()

    # ------------------------------------------------------------------ context isolation
    @staticmethod
    def _resolve_meta(meta: dict[str, Any] | None) -> tuple[str, str | None, str | None, str | None]:
        m = meta if isinstance(meta, dict) else {}
        agent = str(m.get("agent") or "").strip() or None
        session = str(m.get("session") or "").strip() or None
        run = str(m.get("run") or "").strip() or None
        if not agent and not session and not run:
            return "default", None, None, None
        key = f"{agent or 'agent'}:{session or 'session'}:{run or 'main'}"
        return key, agent, session, run

    def _stack(self) -> list[str]:
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    def _current_key(self) -> str:
        stack = getattr(self._local, "stack", None)
        if stack:
            return stack[-1]
        return "default"

    def current_meta(self) -> dict[str, Any]:
        key = self._current_key()
        with self._lock:
            ctx = self._context_locked(key)
            return {
                "key": key,
                "agent": ctx.get("agent"),
                "session": ctx.get("session"),
                "run": ctx.get("run"),
            }

    def _ensure_context_locked(
        self,
        key: str,
        agent: str | None = None,
        session: str | None = None,
        run: str | None = None,
    ) -> dict[str, Any]:
        contexts = self._session.setdefault("contexts", {})
        ctx = contexts.get(key)
        if not isinstance(ctx, dict):
            ctx = _empty_context(key, agent, session, run)
            contexts[key] = ctx
        else:
            if agent is not None:
                ctx["agent"] = agent
            if session is not None:
                ctx["session"] = session
            if run is not None:
                ctx["run"] = run
            for k, v in _empty_context(key).items():
                ctx.setdefault(k, v)
        return ctx

    def _context_locked(self, key: str | None = None) -> dict[str, Any]:
        k = key or self._current_key()
        return self._ensure_context_locked(k)

    @contextmanager
    def context(self, meta: dict[str, Any] | None = None):
        """Activate an isolated agent/session/run context for the duration of a tool call."""
        key, agent, session, run = self._resolve_meta(meta)
        stack = self._stack()
        stack.append(key)
        try:
            with self._lock:
                ctx = self._ensure_context_locked(key, agent, session, run)
                ctx["updatedAt"] = _utc_now()
            yield key
        finally:
            stack.pop()

    def list_contexts(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for key, ctx in sorted(self._session.get("contexts", {}).items()):
                if not isinstance(ctx, dict):
                    continue
                out.append(
                    {
                        "key": key,
                        "agent": ctx.get("agent"),
                        "session": ctx.get("session"),
                        "run": ctx.get("run"),
                        "currentTask": ctx.get("currentTask"),
                        "targetWindow": ctx.get("targetWindow"),
                        "originWindow": ctx.get("originWindow"),
                        "windowsCount": len(ctx.get("windows") or {}),
                        "tasksCount": len(ctx.get("tasks") or []),
                        "tabsCount": len(ctx.get("tabs") or []),
                        "handoffsCount": len(ctx.get("handoffs") or []),
                        "actionCount": ctx.get("actionCount", 0),
                        "lastActionAt": ctx.get("lastActionAt"),
                    }
                )
            return out

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        with self._lock:
            self._events = []
            if self.history_path.is_file():
                try:
                    for line in self.history_path.read_text(encoding="utf-8").splitlines():
                        raw = line.strip()
                        if not raw:
                            continue
                        try:
                            item = json.loads(raw)
                            if isinstance(item, dict):
                                item.setdefault("contextKey", "default")
                                self._events.append(item)
                        except json.JSONDecodeError:
                            continue
                except OSError:
                    pass
                if len(self._events) > self.max_entries:
                    self._events = self._events[-self.max_entries :]

            self._session = _empty_session()
            if self.session_path.is_file():
                try:
                    loaded = json.loads(self.session_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        if isinstance(loaded.get("contexts"), dict):
                            contexts: dict[str, Any] = {}
                            for key, raw_ctx in loaded["contexts"].items():
                                contexts[str(key)] = _normalize_context(raw_ctx, str(key))
                            if "default" not in contexts:
                                contexts["default"] = _empty_context()
                            self._session["contexts"] = contexts
                        else:
                            # Migrate legacy flat session file into the default context.
                            ctx = _empty_context()
                            ctx["currentTask"] = loaded.get("currentTask")
                            notes = loaded.get("notes")
                            if isinstance(notes, list):
                                ctx["notes"] = [str(n) for n in notes[-_MAX_NOTES:]]
                            ctx["lastWindow"] = _compact_window(loaded.get("lastWindow"))
                            ctx["lastTab"] = _compact_tab(loaded.get("lastTab"))
                            ctx["targetWindow"] = _compact_window(loaded.get("targetWindow"))
                            launched = loaded.get("launchedWindows")
                            if isinstance(launched, dict):
                                ctx["launchedWindows"] = {str(k): dict(v) for k, v in launched.items() if isinstance(v, dict)}
                            self._session["contexts"] = {"default": ctx}
                except (OSError, json.JSONDecodeError):
                    pass

    def _save_session(self) -> None:
        _atomic_write_text(
            self.session_path,
            json.dumps(self._session, indent=2) + "\n",
            mode=0o600,
        )

    def _rewrite_history(self) -> None:
        content = "".join(json.dumps(ev, separators=(",", ":")) + "\n" for ev in self._events)
        _atomic_write_text(self.history_path, content, mode=0o600)

    def _append_history(self, event: dict[str, Any]) -> None:
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, separators=(",", ":")) + "\n"
        if os.name == "nt":
            with open(self.history_path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(self.history_path), flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _prune_launched_locked(self, ctx: dict[str, Any] | None = None) -> bool:
        c = ctx if ctx is not None else self._context_locked()
        launched = c.get("launchedWindows")
        if not isinstance(launched, dict):
            c["launchedWindows"] = {}
            return True
        removed = False
        for pid_key, info in list(launched.items()):
            try:
                pid = int(info.get("pid", pid_key))
            except (TypeError, ValueError):
                del launched[pid_key]
                removed = True
                continue
            if not _pid_alive(pid):
                del launched[pid_key]
                removed = True
        return removed

    # ------------------------------------------------------------------ window/task/tab/handoff tracking
    @staticmethod
    def _window_key(win: dict[str, Any]) -> str:
        return str(win.get("id") or win.get("wmId") or win.get("title") or win.get("app") or "unknown")

    def note_window(self, window: dict[str, Any] | None) -> None:
        """Track a window observed in this agent/session/run without clobbering other contexts."""
        cw = _compact_window(window)
        if not cw:
            return
        key = self._window_key(cw)
        with self._lock:
            ctx = self._context_locked()
            windows = ctx.setdefault("windows", {})
            prev = windows.get(key) if isinstance(windows.get(key), dict) else {}
            merged = {**prev, **cw}
            merged["lastSeen"] = _utc_now()
            windows[key] = merged
            if len(windows) > 100:
                # Keep most recently seen windows.
                ordered = sorted(windows.items(), key=lambda kv: str(kv[1].get("lastSeen") or ""))
                windows = dict(ordered[-100:])
                ctx["windows"] = windows
            if merged != prev:
                ctx["updatedAt"] = _utc_now()
                self._save_session()

    def set_origin(self, window: dict[str, Any] | str, *, auto: bool = False) -> dict[str, Any]:
        """Record the window where the agent using Skydyve is running (for post-task refocus)."""
        with self._lock:
            ctx = self._context_locked()
            if isinstance(window, dict):
                cw = _compact_window(window) or {}
            else:
                cw = {"id": str(window).strip()}
            if cw.get("id") or cw.get("title") or cw.get("app"):
                cw["boundBy"] = "auto_origin" if auto else "manual_origin"
                cw["boundAt"] = _utc_now()
                ctx["originWindow"] = cw
                ctx["updatedAt"] = _utc_now()
                self._save_session()
            return dict(ctx.get("originWindow") or {})

    def get_origin(self) -> dict[str, Any] | None:
        with self._lock:
            origin = self._context_locked().get("originWindow")
            return dict(origin) if isinstance(origin, dict) else None

    def clear_origin(self) -> None:
        with self._lock:
            ctx = self._context_locked()
            ctx["originWindow"] = None
            self._save_session()

    def record_handoff(
        self,
        handoff_id: str,
        *,
        message: str = "",
        status: str = "waiting",
        window: dict[str, Any] | None = None,
        resumed: bool | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock:
            ctx = self._context_locked()
            handoffs = ctx.setdefault("handoffs", [])
            item: dict[str, Any] | None = None
            for h in handoffs:
                if isinstance(h, dict) and h.get("id") == handoff_id:
                    item = h
                    break
            if item is None:
                item = {"id": handoff_id, "createdAt": now}
                handoffs.append(item)
            item["status"] = status
            item["message"] = str(message)[:240]
            item["updatedAt"] = now
            if resumed is not None:
                item["resumed"] = bool(resumed)
            if window is not None:
                cw = _compact_window(window)
                if cw:
                    item["window"] = cw
            ctx["handoffs"] = handoffs[-50:]
            ctx["updatedAt"] = now
            self._save_session()
            return dict(item)

    def complete_task(self, note: str | None = None) -> dict[str, Any]:
        with self._lock:
            ctx = self._context_locked()
            now = _utc_now()
            tasks = ctx.setdefault("tasks", [])
            completed_id = None
            for t in reversed(tasks):
                if isinstance(t, dict) and t.get("status", "active") == "active":
                    t["status"] = "completed"
                    t["completedAt"] = now
                    t["updatedAt"] = now
                    completed_id = t.get("id")
                    break
            if note is not None and note.strip():
                notes = ctx.setdefault("notes", [])
                notes.append(f"[{now}] {note.strip()[:240]}")
                if len(notes) > _MAX_NOTES:
                    ctx["notes"] = notes[-_MAX_NOTES:]
            ctx["currentTask"] = None
            ctx["updatedAt"] = now
            self._save_session()
            out = self.summary()
            out["completedTaskId"] = completed_id
            return out

    # ------------------------------------------------------------------ action journal
    def record(
        self,
        tool: str,
        args: dict[str, Any] | None,
        result: dict[str, Any] | None = None,
        *,
        duration_ms: float = 0.0,
        error: str | None = None,
        ref_hint: str | None = None,
    ) -> dict[str, Any]:
        """Record a tool execution in the rolling redacted journal and update context state."""
        safe_args = redact_args(args, ref_hint=ref_hint)
        res = result if isinstance(result, dict) else {}
        ok = error is None and res.get("ok", True) is not False
        key = self._current_key()
        with self._lock:
            ctx = self._context_locked(key)
        event: dict[str, Any] = {
            "ts": _utc_now(),
            "contextKey": key,
            "tool": tool,
            "ok": bool(ok),
            "durationMs": round(float(duration_ms), 1),
        }
        for meta_k in ("agent", "session", "run"):
            val = ctx.get(meta_k)
            if val:
                event[meta_k] = val
        action = safe_args.get("action")
        if action is not None:
            event["action"] = str(action)
        if "backgroundSafe" in res:
            event["backgroundSafe"] = bool(res["backgroundSafe"])
        if "method" in res and res["method"] is not None:
            event["method"] = str(res["method"])
        if res.get("yieldedToUser"):
            event["yieldedToUser"] = True
        if res.get("needsForeground"):
            event["needsForeground"] = True
        if error is not None:
            event["error"] = str(error)[:240]
        elif not ok and res.get("error"):
            event["error"] = str(res["error"])[:240]
        elif not ok and res.get("message"):
            event["error"] = str(res["message"])[:240]

        # Extract compact target descriptor
        target: dict[str, Any] = {}
        if isinstance(res.get("window"), dict):
            w = _compact_window(res["window"])
            if w:
                target["window"] = w.get("id") or w.get("app") or w.get("title")
        elif safe_args.get("window"):
            target["window"] = str(safe_args["window"])
        if safe_args.get("ref"):
            target["ref"] = str(safe_args["ref"])
        if safe_args.get("target"):
            target["app"] = str(safe_args["target"])
        if safe_args.get("url"):
            target["url"] = str(safe_args["url"])
        if isinstance(res.get("tab"), dict):
            tab = _compact_tab(res["tab"])
            if tab:
                target["tab"] = tab.get("id")
                if tab.get("url"):
                    target["url"] = tab["url"]
        if target:
            event["target"] = target
        if safe_args:
            event["args"] = safe_args
        effect = res.get("effect")
        if isinstance(effect, dict):
            summary = str(effect.get("summary") or "")[:160]
            if summary:
                event["effectSummary"] = summary
            seqs = effect.get("eventSeqs")
            if isinstance(seqs, list) and seqs:
                event["eventSeqs"] = [int(s) for s in seqs[:10] if isinstance(s, (int, float))]

        now = _utc_now()
        with self._lock:
            self._events.append(event)
            if len(self._events) > self.max_entries:
                self._events = self._events[-self.max_entries :]
                self._rewrite_history()
            else:
                self._append_history(event)

            ctx = self._context_locked(key)
            ctx["actionCount"] = int(ctx.get("actionCount", 0) or 0) + 1
            ctx["lastActionAt"] = now
            ctx["updatedAt"] = now
            dirty = False
            if isinstance(res.get("window"), dict):
                cw = _compact_window(res["window"])
                if cw and cw != ctx.get("lastWindow"):
                    ctx["lastWindow"] = cw
                    dirty = True
                if cw:
                    windows = ctx.setdefault("windows", {})
                    wk = self._window_key(cw)
                    prev = windows.get(wk) if isinstance(windows.get(wk), dict) else {}
                    merged = {**prev, **cw, "lastSeen": now}
                    if merged != prev:
                        windows[wk] = merged
                        dirty = True
            if tool == "browser":
                tab_obj = res.get("tab")
                if isinstance(tab_obj, dict):
                    ct = _compact_tab(tab_obj)
                    if ct:
                        if ct != ctx.get("lastTab"):
                            ctx["lastTab"] = ct
                            dirty = True
                        tabs = ctx.setdefault("tabs", [])
                        found = None
                        for t in tabs:
                            if isinstance(t, dict) and t.get("id") == ct.get("id"):
                                found = t
                                break
                        entry = {**ct, "lastSeen": now}
                        if found is not None:
                            found.update(entry)
                        else:
                            tabs.append(entry)
                        ctx["tabs"] = tabs[-20:]
                        dirty = True
                elif res.get("id") and res.get("url"):
                    ct = _compact_tab(res)
                    if ct and ct != ctx.get("lastTab"):
                        ctx["lastTab"] = ct
                        dirty = True
            if dirty:
                self._save_session()
        return event

    def track_launch(
        self,
        target: str,
        pid: int,
        *,
        window: dict[str, Any] | None = None,
        workspace: bool = False,
        display: str | None = None,
    ) -> dict[str, Any]:
        """Track a Skydyve-launched process/window in the current context."""
        cw = _compact_window(window)
        entry: dict[str, Any] = {
            "target": target,
            "pid": int(pid),
            "windowId": cw.get("id") if cw else None,
            "app": cw.get("app") if cw else None,
            "title": cw.get("title") if cw else None,
            "workspace": bool(workspace),
            "display": display,
            "launchedAt": _utc_now(),
        }
        with self._lock:
            ctx = self._context_locked()
            self._prune_launched_locked(ctx)
            ctx.setdefault("launchedWindows", {})[str(pid)] = entry
            if cw:
                ctx["lastWindow"] = cw
            ctx["updatedAt"] = _utc_now()
            self._save_session()
        return entry

    def set_target(self, window: dict[str, Any] | str, *, by: str = "manual") -> dict[str, Any]:
        """Bind the persistent target window for this context; survives user focus changes."""
        with self._lock:
            ctx = self._context_locked()
            if isinstance(window, dict):
                cw = _compact_window(window) or {}
            else:
                cw = {"id": str(window).strip()}
            if cw.get("id"):
                cw["boundBy"] = str(by)
                cw["boundAt"] = _utc_now()
                ctx["targetWindow"] = cw
                ctx["updatedAt"] = _utc_now()
                self._save_session()
            return dict(ctx.get("targetWindow") or {})

    def clear_target(self) -> None:
        with self._lock:
            ctx = self._context_locked()
            ctx["targetWindow"] = None
            ctx["updatedAt"] = _utc_now()
            self._save_session()

    def get_target(self) -> dict[str, Any] | None:
        with self._lock:
            tgt = self._context_locked().get("targetWindow")
            return dict(tgt) if isinstance(tgt, dict) else None

    def set_task(
        self,
        task: str | None = None,
        *,
        window: dict[str, Any] | str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Update current task, tracked task history, active window reference, or append a note."""
        with self._lock:
            ctx = self._context_locked()
            now = _utc_now()
            if task is not None:
                new_task = task.strip() or None
                if new_task and new_task != ctx.get("currentTask"):
                    for t in ctx.setdefault("tasks", []):
                        if isinstance(t, dict) and t.get("status", "active") == "active":
                            t["status"] = "superseded"
                            t["updatedAt"] = now
                    ctx["currentTask"] = new_task
                    ctx["tasks"].append(
                        {
                            "id": f"task-{uuid.uuid4().hex[:8]}",
                            "task": new_task,
                            "status": "active",
                            "createdAt": now,
                            "updatedAt": now,
                            "window": _compact_window(ctx.get("targetWindow")),
                        }
                    )
                    ctx["tasks"] = ctx["tasks"][-200:]
                elif new_task is None:
                    ctx["currentTask"] = None
            if window is not None:
                if isinstance(window, dict):
                    cw = _compact_window(window)
                    ctx["lastWindow"] = cw
                    if cw and cw.get("id"):
                        self.set_target(cw, by="set_task")
                        ctx = self._context_locked()
                        if ctx.get("tasks") and isinstance(ctx["tasks"][-1], dict):
                            ctx["tasks"][-1]["window"] = cw
                elif isinstance(window, str) and window.strip():
                    ctx["lastWindow"] = {"id": window.strip()}
                    self.set_target(window.strip(), by="set_task")
                    ctx = self._context_locked()
            if note is not None and note.strip():
                notes = ctx.setdefault("notes", [])
                notes.append(f"[{now}] {note.strip()[:240]}")
                if len(notes) > _MAX_NOTES:
                    ctx["notes"] = notes[-_MAX_NOTES:]
                if ctx.get("tasks") and isinstance(ctx["tasks"][-1], dict):
                    ctx["tasks"][-1]["note"] = note.strip()[:240]
                    ctx["tasks"][-1]["updatedAt"] = now
            ctx["updatedAt"] = now
            self._save_session()
            return self.summary()

    def list_events(
        self,
        limit: int = 25,
        *,
        tool: str | None = None,
        window: str | None = None,
        all_contexts: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the most recent matching events for the active context (newest last)."""
        n = max(1, min(self.max_entries, int(limit)))
        tool_q = tool.strip().lower() if tool else None
        win_q = window.strip().lower() if window else None
        key = self._current_key()
        with self._lock:
            items = self._events
            if not all_contexts:
                items = [e for e in items if str(e.get("contextKey", "default")) == key]
            if tool_q:
                items = [e for e in items if str(e.get("tool", "")).lower() == tool_q]
            if win_q:
                filtered: list[dict[str, Any]] = []
                for e in items:
                    tgt = e.get("target") or {}
                    e_args = e.get("args") or {}
                    hay = f"{tgt.get('window', '')} {e_args.get('window', '')}".lower()
                    if win_q in hay:
                        filtered.append(e)
                items = filtered
            return [dict(e) for e in items[-n:]]

    def summary(self, limit: int = 15) -> dict[str, Any]:
        """Return context state plus the latest rolling events (pruning dead PIDs)."""
        key = self._current_key()
        with self._lock:
            ctx = self._context_locked(key)
            if self._prune_launched_locked(ctx):
                self._save_session()
            recent = self.list_events(limit=limit)
            launched = list(ctx.get("launchedWindows", {}).values())
            return {
                "ok": True,
                "context": {
                    "key": key,
                    "agent": ctx.get("agent"),
                    "session": ctx.get("session"),
                    "run": ctx.get("run"),
                },
                "currentTask": ctx.get("currentTask"),
                "tasks": list(ctx.get("tasks") or []),
                "notes": list(ctx.get("notes", [])[-10:]),
                "lastWindow": ctx.get("lastWindow"),
                "lastTab": ctx.get("lastTab"),
                "targetWindow": ctx.get("targetWindow"),
                "originWindow": ctx.get("originWindow"),
                "windows": list((ctx.get("windows") or {}).values()),
                "tabs": list(ctx.get("tabs") or []),
                "handoffs": list(ctx.get("handoffs") or []),
                "launchedWindows": launched,
                "actionCount": ctx.get("actionCount", 0),
                "lastActionAt": ctx.get("lastActionAt"),
                "historyCount": len(self._events),
                "recent": recent,
            }

    def compact_status(self) -> dict[str, Any]:
        """Return a tiny status summary suitable for embedding inside `skydyve status`."""
        key = self._current_key()
        with self._lock:
            ctx = self._context_locked(key)
            if self._prune_launched_locked(ctx):
                self._save_session()
            last = None
            for e in reversed(self._events):
                if str(e.get("contextKey", "default")) == key:
                    last = e
                    break
            last_action: dict[str, Any] | None = None
            if last:
                last_action = {
                    "ts": last.get("ts"),
                    "tool": last.get("tool"),
                    "action": last.get("action"),
                    "ok": last.get("ok"),
                }
            return {
                "context": {
                    "key": key,
                    "agent": ctx.get("agent"),
                    "session": ctx.get("session"),
                    "run": ctx.get("run"),
                },
                "contextsCount": len(self._session.get("contexts", {})),
                "currentTask": ctx.get("currentTask"),
                "lastAction": last_action,
                "lastWindow": ctx.get("lastWindow"),
                "lastTab": ctx.get("lastTab"),
                "targetWindow": ctx.get("targetWindow"),
                "originWindow": ctx.get("originWindow"),
                "launchedCount": len(ctx.get("launchedWindows", {})),
                "historyCount": len(self._events),
            }

    def clear(self) -> dict[str, Any]:
        """Clear all recorded history and session state from memory and disk."""
        with self._lock:
            cleared = len(self._events)
            self._events = []
            self._session = _empty_session()
            self._rewrite_history()
            self._save_session()
            return {"ok": True, "clearedEvents": cleared}
