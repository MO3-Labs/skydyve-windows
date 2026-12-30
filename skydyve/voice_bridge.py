"""Pure-stdlib Agent Voice Bridge and secure 0600 credential store for Skydyve.

Connects captured voice utterances directly to the user's AI agent (Gemini/OpenAI
multimodal APIs, signed-in `agy` CLI with native audio + MCP tools, `gemini` CLI,
or text agent CLIs paired with STT) with wake-word gating and persistent memory.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from skydyve.acp_client import (
    ACP_SUPPORTED_AGENTS,
    AcpCancelled,
    AcpClient,
    AcpError,
    detect_acp_agents,
    resolve_acp_binary,
    split_sentences,
)
from skydyve.config import (
    VOICE_CONVERSATION_PATH,
    VOICE_SECRETS_PATH,
    _atomic_write_text,
    ensure_dirs,
)

VALID_AGENT_BRIDGE_MODES = (
    "auto",
    "custom",
    "gemini-api",
    "openai-api",
    "agy",
    "gemini",
    "claude",
    "codex",
    "opencode",
    "off",
)

AGENT_AUDIO_NATIVE = frozenset({"custom", "gemini-api", "agy", "gemini"})


def negotiate_delivery_format(
    agent: str | None,
    *,
    supports_audio: bool | None = None,
    has_transcript: bool = False,
) -> str:
    """Choose 'audio', 'audio+text', or 'text' based on agent audio capability."""
    is_audio = (
        bool(supports_audio)
        if supports_audio is not None
        else (str(agent or "").strip().lower() in AGENT_AUDIO_NATIVE)
    )
    if is_audio:
        return "audio+text" if has_transcript else "audio"
    return "text"


def match_connected_agent(client_name: str | None, available: list[str]) -> str | None:
    """Map an active MCP client name to the matching local agent bridge CLI if available."""
    name = str(client_name or "").strip().lower()
    if not name or not available:
        return None
    mapping = (
        (("antigravity", "agy"), "agy"),
        (("claude",), "claude"),
        (("codex",), "codex"),
        (("gemini",), "gemini"),
        (("opencode",), "opencode"),
    )
    for needles, bridge in mapping:
        if any(n in name for n in needles) and bridge in available:
            return bridge
    return None

SECRET_KEYS = (
    "geminiApiKey",
    "openaiApiKey",
    "elevenlabsApiKey",
    "voiceApiUrl",
    "voiceApiKey",
    "agentCommand",
)


def load_voice_secrets(path: Path | None = None) -> dict[str, str]:
    """Load persisted 0600 voice credentials. Never logs or prints values."""
    target = Path(path) if path is not None else VOICE_SECRETS_PATH
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if k in SECRET_KEYS and v is not None and str(v).strip():
            out[k] = str(v).strip()
    return out


def save_voice_secrets(
    updates: dict[str, str | None],
    path: Path | None = None,
) -> dict[str, bool]:
    """Atomically merge voice credentials into 0600 JSON storage; returns configured booleans only."""
    target = Path(path) if path is not None else VOICE_SECRETS_PATH
    data = load_voice_secrets(target)
    for k, v in updates.items():
        if k not in SECRET_KEYS:
            continue
        if v is None or not str(v).strip():
            data.pop(k, None)
        else:
            data[k] = str(v).strip()
    _atomic_write_text(target, json.dumps(data, indent=2) + "\n", mode=0o600)
    return {k: bool(data.get(k)) for k in SECRET_KEYS}


def secrets_configured_flags(path: Path | None = None) -> dict[str, bool]:
    """Return safe boolean flags indicating which voice secrets are configured."""
    data = load_voice_secrets(path)
    return {k: bool(data.get(k)) for k in SECRET_KEYS}


def resolve_voice_credential(
    env_names: tuple[str, ...],
    secret_key: str,
    *,
    secrets_path: Path | None = None,
) -> str | None:
    """Resolve a credential from environment variables first, then 0600 voice-secrets.json."""
    for name in env_names:
        val = os.environ.get(name)
        if val and str(val).strip():
            return str(val).strip()
    secrets = load_voice_secrets(secrets_path)
    val = secrets.get(secret_key)
    if val and str(val).strip():
        return str(val).strip()
    return None


def _which_cli(name: str, which: Callable[[str], str | None] = shutil.which) -> str | None:
    found = which(name)
    if found:
        return found
    if which is shutil.which:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        exts = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
        for d in (
            local_app / "Skydyve" / "bin",
            Path.home() / ".local" / "bin",
            Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "npm",
        ):
            for ext in exts:
                cand = d / f"{name}{ext}"
                if cand.is_file():
                    return str(cand)
    return None


def detect_agent_bridges(
    which: Callable[[str], str | None] = shutil.which,
    *,
    agent_command: str | None = None,
    secrets_path: Path | None = None,
) -> dict[str, Any]:
    """Detect available AI agent voice bridges in priority order."""
    custom_cmd = agent_command or resolve_voice_credential(
        ("SKYDYVE_VOICE_AGENT_CMD",),
        "agentCommand",
        secrets_path=secrets_path,
    )
    available: list[str] = []
    multimodal: list[str] = []

    if custom_cmd:
        available.append("custom")
        multimodal.append("custom")
    if resolve_voice_credential(("GEMINI_API_KEY", "GOOGLE_API_KEY"), "geminiApiKey", secrets_path=secrets_path):
        available.append("gemini-api")
        multimodal.append("gemini-api")
    if resolve_voice_credential(("OPENAI_API_KEY",), "openaiApiKey", secrets_path=secrets_path):
        available.append("openai-api")
        multimodal.append("openai-api")
    for cli in ("agy", "gemini", "claude", "codex", "opencode"):
        if _which_cli(cli, which):
            available.append(cli)
            if cli in ("agy", "gemini"):
                multimodal.append(cli)

    return {
        "active": available[0] if available else None,
        "available": available,
        "multimodalNative": multimodal,
        "hasAgentBridge": bool(available),
    }


def _parse_bridge_json(raw_text: str) -> dict[str, Any]:
    """Parse structured JSON {matchedWakeWord, transcript, intent, reply, audioBase64} from agent output."""
    text = str(raw_text or "").strip()
    if not text:
        return {"matchedWakeWord": False, "transcript": "", "intent": "", "reply": "", "audioBase64": ""}

    candidates: list[str] = [text]
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        candidates.append("\n".join(lines).strip())
    # Also scan individual lines bottom-up in case CLI emits warning lines before JSON envelope.
    for ln in reversed(text.splitlines()):
        stripped = ln.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            candidates.append(stripped)
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if match:
        candidates.append(match.group(0))

    for cand in candidates:
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            cid_outer = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")
            if str(obj.get("status") or "").upper() == "ERROR" and obj.get("error"):
                out_err: dict[str, Any] = {
                    "error": str(obj["error"]),
                    "matchedWakeWord": False,
                    "transcript": "",
                    "intent": "",
                    "reply": "",
                    "audioBase64": "",
                }
                if cid_outer:
                    out_err["conversationId"] = str(cid_outer)
                return out_err
            # Unwrap CLI JSON envelopes (e.g. agy --output-format json)
            for inner_key in ("response", "result", "text", "message", "output"):
                if inner_key in obj and isinstance(obj[inner_key], str) and "transcript" not in obj and "reply" not in obj:
                    inner = _parse_bridge_json(obj[inner_key])
                    if cid_outer and "conversationId" not in inner:
                        inner["conversationId"] = str(cid_outer)
                    return inner
            matched_raw = obj.get("matchedWakeWord")
            matched = True if matched_raw is None else bool(matched_raw)
            tr = str(obj.get("transcript") or "").strip()
            intent = str(obj.get("intent") or "").strip()
            reply = str(obj.get("reply") or "").strip()
            ab = str(obj.get("audioBase64") or "").strip()
            out: dict[str, Any] = {
                "matchedWakeWord": matched,
                "transcript": tr,
                "intent": intent or tr[:80],
                "reply": reply,
                "audioBase64": ab,
            }
            if cid_outer:
                out["conversationId"] = str(cid_outer)
            return out

    return {
        "matchedWakeWord": True,
        "transcript": "",
        "intent": text[:80],
        "reply": text[:260],
        "audioBase64": "",
    }


def _build_voice_prompt(
    wav_path: str,
    *,
    wake_word: str | None,
    require_wake_word: bool,
    transcript_hint: str | None = None,
) -> str:
    ww = str(wake_word or "skydyve").strip()
    hint_clean = " ".join(str(transcript_hint or "").split()).strip()
    if require_wake_word and ww:
        gate = (
            f'First check if the speaker addressed the wake word "{ww}" (e.g. "{ww}", "hey {ww}"). '
            'If NOT addressed, do NOT take any action and respond strictly with: '
            '{"matchedWakeWord": false, "transcript": "<words or empty>", "intent": "", "reply": ""}. '
        )
    else:
        gate = "The user addressed you directly, so treat this utterance as a command. "
    if hint_clean:
        source_line = (
            f'Local transcript hint: {json.dumps(hint_clean)}. '
            f"Also listen to the WAV audio file at {wav_path} if needed to confirm exact words. "
        )
    else:
        source_line = f"Listen to the WAV audio file at {wav_path} and transcribe the user's exact words. "
    return (
        source_line
        + gate
        + "If addressed, use Skydyve MCP tools (if available) to fulfill the request quietly in the background, "
        + "and respond strictly with compact JSON only: "
        + '{"matchedWakeWord": true, "transcript": "...", "intent": "...", "reply": "<short spoken reply>"}.'
    )


def _run_gemini_audio_turn(
    wav_path: str,
    *,
    wake_word: str | None,
    require_wake_word: bool,
    api_key: str,
    transcript_hint: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Pure-stdlib multimodal Gemini API turn with inline base64 audio/wav."""
    path = Path(wav_path)
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    model = os.environ.get("SKYDYVE_GEMINI_VOICE_MODEL", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    prompt = _build_voice_prompt(
        str(path),
        wake_word=wake_word,
        require_wake_word=require_wake_word,
        transcript_hint=transcript_hint,
    )
    body = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": "audio/wav", "data": b64}},
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
    parts = parsed.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    txt = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
    return _parse_bridge_json(txt)


def _run_openai_audio_transcribe(
    wav_path: str,
    *,
    api_key: str,
    timeout: float = 30.0,
) -> str:
    """Pure-stdlib OpenAI Whisper transcription returning plain transcript text."""
    path = Path(wav_path)
    boundary = f"----skydyve-{uuid.uuid4().hex}"
    model = os.environ.get("SKYDYVE_OPENAI_STT_MODEL", "whisper-1")
    wav_bytes = path.read_bytes()
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
    body.extend(f"{model}\r\n".encode("utf-8"))
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode("ascii")
    )
    body.extend(wav_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=bytes(body),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("text") or "").strip()


