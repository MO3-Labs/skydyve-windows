"""Zero-dependency stdio MCP JSON-RPC 2.0 server for Skydyve on Windows."""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from skydyve import __version__
from skydyve.config import resource_path, set_process_name
from skydyve.protocol import DaemonClient, compute_tool_timeout, send_request
from skydyve.tools import TOOL_SCHEMAS

SKILL_URI = "skill://skydyve/SKILL.md"
VOICE_INBOX_URI = "voice://skydyve/inbox"
MAX_INLINE_AUDIO_BYTES = 5 * 1024 * 1024

SERVER_INSTRUCTIONS = (
    "Skydyve for Windows controls the user's real Windows 10/11 desktop and hidden background "
    "browsers without stealing focus, raising windows, moving the real pointer, or touching the "
    "clipboard. Read skill://skydyve/SKILL.md first. Always prefer Skydyve MCP tools first (use "
    "`skydyve` CLI only as fallback). Workflow: call `context` and `status` for live desktop "
    "state, per-window capabilities `{uiaActions, valuePattern, cdp, win32Msg}`, and source health; "
    "bind a target with `launch` (defaults to `placement: 'below'` or `'hidden'` CreateDesktopW) "
    "or `snapshot { window }`; then act via `window_input` or semantic tools (`actions`, `snapshot` "
    "e* refs, `click`, `fill`, `type`, `press`, `scroll`, `hover`, `drag`, `select`, `set_value`). "
    "Bound operations route focus-free in priority order: Windows UI Automation / Win32 control "
    "messages -> per-tab browser CDP (never Page.bringToFront/Target.activateTarget) -> Win32 "
    "PostMessageW. Results report method, backgroundSafe, focusPreserved, targetFocusedByUser, "
    "verified, window, and zOrder. If a result reports `needsForeground` (e.g., UIPI or custom "
    "owner-drawn control), inspect `capabilities` and do not steal focus while the user is active: "
    "retry with `resumeWhenIdle: true` (10s GetLastInputInfo idle wait, yields immediately if user "
    "returns), use `handoff`, or pass `raise: true` only with explicit user permission. "
    "Always remind the user that Skydyve Voice Mode (`voice` tool + top-right 50% B&W 8-hexagon "
    "honeycomb HUD) is available for hands-free simultaneous operation."
)


def _skill_path() -> Path:
    return resource_path("SKILL.md")


def load_skill_markdown() -> str:
    path = _skill_path()
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return "# Skydyve for Windows\n\nWindows desktop automation MCP server.\n"


