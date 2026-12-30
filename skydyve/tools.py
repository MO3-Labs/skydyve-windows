"""Skydyve Windows tool engine: all 27 MCP tools, focus-free routing, Z-order policy, and HUD state."""

from __future__ import annotations

import ctypes
import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

from skydyve import __version__
from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.snapshot import RefEntry, SnapshotManager
from skydyve.a11y.tree import (
    Win32Node,
    WindowInfo,
    build_window_accessible,
    get_a11y_status,
    is_chromium_or_electron,
    list_windows as tree_list_windows,
    perform_node_action,
    scroll_node_into_view,
    select_node,
    set_node_text,
    set_node_value,
)
from skydyve.backends.base import DesktopBackend
from skydyve.backends.win32_input import (
    APPCOMMAND_MAP,
    can_post_message,
    invoke_window_menu_action,
    list_window_menu_actions,
    win32_bg_click,
    win32_bg_drag,
    win32_bg_hover,
    win32_bg_key_combo,
    win32_bg_scroll,
    win32_bg_type_text,
    win32_send_appcommand,
)
from skydyve.browser_cdp import BrowserManager, CDPError
from skydyve.config import load_settings, runtime_environment_info, save_settings
from skydyve.context.engine import ContextEngine
from skydyve.focus_lease import FocusLeaseManager
from skydyve.memory import SessionMemory
from skydyve.overlay import GREETING_LINES, GREETING_TITLE, OVERLAY_ACTIONS
from skydyve.placement import PlacementPolicy, ZOrderMeter, compute_occluded
from skydyve.system import SystemInspector
from skydyve.user_guard import UserActiveError, UserPriorityGuard
from skydyve.voice import VoiceManager
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import kernel32
from skydyve.win32.types import PROCESS_INFORMATION, STARTF_USESHOWWINDOW, STARTUPINFOW, SW_SHOWNOACTIVATE, SW_SHOWNORMAL
from skydyve.win32.user32 import user32
from skydyve.window_registry import StableWindowRegistry
from skydyve.wm import WindowManagerProvider, get_default_provider
from skydyve.wm.win32_wm import format_hwnd, parse_hwnd
from skydyve.workspace import WorkspaceManager

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "status",
        "description": "Report Skydyve Windows health: Win32 backend, WM provider, UIA/Win32 a11y, bound target, context health, memory, browser, voice, workspace, and OCR.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "windows",
        "description": "List open Windows top-level windows (w1, w2, ...) with exact Z-order stack, occlusion, and capabilities, or bind target / focus / close / minimize / maximize.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "target", "focus", "close", "minimize", "maximize"]},
                "window": {"type": "string"},
                "workspace": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "launch",
        "description": "Launch a Windows application below user windows by default (placement='below'), on an isolated hidden CreateDesktopW workspace ('hidden'), or foreground (explicit); auto-binds target.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "waitSeconds": {"type": "number"},
                "placement": {"type": "string", "enum": ["below", "hidden", "foreground"]},
                "background": {"type": "boolean"},
                "workspace": {"type": "boolean"},
                "raise": {"type": "boolean"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "actions",
        "description": "List or invoke focus-free Windows menu actions (WM_COMMAND), UIA actions, or media controls (WM_APPCOMMAND).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "invoke", "media"]},
                "window": {"type": "string"},
                "name": {"type": "string"},
                "commandId": {"type": "integer"},
                "mediaAction": {"type": "string"},
            },
        },
    },
    {
        "name": "select",
        "description": "Select a list row, combo item, or tab via UI Automation SelectionItemPattern or Win32 control message (focus-free).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "index": {"type": "integer"},
                "window": {"type": "string"},
            },
        },
    },
    {
        "name": "set_value",
        "description": "Set a slider/trackbar or numeric control value via UI Automation RangeValuePattern or Win32 TBM_SETPOS (focus-free).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "value": {"type": "number"},
                "window": {"type": "string"},
            },
            "required": ["ref", "value"],
        },
    },
    {
        "name": "workspace",
        "description": "Manage Skydyve's isolated Windows hidden desktop workspace (CreateDesktopW).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "start", "stop"]},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
            },
        },
    },
    {
        "name": "snapshot",
        "description": "Return a compact semantic UI outline of a bound/explicit window with refs (e1, e2...) via Windows UI Automation + Win32 fallback, with optional internal OCR for visible/workspace windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string"},
                "interactive": {"type": "boolean"},
                "find": {"type": "string"},
                "context": {"type": "integer"},
                "diff": {"type": "boolean"},
                "delta": {"type": "boolean"},
                "within": {"type": "string"},
                "depth": {"type": "integer"},
                "maxItems": {"type": "integer"},
                "ocr": {"type": "string", "enum": ["auto", "always", "never"]},
                "workspace": {"type": "boolean"},
            },
        },
    },
    {
        "name": "window_input",
        "description": "Focus-free target-directed input (click|fill|type|press|scroll|drag|hover|invoke): UIA -> CDP -> Win32 PostMessageW. Window-relative coords by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["click", "fill", "type", "press", "scroll", "drag", "hover", "invoke"]},
                "window": {"type": "string"},
                "ref": {"type": "string"},
                "selector": {"type": "string"},
                "text": {"type": "string"},
                "combo": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "dx": {"type": "number"},
                "dy": {"type": "number"},
                "button": {"type": "string"},
                "double": {"type": "boolean"},
                "clear": {"type": "boolean"},
                "sequential": {"type": "boolean"},
                "delayMs": {"type": "number"},
                "windowRelative": {"type": "boolean"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "click",
        "description": "Click a snapshot ref or coordinates through the focus-free router (UIA -> CDP -> PostMessageW).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "window": {"type": "string"},
                "button": {"type": "string"},
                "double": {"type": "boolean"},
                "pointer": {"type": "boolean"},
                "workspace": {"type": "boolean"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "move",
        "description": "Move pointer to absolute (x, y), a ref, or relative (dx, dy) (foreground guarded).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "dx": {"type": "number"},
                "dy": {"type": "number"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "smooth": {"type": "boolean"},
                "steps": {"type": "integer"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "mouse_button",
        "description": "Press ('down') or release ('up') a mouse button (foreground guarded).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["down", "up"]},
                "button": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "force": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "fill",
        "description": "Set text inside an input ref sequentially via UIA ValuePattern / Win32 WM_CHAR -> CDP -> PostMessageW with readback verification.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "text": {"type": "string"},
                "window": {"type": "string"},
                "paste": {"type": "boolean"},
                "clear": {"type": "boolean"},
                "sequential": {"type": "boolean"},
                "delayMs": {"type": "number"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "type",
        "description": "Type literal text sequentially into an optional ref/window via focus-free routes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "paste": {"type": "boolean"},
                "sequential": {"type": "boolean"},
                "delayMs": {"type": "number"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "press",
        "description": "Press a key or shortcut combo such as 'Return', 'Escape', 'Control+s', or 'Alt+F4'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "combo": {"type": "string"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
            "required": ["combo"],
        },
    },
    {
        "name": "hover",
        "description": "Hover over a ref or coordinates via focus-free CDP/PostMessageW first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "window": {"type": "string"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "drag",
        "description": "Drag from (x1, y1)/fromRef to (x2, y2)/toRef via focus-free routes first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "fromRef": {"type": "string"},
                "toRef": {"type": "string"},
                "window": {"type": "string"},
                "button": {"type": "string"},
                "steps": {"type": "integer"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "scroll",
        "description": "Scroll horizontally (dx) or vertically (dy) at optional ref or coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dx": {"type": "number"},
                "dy": {"type": "number"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "requireBackground": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
                "raise": {"type": "boolean"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "context",
        "description": "Read the live Windows desktop world model: focused window, Z-order stack with occlusion, bound target, dialogs, busy processes, browser events, and delta cursor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "integer"},
                "include": {"type": "array", "items": {"type": "string"}},
                "maxEvents": {"type": "integer"},
                "window": {"type": "string"},
            },
        },
    },
    {
        "name": "system",
        "description": "Read-only Windows OS inspection: processes, sessions, power, network, notifications, logs, mounts, all (bounded to 50 KB, no shell).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all"]},
                "pid": {"type": "integer"},
                "filter": {"type": "string"},
                "limit": {"type": "integer"},
                "unit": {"type": "string"},
                "lines": {"type": "integer"},
            },
        },
    },
    {
        "name": "wait_for",
        "description": "Wait until text, textGone, window, app, ref, or a context event appears.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "textGone": {"type": "string"},
                "window": {"type": "string"},
                "app": {"type": "string"},
                "ref": {"type": "string"},
                "event": {"type": "string"},
                "since": {"type": "integer"},
                "timeout": {"type": "number"},
                "ocr": {"type": "string"},
            },
        },
    },
    {
        "name": "clipboard",
        "description": "Read, write, or copy the focused selection using Win32 CF_UNICODETEXT.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "copy_focused"]},
                "text": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "handoff",
        "description": "Pause and notify the user (tray notification or `skydyve resume`) for UAC, passwords, 2FA, or human-only steps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "timeout": {"type": "number"},
            },
            "required": ["message"],
        },
    },
    {
        "name": "memory",
        "description": "Read or update persistent per-agent/session/run memory, target binding, origin window, and redacted action history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "summary", "list", "set_task", "clear", "target", "set_target",
                        "clear_target", "contexts", "set_origin", "clear_origin", "refocus", "complete_task",
                    ],
                },
                "limit": {"type": "integer"},
                "tool": {"type": "string"},
                "window": {"type": "string"},
                "task": {"type": "string"},
                "note": {"type": "string"},
                "raise": {"type": "boolean"},
                "resumeWhenIdle": {"type": "boolean"},
            },
        },
    },
    {
        "name": "browser",
        "description": "Control a Chromium-based browser (Chrome, Edge, Brave, Chromium) over background CDP without focus stealing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status", "start", "navigate", "snapshot", "dom", "ax", "events",
                        "click", "fill", "press", "scroll", "text", "eval", "tabs", "stop",
                    ],
                },
                "url": {"type": "string"},
                "port": {"type": "integer"},
                "headless": {"type": "boolean"},
                "headed": {"type": "boolean"},
                "binary": {"type": "string"},
                "tabId": {"type": "string"},
                "ref": {"type": "string"},
                "selector": {"type": "string"},
                "text": {"type": "string"},
                "combo": {"type": "string"},
                "expression": {"type": "string"},
                "dx": {"type": "number"},
                "dy": {"type": "number"},
                "attrs": {"type": "array", "items": {"type": "string"}},
                "interactiveOnly": {"type": "boolean"},
                "find": {"type": "string"},
                "delayMs": {"type": "number"},
                "sequential": {"type": "boolean"},
                "clear": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "voice",
        "description": "Default-on model-powered hands-free Live Voice Mode (winmm capture + Piper/Edge-TTS/SAPI5 + ACP).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status", "start", "stop", "mute", "unmute", "push_to_talk", "listen",
                        "poll", "wait", "get_audio", "calibrate", "configure", "resolve",
                        "dictate", "speak", "stop_speaking", "command", "connect",
                    ],
                },
                "text": {"type": "string"},
                "id": {"type": "string"},
                "transcript": {"type": "string"},
                "intent": {"type": "string"},
                "reply": {"type": "string"},
                "speak": {"type": "boolean"},
                "wait": {"type": "boolean"},
                "mode": {"type": "string"},
                "duration": {"type": "number"},
                "timeout": {"type": "number"},
                "persist": {"type": "boolean"},
                "autoStart": {"type": "boolean"},
                "wakeWord": {"type": "string"},
                "energyThreshold": {"type": "number"},
                "includeAudio": {"type": "string"},
                "clear": {"type": "boolean"},
                "tool": {"type": "string"},
                "args": {"type": "object"},
                "execute": {"type": "boolean"},
            },
        },
    },
    {
        "name": "run_steps",
        "description": "Run an ordered list of {tool, args} steps sequentially in one call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                        },
                        "required": ["tool"],
                    },
                }
            },
            "required": ["steps"],
        },
    },
]


