"""Pure-stdlib Agent Client Protocol (ACP) client for Skydyve Live Voice Mode.

Keeps one persistent, dedicated voice session open with an ACP-capable agent
(`agy acp`, `opencode acp`). The agent remains the semantic brain for both
directions: Skydyve transcribes locally for wake-word gating and universal
agent text, attaches raw audio only when the agent advertises audio support,
streams the agent's reply sentences into local TTS, supports barge-in via
`session/cancel`, follow-up turns without repeating the wake word, and explicit
permission handling for `session/request_permission`.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

ACP_AGENT_COMMANDS: dict[str, tuple[str, ...]] = {
    "agy": ("agy", "acp"),
    "opencode": ("opencode", "acp"),
}
ACP_SUPPORTED_AGENTS = tuple(ACP_AGENT_COMMANDS.keys())
ACP_PROTOCOL_VERSION = 1
_DEFAULT_PROMPT_SYSTEM = (
    "You are Skydyve's live voice agent. Your reply is spoken aloud by a local TTS engine, "
    "so answer conversationally in at most two short sentences. Use Skydyve MCP tools quietly "
    "in the background when the user asks for a desktop action, then confirm briefly."
)


def resolve_acp_binary(
    agent: str,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Resolve an ACP-capable agent CLI binary (PATH, ~/.local/bin, ~/.opencode/bin, env override)."""
    name = str(agent or "").strip().lower()
    if name not in ACP_AGENT_COMMANDS:
        return None
    override = os.environ.get(f"SKYDYVE_ACP_BIN_{name.upper()}", "").strip()
    if override:
        return override
    found = which(name)
    if found:
        return found
    if which is shutil.which:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        exts = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
        dirs = (
            local_app / "Skydyve" / "bin",
            Path.home() / ".local" / "bin",
            Path.home() / ".opencode" / "bin",
            Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "npm",
        )
        for d in dirs:
            for ext in exts:
                candidate = d / f"{name}{ext}"
                if candidate.is_file():
                    return str(candidate)
    return None


def detect_acp_agents(
    which: Callable[[str], str | None] = shutil.which,
    *,
    only_available: bool = True,
) -> dict[str, Any]:
    """Report which ACP live-voice agents are installed."""
    available: list[str] = []
    binaries: dict[str, str] = {}
    for name in ACP_SUPPORTED_AGENTS:
        resolved = resolve_acp_binary(name, which)
        if resolved:
            binaries[name] = resolved
            available.append(name)
        elif not only_available:
            available.append(name)
    return {"available": available, "binaries": binaries, "supported": list(ACP_SUPPORTED_AGENTS)}