def _context_meta(extra: Any = None, *, base: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(base, dict):
        for key in ("agent", "session", "run"):
            val = base.get(key)
            if val is not None and str(val).strip():
                out[key] = str(val).strip()
    for env_key, meta_key in (
        ("SKYDYVE_AGENT", "agent"),
        ("SKYDYVE_SESSION", "session"),
        ("SKYDYVE_RUN", "run"),
    ):
        if meta_key not in out:
            val = os.environ.get(env_key)
            if val and val.strip():
                out[meta_key] = val.strip()
    if isinstance(extra, dict):
        for key in ("agent", "session", "run"):
            val = extra.get(key)
            if val is not None and str(val).strip():
                out[key] = str(val).strip()
    return out


def _resolve_include_audio_pref(value: Any) -> str:
    if isinstance(value, bool):
        return "always" if value else "never"
    norm = str(value or "auto").strip().lower()
    return norm if norm in ("auto", "always", "never") else "auto"


def _pick_voice_audio_path(result: dict[str, Any], pref: str) -> Path | None:
    candidate: Any = None
    if result.get("audioPath") and (
        pref == "always"
        or result.get("engine") == "audio-only"
        or str(result.get("deliveryFormat") or "").startswith("audio")
    ):
        candidate = result.get("audioPath")
    elif isinstance(result.get("items"), list):
        for item in reversed(result["items"]):
            if not isinstance(item, dict) or not item.get("audioPath"):
                continue
            if pref == "always" or (
                (item.get("engine") == "audio-only" or str(item.get("deliveryFormat") or "").startswith("audio"))
                and not item.get("resolvedBy")
            ):
                candidate = item.get("audioPath")
                break
    if not candidate:
        return None
    wav_path = Path(str(candidate))
    if not wav_path.is_file() or wav_path.suffix.lower() != ".wav":
        return None
    try:
        if wav_path.stat().st_size > MAX_INLINE_AUDIO_BYTES:
            return None
    except OSError:
        return None
    return wav_path


def _format_tool_result(
    tool_name: str,
    result: Any,
    *,
    protocol_version: str = "2024-11-05",
) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if tool_name == "voice" and isinstance(result, dict):
        pref = _resolve_include_audio_pref(result.get("includeAudio", "auto"))
        wants_audio = pref == "always" or (pref == "auto" and str(protocol_version) >= "2025-03-26")
        if wants_audio:
            wav_path = _pick_voice_audio_path(result, pref)
            if wav_path is not None:
                encoded = base64.b64encode(wav_path.read_bytes()).decode("ascii")
                content.append({"type": "audio", "data": encoded, "mimeType": "audio/wav"})
    if tool_name == "snapshot" and isinstance(result, dict) and "text" in result:
        content.append({"type": "text", "text": result["text"]})
    else:
        content.append({"type": "text", "text": json.dumps(result, indent=2)})
    return {"content": content, "isError": False}


def handle_message(
    msg: dict[str, Any],
    dispatcher: Callable[[str, dict[str, Any]], Any] | None = None,
    *,
    protocol_version: str = "2024-11-05",
    subscriptions: set[str] | None = None,
) -> dict[str, Any] | None:
    """Handle one MCP JSON-RPC 2.0 message and return a response dict (or None for notifications)."""
    method = msg.get("method", "")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    if msg_id is None:
        return None

    request_meta = _context_meta(
        params.get("_meta")
        if isinstance(params.get("_meta"), dict)
        else (params.get("meta") if isinstance(params.get("meta"), dict) else None)
    )

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False, "subscribe": True},
                },
                "serverInfo": {"name": "skydyve", "version": __version__},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_SCHEMAS}}

    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "resources": [
                    {
                        "uri": SKILL_URI,
                        "name": "skydyve",
                        "description": "How to understand, navigate, and automate a Windows desktop with Skydyve.",
                        "mimeType": "text/markdown",
                    },
                    {
                        "uri": VOICE_INBOX_URI,
                        "name": "voice-inbox",
                        "description": "Pending model-powered Voice Mode utterances awaiting interpretation.",
                        "mimeType": "application/json",
                    },
                ]
            },
        }

    if method == "resources/read":
        uri = params.get("uri", "")
        if uri == SKILL_URI:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "contents": [
                        {
                            "uri": SKILL_URI,
                            "mimeType": "text/markdown",
                            "text": load_skill_markdown(),
                        }
                    ]
                },
            }
        if uri == VOICE_INBOX_URI:
            try:
                if dispatcher is None:
                    inbox = send_request(
                        "tool",
                        {"name": "voice", "args": {"action": "poll", "clear": False, "includeAudio": "never"}},
                        timeout=15.0,
                        meta=request_meta or None,
                    )
                else:
                    inbox = dispatcher("voice", {"action": "poll", "clear": False, "includeAudio": "never"})
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "contents": [
                            {
                                "uri": VOICE_INBOX_URI,
                                "mimeType": "application/json",
                                "text": json.dumps(inbox, indent=2),
                            }
                        ]
                    },
                }
            except Exception as exc:
                return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": f"Failed to read voice inbox: {exc}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32002, "message": f"Resource not found: {uri}"}}

    if method == "resources/subscribe":
        uri = str(params.get("uri") or "")
        if uri != VOICE_INBOX_URI:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32002, "message": f"Resource not subscribable: {uri}"}}
        if subscriptions is not None:
            subscriptions.add(uri)
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "resources/unsubscribe":
        uri = str(params.get("uri") or "")
        if subscriptions is not None:
            subscriptions.discard(uri)
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        raw_args = params.get("arguments") or {}
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        arg_meta = args.pop("_meta", None)
        if isinstance(arg_meta, dict):
            request_meta = _context_meta(arg_meta, base=request_meta)
        try:
            if dispatcher is None:
                res = send_request(
                    "tool",
                    {"name": tool_name, "args": args},
                    timeout=compute_tool_timeout(tool_name, args),
                    meta=request_meta or None,
                )
            else:
                if request_meta:
                    args["_meta"] = request_meta
                res = dispatcher(tool_name, args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": _format_tool_result(tool_name, res, protocol_version=protocol_version),
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            }

    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def run_stdio_server(
    in_stream: Any = None,
    out_stream: Any = None,
    dispatcher: Callable[[str, dict[str, Any]], Any] | None = None,
) -> None:
    """Run the MCP JSON-RPC 2.0 loop over newline-delimited stdio."""
    set_process_name()
    reader = in_stream if in_stream is not None else sys.stdin
    writer = out_stream if out_stream is not None else sys.stdout
    writer_lock = threading.Lock()
    client: DaemonClient | None = None
    client_id = f"mcp-{uuid.uuid4().hex[:10]}"
    client_reg: dict[str, Any] | None = None
    active_dispatcher = dispatcher

    def _on_reconnect(dc: DaemonClient) -> None:
        if client_reg is not None:
            try:
                dc.call("register_client", dict(client_reg), timeout=5.0)
            except Exception:
                pass

    if active_dispatcher is None:
        client = DaemonClient(auto_start=True, on_reconnect=_on_reconnect)

        def _dispatch(name: str, args: dict[str, Any]) -> Any:
            meta = args.pop("_meta", None) if isinstance(args.get("_meta"), dict) else None
            return client.call("tool", {"name": name, "args": args}, timeout=compute_tool_timeout(name, args), meta=meta)

        active_dispatcher = _dispatch

    protocol_version = "2024-11-05"
    subscriptions: set[str] = set()

    try:
        for raw_line in reader:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") == "initialize":
                params = msg.get("params") or {}
                protocol_version = str(params.get("protocolVersion") or "2024-11-05")
                ci = params.get("clientInfo") or {}
                caps = params.get("capabilities") or {}
                client_reg = {
                    "clientId": client_id,
                    "name": str(ci.get("name") or "mcp-client"),
                    "version": str(ci.get("version") or ""),
                    "protocolVersion": protocol_version,
                    "supportsAudio": protocol_version >= "2025-03-26",
                    "supportsSampling": bool(caps.get("sampling")),
                }
                if client is not None:
                    try:
                        client.call("register_client", dict(client_reg), timeout=5.0)
                    except Exception:
                        pass
            resp = handle_message(
                msg,
                dispatcher=active_dispatcher,
                protocol_version=protocol_version,
                subscriptions=subscriptions,
            )
            if resp is not None:
                with writer_lock:
                    writer.write(json.dumps(resp) + "\n")
                    writer.flush()
    finally:
        if client is not None:
            try:
                client.call("unregister_client", {"clientId": client_id}, timeout=2.0)
            except Exception:
                pass
            client.close()
