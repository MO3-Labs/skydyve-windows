"""Windows Named Pipe JSON-RPC client and frozen-aware background daemon lifecycle."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from skydyve.config import LOG_PATH, PID_PATH, ensure_dirs, get_pipe_name, is_frozen
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import pid_alive, terminate_pid
from skydyve.win32.pipes import close_pipe, open_client_pipe, pipe_read_chunk, pipe_write_all
from skydyve.win32.types import CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, DETACHED_PROCESS


class DaemonError(RuntimeError):
    """Raised when the Skydyve daemon cannot be reached or returns an error."""


def is_daemon_running(timeout: float = 0.5, *, pipe_name: str | None = None) -> bool:
    """Return True if the daemon Named Pipe is accepting connections."""
    if not IS_WINDOWS:
        return False
    target = pipe_name or get_pipe_name()
    try:
        handle = open_client_pipe(target, timeout=timeout)
    except OSError:
        return False
    close_pipe(handle)
    return True


def _daemon_launch_command() -> list[str]:
    """Return command to spawn the background daemon cleanly in both frozen .exe and dev modes."""
    if is_frozen():
        exe = Path(sys.executable).resolve()
        sibling_daemon = exe.with_name("skydyve-daemon.exe")
        if sibling_daemon.is_file():
            return [str(sibling_daemon)]
        return [str(exe), "serve"]
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.is_file() and os.environ.get("SKYDYVE_PREFER_PYTHONW", "1") != "0":
        return [str(pythonw), "-m", "skydyve", "serve"]
    return [sys.executable, "-m", "skydyve", "serve"]


def start_daemon_background(wait_seconds: float = 15.0, *, pipe_name: str | None = None) -> bool:
    """Start the Skydyve daemon detached with zero console window flash and wait for Named Pipe."""
    target = pipe_name or get_pipe_name()
    if is_daemon_running(timeout=0.3, pipe_name=target):
        return True
    ensure_dirs()
    env = dict(os.environ)
    env["SKYDYVE_PIPE_NAME"] = target
    # Clear PyInstaller's _MEIPASS2 so sibling frozen executables initialize cleanly
    env.pop("_MEIPASS2", None)
    if not is_frozen():
        repo_root = str(Path(__file__).resolve().parent.parent)
        existing_pp = env.get("PYTHONPATH", "")
        if repo_root not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root

    cmd = _daemon_launch_command()
    log_fh = open(LOG_PATH, "a", encoding="utf-8")
    try:
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": log_fh,
            "env": env,
            "close_fds": True,
        }
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **popen_kwargs)
    finally:
        log_fh.close()

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if is_daemon_running(timeout=0.25, pipe_name=target):
            return True
        time.sleep(0.08)
    return is_daemon_running(timeout=0.5, pipe_name=target)


def stop_daemon(wait_seconds: float = 4.0, *, pipe_name: str | None = None) -> bool:
    """Gracefully stop the running daemon via RPC, with TerminateProcess fallback."""
    target = pipe_name or get_pipe_name()
    if is_daemon_running(timeout=0.3, pipe_name=target):
        try:
            send_request("shutdown", {}, timeout=2.5, auto_start=False, pipe_name=target)
        except DaemonError:
            pass
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if not is_daemon_running(timeout=0.2, pipe_name=target):
                return True
            time.sleep(0.08)

    if PID_PATH.exists():
        try:
            pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            if pid_alive(pid):
                terminate_pid(pid)
                deadline = time.monotonic() + wait_seconds
                while time.monotonic() < deadline and pid_alive(pid):
                    time.sleep(0.08)
        except (OSError, ValueError):
            pass
        try:
            PID_PATH.unlink()
        except OSError:
            pass
    return not is_daemon_running(timeout=0.2, pipe_name=target)


def compute_tool_timeout(
    tool_name: str,
    args: dict[str, Any] | None = None,
    default: float = 60.0,
) -> float:
    """Compute an appropriate Named Pipe timeout for long-running tools."""
    params = args or {}
    name = tool_name.replace("-", "_")
    if name == "handoff":
        return max(default, float(params.get("timeout", 300.0)) + 15.0)
    if name == "wait_for":
        return max(default, float(params.get("timeout", 10.0)) + 15.0)
    if name == "system":
        return 15.0
    if name in ("type", "fill", "window_input") or (
        name == "browser" and str(params.get("action") or "").lower() == "fill"
    ):
        if not params.get("paste") and params.get("sequential", True) is not False:
            txt_len = len(str(params.get("text") or ""))
            try:
                delay_ms = max(0.0, float(params.get("delayMs", 20.0)))
            except (TypeError, ValueError):
                delay_ms = 20.0
            if txt_len > 0:
                return max(default, (txt_len * delay_ms / 1000.0) + 30.0)
    if name == "voice":
        action = str(params.get("action") or "status").lower().replace("-", "_")
        if action == "listen":
            return max(
                default,
                float(params.get("timeout", 8.0)) + float(params.get("maxDuration", 15.0)) + 20.0,
            )
        if action == "wait":
            return max(default, float(params.get("timeout", 30.0)) + 15.0)
        if action == "calibrate":
            return max(default, float(params.get("duration", 2.0)) + 15.0)
    if name == "run_steps":
        steps = params.get("steps") or []
        total = 120.0
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict):
                    s_name = str(step.get("tool", ""))
                    s_args = step.get("args") or {}
                    if s_name in ("handoff", "wait_for"):
                        total += compute_tool_timeout(s_name, s_args, default=15.0)
                    else:
                        total += 15.0
        return max(default, total)
    return default


def _read_rpc_response(pipe_handle: int, timeout: float, line_buf: bytearray | None = None) -> dict[str, Any]:
    buf = line_buf if line_buf is not None else bytearray()
    deadline = time.monotonic() + max(0.5, float(timeout))
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            break
        remaining = max(0.1, deadline - time.monotonic())
        chunk = pipe_read_chunk(pipe_handle, 65536, timeout=remaining)
        if not chunk:
            if not buf:
                raise DaemonError("Empty response from Skydyve daemon.")
            raw_line = bytes(buf)
            buf.clear()
            break
        buf.extend(chunk)
    line = raw_line.decode("utf-8", errors="replace")
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as exc:
        raise DaemonError(f"Invalid JSON from daemon: {line[:200]}") from exc
    if resp.get("error"):
        err = resp["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise DaemonError(msg)
    return resp


class DaemonClient:
    """Thread-safe persistent keep-alive Named Pipe client for the Skydyve daemon."""

    def __init__(
        self,
        *,
        auto_start: bool = True,
        on_reconnect: Any = None,
        pipe_name: str | None = None,
    ) -> None:
        self._auto_start = auto_start
        self._on_reconnect = on_reconnect
        self._pipe_name = pipe_name
        self._in_reconnect = False
        self._lock = threading.RLock()
        self._handle: int | None = None
        self._buf = bytearray()

    def _target_pipe(self) -> str:
        return self._pipe_name or get_pipe_name()

    def _ensure_pipe(self, timeout: float) -> int:
        if self._handle is not None:
            return self._handle
        target = self._target_pipe()
        try:
            handle = open_client_pipe(target, timeout=min(timeout, 2.0))
        except OSError:
            if not self._auto_start:
                raise DaemonError("Skydyve daemon is not running.")
            if not start_daemon_background(pipe_name=target):
                raise DaemonError(f"Failed to start Skydyve daemon. Check logs at {LOG_PATH}")
            handle = open_client_pipe(target, timeout=min(timeout, 3.0))
        self._handle = handle
        self._buf = bytearray()
        cb = self._on_reconnect
        if callable(cb) and not self._in_reconnect:
            self._in_reconnect = True
            try:
                cb(self)
            except Exception:
                pass
            finally:
                self._in_reconnect = False
        return handle

    def _reset_locked(self) -> None:
        if self._handle is not None:
            close_pipe(self._handle)
            self._handle = None
        self._buf = bytearray()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60.0,
        *,
        meta: dict[str, Any] | None = None,
    ) -> Any:
        req_id = uuid.uuid4().hex
        payload_params = dict(params or {})
        if meta:
            payload_params["meta"] = dict(meta)
        raw = (
            json.dumps({"id": req_id, "method": method, "params": payload_params}) + "\n"
        ).encode("utf-8")
        with self._lock:
            for attempt in range(2):
                had_existing = self._handle is not None
                try:
                    handle = self._ensure_pipe(timeout)
                    pipe_write_all(handle, raw, timeout=min(timeout, 30.0))
                    resp = _read_rpc_response(handle, timeout, self._buf)
                    return resp.get("result")
                except (OSError, DaemonError) as exc:
                    self._reset_locked()
                    if attempt == 0 and had_existing:
                        if "Daemon communication error" in str(exc) or "Empty response" in str(exc) or isinstance(exc, OSError):
                            continue
                    if isinstance(exc, OSError):
                        raise DaemonError(f"Daemon communication error: {exc}") from exc
                    raise

    def close(self) -> None:
        with self._lock:
            self._reset_locked()


def send_request(
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 60.0,
    auto_start: bool = True,
    *,
    meta: dict[str, Any] | None = None,
    pipe_name: str | None = None,
) -> Any:
    """Send a newline-delimited JSON-RPC request to the Skydyve Named Pipe daemon."""
    target = pipe_name or get_pipe_name()
    payload_params = dict(params or {})
    if meta:
        payload_params["meta"] = dict(meta)
    try:
        handle = open_client_pipe(target, timeout=min(timeout, 2.0))
    except OSError:
        if not auto_start:
            raise DaemonError("Skydyve daemon is not running.")
        if not start_daemon_background(pipe_name=target):
            raise DaemonError(f"Failed to start Skydyve daemon. Check logs at {LOG_PATH}")
        try:
            handle = open_client_pipe(target, timeout=min(timeout, 3.0))
        except OSError as exc:
            raise DaemonError(f"Daemon communication error: {exc}") from exc

    req_id = uuid.uuid4().hex
    raw = (
        json.dumps({"id": req_id, "method": method, "params": payload_params}) + "\n"
    ).encode("utf-8")
    try:
        pipe_write_all(handle, raw, timeout=min(timeout, 30.0))
        resp = _read_rpc_response(handle, timeout)
    except OSError as exc:
        raise DaemonError(f"Daemon communication error: {exc}") from exc
    finally:
        close_pipe(handle)
    return resp.get("result")