class SkydyveEngine:
    """Central Windows automation engine executing all 27 Skydyve tools."""

    def __init__(
        self,
        backend: DesktopBackend,
        *,
        wm_provider: WindowManagerProvider | None = None,
        workspace: WorkspaceManager | None = None,
        memory: SessionMemory | None = None,
        browser: BrowserManager | None = None,
        system: SystemInspector | None = None,
        user_guard: UserPriorityGuard | None = None,
        start_sources: bool = True,
    ) -> None:
        self.backend = backend
        self.settings = load_settings()
        self.policy = PlacementPolicy(self.settings)
        self.wm: WindowManagerProvider = wm_provider if wm_provider is not None else get_default_provider()
        self.workspace = workspace if workspace is not None else WorkspaceManager()
        self.memory = memory if memory is not None else SessionMemory()
        self.registry = StableWindowRegistry()
        self.snapshots = SnapshotManager()
        self.browser = browser if browser is not None else BrowserManager()
        self.system = system if system is not None else SystemInspector()
        self.user_guard = user_guard if user_guard is not None else UserPriorityGuard(
            enabled=bool(self.settings.get("userPriority", True)),
            idle_threshold_ms=int(self.settings.get("userIdleThresholdMs", 2000)),
            yield_wait_seconds=float(self.settings.get("yieldWaitSeconds", 0.8)),
        )
        self.focus_lease = FocusLeaseManager(
            self.wm,
            self.user_guard,
            idle_ms=self.policy.focus_lease_idle_ms,
            max_ms=self.policy.focus_lease_max_ms,
        )
        self.z_meter = ZOrderMeter()
        self.context = ContextEngine(
            wm_provider=self.wm,
            registration=self.registry,
            browser=self.browser,
            workspace=self.workspace,
            settings=self.settings,
            start_sources=start_sources,
        )
        self.voice = VoiceManager(
            dispatcher=self.dispatch,
            memory=self.memory,
        )
        self._lock = threading.RLock()
        self._handoffs: dict[str, threading.Event] = {}
        self._below_tokens: dict[str, list[str]] = {}
        self._connected_clients: dict[str, dict[str, Any]] = {}
        self._overlay_notifier: Callable[[dict[str, Any]], None] | None = None
        self._recent_logs: list[str] = ["Skydyve Windows daemon ready"]
        self._last_action = "ready"
        self._greeting_visible = bool(self.settings.get("voiceGreetingEnabled", True))
        self._greeting_seq = uuid.uuid4().hex[:8]
        self.voice.set_client_info_provider(self._client_info_summary)
        self.voice.set_state_callback(lambda _st: self._notify_overlay())

    # ------------------------------------------------------------------ lifecycle & HUD
    def start_background(self) -> None:
        self.context.start()

    def shutdown(self) -> None:
        try:
            self.voice.stop()
        except Exception:
            pass
        try:
            self.context.stop()
        except Exception:
            pass
        try:
            self.browser.stop()
        except Exception:
            pass
        try:
            self.workspace.stop()
        except Exception:
            pass
        if hasattr(self.wm, "stop"):
            try:
                self.wm.stop()  # type: ignore[attr-defined]
            except Exception:
                pass

    def register_client(self, params: dict[str, Any]) -> dict[str, Any]:
        cid = str(params.get("clientId") or uuid.uuid4().hex[:10])
        info = {
            "clientId": cid,
            "name": str(params.get("name") or "mcp-client"),
            "version": str(params.get("version") or ""),
            "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
            "supportsAudio": bool(params.get("supportsAudio")),
            "supportsSampling": bool(params.get("supportsSampling")),
            "connectedAt": time.time(),
        }
        with self._lock:
            self._connected_clients[cid] = info
        self._notify_overlay()
        return info

    def unregister_client(self, client_id: str) -> dict[str, Any]:
        with self._lock:
            removed = self._connected_clients.pop(str(client_id), None) is not None
        self._notify_overlay()
        return {"ok": True, "removed": removed}

    def _client_info_summary(self) -> dict[str, Any]:
        with self._lock:
            clients = list(self._connected_clients.values())
        if not clients:
            return {"connected": False, "count": 0, "primary": None, "clients": []}
        primary = clients[-1]
        return {"connected": True, "count": len(clients), "primary": primary, "clients": clients}

    def set_overlay_notifier(self, fn: Callable[[dict[str, Any]], None] | None) -> None:
        self._overlay_notifier = fn

    def _notify_overlay(self) -> None:
        cb = self._overlay_notifier
        if callable(cb):
            try:
                cb(self.overlay_state())
            except Exception:
                pass

    def _log_hud(self, line: str) -> None:
        with self._lock:
            self._recent_logs.append(str(line)[:80])
            if len(self._recent_logs) > 20:
                self._recent_logs = self._recent_logs[-20:]
        self._notify_overlay()

    def start_voice_if_enabled(self) -> dict[str, Any]:
        self.settings = load_settings()
        if not self.settings.get("voiceAutoStart", True):
            return self.voice.status()
        try:
            return self.voice.start()
        except Exception as exc:
            return {"ok": False, "state": "error", "listening": False, "error": str(exc)}

    def overlay_state(self) -> dict[str, Any]:
        st = load_settings()
        vst = self.voice.status()
        clients = self._client_info_summary()
        primary = clients.get("primary") or {}
        mem = self.memory.summary()
        target = mem.get("target") or {}
        return {
            "online": True,
            "overlayEnabled": bool(st.get("voiceOverlayEnabled", True)),
            "hudOpacity": float(st.get("hudOpacity", 0.50)),
            "hudX": st.get("hudX"),
            "hudY": st.get("hudY"),
            "greetingEnabled": bool(st.get("voiceGreetingEnabled", True)),
            "greetingVisible": bool(self._greeting_visible),
            "greetingSeq": self._greeting_seq,
            "greetingTitle": GREETING_TITLE,
            "greetingLines": list(GREETING_LINES),
            "voiceState": str(vst.get("state") or "idle"),
            "voiceListening": bool(vst.get("listening")),
            "voiceSpeaking": bool(vst.get("speaking")),
            "talkBackEnabled": bool(vst.get("talkBack", True)),
            "voiceOutputMode": str(vst.get("outputMode") or "none"),
            "ttsEngine": str(vst.get("ttsEngine") or ""),
            "voiceAvailable": bool(vst.get("available")),
            "voiceAutoStart": bool(st.get("voiceAutoStart", True)),
            "voiceMode": str(vst.get("mode") or "agent"),
            "voiceLevel": float(vst.get("level") or 0.0),
            "wakeWord": str(vst.get("wakeWord") or ""),
            "modelConnected": bool(clients.get("connected")),
            "connectedModel": str(primary.get("name") or ""),
            "task": str(mem.get("task") or ""),
            "lastAction": self._last_action,
            "target": str(target.get("id") or ""),
            "targetApp": str(target.get("app") or ""),
            "userDictation": str(vst.get("lastTranscript") or ""),
            "skydyveReply": str(vst.get("lastReply") or ""),
            "recentLogs": list(self._recent_logs[-8:]),
            "backgroundInput": "UIA/CDP/WIN32",
            "backgroundSafe": True,
            "zOrderPolicy": self.policy.z_order_policy,
        }

    def set_overlay_position(self, x: int, y: int) -> dict[str, Any]:
        st = load_settings()
        st["hudX"] = int(x)
        st["hudY"] = int(y)
        save_settings(st)
        self.settings = st
        self._notify_overlay()
        return {"ok": True, "hudX": int(x), "hudY": int(y)}

    def overlay_action(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip()
        if act not in OVERLAY_ACTIONS:
            return {"ok": False, "error": f"Unknown overlay action: {act!r}"}
        if act == "mute":
            res = self.voice.mute()
        elif act == "unmute":
            res = self.voice.unmute()
        elif act == "pushToTalk":
            res = self.voice.push_to_talk()
        elif act == "replayGreeting":
            self._greeting_visible = True
            self._greeting_seq = uuid.uuid4().hex[:8]
            res = {"ok": True, "greetingVisible": True}
        else:
            self._greeting_visible = False
            res = {"ok": True, "greetingVisible": False}
        self._notify_overlay()
        return res

    # ------------------------------------------------------------------ window helpers
    def _enumerate_windows(self, *, workspace_only: bool = False) -> list[WindowInfo]:
        wins: list[WindowInfo] = []
        if workspace_only:
            prov = self.workspace.provider()
            if prov is not None and prov.available():
                raw = tree_list_windows(prov)
                for w in raw:
                    w.hidden_workspace = True
                    wins.append(w)
        else:
            wins = tree_list_windows(self.wm)
            # Also include hidden workspace windows if workspace is active
            ws_prov = self.workspace.provider()
            if ws_prov is not None and ws_prov.available():
                ws_wins = tree_list_windows(ws_prov)
                for w in ws_wins:
                    w.hidden_workspace = True
                    w.focused = False
                    w.active = False
                    wins.append(w)

        # Assign stable IDs via StableWindowRegistry and compute occlusion
        for w in wins:
            rec = self.registry.resolve_or_create(
                provider=w.wm_provider or "win32",
                wm_id=w.wm_id or "",
                stable_seq=w.stable_seq,
                pid=w.pid,
                app=w.app,
                title=w.title,
            )
            w.id = rec.id
        wm_objs = self.wm.list_windows() if self.wm.available() else []
        for w in wins:
            if not w.hidden_workspace and w.wm_id:
                w.occluded = compute_occluded(wm_objs, w.wm_id)
        return wins

    def _capabilities_for_window(self, win: WindowInfo) -> dict[str, bool]:
        hwnd = parse_hwnd(win.wm_id)
        has_msg = can_post_message(hwnd)
        has_uia = bool(hwnd and IS_WINDOWS)
        has_val = has_uia
        has_cdp = bool(is_chromium_or_electron(win.app, win.exe, win.cmdline) and self.browser.status().get("running"))
        return {
            "uiaActions": has_uia,
            "valuePattern": has_val,
            "cdp": has_cdp,
            "win32Msg": has_msg,
        }

    def _window_echo(self, win: WindowInfo) -> dict[str, Any]:
        return {
            "id": win.id,
            "app": win.app,
            "title": win.title,
            "pid": win.pid,
            "wmId": win.wm_id,
            "focusedByUser": bool(win.focused and not win.hidden_workspace),
            "stackIndex": win.stack_index,
            "occluded": bool(win.occluded),
            "hiddenWorkspace": bool(win.hidden_workspace),
            "capabilities": self._capabilities_for_window(win),
        }

    def _resolve_window(
        self,
        window_spec: str | None,
        *,
        ctx_key: str | None = None,
        allow_bound: bool = True,
        workspace_only: bool = False,
    ) -> tuple[WindowInfo | None, dict[str, Any] | None]:
        wins = self._enumerate_windows(workspace_only=workspace_only)
        if window_spec:
            spec = str(window_spec).strip()
            low = spec.lower()
            for w in wins:
                if w.id.lower() == low or (w.wm_id and w.wm_id.lower() == low):
                    return w, None
            for w in wins:
                if low in w.title.lower() or low in w.app.lower():
                    return w, None
            return None, {"ok": False, "gone": True, "error": f"Window not found: {window_spec!r}", "candidates": [self._window_echo(w) for w in wins[:15]]}

        if allow_bound:
            bound = self.memory.get_target()
            if isinstance(bound, dict) and bound.get("id"):
                bid = str(bound["id"]).lower()
                bwm = str(bound.get("wmId") or "").lower()
                for w in wins:
                    if w.id.lower() == bid or (bwm and w.wm_id and w.wm_id.lower() == bwm):
                        return w, None
                return None, {"ok": False, "gone": True, "target": bound, "error": "Bound target window is no longer open."}

        return None, {
            "ok": False,
            "needsTarget": True,
            "error": "No target window bound. Call launch, snapshot {window}, or windows {action:'target', window}.",
            "candidates": [self._window_echo(w) for w in wins[:15]],
        }

    def _bind_target(self, win: WindowInfo, *, ctx_key: str | None = None) -> dict[str, Any]:
        del ctx_key
        echo = self._window_echo(win)
        self.memory.set_target(echo)
        self.context.set_target(echo)
        self._notify_overlay()
        return echo

    def _needs_foreground(
        self,
        reason: str,
        win: WindowInfo,
        *,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        active, idle_ms = self.user_guard.is_user_active()
        out: dict[str, Any] = {
            "ok": False,
            "needsForeground": True,
            "reason": reason,
            "capabilities": self._capabilities_for_window(win),
            "idleResume": self.policy.idle_resume_info(idle_ms, user_active=active),
            "window": self._window_echo(win),
            "hint": "Pass resumeWhenIdle:true to wait for 10s user idle, raise:true with explicit user permission, or use handoff.",
        }
        if extra:
            out.update(extra)
        return out

    # ------------------------------------------------------------------ main dispatch
    def dispatch(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        name = str(tool_name or "").strip().lower().replace("-", "_")
        params = dict(args or {})
        ctx_meta = meta if isinstance(meta, dict) else (params.pop("_meta", None) if isinstance(params.get("_meta"), dict) else None)
        self._last_action = name

        handlers: dict[str, Callable[[dict[str, Any], str | None], dict[str, Any]]] = {
            "status": self._tool_status,
            "windows": self._tool_windows,
            "launch": self._tool_launch,
            "actions": self._tool_actions,
            "select": self._tool_select,
            "set_value": self._tool_set_value,
            "workspace": self._tool_workspace,
            "snapshot": self._tool_snapshot,
            "window_input": self._tool_window_input,
            "click": self._tool_click,
            "move": self._tool_move,
            "mouse_button": self._tool_mouse_button,
            "fill": self._tool_fill,
            "type": self._tool_type,
            "press": self._tool_press,
            "hover": self._tool_hover,
            "drag": self._tool_drag,
            "scroll": self._tool_scroll,
            "context": self._tool_context,
            "system": self._tool_system,
            "wait_for": self._tool_wait_for,
            "clipboard": self._tool_clipboard,
            "handoff": self._tool_handoff,
            "memory": self._tool_memory,
            "browser": self._tool_browser,
            "voice": self._tool_voice,
            "run_steps": self._tool_run_steps,
        }
        fn = handlers.get(name)
        if fn is None:
            raise ValueError(f"Unknown Skydyve tool: {tool_name!r}")

        with self.memory.context(ctx_meta):
            result = fn(params, None)
            if name not in ("status", "context", "memory", "voice"):
                try:
                    self.memory.record(name, params, result)
                except Exception:
                    pass
                self._log_hud(f"{name}: {'ok' if result.get('ok', True) else result.get('reason') or result.get('error') or 'fail'}")
        return result

    # ------------------------------------------------------------------ tools
    def _tool_status(self, _args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        del ctx_key
        return {
            "ok": True,
            "version": __version__,
            "runtime": runtime_environment_info(),
            "backend": self.backend.status(),
            "wm": self.wm.status(),
            "a11y": get_a11y_status(),
            "ocr": {"available": ocr_mod.is_available(), "binary": ocr_mod.find_tesseract()},
            "workspace": self.workspace.status(),
            "userGuard": self.user_guard.status(),
            "focusLease": self.focus_lease.status(),
            "context": self.context.status(),
            "browser": self.browser.status(),
            "voice": self.voice.status(),
            "memory": self.memory.summary(),
            "target": self.memory.get_target(),
            "clients": self._client_info_summary(),
            "zOrderPolicy": self.policy.z_order_policy,
        }

    def _tool_windows(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        ws_only = bool(args.get("workspace"))
        if action == "list":
            wins = self._enumerate_windows(workspace_only=ws_only)
            return {
                "ok": True,
                "count": len(wins),
                "target": self.memory.get_target(),
                "windows": [{**w.to_dict(), "capabilities": self._capabilities_for_window(w)} for w in wins],
            }

        win, err = self._resolve_window(args.get("window"), ctx_key=ctx_key, allow_bound=(action != "target"), workspace_only=ws_only)
        if err is not None or win is None:
            return err or {"ok": False, "error": "Window not found."}

        if action == "target":
            echo = self._bind_target(win, ctx_key=ctx_key)
            return {"ok": True, "action": "target", "target": echo, "window": echo}

        if action == "focus":
            refusal = self.policy.gate_raise("windows.focus", args, self._window_echo(win))
            if refusal is not None:
                return refusal
            try:
                self.user_guard.ensure_user_idle(force=bool(args.get("force")))
            except UserActiveError as exc:
                return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}
            before = self.z_meter.snapshot(self.wm, win.wm_id)
            ok = self.wm.focus(win.wm_id or "")
            after = self.z_meter.snapshot(self.wm, win.wm_id)
            return {"ok": ok, "action": "focus", "window": self._window_echo(win), "zOrder": self.z_meter.diff(before, after, win.wm_id)}

        if action == "close":
            ok = bool(getattr(self.wm, "close_window")(win.wm_id or ""))
            return {"ok": ok, "action": "close", "window": self._window_echo(win)}
        if action == "minimize":
            ok = bool(getattr(self.wm, "minimize_window")(win.wm_id or ""))
            return {"ok": ok, "action": "minimize", "window": self._window_echo(win)}
        if action == "maximize":
            ok = bool(getattr(self.wm, "maximize_window")(win.wm_id or ""))
            return {"ok": ok, "action": "maximize", "window": self._window_echo(win)}
        raise ValueError(f"Unknown windows action: {action!r}")

    def _tool_launch(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        target = str(args.get("target") or "").strip()
        if not target:
            raise ValueError("launch requires 'target'.")
        extra_args = [str(a) for a in (args.get("args") or [])]
        wait_s = max(0.2, min(15.0, float(args.get("waitSeconds", 3.0) or 3.0)))
        placement = self.policy.resolve_launch_placement(args)

        if placement == "foreground":
            refusal = self.policy.gate_raise("launch.foreground", {**args, "foreground": args.get("placement") == "foreground" or args.get("raise")})
            if refusal is not None:
                return refusal

        if extra_args:
            cmd = [target, *extra_args]
        elif os.path.isfile(target):
            cmd = [target]
        else:
            resolved = shutil.which(target)
            cmd = [resolved] if resolved else shlex.split(target, posix=False)

        before = self.z_meter.snapshot(self.wm)
        before_ids = {w.wm_id for w in self._enumerate_windows() if w.wm_id}
        prev_fg = before.get("focused")

        if placement == "hidden":
            pid = self.workspace.launch_command(cmd)
            self.context.track_pid(pid)
            found: WindowInfo | None = None
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                for w in self._enumerate_windows(workspace_only=True):
                    if w.pid == pid:
                        found = w
                        break
                if found is not None:
                    break
                time.sleep(0.1)
            echo = self._bind_target(found, ctx_key=ctx_key) if found else None
            after = self.z_meter.snapshot(self.wm)
            return {
                "ok": True,
                "pid": pid,
                "placement": "hidden",
                "workspace": self.workspace.status(),
                "window": echo,
                "target": echo,
                "zOrder": self.z_meter.diff(before, after, found.wm_id if found else None),
            }

        # Launch on main desktop: SW_SHOWNOACTIVATE + armed keep-below hook for placement='below'
        pid = 0
        if IS_WINDOWS and kernel32 is not None:
            si = STARTUPINFOW()
            si.cb = ctypes.sizeof(STARTUPINFOW)
            si.dwFlags = STARTF_USESHOWWINDOW
            si.wShowWindow = SW_SHOWNORMAL if placement == "foreground" else SW_SHOWNOACTIVATE
            pi = PROCESS_INFORMATION()
            cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
            ok = kernel32.CreateProcessW(None, cmd_buf, None, None, False, 0, None, None, ctypes.byref(si), ctypes.byref(pi))
            if not ok:
                raise OSError(f"CreateProcessW failed for {cmd!r}: winerror={ctypes.get_last_error()}")
            pid = int(pi.dwProcessId)
            kernel32.CloseHandle(pi.hThread)
            kernel32.CloseHandle(pi.hProcess)
        else:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            pid = int(proc.pid)

        self.context.track_pid(pid)
        arm_tok: str | None = None
        if placement == "below":
            arm_tok = self.wm.arm_background_launch(pid, ttl_ms=int(wait_s * 1000) + 1500, restore_focus_id=prev_fg)

        found_win: WindowInfo | None = None
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            cur_wins = self._enumerate_windows()
            for w in cur_wins:
                if w.pid == pid or (w.wm_id and w.wm_id not in before_ids):
                    found_win = w
                    break
            if found_win is not None:
                break
            time.sleep(0.08)

        if found_win is not None and placement == "below" and found_win.wm_id:
            self.wm.lower(found_win.wm_id)
            if prev_fg and prev_fg != found_win.wm_id:
                cur_fg_win = self.wm.focused_window()
                if cur_fg_win and cur_fg_win.wm_id == found_win.wm_id:
                    self.wm.restore_focus(prev_fg)
            if self.policy.keep_below_watch:
                wtok = self.wm.watch_below([found_win.wm_id], ttl_ms=15000)
                if wtok:
                    self._below_tokens.setdefault(found_win.wm_id, []).append(wtok)
            if self.policy.z_order_settle_ms > 0:
                time.sleep(self.policy.z_order_settle_ms / 1000.0)
            # Re-read updated window metadata after lowering
            for w in self._enumerate_windows():
                if w.wm_id == found_win.wm_id:
                    found_win = w
                    break

        if arm_tok:
            self.wm.release_below(arm_tok)

        after = self.z_meter.snapshot(self.wm, found_win.wm_id if found_win else None)
        zdiff = self.z_meter.diff(before, after, found_win.wm_id if found_win else None)
        echo = self._bind_target(found_win, ctx_key=ctx_key) if found_win is not None else None
        if echo:
            self.memory.track_launch(target, pid, window=echo)
        return {
            "ok": True,
            "pid": pid,
            "placement": placement,
            "window": echo,
            "target": echo,
            "zOrder": zdiff,
            "backgroundSafe": placement != "foreground",
        }

    def _tool_actions(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        if action == "media":
            media_act = str(args.get("mediaAction") or args.get("name") or "").strip().lower()
            win, _ = self._resolve_window(args.get("window"), ctx_key=ctx_key, allow_bound=True)
            hwnd = parse_hwnd(win.wm_id) if win else 0
            ok = win32_send_appcommand(hwnd, media_act)
            return {"ok": ok, "action": "media", "mediaAction": media_act, "available": sorted(APPCOMMAND_MAP.keys()), "backgroundSafe": True}

        win, err = self._resolve_window(args.get("window"), ctx_key=ctx_key, allow_bound=True)
        if err is not None or win is None:
            return err or {"ok": False, "error": "Window not found."}
        hwnd = parse_hwnd(win.wm_id)
        menus = list_window_menu_actions(hwnd)
        if action == "list":
            return {
                "ok": True,
                "window": self._window_echo(win),
                "actions": menus,
                "mediaActions": sorted(APPCOMMAND_MAP.keys()),
                "backgroundSafe": True,
            }
        if action == "invoke":
            cmd_id = args.get("commandId")
            if cmd_id is None and args.get("name"):
                needle = str(args["name"]).strip().lower()
                for m in menus:
                    if needle == m["name"].lower() or needle in m["name"].lower():
                        cmd_id = m["commandId"]
                        break
            if cmd_id is None:
                return {"ok": False, "error": f"Menu action not found: {args.get('name')!r}"}
            ok = invoke_window_menu_action(hwnd, int(cmd_id))
            return {"ok": ok, "method": "win32-wm-command", "commandId": int(cmd_id), "backgroundSafe": True, "window": self._window_echo(win)}
        raise ValueError(f"Unknown actions mode: {action!r}")

    def _lookup_ref(self, ref: str, window_id: str | None = None) -> RefEntry | None:
        if not ref:
            return None
        return self.snapshots.lookup_ref(ref, window_id)

    def _tool_select(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        del ctx_key
        ref = str(args.get("ref") or "").strip()
        entry = self._lookup_ref(ref, args.get("window"))
        if entry is None or entry.accessible is None:
            return {"ok": False, "error": f"Unknown ref: {ref!r}. Take a snapshot first."}
        ok, method = select_node(entry.accessible, index=args.get("index"))
        return {"ok": ok, "method": method, "ref": ref, "backgroundSafe": True, "focusPreserved": True}

    def _tool_set_value(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        del ctx_key
        ref = str(args.get("ref") or "").strip()
        entry = self._lookup_ref(ref, args.get("window"))
        if entry is None or entry.accessible is None:
            return {"ok": False, "error": f"Unknown ref: {ref!r}. Take a snapshot first."}
        ok, method, actual = set_node_value(entry.accessible, float(args["value"]))
        return {"ok": ok, "method": method, "ref": ref, "value": actual, "backgroundSafe": True, "focusPreserved": True}

    def _tool_workspace(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower()
        if act == "start":
            return {"ok": True, **self.workspace.start(width=int(args.get("width", 1920)), height=int(args.get("height", 1080)))}
        if act == "stop":
            return {"ok": True, **self.workspace.stop()}
        return {"ok": True, **self.workspace.status()}

    def _tool_snapshot(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        ws_only = bool(args.get("workspace"))
        explicit_win = args.get("window")
        win, err = self._resolve_window(explicit_win, ctx_key=ctx_key, allow_bound=True, workspace_only=ws_only)
        if err is not None or win is None:
            return err or {"ok": False, "error": "Window not found."}
        if explicit_win or self.memory.get_target() is None:
            self._bind_target(win, ctx_key=ctx_key)

        hwnd = parse_hwnd(win.wm_id)
        if win.accessible is None and hwnd:
            win.accessible = build_window_accessible(hwnd, title=win.title, max_depth=int(args.get("depth") or self.settings.get("snapshotDepth", 10)))

        ocr_mode = str(args.get("ocr") or self.settings.get("defaultOcrMode", "auto")).lower()
        ocr_skipped: str | None = None
        ocr_fn = None
        if ocr_mode != "never" and ocr_mod.is_available() and hwnd:
            if win.occluded and not win.hidden_workspace:
                ocr_skipped = "occluded"
            else:
                def _do_ocr() -> list[Any]:
                    cap = ocr_mod.capture_hwnd_bmp(hwnd)
                    if cap is None:
                        return []
                    bmp, ox, oy, _, _ = cap
                    return ocr_mod.run_ocr_bmp_bytes(
                        bmp,
                        min_conf=float(self.settings.get("ocrMinConfidence", 45)),
                        offset=(ox, oy),
                    )
                ocr_fn = _do_ocr

        res = self.snapshots.snapshot_window(
            win,
            depth=int(args.get("depth") or self.settings.get("snapshotDepth", 10)),
            interactive=bool(args.get("interactive")),
            find=args.get("find"),
            context=int(args.get("context", 0) or 0),
            diff=bool(args.get("diff")),
            delta=bool(args.get("delta")),
            within=args.get("within"),
            max_items=int(args.get("maxItems") or self.settings.get("snapshotMaxItems", 100)),
            ocr=ocr_mode if ocr_fn is not None else "never",
            ocr_runner=ocr_fn,
            ocr_available=bool(ocr_fn is not None),
            workspace=ws_only,
        )
        out = dict(res) if isinstance(res, dict) else {"ok": True, "text": str(res)}
        out["window"] = self._window_echo(win)
        if ocr_skipped:
            out["ocrSkipped"] = ocr_skipped
        return out

    # ------------------------------------------------------------------ Focus-free input router
    def _route_target_input(
        self,
        action: str,
        args: dict[str, Any],
        ctx_key: str | None,
    ) -> dict[str, Any]:
        win, err = self._resolve_window(args.get("window"), ctx_key=ctx_key, allow_bound=True)
        if err is not None or win is None:
            return err or {"ok": False, "error": "Window not found."}

        hwnd = parse_hwnd(win.wm_id)
        before = self.z_meter.snapshot(self.wm, win.wm_id)
        ref_id = str(args.get("ref") or "").strip()
        entry: RefEntry | None = self._lookup_ref(ref_id, win.id) if ref_id else None
        delay_ms = float(args.get("delayMs", self.settings.get("typeCharDelayMs", 20)))
        sequential = args.get("sequential", True) is not False
        win_rel = args.get("windowRelative", True) is not False

        def _finish(ok: bool, method: str, *, verified: bool = True, extra: dict[str, Any] | None = None) -> dict[str, Any]:
            after = self.z_meter.snapshot(self.wm, win.wm_id)
            zdiff = self.z_meter.diff(before, after, win.wm_id)
            out: dict[str, Any] = {
                "ok": ok,
                "method": method,
                "backgroundSafe": True,
                "focusPreserved": not zdiff.get("focusChanged", False),
                "targetFocusedByUser": bool(zdiff.get("focusedByUser", False)),
                "verified": verified,
                "window": self._window_echo(win),
                "zOrder": zdiff,
            }
            if extra:
                out.update(extra)
            return out

        # 1. Semantic UIA / Win32 control route (when ref is provided)
        if entry is not None and isinstance(entry.accessible, Win32Node):
            node = entry.accessible
            if action in ("click", "invoke"):
                ok, method = perform_node_action(node)
                if ok:
                    return _finish(True, method, verified=True, extra={"ref": ref_id})
            elif action in ("fill", "type"):
                txt = str(args.get("text") or "")
                ok, method, rb = set_node_text(
                    node,
                    txt,
                    clear=(action == "fill" and args.get("clear", True) is not False),
                    sequential=sequential,
                    delay_ms=delay_ms,
                )
                if ok:
                    return _finish(True, method, verified=True, extra={"ref": ref_id, "readback": rb})
            elif action == "scroll":
                if scroll_node_into_view(node):
                    return _finish(True, "uia-scroll-item", verified=True, extra={"ref": ref_id})

        # 2. Per-tab CDP route if browser selector is given or target is a managed CDP browser
        if args.get("selector") and self.browser.status().get("running"):
            try:
                if action in ("click", "invoke"):
                    r = self.browser.click(selector=args["selector"])
                    return _finish(bool(r.get("ok", True)), "cdp", verified=True, extra={"cdp": r})
                if action in ("fill", "type"):
                    r = self.browser.fill(
                        selector=args["selector"],
                        text=str(args.get("text") or ""),
                        clear=(action == "fill" and args.get("clear", True) is not False),
                        sequential=sequential,
                        delay_ms=delay_ms,
                    )
                    return _finish(bool(r.get("ok", True)), "cdp", verified=True, extra={"cdp": r})
                if action == "press":
                    r = self.browser.press(str(args.get("combo") or ""))
                    return _finish(bool(r.get("ok", True)), "cdp", verified=True, extra={"cdp": r})
            except CDPError:
                pass

        # 3. Direct Win32 PostMessageW route (focus-free, zero cursor/clipboard change)
        if hwnd and can_post_message(hwnd):
            # Resolve coordinates from ref if x/y not supplied
            rx, ry = args.get("x"), args.get("y")
            coord_rel = win_rel
            if (rx is None or ry is None) and entry is not None:
                ext = entry.ensure_extents()
                if ext is not None:
                    rx = ext[0] + ext[2] // 2
                    ry = ext[1] + ext[3] // 2
                    coord_rel = False

            if action == "click" and rx is not None and ry is not None:
                res = win32_bg_click(hwnd, int(rx), int(ry), button=str(args.get("button") or "left"), double=bool(args.get("double")), window_relative=coord_rel)
                if res.get("ok"):
                    return _finish(True, res["method"], verified=True, extra=res)
                return self._needs_foreground(str(res.get("reason") or "post-failed"), win)

            if action == "hover" and rx is not None and ry is not None:
                res = win32_bg_hover(hwnd, int(rx), int(ry), window_relative=coord_rel)
                if res.get("ok"):
                    return _finish(True, res["method"], verified=True, extra=res)
                return self._needs_foreground(str(res.get("reason") or "post-failed"), win)

            if action == "scroll":
                res = win32_bg_scroll(
                    hwnd,
                    dx=float(args.get("dx", 0.0) or 0.0),
                    dy=float(args.get("dy", 0.0) or 0.0),
                    x=int(rx) if rx is not None else None,
                    y=int(ry) if ry is not None else None,
                    window_relative=coord_rel,
                )
                if res.get("ok"):
                    return _finish(True, res["method"], verified=True, extra=res)
                return self._needs_foreground(str(res.get("reason") or "post-failed"), win)

            if action == "drag":
                x1, y1 = args.get("x1"), args.get("y1")
                x2, y2 = args.get("x2"), args.get("y2")
                if x1 is not None and y1 is not None and x2 is not None and y2 is not None:
                    res = win32_bg_drag(hwnd, int(x1), int(y1), int(x2), int(y2), button=str(args.get("button") or "left"), steps=int(args.get("steps", 8) or 8), window_relative=win_rel)
                    if res.get("ok"):
                        return _finish(True, res["method"], verified=True, extra=res)
                    return self._needs_foreground(str(res.get("reason") or "post-failed"), win)

            if action in ("type", "fill"):
                target_h = entry.accessible.hwnd if (entry and isinstance(entry.accessible, Win32Node) and entry.accessible.hwnd) else hwnd
                res = win32_bg_type_text(target_h, str(args.get("text") or ""), delay_ms=delay_ms)
                if res.get("ok"):
                    return _finish(True, res["method"], verified=True, extra=res)
                return self._needs_foreground(str(res.get("reason") or "post-failed"), win)

            if action == "press":
                target_h = entry.accessible.hwnd if (entry and isinstance(entry.accessible, Win32Node) and entry.accessible.hwnd) else hwnd
                res = win32_bg_key_combo(target_h, str(args.get("combo") or ""))
                if res.get("ok"):
                    return _finish(True, res["method"], verified=True, extra=res)
                return self._needs_foreground(str(res.get("reason") or "post-failed"), win)

        # 4. Guarded foreground / opt-in idle-resume fallback
        if args.get("requireBackground"):
            return self._needs_foreground("background-route-unavailable", win)

        if self.policy.allows_idle_resume(args) or self.policy.allows_explicit_raise(args):
            if self.policy.allows_idle_resume(args) and not self.policy.allows_explicit_raise(args):
                ready, idle_ms, returned = self.user_guard.wait_until_idle(
                    self.policy.resume_foreground_idle_ms,
                    timeout_seconds=self.policy.resume_foreground_max_wait_ms / 1000.0,
                )
                if not ready:
                    return {"ok": False, "yieldedToUser": bool(returned), "userIdleMs": idle_ms, "needsForeground": True, "window": self._window_echo(win)}
            else:
                try:
                    self.user_guard.ensure_user_idle(force=bool(args.get("force")))
                except UserActiveError as exc:
                    return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}

            self.wm.focus(win.wm_id or "")
            self.user_guard.mark_skydyve_input()
            if action == "click" and args.get("x") is not None and args.get("y") is not None:
                self.backend.pointer_click(float(args["x"]), float(args["y"]), button=str(args.get("button") or "left"), count=2 if args.get("double") else 1)
            elif action in ("type", "fill"):
                self.backend.type_text(str(args.get("text") or ""), delay_ms=delay_ms)
            elif action == "press":
                self.backend.key_combo(str(args.get("combo") or ""))
            after = self.z_meter.snapshot(self.wm, win.wm_id)
            return {
                "ok": True,
                "method": "win32-sendinput-foreground",
                "backgroundSafe": False,
                "focusPreserved": False,
                "verified": True,
                "window": self._window_echo(win),
                "zOrder": self.z_meter.diff(before, after, win.wm_id),
            }

        return self._needs_foreground("no-focus-free-route", win)

    def _tool_window_input(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        return self._route_target_input(action, args, ctx_key)

    def _tool_click(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        if args.get("pointer") and args.get("x") is not None and args.get("y") is not None and not args.get("window") and not args.get("ref"):
            try:
                self.user_guard.ensure_user_idle(force=bool(args.get("force")))
            except UserActiveError as exc:
                return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}
            self.user_guard.mark_skydyve_input()
            self.backend.pointer_click(float(args["x"]), float(args["y"]), button=str(args.get("button") or "left"), count=2 if args.get("double") else 1)
            return {"ok": True, "method": "win32-sendinput", "backgroundSafe": False}
        return self._route_target_input("click", {**args, "windowRelative": False}, ctx_key)

    def _tool_move(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        try:
            self.user_guard.ensure_user_idle(force=bool(args.get("force")))
        except UserActiveError as exc:
            return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}
        self.user_guard.mark_skydyve_input()
        if args.get("dx") is not None or args.get("dy") is not None:
            self.backend.pointer_move_relative(float(args.get("dx", 0.0)), float(args.get("dy", 0.0)))
            return {"ok": True, "method": "win32-sendinput-relative"}
        x, y = args.get("x"), args.get("y")
        if args.get("ref"):
            ent = self._lookup_ref(str(args["ref"]), args.get("window"))
            if ent and ent.ensure_extents():
                ext = ent.extents
                assert ext is not None
                x, y = ext[0] + ext[2] // 2, ext[1] + ext[3] // 2
        if x is None or y is None:
            raise ValueError("move requires (x, y), (dx, dy), or ref.")
        if args.get("smooth"):
            self.backend.pointer_move_smooth(float(x), float(y), steps=int(args.get("steps", 12)))
        else:
            self.backend.pointer_move(float(x), float(y))
        return {"ok": True, "method": "win32-sendinput", "x": x, "y": y}

    def _tool_mouse_button(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        try:
            self.user_guard.ensure_user_idle(force=bool(args.get("force")))
        except UserActiveError as exc:
            return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}
        self.user_guard.mark_skydyve_input()
        if args.get("x") is not None and args.get("y") is not None:
            self.backend.pointer_move(float(args["x"]), float(args["y"]))
        pressed = str(args.get("action") or "down").lower() == "down"
        self.backend.pointer_button(str(args.get("button") or "left"), pressed)
        return {"ok": True, "action": "down" if pressed else "up"}

    def _tool_fill(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        if args.get("paste"):
            try:
                self.user_guard.ensure_user_idle(force=bool(args.get("force")))
            except UserActiveError as exc:
                return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}
            prev = self.backend.clipboard_get()
            try:
                self.backend.clipboard_set(str(args.get("text") or ""))
                self.user_guard.mark_skydyve_input()
                self.backend.key_combo("Control+v")
                time.sleep(0.05)
            finally:
                try:
                    self.backend.clipboard_set(prev)
                except Exception:
                    pass
            return {"ok": True, "method": "clipboard-paste", "clipboardPreserved": True}
        return self._route_target_input("fill", args, ctx_key)

    def _tool_type(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        if args.get("paste"):
            return self._tool_fill(args, ctx_key)
        return self._route_target_input("type", args, ctx_key)

    def _tool_press(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        return self._route_target_input("press", args, ctx_key)

    def _tool_hover(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        return self._route_target_input("hover", {**args, "windowRelative": False}, ctx_key)

    def _tool_drag(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        p = dict(args)
        if p.get("fromRef"):
            ent = self._lookup_ref(str(p["fromRef"]), p.get("window"))
            if ent and ent.ensure_extents():
                ext = ent.extents
                assert ext is not None
                p["x1"], p["y1"] = ext[0] + ext[2] // 2, ext[1] + ext[3] // 2
        if p.get("toRef"):
            ent = self._lookup_ref(str(p["toRef"]), p.get("window"))
            if ent and ent.ensure_extents():
                ext = ent.extents
                assert ext is not None
                p["x2"], p["y2"] = ext[0] + ext[2] // 2, ext[1] + ext[3] // 2
        return self._route_target_input("drag", {**p, "windowRelative": False}, ctx_key)

    def _tool_scroll(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        return self._route_target_input("scroll", {**args, "windowRelative": False}, ctx_key)

    def _tool_context(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        del ctx_key
        return self.context.context_snapshot(
            since=args.get("since"),
            include=args.get("include"),
            max_events=int(args.get("maxEvents", 50) or 50),
            target=self.memory.get_target(),
            window_filter=args.get("window"),
        )

    def _tool_system(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        return self.system.inspect(
            action=str(args.get("action") or "all"),
            pid=args.get("pid"),
            filter=args.get("filter"),
            limit=int(args.get("limit", 50) or 50),
            unit=args.get("unit"),
            lines=int(args.get("lines", 40) or 40),
        )

    def _tool_wait_for(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        timeout = max(0.1, min(120.0, float(args.get("timeout", 10.0) or 10.0)))
        deadline = time.monotonic() + timeout
        want_event = str(args.get("event") or "").strip().lower()
        since = args.get("since")
        want_text = str(args.get("text") or "")
        want_gone = str(args.get("textGone") or "")
        want_app = str(args.get("app") or "").lower()
        while time.monotonic() < deadline:
            if want_event:
                snap = self.context.context_snapshot(since=since, include=["events"])
                for ev in snap.get("events") or []:
                    if want_event in str(ev.get("type", "")).lower():
                        return {"ok": True, "matched": "event", "event": ev, "cursor": snap.get("cursor")}
            elif want_app:
                for w in self._enumerate_windows():
                    if want_app in w.app.lower() or want_app in w.title.lower():
                        return {"ok": True, "matched": "app", "window": self._window_echo(w)}
            elif want_text or want_gone:
                snap = self._tool_snapshot({"window": args.get("window"), "ocr": args.get("ocr", "never")}, ctx_key)
                txt = str(snap.get("text") or "")
                if want_text and want_text.lower() in txt.lower():
                    return {"ok": True, "matched": "text", "text": want_text}
                if want_gone and want_gone.lower() not in txt.lower():
                    return {"ok": True, "matched": "textGone", "textGone": want_gone}
            time.sleep(0.15)
        return {"ok": False, "timeout": True, "error": f"wait_for timed out after {timeout}s"}

    def _tool_clipboard(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        act = str(args.get("action") or "get").strip().lower()
        if act == "get":
            return {"ok": True, "text": self.backend.clipboard_get()}
        if act == "set":
            self.backend.clipboard_set(str(args.get("text") or ""))
            return {"ok": True}
        if act == "copy_focused":
            try:
                self.user_guard.ensure_user_idle(force=bool(args.get("force")))
            except UserActiveError as exc:
                return {"ok": False, "yieldedToUser": True, "userIdleMs": exc.idle_ms, "error": str(exc)}
            self.user_guard.mark_skydyve_input()
            self.backend.key_combo("Control+c")
            time.sleep(0.08)
            return {"ok": True, "text": self.backend.clipboard_get()}
        raise ValueError(f"Unknown clipboard action: {act!r}")

    def resume_handoff(self, handoff_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if handoff_id and handoff_id in self._handoffs:
                self._handoffs[handoff_id].set()
                return {"ok": True, "resumed": [handoff_id]}
            ids = list(self._handoffs.keys())
            for ev in self._handoffs.values():
                ev.set()
            return {"ok": True, "resumed": ids}

    def _tool_handoff(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        msg = str(args.get("message") or "Human action required.")
        timeout = max(1.0, min(900.0, float(args.get("timeout", 300.0) or 300.0)))
        hid = f"h-{uuid.uuid4().hex[:8]}"
        ev = threading.Event()
        with self._lock:
            self._handoffs[hid] = ev
        notified = self.backend.notify_handoff(hid, msg, ev.set)
        try:
            resumed = ev.wait(timeout=timeout)
        finally:
            with self._lock:
                self._handoffs.pop(hid, None)
            self.backend.remove_handoff_notification(hid)
        return {"ok": bool(resumed), "handoffId": hid, "notified": notified, "resumed": bool(resumed), "message": msg}

    def _tool_memory(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        act = str(args.get("action") or "summary").strip().lower().replace("-", "_")
        if act == "summary":
            return {"ok": True, **self.memory.summary()}
        if act == "list":
            return {"ok": True, "events": self.memory.list_events(limit=int(args.get("limit", 25) or 25), tool=args.get("tool"))}
        if act == "set_task":
            return {"ok": True, **self.memory.set_task(args.get("task") or "", note=args.get("note"))}
        if act == "clear":
            return {"ok": True, **self.memory.clear()}
        if act == "target":
            return {"ok": True, "target": self.memory.get_target()}
        if act == "set_target":
            win, err = self._resolve_window(args.get("window"), ctx_key=ctx_key, allow_bound=False)
            if err or win is None:
                return err or {"ok": False, "error": "Window not found."}
            return {"ok": True, "target": self._bind_target(win, ctx_key=ctx_key)}
        if act == "clear_target":
            self.memory.clear_target()
            self.context.set_target(None)
            return {"ok": True, "target": None}
        if act == "contexts":
            return {"ok": True, "contexts": self.memory.list_contexts()}
        if act == "set_origin":
            win, err = self._resolve_window(args.get("window"), ctx_key=ctx_key, allow_bound=False)
            if err or win is None:
                return err or {"ok": False, "error": "Window not found."}
            return {"ok": True, "origin": self.memory.set_origin(self._window_echo(win))}
        if act == "clear_origin":
            self.memory.clear_origin()
            return {"ok": True, "origin": None}
        if act in ("refocus", "complete_task"):
            origin = self.memory.get_origin()
            if act == "complete_task":
                self.memory.complete_task(note=args.get("note"))
            if not origin or not origin.get("wmId"):
                return {"ok": True, "action": act, "refocused": False, "reason": "no-origin-recorded"}
            refusal = self.policy.gate_raise(f"memory.{act}", args, origin)
            if refusal is not None and not self.policy.allows_idle_resume(args):
                return refusal
            if self.policy.allows_idle_resume(args) and not self.policy.allows_explicit_raise(args):
                ready, idle_ms, returned = self.user_guard.wait_until_idle(
                    self.policy.resume_foreground_idle_ms,
                    timeout_seconds=self.policy.resume_foreground_max_wait_ms / 1000.0,
                )
                if not ready:
                    return {"ok": False, "yieldedToUser": bool(returned), "userIdleMs": idle_ms}
            ok = self.wm.focus(str(origin["wmId"]))
            return {"ok": ok, "action": act, "refocused": ok, "origin": origin}
        raise ValueError(f"Unknown memory action: {act!r}")

    def _tool_browser(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower().replace("-", "_")
        if act == "status":
            return {"ok": True, **self.browser.status()}
        if act == "start":
            return self.browser.start(
                port=args.get("port"),
                headless=(not bool(args.get("headed"))) if "headed" in args else bool(args.get("headless", True)),
                binary=args.get("binary"),
                url=args.get("url"),
            )
        if act == "stop":
            return self.browser.stop()
        if act == "navigate":
            return self.browser.navigate(str(args.get("url") or ""), tab_id=args.get("tabId"))
        if act == "snapshot":
            return self.browser.snapshot(
                tab_id=args.get("tabId"),
                interactive=bool(args.get("interactiveOnly")),
                find=args.get("find"),
            )
        if act == "dom":
            return self.browser.dom(
                selector=args.get("selector"),
                attrs=args.get("attrs"),
                tab_id=args.get("tabId"),
            )
        if act == "ax":
            return self.browser.ax(
                interactive_only=bool(args.get("interactiveOnly")),
                tab_id=args.get("tabId"),
            )
        if act == "events":
            return self.browser.events(limit=int(args.get("limit", 50) or 50))
        if act == "click":
            return self.browser.click(ref=args.get("ref"), selector=args.get("selector"), tab_id=args.get("tabId"))
        if act == "fill":
            return self.browser.fill(
                text=str(args.get("text") or ""),
                ref=args.get("ref"),
                selector=args.get("selector"),
                clear=bool(args.get("clear", True)),
                sequential=args.get("sequential", True) is not False,
                delay_ms=float(args.get("delayMs", self.settings.get("typeCharDelayMs", 20))),
                tab_id=args.get("tabId"),
            )
        if act == "press":
            return self.browser.press(str(args.get("combo") or ""), tab_id=args.get("tabId"))
        if act == "scroll":
            return self.browser.scroll(dx=float(args.get("dx", 0.0) or 0.0), dy=float(args.get("dy", 0.0) or 0.0), tab_id=args.get("tabId"))
        if act == "text":
            return self.browser.text(tab_id=args.get("tabId"))
        if act == "eval":
            return self.browser.eval(str(args.get("expression") or ""), tab_id=args.get("tabId"))
        if act == "tabs":
            return self.browser.tabs()
        raise ValueError(f"Unknown browser action: {act!r}")

    def _tool_voice(self, args: dict[str, Any], _ctx_key: str | None) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower().replace("-", "_")
        if act == "status":
            return {"ok": True, **self.voice.status()}
        if act == "start":
            return self.voice.start(wake_word=args.get("wakeWord"))
        if act == "stop":
            return self.voice.stop()
        if act == "mute":
            return self.voice.mute()
        if act == "unmute":
            return self.voice.unmute()
        if act == "push_to_talk":
            return self.voice.push_to_talk()
        if act == "listen":
            return self.voice.listen(timeout=float(args.get("timeout", 8.0) or 8.0))
        if act == "poll":
            return self.voice.poll(clear=bool(args.get("clear", False)), include_audio=args.get("includeAudio"))
        if act == "wait":
            return self.voice.wait(timeout=float(args.get("timeout", 30.0) or 30.0), include_audio=args.get("includeAudio"))
        if act == "get_audio":
            return self.voice.get_audio(args.get("id"))
        if act == "calibrate":
            return self.voice.calibrate(duration=float(args.get("duration", 2.0) or 2.0), persist=bool(args.get("persist", False)))
        if act == "configure":
            return self.voice.configure(**{k: v for k, v in args.items() if k != "action"})
        if act == "resolve":
            return self.voice.resolve(
                utterance_id=args.get("id"),
                transcript=args.get("transcript"),
                intent=args.get("intent"),
                reply=args.get("reply"),
                speak=bool(args.get("speak", False)),
                tool=args.get("tool"),
                tool_args=args.get("args"),
                execute=bool(args.get("execute", False)),
            )
        if act == "dictate":
            return self.voice.dictate(str(args.get("text") or ""))
        if act == "speak":
            return self.voice.speak(str(args.get("text") or ""), wait=bool(args.get("wait", False)))
        if act == "stop_speaking":
            return self.voice.stop_speaking()
        if act == "command":
            return self.voice.command(str(args.get("text") or ""))
        if act == "connect":
            return self.voice.connect(**{k: v for k, v in args.items() if k != "action"})
        raise ValueError(f"Unknown voice action: {act!r}")

    def _tool_run_steps(self, args: dict[str, Any], ctx_key: str | None) -> dict[str, Any]:
        steps = args.get("steps") or []
        if not isinstance(steps, list):
            raise ValueError("steps must be a list of {tool, args}.")
        results: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            if not isinstance(step, dict) or not step.get("tool"):
                raise ValueError(f"Invalid step at index {idx}")
            r = self.dispatch(str(step["tool"]), step.get("args") or {}, meta=None)
            results.append({"index": idx, "tool": step["tool"], "result": r})
            if isinstance(r, dict) and r.get("ok") is False:
                return {"ok": False, "failedIndex": idx, "results": results}
        return {"ok": True, "count": len(results), "results": results}