def _run_openai_audio_turn(
    wav_path: str,
    *,
    api_key: str,
    wake_word: str | None = None,
    require_wake_word: bool = False,
    transcript_hint: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Transcribe with Whisper (unless hinted) then generate a concise JSON reply via chat completions."""
    transcript = str(transcript_hint or "").strip()
    if not transcript:
        transcript = _run_openai_audio_transcribe(wav_path, api_key=api_key, timeout=timeout)
    if not transcript:
        return {"matchedWakeWord": False, "transcript": "", "intent": "", "reply": ""}
    if require_wake_word and wake_word:
        from skydyve.voice import strip_wake_word

        ok_ww, cleaned = strip_wake_word(transcript, wake_word=wake_word)
        if not ok_ww:
            return {"matchedWakeWord": False, "transcript": transcript, "intent": "", "reply": ""}
        if cleaned:
            transcript = cleaned
    model = os.environ.get("SKYDYVE_OPENAI_VOICE_MODEL", "gpt-4o-mini")
    body = {
        "model": model,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are Skydyve's concise voice assistant. Respond strictly with JSON: "
                    '{"matchedWakeWord": true, "transcript": "...", "intent": "...", "reply": "<brief spoken reply>"}.'
                ),
            },
            {"role": "user", "content": transcript},
        ],
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = (
        data.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
    )
    parsed = _parse_bridge_json(str(content or ""))
    if not parsed.get("transcript"):
        parsed["transcript"] = transcript
    return parsed


def _run_agy_turn(
    wav_path: str,
    *,
    wake_word: str | None,
    require_wake_word: bool,
    conversation_id: str | None,
    which: Callable[[str], str | None],
    transcript_hint: str | None = None,
    timeout: float = 75.0,
) -> dict[str, Any]:
    """Run signed-in Antigravity CLI (`agy --output-format json --print=...`) with native WAV audio + MCP tools."""
    agy_bin = _which_cli("agy", which)
    if not agy_bin:
        raise RuntimeError("agy CLI not found")
    prompt = _build_voice_prompt(
        wav_path,
        wake_word=wake_word,
        require_wake_word=require_wake_word,
        transcript_hint=transcript_hint,
    )
    default_model = os.environ.get("SKYDYVE_AGY_VOICE_MODEL", "Gemini Helium (Low)").strip() or None

    def _build_argv(model_name: str | None) -> list[str]:
        cmd = [agy_bin, "--output-format", "json", "--disable-slash-commands"]
        if model_name:
            cmd.extend(["--model", model_name])
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        cmd.append(f"--print={prompt}")
        return cmd

    attempts: list[str | None] = [default_model, None] if default_model else [None]
    last_err = "agy turn failed"
    for idx, model_name in enumerate(attempts):
        proc = subprocess.run(
            _build_argv(model_name),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if "invalid model selection" in combined.lower() and idx + 1 < len(attempts):
            last_err = combined.strip()
            continue
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "").strip() or (proc.stdout or "").strip() or f"agy exited with status {proc.returncode}")
        parsed = _parse_bridge_json(proc.stdout)
        if parsed.get("error"):
            err_msg = str(parsed["error"])
            if "invalid model selection" in err_msg.lower() and idx + 1 < len(attempts):
                last_err = err_msg
                continue
            raise RuntimeError(err_msg)
        return parsed
    raise RuntimeError(last_err)


def _run_gemini_cli_turn(
    wav_path: str,
    *,
    wake_word: str | None,
    require_wake_word: bool,
    which: Callable[[str], str | None],
    transcript_hint: str | None = None,
    timeout: float = 75.0,
) -> dict[str, Any]:
    """Run Gemini CLI with `@<wav_path>` multimodal audio attachment."""
    gem_bin = _which_cli("gemini", which)
    if not gem_bin:
        raise RuntimeError("gemini CLI not found")
    prompt = f"@{wav_path} " + _build_voice_prompt(
        wav_path,
        wake_word=wake_word,
        require_wake_word=require_wake_word,
        transcript_hint=transcript_hint,
    )
    proc = subprocess.run(
        [gem_bin, "-p", prompt],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gemini exited with status {proc.returncode}")
    return _parse_bridge_json(proc.stdout)


def _run_text_agent_cli_turn(
    cli_name: str,
    transcript: str,
    *,
    which: Callable[[str], str | None],
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Run a text-based agent CLI (claude/codex/opencode) on a transcribed voice command."""
    bin_path = _which_cli(cli_name, which)
    if not bin_path:
        raise RuntimeError(f"{cli_name} CLI not found")
    prompt = (
        f'The user spoke to Skydyve: "{transcript}". '
        "Respond strictly with compact JSON: "
        '{"matchedWakeWord": true, "transcript": ' + json.dumps(transcript) + ', "intent": "...", "reply": "<brief spoken reply>"}.'
    )
    if cli_name == "claude":
        attempts = [
            [bin_path, "-p", prompt, "--output-format", "json"],
            [bin_path, "-p", prompt],
        ]
    elif cli_name == "codex":
        attempts = [[bin_path, "exec", prompt]]
    else:
        attempts = [
            [bin_path, "run", prompt],
            [bin_path, "-p", prompt],
        ]
    last_err = f"{cli_name} turn failed"
    for idx, argv in enumerate(attempts):
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            last_err = (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"{cli_name} exited with status {proc.returncode}"
            if idx + 1 < len(attempts):
                continue
            raise RuntimeError(last_err)
        parsed = _parse_bridge_json(proc.stdout)
        if not parsed.get("transcript"):
            parsed["transcript"] = transcript
        return parsed
    raise RuntimeError(last_err)


def _run_custom_agent_cmd(
    cmd_template: str,
    wav_path: str,
    *,
    wake_word: str | None,
    require_wake_word: bool,
    transcript_hint: str | None = None,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Invoke user-configured SKYDYVE_VOICE_AGENT_CMD ({audio} placeholder supported)."""
    tokens = shlex.split(cmd_template)
    if any("{audio}" in t or "{file}" in t for t in tokens):
        argv = [
            t.replace("{audio}", wav_path).replace("{file}", wav_path)
            for t in tokens
        ]
    else:
        argv = [*tokens, wav_path]
    env = dict(os.environ)
    env["SKYDYVE_VOICE_AUDIO"] = wav_path
    env["SKYDYVE_VOICE_WAKE_WORD"] = str(wake_word or "")
    env["SKYDYVE_VOICE_REQUIRE_WAKE"] = "1" if require_wake_word else "0"
    if transcript_hint:
        env["SKYDYVE_VOICE_TRANSCRIPT"] = str(transcript_hint)
    proc = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"custom agent command exited {proc.returncode}")
    return _parse_bridge_json(proc.stdout)


class AgentVoiceBridge:
    """Latest-wins background bridge turning captured utterances into adaptive speech/text agent turns."""

    def __init__(
        self,
        *,
        mode: str = "auto",
        agent_command: str | None = None,
        secrets_path: Path | None = None,
        conversation_path: Path | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner_fn: Callable[..., dict[str, Any]] | None = None,
        transcribe_fn: Callable[[str], dict[str, Any]] | None = None,
        client_info_provider: Callable[[], dict[str, Any]] | None = None,
        has_local_stt_fn: Callable[[], bool] | None = None,
        timeout: float = 75.0,
        enable_live: bool = True,
        acp_session_path: Path | None = None,
        permission_policy: str = "deny",
        acp_cwd: str | None = None,
    ) -> None:
        norm = str(mode or "auto").strip().lower()
        self._mode = norm if norm in VALID_AGENT_BRIDGE_MODES else "auto"
        self._agent_command = agent_command
        self._secrets_path = Path(secrets_path) if secrets_path is not None else VOICE_SECRETS_PATH
        self._conversation_path = Path(conversation_path) if conversation_path is not None else VOICE_CONVERSATION_PATH
        self._which = which
        self._runner_fn = runner_fn
        self._transcribe_fn = transcribe_fn
        self._client_info_provider = client_info_provider
        self._has_local_stt_fn = has_local_stt_fn
        self._timeout = max(5.0, float(timeout))
        self._lock = threading.RLock()
        self._slot_cond = threading.Condition(self._lock)
        self._pending_job: dict[str, Any] | None = None
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_agent: str | None = None
        self._last_delivery_format: str | None = None
        self._last_latency_ms: int | None = None
        self._last_error: str | None = None
        self._conversation_id: str | None = self._load_conversation_id()
        self._live_enabled = bool(enable_live)
        self._acp_session_path = (
            Path(acp_session_path)
            if acp_session_path is not None
            else self._conversation_path.with_name(self._conversation_path.name + ".acp.json")
        )
        self._permission_policy = "allow" if str(permission_policy).lower() == "allow" else "deny"
        self._acp_cwd = acp_cwd or os.environ.get("SKYDYVE_ACP_CWD") or str(Path.home())
        self._live_lock = threading.RLock()
        self._acp_clients: dict[str, AcpClient] = {}
        self._acp_retry_after: dict[str, float] = {}
        self._acp_sessions: dict[str, str] = self._load_acp_sessions()
        self._active_client: AcpClient | None = None
        self._active_uid: str | None = None
        self._last_transport: str = "none"
        self._live_agent: str | None = None
        self._live_error: str | None = None
        self._last_streamed: bool = False

    def set_client_info_provider(self, provider: Callable[[], dict[str, Any]] | None) -> None:
        with self._lock:
            self._client_info_provider = provider

    def _local_stt_available(self) -> bool:
        fn = self._has_local_stt_fn
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return self._transcribe_fn is not None

    def _connected_match(self, avail: list[str]) -> str | None:
        provider = self._client_info_provider
        if not callable(provider):
            return None
        try:
            info = provider()
        except Exception:
            return None
        if not isinstance(info, dict) or not info.get("modelConnected"):
            return None
        candidates = [info.get("primaryModel"), *(info.get("connectedModels") or [])]
        for cname in candidates:
            matched = match_connected_agent(str(cname or ""), avail)
            if matched:
                return matched
        return None

    def _load_conversation_id(self) -> str | None:
        try:
            if self._conversation_path.is_file():
                val = self._conversation_path.read_text(encoding="utf-8").strip()
                return val or None
        except OSError:
            pass
        return None

    def _save_conversation_id(self, cid: str | None) -> None:
        if not cid:
            return
        with self._lock:
            self._conversation_id = str(cid).strip()
        try:
            ensure_dirs()
            _atomic_write_text(self._conversation_path, str(cid).strip() + "\n", mode=0o600)
        except OSError:
            pass

    def _load_acp_sessions(self) -> dict[str, str]:
        try:
            if self._acp_session_path.is_file():
                raw = json.loads(self._acp_session_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {str(k): str(v) for k, v in raw.items() if k and v}
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_acp_session(self, agent: str, session_id: str) -> None:
        if not agent or not session_id:
            return
        with self._lock:
            self._acp_sessions[agent] = str(session_id)
            payload = dict(self._acp_sessions)
        try:
            ensure_dirs()
            _atomic_write_text(self._acp_session_path, json.dumps(payload, indent=2) + "\n", mode=0o600)
        except OSError:
            pass

    def _skydyve_mcp_server(self) -> dict[str, Any]:
        launcher = os.environ.get("SKYDYVE_BIN", "").strip()
        if not launcher or not Path(launcher).is_file():
            candidate = Path.home() / ".local" / "bin" / "skydyve"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                launcher = str(candidate)
            else:
                found = shutil.which("skydyve")
                launcher = found or ""
        if launcher:
            cmd = launcher
            args = ["mcp"]
        else:
            cmd = sys.executable
            args = ["-m", "skydyve", "mcp"]
        return {"name": "skydyve", "command": cmd, "args": args, "env": []}

    def _live_agent_candidates(self, chosen: str | None) -> list[str]:
        if not self._live_enabled or self._runner_fn is not None:
            return []
        if self._mode == "off":
            return []
        found = detect_acp_agents(which=self._which).get("available") or []
        if chosen and chosen in ACP_SUPPORTED_AGENTS and chosen in found:
            return [chosen]
        if self._mode == "auto":
            return [a for a in found if a in ACP_SUPPORTED_AGENTS]
        return []

    def _get_live_client(self, agent: str) -> AcpClient:
        with self._live_lock:
            client = self._acp_clients.get(agent)
            if client is not None and client.running and client.session_id:
                return client
            retry_at = self._acp_retry_after.get(agent, 0.0)
            if retry_at > time.monotonic():
                raise AcpError(f"ACP live session for {agent} backing off after error: {self._live_error}")
            if client is not None:
                client.close()
            client = AcpClient(
                agent,
                which=self._which,
                cwd=self._acp_cwd,
                client_name="skydyve-voice",
                mcp_servers=[self._skydyve_mcp_server()],
                permission_policy=self._permission_policy,
                prompt_timeout=self._timeout,
            )
            try:
                client.start(session_id=self._acp_sessions.get(agent))
            except Exception as exc:
                client.close()
                self._acp_retry_after[agent] = time.monotonic() + 30.0
                self._live_error = str(exc)
                raise
            self._acp_clients[agent] = client
            self._live_agent = agent
            if client.session_id:
                self._save_acp_session(agent, client.session_id)
            self._acp_retry_after.pop(agent, None)
            self._live_error = None
            return client

    def cancel_live(self, *, reason: str = "barge-in") -> bool:
        """Cancel the in-flight ACP turn for barge-in without dropping a newer pending turn."""
        with self._live_lock:
            client = self._active_client
        cancelled = False
        if client is not None and client.running:
            cancelled = client.cancel()
        if cancelled:
            self._live_error = None
        _ = reason
        return cancelled

    def cancel_active(self, *, reason: str = "barge-in") -> bool:
        """Cancel whichever agent turn is active (ACP live session; latest-wins for queued jobs)."""
        return self.cancel_live(reason=reason)

    def _build_live_prompt(
        self,
        transcript: str,
        *,
        wake_word: str | None,
        require_wake_word: bool,
        from_ptt: bool,
        has_audio: bool,
    ) -> str:
        ww = str(wake_word or "skydyve").strip() or "skydyve"
        clean = " ".join(str(transcript or "").split()).strip()
        lines = [
            "You are Skydyve's live voice agent. Your reply is spoken aloud by local TTS, so answer "
            "conversationally in at most two short sentences. Use Skydyve MCP tools quietly in the "
            "background for desktop actions, then confirm briefly. Never read JSON or tool output aloud.",
        ]
        if clean:
            lines.append(f"The user's transcribed speech: {json.dumps(clean)}")
        elif has_audio:
            lines.append("Listen to the attached audio/wav and transcribe it silently.")
        if require_wake_word and not from_ptt:
            lines.append(
                f'The wake word is "{ww}". If the user did not address you with that wake word '
                f'(or a clear greeting/phonetic variant), do not act; reply exactly [[NO_WAKE]].'
            )
            if clean and clean.lower().strip(" .,!?") == ww.lower():
                lines.append("The utterance was only the wake word; reply with a brief ready greeting.")
        else:
            lines.append("The user addressed you directly (push-to-talk or active follow-up); treat it as a command.")
        return "\n".join(lines)

    def _run_live_turn(
        self,
        agent: str,
        *,
        transcript: str,
        wav_path: str,
        wake_word: str | None,
        require_wake_word: bool,
        from_ptt: bool,
        follow_up: bool = False,
        include_audio: str,
        uid: str,
        on_reply_sentence: Callable[[str, str], Any] | None,
        stop_event: threading.Event,
    ) -> dict[str, Any]:
        client = self._get_live_client(agent)
        has_text = bool(transcript.strip())
        has_audio = bool(wav_path and Path(wav_path).is_file())
        attach_audio = bool(
            has_audio
            and client.supports_audio
            and include_audio != "never"
        )
        prompt = self._build_live_prompt(
            transcript,
            wake_word=wake_word,
            require_wake_word=require_wake_word,
            from_ptt=bool(from_ptt or follow_up),
            has_audio=has_audio,
        )
        buffer = ""
        spoken_sentences: list[str] = []
        full_parts: list[str] = []

        def _emit_sentence(sentence: str) -> None:
            s = " ".join(str(sentence or "").split()).strip()
            if not s:
                return
            spoken_sentences.append(s)
            if callable(on_reply_sentence):
                try:
                    on_reply_sentence(uid, s)
                except Exception:
                    pass

        def _on_delta(chunk: str) -> None:
            nonlocal buffer
            if stop_event.is_set():
                return
            full_parts.append(chunk)
            buffer += chunk
            complete, buffer = split_sentences(buffer)
            for sentence in complete:
                if stop_event.is_set():
                    return
                _emit_sentence(sentence)

        with self._live_lock:
            self._active_client = client
            self._active_uid = uid
        try:
            res = client.prompt(
                prompt,
                audio_path=wav_path if attach_audio else None,
                on_text_delta=_on_delta,
                timeout=self._timeout,
                attach_audio=attach_audio,
            )
        finally:
            with self._live_lock:
                if self._active_client is client:
                    self._active_client = None
                if self._active_uid == uid:
                    self._active_uid = None
        reply = str(res.get("reply") or "").strip()
        leftover = buffer.strip()
        if reply.strip() == "[[NO_WAKE]]" or leftover == "[[NO_WAKE]]":
            return {"matchedWakeWord": False, "cancelled": False, "transport": "acp"}
        if res.get("cancelled") or stop_event.is_set():
            return {
                "matchedWakeWord": False,
                "cancelled": True,
                "reply": reply,
                "transport": "acp",
                "latencyMs": res.get("latencyMs"),
            }
        if leftover and not leftover.endswith("[[NO_WAKE]]"):
            _emit_sentence(leftover)
        reply = reply or " ".join(spoken_sentences).strip()
        return {
            "matchedWakeWord": True,
            "reply": reply,
            "transport": "acp",
            "streamed": bool(spoken_sentences),
            "stopReason": res.get("stopReason"),
            "latencyMs": res.get("latencyMs"),
            "chunks": res.get("chunks"),
            "sessionId": res.get("sessionId"),
            "deliveryFormat": "audio+text" if attach_audio and has_text else ("audio" if attach_audio else "text"),
        }

    def shutdown(self) -> None:
        """Stop worker and close persistent ACP live sessions."""
        self.stop()
        with self._live_lock:
            clients = list(self._acp_clients.values())
            self._acp_clients.clear()
            self._active_client = None
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def configure(
        self,
        *,
        mode: str | None = None,
        agent_command: Any = ...,
        enable_live: bool | None = None,
        permission_policy: str | None = None,
    ) -> None:
        with self._lock:
            if mode is not None:
                norm = str(mode).strip().lower()
                if norm not in VALID_AGENT_BRIDGE_MODES:
                    raise ValueError(f"Invalid agentBridge mode {mode!r}; expected one of {VALID_AGENT_BRIDGE_MODES}.")
                self._mode = norm
            if agent_command is not ...:
                cleaned = str(agent_command).strip() if agent_command is not None else ""
                self._agent_command = cleaned or None
        close_clients = False
        if enable_live is not None and bool(enable_live) != self._live_enabled:
            self._live_enabled = bool(enable_live)
            if not self._live_enabled:
                close_clients = True
        if permission_policy is not None:
            cleaned_policy = "allow" if str(permission_policy).strip().lower() == "allow" else "deny"
            if cleaned_policy != self._permission_policy:
                self._permission_policy = cleaned_policy
                close_clients = True
        if close_clients:
            with self._live_lock:
                clients = list(self._acp_clients.values())
                self._acp_clients.clear()
                self._active_client = None
            for client in clients:
                try:
                    client.close()
                except Exception:
                    pass

    def active_bridge(self) -> tuple[str | None, list[str]]:
        info = detect_agent_bridges(
            which=self._which,
            agent_command=self._agent_command,
            secrets_path=self._secrets_path,
        )
        avail = list(info["available"])
        multimodal = set(info.get("multimodalNative") or [])
        if self._mode == "off":
            return None, avail
        if self._runner_fn is not None:
            if self._mode != "auto":
                return self._mode, avail
            cm = self._connected_match(avail)
            return (cm or (avail[0] if avail else "mock")), avail
        if self._mode == "auto":
            has_stt = self._local_stt_available()
            cm = self._connected_match(avail)
            if cm and (cm in multimodal or has_stt):
                return cm, avail
            if not has_stt:
                for cand in avail:
                    if cand in multimodal:
                        return cand, avail
            return (avail[0] if avail else None), avail
        return (self._mode if self._mode in avail else None), avail

    def is_enabled(self) -> bool:
        chosen, _ = self.active_bridge()
        return chosen is not None

    def is_busy(self) -> bool:
        """True while an agent turn (ACP prompt or fallback job) is in flight."""
        with self._live_lock:
            if self._active_client is not None and self._active_client.running:
                return True
        with self._lock:
            return bool(self._running)

    def status(self) -> dict[str, Any]:
        chosen, avail = self.active_bridge()
        cm = self._connected_match(avail)
        acp_info = detect_acp_agents(which=self._which)
        with self._live_lock:
            live_clients = {name: c.status() for name, c in self._acp_clients.items() if c.running}
            live_agent = self._live_agent
            live_error = self._live_error
        with self._lock:
            return {
                "mode": self._mode,
                "active": chosen,
                "available": avail,
                "connectedMatch": cm,
                "enabled": chosen is not None,
                "running": self._running,
                "conversationId": self._conversation_id,
                "lastAgent": self._last_agent,
                "lastDeliveryFormat": self._last_delivery_format,
                "lastLatencyMs": self._last_latency_ms,
                "lastError": self._last_error,
                "transport": self._last_transport,
                "live": {
                    "enabled": self._live_enabled,
                    "supportedAgents": acp_info.get("available") or [],
                    "activeAgent": live_agent,
                    "transport": self._last_transport,
                    "streaming": self._last_streamed,
                    "permissionPolicy": self._permission_policy,
                    "error": live_error,
                    "clients": live_clients,
                },
            }

    def stop(self) -> None:
        self._stop_event.set()
        dropped: dict[str, Any] | None = None
        with self._slot_cond:
            dropped = self._pending_job
            self._pending_job = None
            self._slot_cond.notify_all()
        if dropped and callable(dropped.get("on_discard")):
            try:
                dropped["on_discard"](str(dropped["entry"].get("id") or ""))
            except Exception:
                pass

    def reset_stop(self) -> None:
        self._stop_event.clear()

    def _run_turn(
        self,
        agent: str,
        wav_path: str,
        *,
        wake_word: str | None,
        require_wake_word: bool,
        transcript_hint: str | None = None,
        delivery_format: str | None = None,
    ) -> dict[str, Any]:
        use_format = delivery_format or negotiate_delivery_format(agent, has_transcript=bool(transcript_hint))
        if self._runner_fn is not None:
            try:
                return self._runner_fn(
                    agent,
                    wav_path,
                    wake_word=wake_word,
                    require_wake_word=require_wake_word,
                    conversation_id=self._conversation_id,
                    transcript_hint=transcript_hint,
                    delivery_format=use_format,
                )
            except TypeError:
                return self._runner_fn(
                    agent,
                    wav_path,
                    wake_word=wake_word,
                    require_wake_word=require_wake_word,
                    conversation_id=self._conversation_id,
                )
        if agent == "custom":
            cmd = self._agent_command or resolve_voice_credential(
                ("SKYDYVE_VOICE_AGENT_CMD",),
                "agentCommand",
                secrets_path=self._secrets_path,
            )
            if not cmd:
                raise RuntimeError("No custom agent command configured")
            return _run_custom_agent_cmd(
                cmd,
                wav_path,
                wake_word=wake_word,
                require_wake_word=require_wake_word,
                transcript_hint=transcript_hint,
                timeout=self._timeout,
            )
        if agent == "gemini-api":
            key = resolve_voice_credential(
                ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
                "geminiApiKey",
                secrets_path=self._secrets_path,
            )
            if not key:
                raise RuntimeError("GEMINI_API_KEY not configured")
            return _run_gemini_audio_turn(
                wav_path,
                wake_word=wake_word,
                require_wake_word=require_wake_word,
                api_key=key,
                transcript_hint=transcript_hint,
                timeout=self._timeout,
            )
        if agent == "openai-api":
            key = resolve_voice_credential(
                ("OPENAI_API_KEY",),
                "openaiApiKey",
                secrets_path=self._secrets_path,
            )
            if not key:
                raise RuntimeError("OPENAI_API_KEY not configured")
            return _run_openai_audio_turn(
                wav_path,
                api_key=key,
                wake_word=wake_word,
                require_wake_word=require_wake_word,
                transcript_hint=transcript_hint,
                timeout=self._timeout,
            )
        if agent == "agy":
            return _run_agy_turn(
                wav_path,
                wake_word=wake_word,
                require_wake_word=require_wake_word,
                conversation_id=self._conversation_id,
                which=self._which,
                transcript_hint=transcript_hint,
                timeout=self._timeout,
            )
        if agent == "gemini":
            return _run_gemini_cli_turn(
                wav_path,
                wake_word=wake_word,
                require_wake_word=require_wake_word,
                which=self._which,
                transcript_hint=transcript_hint,
                timeout=self._timeout,
            )
        if agent in ("claude", "codex", "opencode"):
            transcript = str(transcript_hint or "").strip()
            if not transcript and callable(self._transcribe_fn):
                stt = self._transcribe_fn(wav_path)
                transcript = str((stt or {}).get("transcript") or "").strip()
            if not transcript:
                raise RuntimeError(f"{agent} requires local STT or multimodal API to transcribe audio")
            return _run_text_agent_cli_turn(agent, transcript, which=self._which, timeout=self._timeout)
        raise RuntimeError(f"Unsupported agent bridge: {agent!r}")

    def _process_job(self, job: dict[str, Any]) -> None:
        chosen = str(job["agent"])
        entry = job["entry"]
        wav_path = str(entry.get("audioPath") or "")
        uid = str(entry.get("id") or "")
        wake_word = job["wake_word"]
        require_wake_word = bool(job["require_wake_word"])
        has_sampling_client = bool(job["has_sampling_client"])
        from_ptt = bool(job.get("from_ptt"))
        follow_up = bool(job.get("follow_up"))
        direct = from_ptt or follow_up
        include_audio = str(entry.get("includeAudio") or "auto")
        on_dictate = job.get("on_dictate")
        on_resolve = job.get("on_resolve")
        on_discard = job.get("on_discard")
        on_reply_sentence = job.get("on_reply_sentence")

        with self._lock:
            self._running = True
        t0 = time.monotonic()
        try:
            # Fast local pre-transcription & wake-word gate when local STT is wired in.
            local_transcript = str(entry.get("transcript") or "").strip()
            if not local_transcript and callable(self._transcribe_fn):
                try:
                    stt = self._transcribe_fn(wav_path)
                    if isinstance(stt, dict) and stt.get("transcript"):
                        local_transcript = str(stt["transcript"]).strip()
                except Exception:
                    local_transcript = ""
            if self._stop_event.is_set() or entry.get("resolvedBy"):
                return
            if local_transcript:
                if require_wake_word and wake_word:
                    from skydyve.voice import strip_wake_word

                    ok_ww, cleaned = strip_wake_word(local_transcript, wake_word=wake_word)
                    if not ok_ww:
                        with self._lock:
                            self._last_latency_ms = int(round((time.monotonic() - t0) * 1000.0))
                            self._last_error = None
                        if callable(on_discard):
                            on_discard(uid)
                        return
                    if cleaned:
                        local_transcript = cleaned
                if callable(on_dictate):
                    on_dictate(uid, local_transcript)

            # 1. Preferred: persistent ACP Live Voice Mode (streaming sentences, barge-in, follow-ups).
            live_candidates = self._live_agent_candidates(chosen)
            last_live_exc: Exception | None = None
            for live_agent in live_candidates:
                if self._stop_event.is_set() or entry.get("resolvedBy"):
                    return
                try:
                    with self._lock:
                        self._last_streamed = False
                    live_res = self._run_live_turn(
                        live_agent,
                        transcript=local_transcript,
                        wav_path=wav_path,
                        wake_word=wake_word,
                        require_wake_word=require_wake_word and not bool(local_transcript) and not direct,
                        from_ptt=from_ptt,
                        follow_up=follow_up,
                        include_audio=include_audio,
                        uid=uid,
                        on_reply_sentence=on_reply_sentence,
                        stop_event=self._stop_event,
                    )
                    if live_res.get("cancelled") or self._stop_event.is_set():
                        if callable(on_discard):
                            on_discard(uid)
                        return
                    if not live_res.get("matchedWakeWord", True):
                        if callable(on_discard):
                            on_discard(uid)
                        return
                    latency_ms = int(round((time.monotonic() - t0) * 1000.0))
                    reply = str(live_res.get("reply") or "").strip()
                    with self._lock:
                        self._last_agent = live_agent
                        self._last_delivery_format = str(live_res.get("deliveryFormat") or "text")
                        self._last_latency_ms = latency_ms
                        self._last_error = None
                        self._last_transport = "acp"
                        self._last_streamed = bool(live_res.get("streamed"))
                        self._live_agent = live_agent
                        self._live_error = None
                    if live_res.get("sessionId"):
                        self._save_acp_session(live_agent, str(live_res["sessionId"]))
                    intent = local_transcript[:80] if local_transcript else reply[:80]
                    if callable(on_resolve):
                        on_resolve(uid, local_transcript, intent, reply, "")
                    return
                except AcpCancelled:
                    if callable(on_discard):
                        on_discard(uid)
                    return
                except Exception as exc:
                    last_live_exc = exc
                    with self._live_lock:
                        self._live_error = str(exc)
                        client = self._acp_clients.get(live_agent)
                        if client is not None:
                            try:
                                client.close()
                            except Exception:
                                pass
                            self._acp_clients.pop(live_agent, None)
                        self._acp_retry_after[live_agent] = time.monotonic() + 10.0
                    if self._stop_event.is_set():
                        return
            if last_live_exc is not None:
                with self._lock:
                    self._last_error = f"live fallback: {last_live_exc}"

            # 2. MCP sampling / inbox fallback when the connected MCP client can answer.
            if has_sampling_client:
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and not self._stop_event.is_set():
                    if entry.get("resolvedBy"):
                        with self._lock:
                            self._last_transport = "sampling"
                            self._last_streamed = False
                        return
                    time.sleep(0.1)
            if self._stop_event.is_set() or entry.get("resolvedBy"):
                if entry.get("resolvedBy"):
                    with self._lock:
                        self._last_transport = self._last_transport if self._last_transport == "acp" else "inbox"
                        self._last_streamed = False
                return

            # 3. CLI bridge fallback.
            delivery_format = negotiate_delivery_format(chosen, has_transcript=bool(local_transcript))
            result = self._run_turn(
                chosen,
                wav_path,
                wake_word=wake_word,
                require_wake_word=require_wake_word and not bool(local_transcript) and not direct,
                transcript_hint=local_transcript or None,
                delivery_format=delivery_format,
            )
            latency_ms = int(round((time.monotonic() - t0) * 1000.0))
            with self._lock:
                self._last_agent = chosen
                self._last_delivery_format = delivery_format
                self._last_latency_ms = latency_ms
                self._last_error = None
                self._last_transport = "cli"
                self._last_streamed = False
            if result.get("conversationId"):
                self._save_conversation_id(str(result["conversationId"]))
            if entry.get("resolvedBy") or self._stop_event.is_set():
                return
            transcript = str(result.get("transcript") or local_transcript or "").strip()
            matched = bool(result.get("matchedWakeWord", True))
            # Enforce deterministic wake-word guard when not already verified locally
            if matched and require_wake_word and wake_word and transcript and not local_transcript:
                from skydyve.voice import strip_wake_word

                ok_ww, cleaned = strip_wake_word(transcript, wake_word=wake_word)
                if not ok_ww:
                    matched = False
                elif cleaned:
                    transcript = cleaned
            if not matched:
                if callable(on_discard):
                    on_discard(uid)
                return
            if transcript and callable(on_dictate):
                on_dictate(uid, transcript)
            intent = str(result.get("intent") or transcript[:80]).strip()
            reply = str(result.get("reply") or "").strip()
            audio_b64 = str(result.get("audioBase64") or "").strip()
            if callable(on_resolve):
                on_resolve(uid, transcript, intent, reply, audio_b64)
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                self._running = False

    def _worker_loop(self) -> None:
        while True:
            with self._slot_cond:
                while self._pending_job is None and not self._stop_event.is_set():
                    self._slot_cond.wait(timeout=1.0)
                    if self._pending_job is None:
                        self._worker_thread = None
                        return
                if self._stop_event.is_set():
                    self._worker_thread = None
                    return
                job = self._pending_job
                self._pending_job = None
            if job is not None:
                self._process_job(job)

    def submit(
        self,
        entry: dict[str, Any],
        *,
        wake_word: str | None,
        require_wake_word: bool,
        has_sampling_client: bool = False,
        on_dictate: Callable[[str, str], Any] | None = None,
        on_resolve: Callable[[str, str, str, str, str], Any] | None = None,
        on_discard: Callable[[str], Any] | None = None,
        on_reply_sentence: Callable[[str, str], Any] | None = None,
        from_ptt: bool = False,
        follow_up: bool = False,
    ) -> bool:
        """Queue an utterance into the latest-wins slot (superseding stale unstarted noise)."""
        chosen, _ = self.active_bridge()
        wav_path = str(entry.get("audioPath") or "")
        uid = str(entry.get("id") or "")
        if not chosen or not uid or not wav_path:
            return False
        if self._runner_fn is None and not Path(wav_path).is_file():
            return False

        self.reset_stop()
        job = {
            "agent": chosen,
            "entry": entry,
            "wake_word": wake_word,
            "require_wake_word": require_wake_word,
            "has_sampling_client": has_sampling_client,
            "from_ptt": bool(from_ptt),
            "follow_up": bool(follow_up),
            "on_dictate": on_dictate,
            "on_resolve": on_resolve,
            "on_discard": on_discard,
            "on_reply_sentence": on_reply_sentence,
        }
        superseded: dict[str, Any] | None = None
        with self._slot_cond:
            superseded = self._pending_job
            self._pending_job = job
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker_loop,
                    name="skydyve-voice-bridge",
                    daemon=True,
                )
                self._worker_thread.start()
            self._slot_cond.notify_all()
        if superseded is not None and callable(superseded.get("on_discard")):
            try:
                superseded["on_discard"](str(superseded["entry"].get("id") or ""))
            except Exception:
                pass
        return True
