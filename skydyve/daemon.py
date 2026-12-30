"""Background Windows Skydyve daemon: Named Pipe RPC server, Win32 loop, HUD, and Voice."""

from __future__ import annotations

import ctypes
import json
import os
import signal
import sys
import threading
from typing import Any

from skydyve.backends import create_backend
from skydyve.config import (
    MUTEX_NAME,
    PID_PATH,
    configure_logging,
    ensure_dirs,
    get_pipe_name,
    load_settings,
    set_process_name,
)
from skydyve.overlay import OverlayService
from skydyve.protocol import is_daemon_running
from skydyve.tools import SkydyveEngine
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import is_valid_handle, kernel32
from skydyve.win32.pipes import (
    close_pipe,
    connect_server_pipe,
    create_server_pipe,
    pipe_read_chunk,
    pipe_write_all,
)
from skydyve.win32.user32 import ensure_dpi_awareness


def _ensure_safe_stdio() -> None:
    """Guard against sys.stdout/stderr being None in windowed PyInstaller console=False builds."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


class SkydyveDaemon:
    """Runs the persistent Windows desktop automation daemon over Named Pipes."""

    def __init__(self, *, pipe_name: str | None = None) -> None:
        ensure_dpi_awareness()
        self.pipe_name = pipe_name or get_pipe_name()
        self.backend = create_backend()
        self.engine = SkydyveEngine(self.backend)
        self._stop_event = threading.Event()
        self._win_stop_handle: int = 0
        self._mutex_handle: int = 0
        self._overlay: OverlayService | None = None
        self._log = configure_logging()

    def _handle_rpc(self, method: str, params: dict[str, Any]) -> Any:
        if method == "ping":
            return {"pong": True, "pid": os.getpid(), "pipe": self.pipe_name}
        if method == "tool":
            name = str(params["name"])
            args = params.get("args") or {}
            meta = params.get("meta")
            if not isinstance(meta, dict):
                meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            return self.engine.dispatch(name, args, meta=meta)
        if method == "register_client":
            cid = str(params.get("clientId") or "").strip()
            existing = False
            clients_map = getattr(self.engine, "_connected_clients", None)
            if cid and isinstance(clients_map, dict):
                existing = cid in clients_map
            res = self.engine.register_client(params)
            if not existing:
                self._log.info("MCP client connected: %s (id=%s)", res.get("name"), res.get("clientId"))
            return res
        if method == "unregister_client":
            cid = str(params.get("clientId") or "")
            res = self.engine.unregister_client(cid)
            self._log.info("MCP client disconnected: id=%s removed=%s", cid, res.get("removed"))
            return res
        if method == "pair":
            return self.backend.connect(interactive=True)
        if method == "resume":
            return self.engine.resume_handoff(params.get("id"))
        if method == "overlay_state":
            return self.engine.overlay_state()
        if method == "overlay_action":
            act = str(params.get("action", ""))
            self._log.info("HUD action: %s", act)
            return self.engine.overlay_action(act)
        if method == "overlay_set_position":
            return self.engine.set_overlay_position(
                int(params.get("x", 0)),
                int(params.get("y", 0)),
            )
        if method == "shutdown":
            self._log.info("Shutdown requested over Named Pipe RPC")
            threading.Timer(0.08, self.stop).start()
            return {"stopping": True}
        raise ValueError(f"Unknown RPC method: {method!r}")

    def stop(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if kernel32 is not None and is_valid_handle(self._win_stop_handle):
            try:
                kernel32.SetEvent(ctypes.c_void_p(self._win_stop_handle))
            except Exception:
                pass

    def _serve_client(self, pipe_handle: int) -> None:
        buf = bytearray()
        try:
            while not self._stop_event.is_set():
                try:
                    chunk = pipe_read_chunk(pipe_handle, 65536, timeout=1.0)
                except TimeoutError:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    raw_line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if not raw_line.strip():
                        continue
                    req_id = None
                    try:
                        req = json.loads(raw_line.decode("utf-8"))
                        req_id = req.get("id")
                        method = str(req.get("method", ""))
                        params = req.get("params") or {}
                        result = self._handle_rpc(method, params)
                        resp = {"id": req_id, "result": result}
                    except Exception as exc:
                        self._log.exception("RPC error in %s: %s", req_id, exc)
                        resp = {"id": req_id, "error": {"code": -32000, "message": str(exc)}}
                    try:
                        pipe_write_all(pipe_handle, (json.dumps(resp) + "\n").encode("utf-8"), timeout=30.0)
                    except OSError:
                        return
        finally:
            close_pipe(pipe_handle, disconnect=True)

    def _accept_loop(self) -> None:
        # Always keep a standby listening pipe instance created before handing off
        # the connected one so clients never hit ERROR_FILE_NOT_FOUND between accepts.
        next_pipe: int | None = None
        try:
            while not self._stop_event.is_set():
                if next_pipe is None:
                    try:
                        next_pipe = create_server_pipe(self.pipe_name)
                    except OSError as exc:
                        self._log.error("Failed to create Named Pipe %s: %s", self.pipe_name, exc)
                        self._stop_event.wait(0.25)
                        continue
                pipe_h = next_pipe
                next_pipe = None
                # Pre-create standby instance while current instance awaits connection
                try:
                    next_pipe = create_server_pipe(self.pipe_name)
                except OSError:
                    next_pipe = None
                connected = False
                try:
                    connected = connect_server_pipe(pipe_h, self._win_stop_handle)
                except Exception as exc:
                    self._log.warning("ConnectNamedPipe error: %s", exc)
                    connected = False
                if not connected or self._stop_event.is_set():
                    close_pipe(pipe_h)
                    continue
                t = threading.Thread(target=self._serve_client, args=(pipe_h,), daemon=True)
                t.start()
        finally:
            if next_pipe is not None:
                close_pipe(next_pipe)

    def _start_voice(self) -> None:
        voice = getattr(self.engine, "voice", None)
        set_ucb = getattr(voice, "set_utterance_callback", None)
        if callable(set_ucb):
            try:
                set_ucb(
                    lambda entry: self._log.info(
                        "Voice utterance captured: id=%s dur=%sms engine=%s transcript=%s",
                        entry.get("id"),
                        entry.get("durationMs"),
                        entry.get("engine"),
                        (entry.get("transcript") or "<audio-only>")[:80],
                    )
                )
            except Exception:
                pass
        starter = getattr(self.engine, "start_voice_if_enabled", None)
        if callable(starter):
            try:
                res = starter()
                self._log.info(
                    "Voice startup: state=%s mode=%s listening=%s",
                    res.get("state"),
                    res.get("mode"),
                    res.get("listening"),
                )
            except Exception as exc:
                self._log.warning("Voice startup failed: %s", exc)

    def _start_overlay(self) -> None:
        if os.environ.get("SKYDYVE_DISABLE_HUD", "").strip().lower() in ("1", "true", "yes"):
            return
        try:
            settings = load_settings()
            if not settings.get("voiceOverlayEnabled", True):
                return
            overlay = OverlayService(
                self.engine.overlay_state,
                self.engine.overlay_action,
                getattr(self.engine, "set_overlay_position", None),
            )
            setter = getattr(self.engine, "set_overlay_notifier", None)
            if callable(setter):
                setter(overlay.publish)
            self._overlay = overlay
            ok = overlay.start()
            self._log.info("Win32 layered HUD service started: ok=%s", ok)
        except Exception as exc:
            self._log.warning("Win32 HUD startup failed: %s", exc)
            self._overlay = None

    def serve_forever(self) -> None:
        _ensure_safe_stdio()
        ensure_dpi_awareness()
        if is_daemon_running(timeout=0.3, pipe_name=self.pipe_name):
            return
        set_process_name()
        ensure_dirs()
        self._log = configure_logging()

        if IS_WINDOWS and kernel32 is not None:
            m = kernel32.CreateMutexW(None, False, MUTEX_NAME)
            if is_valid_handle(m):
                self._mutex_handle = int(m)
            evt = kernel32.CreateEventW(None, True, False, None)
            if is_valid_handle(evt):
                self._win_stop_handle = int(evt)

        self._log.info("Skydyve Windows daemon starting (pid=%d pipe=%s)", os.getpid(), self.pipe_name)
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")

        def _on_sig(_signum: int, _frame: Any) -> None:
            self.stop()

        for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _on_sig)
                except (OSError, ValueError):
                    pass

        # Bind Named Pipe server FIRST so clients/MCP connect immediately without waiting on HUD/Voice/Sources
        accept_thread = threading.Thread(target=self._accept_loop, name="skydyve-pipe-accept", daemon=True)
        accept_thread.start()

        def _init_subsystems() -> None:
            try:
                self.engine.start_background()
            except Exception as exc:
                self._log.warning("Background engine startup warning: %s", exc)
            self._start_overlay()
            self._start_voice()

        threading.Thread(target=_init_subsystems, name="skydyve-subsystems", daemon=True).start()

        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.25)
        finally:
            self._log.info("Skydyve Windows daemon stopping")
            if self._overlay is not None:
                try:
                    self._overlay.stop()
                except Exception:
                    pass
                self._overlay = None
            try:
                self.engine.shutdown()
            except Exception:
                pass
            try:
                self.backend.disconnect()
            except Exception:
                pass
            accept_thread.join(timeout=1.5)
            if kernel32 is not None:
                if is_valid_handle(self._win_stop_handle):
                    kernel32.CloseHandle(ctypes.c_void_p(self._win_stop_handle))
                    self._win_stop_handle = 0
                if is_valid_handle(self._mutex_handle):
                    kernel32.CloseHandle(ctypes.c_void_p(self._mutex_handle))
                    self._mutex_handle = 0
            try:
                PID_PATH.unlink()
            except OSError:
                pass


def run_daemon() -> None:
    """Entry point for `skydyve serve` and `skydyve-daemon.exe`."""
    SkydyveDaemon().serve_forever()
