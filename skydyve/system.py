"""Read-only Windows OS inspection used by the `system` tool (no shell, bounded to 50 KB)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
from typing import Any, Callable

from skydyve.config import LOG_PATH
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.system import (
    get_internet_connected_state,
    get_power_status,
    list_mounts,
    snapshot_processes,
)

MAX_OUTPUT_BYTES = 50 * 1024
_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,96}$")
_FILTER_RE = re.compile(r"^[A-Za-z0-9_ .:/@+-]{1,64}$")
_SAFE_ACTIONS = ("processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all")


def _default_runner(cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
    try:
        kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
        if IS_WINDOWS:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None


def _clip(text: str, limit: int = 200) -> str:
    text = str(text or "").replace("\x00", "")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bound(data: Any) -> dict[str, Any]:
    encoded = json.dumps(data, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) <= MAX_OUTPUT_BYTES:
        return data
    trimmed = dict(data) if isinstance(data, dict) else {"value": data}
    for key in ("processes", "logs", "mounts", "sessions", "notifications", "items"):
        val = trimmed.get(key)
        while isinstance(val, list) and val and len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
            val = val[: max(0, len(val) // 2)]
            trimmed[key] = val
            encoded = json.dumps(trimmed, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        trimmed = {"truncated": True, "message": "Output exceeded 50KB limit."}
    return trimmed


class SystemInspector:
    """Validated, read-only Windows process/session/power/network/log/mount inspection."""

    def __init__(self, *, runner: Callable[..., subprocess.CompletedProcess[str] | None] | None = None) -> None:
        self._runner_override = runner

    def _run(self, cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
        runner = self._runner_override or _default_runner
        try:
            return runner(cmd, timeout=timeout)
        except (OSError, subprocess.SubprocessError, TypeError):
            return None

    def status(self) -> dict[str, Any]:
        return {
            "readOnly": True,
            "maxOutputBytes": MAX_OUTPUT_BYTES,
            "actions": list(_SAFE_ACTIONS),
            "platform": "win32",
            "tools": {"wevtutil": bool(shutil.which("wevtutil")), "win32": IS_WINDOWS},
        }

    def processes(self, *, pid: int | None = None, filter: str | None = None, limit: int = 50) -> dict[str, Any]:
        if pid is not None:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                raise ValueError("pid must be an integer.")
            if pid <= 0:
                raise ValueError("pid must be positive.")
        if filter is not None:
            filter = str(filter)
            if not _FILTER_RE.match(filter):
                raise ValueError("filter must be a short literal token.")
        limit = max(1, min(200, int(50 if limit is None else limit)))

        t0 = time.monotonic()
        first = {p["pid"]: p["_cpu100ns"] for p in snapshot_processes()}
        time.sleep(0.08)
        t1 = time.monotonic()
        dt = max(0.01, t1 - t0)
        rows = snapshot_processes()

        out: list[dict[str, Any]] = []
        for r in rows:
            p = int(r["pid"])
            if pid is not None and p != pid:
                continue
            prev_c = first.get(p)
            cpu = 0.0
            if prev_c is not None and r["_cpu100ns"] >= prev_c:
                # 100ns ticks -> seconds / wall_seconds * 100
                cpu = ((r["_cpu100ns"] - prev_c) / 1e7) / dt * 100.0
            row = {
                "pid": p,
                "ppid": int(r["ppid"]),
                "comm": _clip(r["comm"], 60),
                "state": "R",
                "cpu": round(cpu, 1),
                "rss": int(r["rss"]),
                "threads": int(r.get("threads", 0)),
                "cmdline": _clip(r["cmdline"], 160),
            }
            if filter is not None:
                nl = filter.lower()
                if nl not in row["comm"].lower() and nl not in row["cmdline"].lower():
                    continue
            out.append(row)
        out.sort(key=lambda r: (r["cpu"], r["rss"]), reverse=True)
        out = out[:limit]
        return {"ok": True, "action": "processes", "count": len(out), "processes": out}

    def sessions(self) -> dict[str, Any]:
        sess = {
            "id": os.environ.get("SESSIONNAME", "Console"),
            "user": os.environ.get("USERNAME", ""),
            "domain": os.environ.get("USERDOMAIN", ""),
            "active": True,
        }
        return {"ok": True, "action": "sessions", "sessions": [sess]}

    def power(self) -> dict[str, Any]:
        st = get_power_status()
        return {"ok": True, "action": "power", **st}

    def network(self) -> dict[str, Any]:
        inet = get_internet_connected_state()
        hostname = socket.gethostname()
        addrs: list[str] = []
        try:
            for info in socket.getaddrinfo(hostname, None):
                ip = info[4][0]
                if ip not in addrs:
                    addrs.append(ip)
        except OSError:
            pass
        return {
            "ok": True,
            "action": "network",
            "hostname": hostname,
            "connected": inet.get("connected"),
            "addresses": addrs[:16],
        }

    def notifications(self) -> dict[str, Any]:
        return {"ok": True, "action": "notifications", "notifications": []}

    def logs(self, *, unit: str | None = None, lines: int = 40, priority: str | None = None) -> dict[str, Any]:
        del priority
        n = max(1, min(200, int(lines or 40)))
        if unit:
            unit = str(unit).strip()
            if not _UNIT_RE.match(unit):
                raise ValueError("Invalid unit/channel name.")
        if unit and unit.lower() in ("skydyve", "skydyve-daemon"):
            log_lines: list[str] = []
            try:
                if LOG_PATH.exists():
                    raw = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
                    log_lines = [_clip(ln, 240) for ln in raw[-n:]]
            except OSError:
                pass
            return {"ok": True, "action": "logs", "unit": "skydyve", "logs": log_lines}
        channel = unit or "Application"
        wevt = shutil.which("wevtutil")
        if wevt:
            res = self._run([wevt, "qe", channel, f"/c:{n}", "/rd:true", "/f:text"], timeout=3.0)
            if res is not None and res.returncode == 0:
                lines_out = [_clip(ln, 220) for ln in (res.stdout or "").splitlines() if ln.strip()][:n]
                return {"ok": True, "action": "logs", "channel": channel, "logs": lines_out}
        # Fallback to daemon log
        fallback: list[str] = []
        if LOG_PATH.exists():
            try:
                fallback = [_clip(ln, 220) for ln in LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]]
            except OSError:
                pass
        return {"ok": True, "action": "logs", "channel": channel, "logs": fallback}

    def mounts(self) -> dict[str, Any]:
        items = list_mounts()
        return {"ok": True, "action": "mounts", "count": len(items), "mounts": items}

    def inspect(
        self,
        action: str = "all",
        *,
        pid: int | None = None,
        filter: str | None = None,
        limit: int = 50,
        unit: str | None = None,
        lines: int = 40,
        priority: str | None = None,
    ) -> dict[str, Any]:
        act = str(action or "all").strip().lower()
        if act not in _SAFE_ACTIONS:
            raise ValueError(f"Unknown system action {action!r}; expected one of {_SAFE_ACTIONS}.")
        if act == "processes":
            return _bound(self.processes(pid=pid, filter=filter, limit=limit))
        if act == "sessions":
            return _bound(self.sessions())
        if act == "power":
            return _bound(self.power())
        if act == "network":
            return _bound(self.network())
        if act == "notifications":
            return _bound(self.notifications())
        if act == "logs":
            return _bound(self.logs(unit=unit, lines=lines, priority=priority))
        if act == "mounts":
            return _bound(self.mounts())
        return _bound(
            {
                "ok": True,
                "action": "all",
                "processes": self.processes(limit=min(15, limit)).get("processes", []),
                "sessions": self.sessions().get("sessions", []),
                "power": self.power(),
                "network": self.network(),
                "mounts": self.mounts().get("mounts", []),
            }
        )