class AcpError(RuntimeError):
    """ACP transport or protocol error."""

    def __init__(self, message: str, *, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class AcpCancelled(AcpError):
    """Raised when an in-flight prompt was cancelled (barge-in)."""


class AcpPermissionDenied(AcpError):
    """Raised/recorded when the agent requested permission that was not granted."""


class AcpClient:
    """Persistent JSON-RPC-over-stdio ACP client for one live voice session."""

    def __init__(
        self,
        agent: str,
        *,
        which: Callable[[str], str | None] = shutil.which,
        cwd: str | Path | None = None,
        client_name: str = "skydyve-voice",
        client_version: str = "0.2.0",
        mcp_servers: list[dict[str, Any]] | None = None,
        permission_policy: str = "deny",
        on_permission: Callable[[dict[str, Any]], str | None] | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        prompt_timeout: float = 90.0,
        request_timeout: float = 30.0,
    ) -> None:
        self.agent = str(agent or "").strip().lower()
        self._which = which
        self._cwd = str(Path(cwd).expanduser()) if cwd is not None else str(Path.home())
        self._client_name = client_name
        self._client_version = client_version
        self._mcp_servers = list(mcp_servers or [])
        self._permission_policy = "allow" if str(permission_policy).lower() == "allow" else "deny"
        self._on_permission = on_permission
        self._on_update = on_update
        self._prompt_timeout = max(5.0, float(prompt_timeout))
        self._request_timeout = max(2.0, float(request_timeout))

        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[Any, dict[str, Any]] = {}
        self._next_id = 0
        self._closed = False
        self._session_id: str | None = None
        self._capabilities: dict[str, Any] = {}
        self._agent_info: dict[str, Any] = {}
        self._auth_methods: list[dict[str, Any]] = []
        self._authenticated: str | None = None
        self._supports_audio = False
        self._supports_load = False
        self._current_model: str | None = None
        self._last_error: str | None = None
        self._active_cancel: threading.Event | None = None
        self._permission_denials = 0
        self._permission_events: list[dict[str, Any]] = []
        self._text_parts: list[str] = []
        self._chunks = 0

    # ---- lifecycle -----------------------------------------------------
    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._closed

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def supports_audio(self) -> bool:
        return bool(self._supports_audio)

    def status(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "running": self.running,
            "sessionId": self._session_id,
            "supportsAudio": self._supports_audio,
            "supportsLoadSession": self._supports_load,
            "authenticated": self._authenticated,
            "agentInfo": dict(self._agent_info),
            "model": self._current_model,
            "permissionPolicy": self._permission_policy,
            "permissionDenials": self._permission_denials,
            "permissionEvents": list(self._permission_events[-4:]),
            "lastError": self._last_error,
        }

    def start(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Spawn the agent, initialize ACP, authenticate if needed, and open/load a session."""
        if self.running and self._session_id:
            return self.status()
        self.close()
        self._closed = False
        binary = resolve_acp_binary(self.agent, self._which)
        if not binary:
            raise AcpError(f"ACP agent binary not found for {self.agent!r}")
        cmd = [binary, "acp"]
        try:
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL,
                "text": True,
                "bufsize": 1,
                "cwd": self._cwd,
                "env": dict(os.environ),
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            self._proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            raise AcpError(f"Failed to start {binary} acp: {exc}") from exc
        self._reader = threading.Thread(
            target=self._reader_loop,
            name=f"skydyve-acp-{self.agent}",
            daemon=True,
        )
        self._reader.start()

        init = self._request(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                },
                "clientInfo": {"name": self._client_name, "version": self._client_version},
            },
            timeout=self._request_timeout,
        )
        self._capabilities = dict(init.get("agentCapabilities") or {})
        self._agent_info = dict(init.get("agentInfo") or {})
        self._auth_methods = [a for a in (init.get("authMethods") or []) if isinstance(a, dict)]
        prompt_caps = self._capabilities.get("promptCapabilities") or {}
        self._supports_audio = bool(isinstance(prompt_caps, dict) and prompt_caps.get("audio"))
        self._supports_load = bool(
            self._capabilities.get("loadSession") or self._capabilities.get("load_session")
        )

        self._maybe_authenticate()

        opened = False
        load_err: Exception | None = None
        if session_id and self._supports_load:
            try:
                load_res = self._request(
                    "session/load",
                    {
                        "sessionId": session_id,
                        "cwd": self._cwd,
                        "mcpServers": self._mcp_servers,
                    },
                    timeout=self._request_timeout,
                )
                if isinstance(load_res, dict):
                    self._session_id = session_id
                    self._capture_session_meta(load_res)
                    opened = True
            except Exception as exc:
                load_err = exc
        if not opened:
            new_res = self._request(
                "session/new",
                {"cwd": self._cwd, "mcpServers": self._mcp_servers},
                timeout=self._request_timeout,
            )
            sid = str((new_res or {}).get("sessionId") or "").strip()
            if not sid:
                raise AcpError(f"ACP session/new returned no sessionId (load error: {load_err})")
            self._session_id = sid
            self._capture_session_meta(new_res or {})
        self._last_error = None
        return self.status()

    def _capture_session_meta(self, result: dict[str, Any]) -> None:
        models = result.get("models")
        if isinstance(models, dict):
            self._current_model = str(models.get("currentModelId") or "").strip() or self._current_model

    def _maybe_authenticate(self) -> None:
        ids = [str(a.get("id") or "") for a in self._auth_methods]
        if not ids:
            return
        preferred: list[str] = []
        if "oauth-personal" in ids:
            preferred.append("oauth-personal")
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            if "gemini-api-key" in ids:
                preferred.append("gemini-api-key")
        # opencode-login / other ids: session/new may already work with existing CLI auth.
        for method_id in preferred:
            try:
                self._request(
                    "authenticate",
                    {"methodId": method_id},
                    timeout=self._request_timeout,
                )
                self._authenticated = method_id
                return
            except Exception as exc:
                self._last_error = str(exc)
        # Some agents (e.g. opencode) accept session/new with stored login and do not need authenticate.

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        if proc.stdin is not None:
                            proc.stdin.close()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=1.0)
            except OSError:
                pass
        reader = self._reader
        self._reader = None
        if reader is not None and reader.is_alive() and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        if proc is not None:
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                try:
                    if stream is not None and not stream.closed:
                        stream.close()
                except (OSError, ValueError):
                    pass
        self._session_id = None
        self._supports_audio = False
        self._supports_load = False
        self._authenticated = None
        self._cancel_all_pending(AcpError("ACP client closed"))

    # ---- JSON-RPC plumbing ---------------------------------------------
    def _next_request_id(self) -> int:
        with self._write_lock:
            self._next_id += 1
            return self._next_id

    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise AcpError("ACP agent is not running")
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise AcpError(f"Failed to write to ACP agent: {exc}") from exc

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        rid = self._next_request_id()
        waiter = {"event": threading.Event(), "result": None, "error": None}
        with self._pending_lock:
            self._pending[rid] = waiter
        try:
            self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except Exception:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise
        deadline = time.monotonic() + float(timeout if timeout is not None else self._request_timeout)
        while not waiter["event"].is_set():
            if cancel_event is not None and cancel_event.is_set():
                with self._pending_lock:
                    self._pending.pop(rid, None)
                raise AcpCancelled("ACP prompt cancelled")
            if self._proc is not None and self._proc.poll() is not None and not waiter["event"].is_set():
                with self._pending_lock:
                    self._pending.pop(rid, None)
                err = AcpError(f"ACP agent exited with status {self._proc.returncode}")
                self._last_error = str(err)
                raise err
            left = deadline - time.monotonic()
            if left <= 0:
                with self._pending_lock:
                    self._pending.pop(rid, None)
                err = AcpError(f"ACP request timed out: {method}")
                self._last_error = str(err)
                raise err
            waiter["event"].wait(timeout=min(0.1, left))
        if waiter["error"] is not None:
            err = waiter["error"]
            msg = str(err.get("message") or err)
            raise AcpError(msg, code=err.get("code"), data=err.get("data"))
        return waiter["result"] if isinstance(waiter["result"], dict) else {"result": waiter["result"]}

    def _cancel_all_pending(self, exc: Exception) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for waiter in items:
            if waiter["error"] is None and waiter["result"] is None:
                waiter["error"] = {"message": str(exc), "code": -32000}
            waiter["event"].set()

    def _resolve_pending(self, msg: dict[str, Any]) -> None:
        with self._pending_lock:
            waiter = self._pending.pop(msg.get("id"), None)
        if waiter is None:
            return
        if "error" in msg and msg.get("error") is not None:
            waiter["error"] = msg.get("error")
        else:
            waiter["result"] = msg.get("result")
        waiter["event"].set()

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg:
                    if msg.get("id") is not None:
                        self._handle_server_request(msg)
                    else:
                        self._handle_notification(msg)
                else:
                    self._resolve_pending(msg)
        except Exception as exc:
            self._last_error = str(exc)
        finally:
            self._cancel_all_pending(AcpError("ACP agent connection closed"))

    def _handle_notification(self, msg: dict[str, Any]) -> None:
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/update":
            update = params.get("update") if isinstance(params.get("update"), dict) else {}
            cb = self._on_update
            if callable(cb):
                try:
                    cb(update)
                except Exception:
                    pass

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            result = self._answer_permission(params)
            try:
                self._write({"jsonrpc": "2.0", "id": rid, "result": result})
            except Exception:
                pass
            return
        try:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": f"Client method not supported: {method}"},
                }
            )
        except Exception:
            pass

    def _answer_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        options = [o for o in (params.get("options") or []) if isinstance(o, dict)]
        allow_ids = [str(o.get("optionId") or "") for o in options if str(o.get("kind") or "") in ("allow_once", "allow_always")]
        deny_ids = [str(o.get("optionId") or "") for o in options if str(o.get("kind") or "") in ("reject_once", "reject_always")]
        decision: str | None = None
        cb = self._on_permission
        if callable(cb):
            try:
                decision = cb(dict(params))
            except Exception:
                decision = None
        if decision is None:
            decision = "allow" if self._permission_policy == "allow" else "deny"
        decision_norm = str(decision).strip().lower()
        allowed = decision_norm in ("allow", "allow_once", "approve", "yes")
        chosen: str | None = None
        if allowed:
            chosen = decision if decision_norm in allow_ids else (allow_ids[0] if allow_ids else None)
        else:
            chosen = deny_ids[0] if deny_ids else None
        self._permission_events.append(
            {
                "allowed": bool(allowed and chosen),
                "title": str((params.get("toolCall") or {}).get("title") or "")[:160]
                if isinstance(params.get("toolCall"), dict)
                else "",
                "decision": decision_norm,
            }
        )
        if not allowed or not chosen:
            self._permission_denials += 1
        if chosen:
            return {"outcome": {"outcome": "selected", "optionId": chosen}}
        return {"outcome": {"outcome": "cancelled"}}

    # ---- prompting -----------------------------------------------------
    def prompt(
        self,
        text: str,
        *,
        audio_path: str | Path | None = None,
        audio_base64: str | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        timeout: float | None = None,
        attach_audio: bool | None = None,
    ) -> dict[str, Any]:
        """Send one prompt to the persistent voice session and stream reply text chunks."""
        if not self.running or not self._session_id:
            raise AcpError("ACP session is not started")
        cleaned = str(text or "").strip()
        blocks: list[dict[str, Any]] = []
        use_audio = self._supports_audio if attach_audio is None else bool(attach_audio and self._supports_audio)
        audio_bytes: bytes | None = None
        if use_audio:
            if audio_base64:
                try:
                    audio_bytes = base64.b64decode(str(audio_base64), validate=False)
                except Exception:
                    audio_bytes = None
            elif audio_path:
                ap = Path(str(audio_path))
                if ap.is_file():
                    try:
                        audio_bytes = ap.read_bytes()
                    except OSError:
                        audio_bytes = None
        if cleaned:
            blocks.append({"type": "text", "text": cleaned})
        if audio_bytes:
            blocks.append(
                {
                    "type": "audio",
                    "data": base64.b64encode(audio_bytes).decode("ascii"),
                    "mimeType": "audio/wav",
                }
            )
        if not blocks:
            raise AcpError("Provide text or audio for an ACP prompt")

        cancel_event = threading.Event()
        self._active_cancel = cancel_event
        self._text_parts = []
        self._chunks = 0
        deltas: list[str] = []
        t0 = time.monotonic()

        def _on_update(update: dict[str, Any]) -> None:
            kind = str(update.get("sessionUpdate") or "")
            if kind != "agent_message_chunk":
                return
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                chunk = str(content.get("text") or "")
                if chunk:
                    self._chunks += 1
                    self._text_parts.append(chunk)
                    deltas.append(chunk)
                    if on_text_delta is not None:
                        try:
                            on_text_delta(chunk)
                        except Exception:
                            pass

        prev_cb = self._on_update
        self._on_update = _on_update
        try:
            try:
                result = self._request(
                    "session/prompt",
                    {"sessionId": self._session_id, "prompt": blocks},
                    timeout=float(timeout if timeout is not None else self._prompt_timeout),
                    cancel_event=cancel_event,
                )
                stop_reason = str(result.get("stopReason") or result.get("stop_reason") or "end_turn")
                if stop_reason == "cancelled" or cancel_event.is_set():
                    return {
                        "ok": False,
                        "cancelled": True,
                        "reply": "".join(deltas).strip(),
                        "stopReason": stop_reason,
                        "latencyMs": int(round((time.monotonic() - t0) * 1000.0)),
                        "sessionId": self._session_id,
                    }
                return {
                    "ok": True,
                    "cancelled": False,
                    "reply": "".join(deltas).strip(),
                    "stopReason": stop_reason,
                    "latencyMs": int(round((time.monotonic() - t0) * 1000.0)),
                    "sessionId": self._session_id,
                    "chunks": self._chunks,
                    "permissionDenials": self._permission_denials,
                    "usage": result.get("usage") if isinstance(result.get("usage"), dict) else None,
                }
            except AcpCancelled:
                return {
                    "ok": False,
                    "cancelled": True,
                    "reply": "".join(deltas).strip(),
                    "stopReason": "cancelled",
                    "latencyMs": int(round((time.monotonic() - t0) * 1000.0)),
                    "sessionId": self._session_id,
                }
        finally:
            if self._active_cancel is cancel_event:
                self._active_cancel = None
            self._on_update = prev_cb

    def cancel(self) -> bool:
        """Ask the agent to cancel the active prompt (barge-in). Never blocks."""
        ev = self._active_cancel
        if ev is not None:
            ev.set()
        if not self._session_id or not self.running:
            return False
        try:
            self._notify("session/cancel", {"sessionId": self._session_id})
            return True
        except Exception:
            return False


def split_sentences(text: str, *, min_chars: int = 2) -> tuple[list[str], str]:
    """Split a growing text buffer into complete spoken sentences plus leftover text."""
    out: list[str] = []
    buf = str(text or "")
    while True:
        cut = -1
        for i, ch in enumerate(buf):
            if ch in ".!?\n" and (ch != "." or i + 1 >= len(buf) or buf[i + 1].isspace()):
                cut = i + 1
                break
        if cut < 0:
            break
        sentence = " ".join(buf[:cut].split()).strip()
        rest = buf[cut:].lstrip()
        if sentence and len(sentence) >= min_chars:
            out.append(sentence)
            buf = rest
        else:
            break
    return out, buf
