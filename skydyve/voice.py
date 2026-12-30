"""Zero-dependency voice input, RMS VAD, pluggable STT, and safe background command routing."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from skydyve.config import DATA_DIR, VOICE_DIR, VOICE_SECRETS_PATH, ensure_dirs, load_settings, save_settings
from skydyve.voice_bridge import (
    AgentVoiceBridge,
    VALID_AGENT_BRIDGE_MODES,
    resolve_voice_credential,
    save_voice_secrets,
    secrets_configured_flags,
)

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit signed LE
CHUNK_MS = 100
CHUNK_BYTES = int(SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS * (CHUNK_MS / 1000.0))  # 3200 bytes
MAX_SAVED_CLIPS = 20
MAX_INBOX_ITEMS = 50
MAX_DIALOGUE_ITEMS = 12
VALID_VOICE_MODES = ("agent", "hybrid", "local")
VALID_INCLUDE_AUDIO = ("auto", "always", "never")
DEFAULT_TTS_VOICE = "en-US-GuyNeural"
FALLBACK_NEURAL_VOICES = ("en-US-GuyNeural", "en-US-AriaNeural", "en-US-AndrewNeural")
DEFAULT_TTS_RATE = "+0%"
_UNSET = object()


def _normalize_include_audio(value: Any) -> str:
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "always" if value else "never"
    norm = str(value).strip().lower()
    if norm in VALID_INCLUDE_AUDIO:
        return norm
    raise ValueError(f"Invalid includeAudio value {value!r}; expected one of {VALID_INCLUDE_AUDIO}.")


def _compute_suggested_threshold(noise_floor: float, peak_noise: float = 0.0, default: float = 450.0) -> float:
    if noise_floor <= 0 and peak_noise <= 0:
        return float(default)
    candidate = max(peak_noise * 1.6, noise_floor * 2.5, noise_floor + 150.0)
    return round(max(200.0, min(2500.0, candidate)), 1)


def _build_optimization_hints(
    *,
    noise_floor: float,
    avg_speech: float,
    peak_rms: float,
    clipped: bool,
    threshold: float,
    suggested_threshold: float,
) -> list[str]:
    hints: list[str] = []
    if clipped or peak_rms >= 31000.0:
        hints.append("Audio clipped (peakRms >= 31000); ask user to lower mic input gain.")
    if noise_floor > 0 and noise_floor >= threshold * 0.8:
        hints.append(
            f"Ambient noise ({noise_floor} RMS) is close to energyThreshold ({threshold}); "
            f"call voice configure with energyThreshold={suggested_threshold}."
        )
    if avg_speech > 0 and avg_speech < threshold * 1.3:
        hints.append(
            "Speech level is close to threshold; consider lowering energyThreshold or running voice calibrate."
        )
    return hints


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def detect_audio_recorder(which: Callable[[str], str | None] = shutil.which) -> str | None:
    """Detect the best available Windows microphone capture backend (winmm -> ffmpeg dshow)."""
    if os.name == "nt":
        try:
            from skydyve.win32.audio import wave_in_device_count

            if wave_in_device_count() > 0:
                return "winmm"
        except Exception:
            pass
    if which("ffmpeg"):
        return "ffmpeg"
    return None


def detect_audio_player(which: Callable[[str], str | None] = shutil.which) -> str | None:
    """Detect the best available Windows audio playback backend (winmm -> ffplay)."""
    if os.name == "nt":
        try:
            from skydyve.win32.audio import wave_out_device_count

            if wave_out_device_count() > 0:
                return "winmm"
        except Exception:
            pass
    for candidate in ("ffplay", "mpv"):
        if which(candidate):
            return candidate
    return None


def _which_binary(name: str, which: Callable[[str], str | None] = shutil.which) -> str | None:
    """Resolve a CLI binary across PATH, Skydyve bin, and voice-venv/Scripts on Windows."""
    found = which(name)
    if found:
        return found
    if which is shutil.which:
        exts = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
        dirs = [
            DATA_DIR / "bin",
            Path.home() / ".local" / "bin",
            DATA_DIR / "voice-venv" / ("Scripts" if os.name == "nt" else "bin"),
        ]
        for d in dirs:
            for ext in exts:
                cand = d / f"{name}{ext}"
                if cand.is_file():
                    return str(cand)
    return None


_CLI_PROBE_CACHE: dict[str, bool] = {}
_STT_NEG_CACHE: dict[str, float] = {}
_STT_NEG_TTL_SECONDS = 10.0


def _cli_runnable(path: str, args: tuple[str, ...] = ("--version",), timeout: float = 2.0) -> bool:
    """Verify a CLI binary actually runs (catches orphaned shims with missing Python modules)."""
    if path in _CLI_PROBE_CACHE:
        return _CLI_PROBE_CACHE[path]
    ok = False
    try:
        proc = subprocess.run(
            [path, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        ok = proc.returncode == 0
    except Exception:
        ok = False
    _CLI_PROBE_CACHE[path] = ok
    return ok


def detect_ai_voice_providers(*, secrets_path: Path | None = None) -> list[str]:
    """Detect directly configured AI/agent voice API providers (env first, then 0600 secrets)."""
    found: list[str] = []
    if resolve_voice_credential(("SKYDYVE_VOICE_API_URL",), "voiceApiUrl", secrets_path=secrets_path):
        found.append("custom")
    if resolve_voice_credential(("GEMINI_API_KEY", "GOOGLE_API_KEY"), "geminiApiKey", secrets_path=secrets_path):
        found.append("gemini")
    if resolve_voice_credential(("OPENAI_API_KEY",), "openaiApiKey", secrets_path=secrets_path):
        found.append("openai")
    if resolve_voice_credential(("ELEVENLABS_API_KEY",), "elevenlabsApiKey", secrets_path=secrets_path):
        found.append("elevenlabs")
    return found


def _resolve_edge_tts_cmd(which: Callable[[str], str | None] = shutil.which) -> tuple[list[str] | None, str | None]:
    """Return (argv_prefix, broken_shim_path) for neural edge-tts, falling back to runnable uvx."""
    broken_path: str | None = None
    edge_bin = _which_binary("edge-tts", which)
    if edge_bin:
        if which is not shutil.which or _cli_runnable(edge_bin, ("--version",)):
            return [edge_bin], None
        broken_path = edge_bin
    uvx_bin = _which_binary("uvx", which)
    if not uvx_bin and which is shutil.which:
        brew_uvx = Path("/home/linuxbrew/.linuxbrew/bin/uvx")
        if brew_uvx.is_file() and os.access(brew_uvx, os.X_OK):
            uvx_bin = str(brew_uvx)
    if uvx_bin and (which is not shutil.which or _cli_runnable(uvx_bin, ("--from", "edge-tts", "edge-tts", "--version"), timeout=10.0)):
        return [uvx_bin, "--from", "edge-tts", "edge-tts"], broken_path
    return None, broken_path


DEFAULT_PIPER_MODEL_FILENAME = "en_US-lessac-medium.onnx"


def _resolve_piper_model(model_override: str | None = None) -> Path | None:
    """Resolve the local Piper voice model (.onnx) from override, env, or voice-models dir."""
    candidates: list[Path] = []
    if model_override:
        candidates.append(Path(str(model_override)).expanduser())
    env_model = os.environ.get("SKYDYVE_PIPER_MODEL", "").strip()
    if env_model:
        candidates.append(Path(env_model).expanduser())
    models_dir = DATA_DIR / "voice-models"
    candidates.append(models_dir / DEFAULT_PIPER_MODEL_FILENAME)
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    try:
        if models_dir.is_dir():
            for cand in sorted(models_dir.glob("*.onnx")):
                if cand.is_file() and cand.stat().st_size > 0:
                    return cand
    except OSError:
        pass
    return None


def _resolve_piper_tts(
    which: Callable[[str], str | None] = shutil.which,
    model_override: str | None = None,
) -> tuple[str | None, Path | None]:
    """Return (piper binary, model path) when both the local engine and a voice model exist."""
    binary = _which_binary("piper", which)
    if not binary:
        return None, None
    return binary, _resolve_piper_model(model_override)


def detect_tts_backends(
    which: Callable[[str], str | None] = shutil.which,
    *,
    tts_command: str | None = None,
    ai_provider: str = "auto",
    secrets_path: Path | None = None,
    piper_model: str | None = None,
) -> dict[str, Any]:
    """Detect voice output engines (AI voice -> custom -> local Piper -> edge-tts -> offline fallback)."""
    env_cmd = tts_command or os.environ.get("SKYDYVE_TTS_CMD")
    ai_avail = detect_ai_voice_providers(secrets_path=secrets_path)
    available: list[str] = []
    broken: list[str] = []
    prov = str(ai_provider or "auto").strip().lower()
    if prov in ("auto", "gemini", "openai", "elevenlabs", "custom"):
        for p in ai_avail:
            if prov == "auto" or prov == p:
                tag = p if p == "custom" else f"ai-{p}"
                if tag not in available:
                    available.append(tag)
    if env_cmd and "custom" not in available:
        available.append("custom")
    piper_bin, piper_path = _resolve_piper_tts(which, piper_model)
    if piper_bin and piper_path:
        available.append("piper")
    edge_argv, edge_broken = _resolve_edge_tts_cmd(which)
    if edge_broken:
        broken.append("edge-tts")
    if edge_argv:
        available.append("edge-tts")
    if os.name == "nt":
        try:
            from skydyve.win32.audio import sapi_available

            if sapi_available():
                available.append("sapi5")
        except Exception:
            pass
    for binary in ("espeak-ng", "espeak"):
        resolved = _which_binary(binary, which)
        if not resolved:
            continue
        available.append(binary)
    player = detect_audio_player(which=which)
    return {
        "active": available[0] if available else None,
        "available": available,
        "aiProviders": ai_avail,
        "broken": broken,
        "edgeViaUvx": bool(edge_argv and len(edge_argv) > 1),
        "piperBinary": piper_bin,
        "piperModel": str(piper_path) if piper_path else None,
        "player": player,
        "hasTts": bool(available),
        "hasAiVoice": bool(ai_avail or env_cmd),
    }


def _play_audio_file(
    path: Path,
    *,
    which: Callable[[str], str | None] = shutil.which,
    stop_event: threading.Event | None = None,
    process_cb: Callable[[subprocess.Popen[Any] | None], None] | None = None,
) -> tuple[bool, str | None]:
    """Play an audio file via native winmm PlaySoundW (WAV) or ffplay/mpv."""
    ext = path.suffix.lower()
    if os.name == "nt" and ext == ".wav":
        try:
            from skydyve.win32.audio import play_wav_file, stop_wav_playback

            if stop_event is not None and stop_event.is_set():
                return False, "Speech stopped."
            ok = play_wav_file(str(path), wait=False)
            if ok:
                dur = 0.2
                try:
                    with wave.open(str(path), "rb") as wf:
                        fr = wf.getframerate() or 16000
                        dur = max(0.05, wf.getnframes() / float(fr))
                except Exception:
                    dur = 1.0
                deadline = time.monotonic() + dur + 0.15
                while time.monotonic() < deadline:
                    if stop_event is not None and stop_event.is_set():
                        stop_wav_playback()
                        return False, "Speech stopped."
                    time.sleep(0.05)
                return True, None
        except Exception:
            pass
    candidates: tuple[str, ...] = ("ffplay", "mpv")
    available = [c for c in candidates if which(c)]
    if not available:
        return False, "No audio player found (winmm WAV or ffplay required)."

    errors: list[str] = []
    for chosen in available:
        if stop_event is not None and stop_event.is_set():
            return False, "Speech stopped."
        if chosen == "ffplay":
            argv = [chosen, "-nodisp", "-autoexit", "-loglevel", "error", str(path)]
        elif chosen == "mpv":
            argv = [chosen, "--no-video", "--really-quiet", str(path)]
        elif chosen == "aplay":
            argv = [chosen, "-q", str(path)]
        else:
            argv = [chosen, str(path)]
        proc: subprocess.Popen[bytes] | None = None
        stderr_fh: Any = None
        try:
            stderr_fh = tempfile.TemporaryFile()
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_fh,
            )
            if process_cb is not None:
                process_cb(proc)
            while proc.poll() is None:
                if stop_event is not None and stop_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    return False, "Speech stopped."
                time.sleep(0.05)
            if proc.returncode == 0:
                return True, None
            stderr_txt = ""
            try:
                stderr_fh.seek(0)
                stderr_txt = stderr_fh.read().decode("utf-8", errors="replace").strip().splitlines()[0]
            except Exception:
                stderr_txt = ""
            errors.append(f"{chosen} exited with status {proc.returncode}" + (f" ({stderr_txt})" if stderr_txt else ""))
        except Exception as exc:
            errors.append(f"{chosen}: {exc}")
        finally:
            if stderr_fh is not None:
                try:
                    stderr_fh.close()
                except Exception:
                    pass
            if process_cb is not None:
                process_cb(None)
    return False, "; ".join(errors) + "."


def _run_tts_process(
    argv: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout: float = 30.0,
    stop_event: threading.Event | None = None,
    process_cb: Callable[[subprocess.Popen[Any] | None], None] | None = None,
) -> tuple[bool, str | None]:
    """Run a TTS command while watching stop_event and timing out cleanly (no stderr pipe deadlock)."""
    proc: subprocess.Popen[bytes] | None = None
    stderr_fh: Any = None
    try:
        stderr_fh = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_fh,
        )
        if process_cb is not None:
            process_cb(proc)
        if input_bytes is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_bytes)
                proc.stdin.close()
            except OSError:
                pass
        deadline = time.monotonic() + max(1.0, timeout)
        while proc.poll() is None:
            if stop_event is not None and stop_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
                return False, "Speech stopped."
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait(timeout=1.0)
                return False, f"TTS command timed out: {argv[0]}"
            time.sleep(0.05)
        if proc.returncode != 0:
            stderr_txt = ""
            try:
                stderr_fh.seek(0)
                stderr_txt = stderr_fh.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            return False, stderr_txt or f"{argv[0]} exited with status {proc.returncode}."
        return True, None
    except Exception as exc:
        return False, str(exc)
    finally:
        if stderr_fh is not None:
            try:
                stderr_fh.close()
            except Exception:
                pass
        if process_cb is not None:
            process_cb(None)


def _pcm_to_wav_bytes(pcm: bytes, *, sample_rate: int = 24000, channels: int = 1, sampwidth: int = 2) -> bytes:
    """Wrap raw PCM bytes in a minimal WAV container using stdlib wave."""
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _write_temp_audio(raw: bytes, suffix: str = ".wav") -> Path:
    ensure_dirs()
    tmp_path = VOICE_DIR / f"ai-reply-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}{suffix}"
    tmp_path.write_bytes(raw)
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    return tmp_path


def _synthesize_ai_voice(
    text: str,
    *,
    provider: str = "auto",
    voice: str = "",
    secrets_path: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    stop_event: threading.Event | None = None,
    process_cb: Callable[[subprocess.Popen[Any] | None], None] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Call a configured AI voice API (pure stdlib urllib) and play returned native audio."""
    prov = str(provider or "auto").strip().lower()
    errors: list[str] = []
    temp_files: list[Path] = []
    try:
        # 1. Custom HTTP voice bridge (SKYDYVE_VOICE_API_URL)
        bridge_url = resolve_voice_credential(("SKYDYVE_VOICE_API_URL",), "voiceApiUrl", secrets_path=secrets_path)
        if bridge_url and prov in ("auto", "custom"):
            try:
                payload = json.dumps({"text": text, "voice": voice or None}).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                token = resolve_voice_credential(("SKYDYVE_VOICE_API_KEY",), "voiceApiKey", secrets_path=secrets_path)
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                req = urllib.request.Request(bridge_url, data=payload, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=20.0) as resp:
                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    body = resp.read()
                suffix = ".mp3" if "mpeg" in ctype or "mp3" in ctype else ".wav"
                if "json" in ctype:
                    parsed = json.loads(body.decode("utf-8", errors="replace"))
                    b64 = parsed.get("audioBase64") or parsed.get("audio") or ""
                    mime = str(parsed.get("mimeType") or "").lower()
                    if "mp3" in mime or "mpeg" in mime:
                        suffix = ".mp3"
                    raw = base64.b64decode(b64)
                else:
                    raw = body
                tmp = _write_temp_audio(raw, suffix)
                temp_files.append(tmp)
                ok, err = _play_audio_file(tmp, which=which, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "ai-bridge", "outputMode": "custom", "text": text, "played": True}, errors
                errors.append(f"ai-bridge: {err}")
            except Exception as exc:
                errors.append(f"ai-bridge: {exc}")

        # 2. Gemini native audio (GEMINI_API_KEY / GOOGLE_API_KEY / voice-secrets.json)
        gemini_key = resolve_voice_credential(("GEMINI_API_KEY", "GOOGLE_API_KEY"), "geminiApiKey", secrets_path=secrets_path)
        if gemini_key and prov in ("auto", "gemini"):
            try:
                model = os.environ.get("SKYDYVE_GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
                vname = voice or os.environ.get("SKYDYVE_GEMINI_VOICE", "Kore")
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
                body_obj = {
                    "contents": [{"parts": [{"text": text}]}],
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": vname}}
                        },
                    },
                }
                req = urllib.request.Request(
                    url,
                    data=json.dumps(body_obj).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                part = (
                    parsed.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("inlineData", {})
                )
                b64 = part.get("data") or ""
                mime = str(part.get("mimeType") or "audio/L16;rate=24000").lower()
                raw = base64.b64decode(b64)
                if "l16" in mime or "pcm" in mime:
                    rate_m = re.search(r"rate=(\d+)", mime)
                    raw = _pcm_to_wav_bytes(raw, sample_rate=int(rate_m.group(1)) if rate_m else 24000)
                    suffix = ".wav"
                elif "mp3" in mime or "mpeg" in mime:
                    suffix = ".mp3"
                else:
                    suffix = ".wav"
                tmp = _write_temp_audio(raw, suffix)
                temp_files.append(tmp)
                ok, err = _play_audio_file(tmp, which=which, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "ai-gemini", "outputMode": "ai-gemini", "voice": vname, "text": text, "played": True}, errors
                errors.append(f"ai-gemini: {err}")
            except Exception as exc:
                errors.append(f"ai-gemini: {exc}")

        # 3. OpenAI native speech (OPENAI_API_KEY / voice-secrets.json)
        openai_key = resolve_voice_credential(("OPENAI_API_KEY",), "openaiApiKey", secrets_path=secrets_path)
        if openai_key and prov in ("auto", "openai"):
            try:
                model = os.environ.get("SKYDYVE_OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
                vname = voice or os.environ.get("SKYDYVE_OPENAI_VOICE", "onyx")
                req = urllib.request.Request(
                    "https://api.openai.com/v1/audio/speech",
                    data=json.dumps({"model": model, "voice": vname, "input": text, "response_format": "wav"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {openai_key}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    raw = resp.read()
                tmp = _write_temp_audio(raw, ".wav")
                temp_files.append(tmp)
                ok, err = _play_audio_file(tmp, which=which, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "ai-openai", "outputMode": "ai-openai", "voice": vname, "text": text, "played": True}, errors
                errors.append(f"ai-openai: {err}")
            except Exception as exc:
                errors.append(f"ai-openai: {exc}")

        # 4. ElevenLabs speech (ELEVENLABS_API_KEY / voice-secrets.json)
        el_key = resolve_voice_credential(("ELEVENLABS_API_KEY",), "elevenlabsApiKey", secrets_path=secrets_path)
        if el_key and prov in ("auto", "elevenlabs"):
            try:
                vid = voice or os.environ.get("SKYDYVE_ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")
                req = urllib.request.Request(
                    f"https://api.elevenlabs.io/v1/text-to-speech/{vid}",
                    data=json.dumps({"text": text, "model_id": os.environ.get("SKYDYVE_ELEVENLABS_MODEL", "eleven_turbo_v2_5")}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "xi-api-key": el_key, "Accept": "audio/mpeg"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    raw = resp.read()
                tmp = _write_temp_audio(raw, ".mp3")
                temp_files.append(tmp)
                ok, err = _play_audio_file(tmp, which=which, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "ai-elevenlabs", "outputMode": "ai-elevenlabs", "voice": vid, "text": text, "played": True}, errors
                errors.append(f"ai-elevenlabs: {err}")
            except Exception as exc:
                errors.append(f"ai-elevenlabs: {exc}")
    finally:
        for tmp in temp_files:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return None, errors


def synthesize_and_play(
    text: str,
    *,
    audio_path: str | None = None,
    audio_base64: str | None = None,
    ai_provider: str = "auto",
    ai_voice: str = "",
    allow_offline_fallback: bool = True,
    secrets_path: Path | None = None,
    tts_command: str | None = None,
    tts_voice: str = DEFAULT_TTS_VOICE,
    tts_rate: str = DEFAULT_TTS_RATE,
    piper_model: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    stop_event: threading.Event | None = None,
    process_cb: Callable[[subprocess.Popen[Any] | None], None] | None = None,
) -> dict[str, Any]:
    """Speak reply aloud: MCP audio -> AI voice API -> custom cmd -> local Piper -> edge-tts -> offline fallback."""
    cleaned = " ".join(str(text or "").split()).strip()
    temp_files: list[Path] = []
    errors: list[str] = []

    try:
        # 1. Model/agent-supplied native audio (path or base64) takes top priority.
        if audio_base64:
            ensure_dirs()
            try:
                raw = base64.b64decode(str(audio_base64), validate=False)
                suffix = ".mp3" if raw[:3] == b"ID3" or raw[:2] == b"\xff\xfb" else ".wav"
                tmp_path = _write_temp_audio(raw, suffix)
                temp_files.append(tmp_path)
                ok, err = _play_audio_file(tmp_path, which=which, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "mcp-audio", "outputMode": "mcp-audio", "text": cleaned, "played": True}
                errors.append(f"mcp-audio: {err}")
            except Exception as exc:
                errors.append(f"mcp-audio: {exc}")

        if audio_path:
            ap = Path(str(audio_path))
            if ap.is_file():
                ok, err = _play_audio_file(ap, which=which, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "mcp-audio", "outputMode": "mcp-audio", "text": cleaned, "played": True}
                errors.append(f"mcp-audio: {err}")
            else:
                errors.append(f"mcp-audio: file not found: {ap}")

        if not cleaned:
            return {
                "ok": False,
                "engine": None,
                "outputMode": "none",
                "text": "",
                "played": False,
                "error": "; ".join(errors) if errors else "Provide non-empty text or audio to speak.",
            }

        # 2. Direct AI model voice API plug-in (Gemini / OpenAI / ElevenLabs / custom HTTP bridge).
        ai_res, ai_errs = _synthesize_ai_voice(
            cleaned,
            provider=ai_provider,
            voice=ai_voice,
            secrets_path=secrets_path,
            which=which,
            stop_event=stop_event,
            process_cb=process_cb,
        )
        errors.extend(ai_errs)
        if ai_res is not None:
            return ai_res

        # 3. Custom command (SKYDYVE_TTS_CMD / voiceTtsCommand).
        env_cmd = tts_command or os.environ.get("SKYDYVE_TTS_CMD")
        if env_cmd:
            try:
                tokens = shlex.split(env_cmd)
                if any("{text}" in t for t in tokens):
                    argv = [t.replace("{text}", cleaned) for t in tokens]
                    stdin_data = None
                else:
                    argv = tokens
                    stdin_data = (cleaned + "\n").encode("utf-8")
                ok, err = _run_tts_process(argv, input_bytes=stdin_data, stop_event=stop_event, process_cb=process_cb)
                if ok:
                    return {"ok": True, "engine": "custom", "outputMode": "custom", "text": cleaned, "played": True}
                if stop_event is not None and stop_event.is_set():
                    return {"ok": False, "engine": "custom", "outputMode": "custom", "text": cleaned, "played": False, "stopped": True, "error": err}
                errors.append(f"custom: {err}")
            except Exception as exc:
                errors.append(f"custom: {exc}")

        # 3b. Preferred local neural TTS: Piper (MIT, CPU-only, fully offline).
        if allow_offline_fallback:
            piper_bin, piper_path = _resolve_piper_tts(which, piper_model)
            if piper_bin and piper_path:
                ensure_dirs()
                fd, raw_wav = tempfile.mkstemp(prefix="skydyve-piper-", suffix=".wav", dir=str(VOICE_DIR))
                os.close(fd)
                tmp_wav = Path(raw_wav)
                temp_files.append(tmp_wav)
                ok, err = _run_tts_process(
                    [piper_bin, "--model", str(piper_path), "--output_file", str(tmp_wav)],
                    input_bytes=(cleaned + "\n").encode("utf-8"),
                    stop_event=stop_event,
                    process_cb=process_cb,
                )
                if ok and tmp_wav.is_file() and tmp_wav.stat().st_size > 0:
                    play_ok, play_err = _play_audio_file(tmp_wav, which=which, stop_event=stop_event, process_cb=process_cb)
                    if play_ok:
                        return {
                            "ok": True,
                            "engine": "piper",
                            "outputMode": "local-neural",
                            "text": cleaned,
                            "played": True,
                            "voice": piper_path.stem,
                        }
                    if stop_event is not None and stop_event.is_set():
                        return {"ok": False, "engine": "piper", "outputMode": "local-neural", "text": cleaned, "played": False, "stopped": True, "error": play_err}
                    errors.append(f"piper playback: {play_err}")
                elif stop_event is not None and stop_event.is_set():
                    return {"ok": False, "engine": "piper", "outputMode": "local-neural", "text": cleaned, "played": False, "stopped": True, "error": err}
                else:
                    errors.append(f"piper: {err or 'empty output'}")

        # 4. Verified runnable neural edge-tts (with automatic uvx fallback + multi-voice retry on transient drops).
        edge_argv, edge_broken = _resolve_edge_tts_cmd(which)
        if edge_argv:
            ensure_dirs()
            fd, raw_tmp = tempfile.mkstemp(prefix="skydyve-tts-", suffix=".mp3", dir=str(VOICE_DIR))
            os.close(fd)
            tmp_mp3 = Path(raw_tmp)
            temp_files.append(tmp_mp3)
            primary_voice = str(tts_voice or DEFAULT_TTS_VOICE)
            candidate_voices = [primary_voice, *(v for v in FALLBACK_NEURAL_VOICES if v != primary_voice)][:3]
            for attempt_idx, voice_name in enumerate(candidate_voices):
                if stop_event is not None and stop_event.is_set():
                    return {"ok": False, "engine": "edge-tts", "outputMode": "edge-tts", "text": cleaned, "played": False, "stopped": True, "error": "Speech stopped."}
                if attempt_idx > 0:
                    time.sleep(0.35)
                try:
                    tmp_mp3.write_bytes(b"")
                except OSError:
                    pass
                argv = [
                    *edge_argv,
                    "--voice",
                    voice_name,
                    "--rate",
                    str(tts_rate or DEFAULT_TTS_RATE),
                    "--text",
                    cleaned,
                    "--write-media",
                    str(tmp_mp3),
                ]
                ok, err = _run_tts_process(argv, timeout=25.0, stop_event=stop_event, process_cb=process_cb)
                if ok and tmp_mp3.is_file() and tmp_mp3.stat().st_size > 0:
                    play_ok, play_err = _play_audio_file(tmp_mp3, which=which, stop_event=stop_event, process_cb=process_cb)
                    if play_ok:
                        return {
                            "ok": True,
                            "engine": "edge-tts",
                            "outputMode": "edge-tts",
                            "text": cleaned,
                            "played": True,
                            "voice": voice_name,
                            "viaUvx": len(edge_argv) > 1,
                            "attempts": attempt_idx + 1,
                        }
                    if stop_event is not None and stop_event.is_set():
                        return {"ok": False, "engine": "edge-tts", "outputMode": "edge-tts", "text": cleaned, "played": False, "stopped": True, "error": play_err}
                    errors.append(f"edge-tts playback ({voice_name}): {play_err}")
                    break
                if stop_event is not None and stop_event.is_set():
                    return {"ok": False, "engine": "edge-tts", "outputMode": "edge-tts", "text": cleaned, "played": False, "stopped": True, "error": err}
                errors.append(f"edge-tts ({voice_name}): {err or 'empty output'}")
        elif edge_broken:
            errors.append(f"edge-tts: skipped broken shim at {edge_broken}")

        if not allow_offline_fallback:
            return {
                "ok": False,
                "engine": None,
                "outputMode": "none",
                "text": cleaned,
                "played": False,
                "error": "; ".join(errors) if errors else "No AI/agent audio or neural voice configured (offline fallback disabled).",
            }

        # 5. Native Windows SAPI 5 offline fallback (zero external tools required).
        if os.name == "nt":
            try:
                from skydyve.win32.audio import sapi_speak

                if sapi_speak(cleaned, wait=True):
                    return {
                        "ok": True,
                        "engine": "sapi5",
                        "outputMode": "offline-fallback",
                        "text": cleaned,
                        "played": True,
                    }
            except Exception as exc:
                errors.append(f"sapi5: {exc}")

        for binary in ("espeak-ng", "espeak"):
            if which(binary):
                ok, err = _run_tts_process(
                    [binary, "-s", "165", "--", cleaned],
                    stop_event=stop_event,
                    process_cb=process_cb,
                )
                if ok:
                    return {"ok": True, "engine": binary, "outputMode": "offline-fallback", "text": cleaned, "played": True}
                if stop_event is not None and stop_event.is_set():
                    return {"ok": False, "engine": binary, "outputMode": "offline-fallback", "text": cleaned, "played": False, "stopped": True, "error": err}
                errors.append(f"{binary}: {err}")

        if which("spd-say"):
            ok, err = _run_tts_process(
                ["spd-say", "-w", "--", cleaned],
                stop_event=stop_event,
                process_cb=process_cb,
            )
            if ok:
                return {"ok": True, "engine": "spd-say", "outputMode": "offline-fallback", "text": cleaned, "played": True}
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "engine": "spd-say", "outputMode": "offline-fallback", "text": cleaned, "played": False, "stopped": True, "error": err}
            errors.append(f"spd-say: {err}")

        if which("festival"):
            ok, err = _run_tts_process(
                ["festival", "--tts"],
                input_bytes=(cleaned + "\n").encode("utf-8"),
                stop_event=stop_event,
                process_cb=process_cb,
            )
            if ok:
                return {"ok": True, "engine": "festival", "outputMode": "offline-fallback", "text": cleaned, "played": True}
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "engine": "festival", "outputMode": "offline-fallback", "text": cleaned, "played": False, "stopped": True, "error": err}
            errors.append(f"festival: {err}")

        if which("flite"):
            ok, err = _run_tts_process(
                ["flite", "-t", cleaned],
                stop_event=stop_event,
                process_cb=process_cb,
            )
            if ok:
                return {"ok": True, "engine": "flite", "outputMode": "offline-fallback", "text": cleaned, "played": True}
            errors.append(f"flite: {err}")

        return {
            "ok": False,
            "engine": None,
            "outputMode": "none",
            "text": cleaned,
            "played": False,
            "error": "; ".join(errors) if errors else "No voice output engine available.",
        }
    finally:
        for tmp in temp_files:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


class _WinMMChunkStream:
    """File-like .read() wrapper around WinMMRecorder for pure-stdlib VAD."""

    def __init__(self) -> None:
        import queue as _q
        from skydyve.win32.audio import WinMMRecorder

        self._q: _q.Queue[bytes] = _q.Queue(maxsize=64)
        self._buf = bytearray()
        self._closed = False
        self._recorder = WinMMRecorder(
            sample_rate=SAMPLE_RATE,
            channels=CHANNELS,
            sample_width=SAMPLE_WIDTH,
            chunk_bytes=CHUNK_BYTES,
        )
        self._thread = threading.Thread(target=self._run, name="skydyve-winmm-mic", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self._recorder.stream(self._on_chunk)
        except Exception:
            pass
        finally:
            try:
                self._q.put_nowait(b"")
            except Exception:
                pass

    def _on_chunk(self, data: bytes) -> None:
        if self._closed:
            return
        try:
            self._q.put_nowait(data)
        except Exception:
            pass

    def read(self, n: int = CHUNK_BYTES) -> bytes:
        while len(self._buf) < n and not self._closed:
            try:
                chunk = self._q.get(timeout=0.5)
            except Exception:
                continue
            if not chunk:
                self._closed = True
                break
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def close(self) -> None:
        self._closed = True
        self._recorder.stop()
        try:
            self._q.put_nowait(b"")
        except Exception:
            pass
        self._thread.join(timeout=1.5)


def _recorder_argv(recorder: str) -> list[str]:
    if recorder == "ffmpeg":
        return [
            "ffmpeg",
            "-loglevel",
            "quiet",
            "-f",
            "dshow",
            "-i",
            "audio=default",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-f",
            "s16le",
            "pipe:1",
        ]
    raise ValueError(f"Unsupported audio recorder: {recorder!r}")


def compute_rms_s16le(pcm_bytes: bytes) -> float:
    """Compute root-mean-square amplitude for 16-bit signed little-endian PCM bytes."""
    count = len(pcm_bytes) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    total = sum(s * s for s in samples)
    return math.sqrt(total / count)


def _prune_clips(
    voice_dir: Path,
    keep: int = MAX_SAVED_CLIPS,
    protected: set[str] | None = None,
) -> None:
    try:
        protected_resolved: set[str] = set()
        if protected:
            for raw in protected:
                try:
                    protected_resolved.add(str(Path(raw).resolve()))
                except OSError:
                    protected_resolved.add(str(raw))
        clips = sorted(
            (p for p in voice_dir.glob("*.wav") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        for old in clips[:-keep]:
            try:
                if str(old.resolve()) in protected_resolved:
                    continue
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def record_utterance(
    output_path: Path | None = None,
    *,
    timeout: float = 8.0,
    max_duration: float = 15.0,
    silence_seconds: float = 1.2,
    energy_threshold: float = 450.0,
    onset_chunks: int = 2,
    min_speech_chunks: int = 3,
    recorder: str | None = None,
    pcm_stream: Any = None,
    stop_event: threading.Event | None = None,
    level_callback: Callable[[float, bool], None] | None = None,
    protected_paths: set[str] | None = None,
) -> dict[str, Any]:
    """Capture a single spoken utterance using pure-stdlib RMS Voice Activity Detection.

    Returns a dict with ok, speechDetected, audioPath, durationMs, peakRms, recorder.
    """
    if pcm_stream is None:
        rec_name = recorder or detect_audio_recorder()
        if not rec_name:
            return {
                "ok": False,
                "speechDetected": False,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
    else:
        rec_name = recorder or "stream"

    ensure_dirs()
    target = (
        Path(output_path)
        if output_path is not None
        else VOICE_DIR / f"utterance-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.wav"
    )
    target.parent.mkdir(parents=True, exist_ok=True)

    proc: subprocess.Popen[bytes] | None = None
    winmm_stream: _WinMMChunkStream | None = None
    stream = pcm_stream
    if stream is None:
        if rec_name == "winmm":
            winmm_stream = _WinMMChunkStream()
            stream = winmm_stream
        else:
            popen_kw: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.Popen(_recorder_argv(rec_name), **popen_kw)
            stream = proc.stdout

    pre_roll: deque[bytes] = deque(maxlen=4)  # ~400 ms lead-in before onset
    frames: list[bytes] = []
    speech_started = False
    silence_chunks = 0
    above_streak = 0
    needed_onset = max(1, int(onset_chunks))
    needed_speech = max(1, int(min_speech_chunks))
    max_silence_chunks = max(2, int(round(silence_seconds * 1000.0 / CHUNK_MS)))
    max_wait_chunks = max(1, int(round(timeout * 1000.0 / CHUNK_MS)))
    max_speech_chunks = max(2, int(round(max_duration * 1000.0 / CHUNK_MS)))
    waited_chunks = 0
    speech_chunks = 0
    peak_rms = 0.0
    noise_rms_samples: list[float] = []
    speech_rms_samples: list[float] = []

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            rms = compute_rms_s16le(chunk)
            if rms > peak_rms:
                peak_rms = rms

            if not speech_started:
                pre_roll.append(chunk)
                if rms >= energy_threshold:
                    above_streak += 1
                    if above_streak >= needed_onset:
                        speech_started = True
                        frames.extend(pre_roll)
                        pre_roll.clear()
                        speech_chunks = above_streak
                        silence_chunks = 0
                        speech_rms_samples.append(rms)
                    else:
                        waited_chunks += 1
                else:
                    above_streak = 0
                    noise_rms_samples.append(rms)
                    waited_chunks += 1
                if not speech_started and waited_chunks >= max_wait_chunks:
                    break
            else:
                frames.append(chunk)
                speech_chunks += 1
                if rms < energy_threshold:
                    silence_chunks += 1
                    if silence_chunks >= max_silence_chunks:
                        if level_callback is not None:
                            try:
                                level_callback(rms, speech_started)
                            except Exception:
                                pass
                        break
                else:
                    silence_chunks = 0
                    speech_rms_samples.append(rms)
                if speech_chunks >= max_speech_chunks:
                    if level_callback is not None:
                        try:
                            level_callback(rms, speech_started)
                        except Exception:
                            pass
                    break
            if level_callback is not None:
                try:
                    level_callback(rms, speech_started)
                except Exception:
                    pass
    finally:
        if winmm_stream is not None:
            winmm_stream.close()
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except OSError:
                    pass

    noise_floor = round(sum(noise_rms_samples) / len(noise_rms_samples), 1) if noise_rms_samples else 0.0
    avg_speech = round(sum(speech_rms_samples) / len(speech_rms_samples), 1) if speech_rms_samples else 0.0
    clipped = bool(peak_rms >= 31000.0)
    ambient_too_high = bool(
        speech_started
        and not noise_rms_samples
        and avg_speech < energy_threshold * 1.5
        and peak_rms < energy_threshold * 2.2
    )
    if ambient_too_high:
        suggested_threshold = round(min(2500.0, max(energy_threshold * 1.5, avg_speech * 1.6)), 1)
    elif noise_floor > 0:
        suggested_threshold = _compute_suggested_threshold(noise_floor, default=float(energy_threshold))
    else:
        suggested_threshold = float(energy_threshold)
    telemetry = {
        "peakRms": round(peak_rms, 1),
        "noiseFloorRms": noise_floor,
        "avgSpeechRms": avg_speech,
        "clipped": clipped,
        "suggestedThreshold": suggested_threshold,
    }

    if not speech_started or not frames or speech_chunks < needed_speech or ambient_too_high:
        out = {
            "ok": True,
            "speechDetected": False,
            "audioPath": None,
            "durationMs": 0,
            "recorder": rec_name,
            **telemetry,
        }
        if ambient_too_high:
            out["ambientTooHigh"] = True
        return out

    pcm_data = b"".join(frames)
    duration_ms = int(round((len(pcm_data) / (SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS)) * 1000.0))
    with wave.open(str(target), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_data)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    _prune_clips(target.parent, protected=protected_paths)

    return {
        "ok": True,
        "speechDetected": True,
        "audioPath": str(target),
        "durationMs": duration_ms,
        "recorder": rec_name,
        **telemetry,
    }


def calibrate_microphone(
    *,
    duration: float = 2.0,
    recorder: str | None = None,
    pcm_stream: Any = None,
) -> dict[str, Any]:
    """Sample ambient microphone noise and recommend a VAD energyThreshold."""
    if pcm_stream is None:
        rec_name = recorder or detect_audio_recorder()
        if not rec_name:
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
    else:
        rec_name = recorder or "stream"

    clamped = max(0.3, min(10.0, float(duration)))
    target_chunks = max(3, int(round(clamped * 1000.0 / CHUNK_MS)))

    proc: subprocess.Popen[bytes] | None = None
    winmm_stream: _WinMMChunkStream | None = None
    stream = pcm_stream
    if stream is None:
        if rec_name == "winmm":
            winmm_stream = _WinMMChunkStream()
            stream = winmm_stream
        else:
            popen_kw: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.Popen(_recorder_argv(rec_name), **popen_kw)
            stream = proc.stdout

    samples: list[float] = []
    try:
        for _ in range(target_chunks):
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            samples.append(compute_rms_s16le(chunk))
    finally:
        if winmm_stream is not None:
            winmm_stream.close()
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except OSError:
                    pass

    ambient = round(sum(samples) / len(samples), 1) if samples else 0.0
    peak_noise = round(max(samples), 1) if samples else 0.0
    recommended = _compute_suggested_threshold(ambient, peak_noise=peak_noise, default=450.0)
    return {
        "ok": True,
        "backgroundSafe": True,
        "recorder": rec_name,
        "durationMs": len(samples) * CHUNK_MS,
        "ambientRms": ambient,
        "peakNoiseRms": peak_noise,
        "recommendedThreshold": recommended,
    }


def _has_python_module(name: str) -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _stt_worker_script() -> Path:
    return Path(__file__).resolve().parent / "_stt_worker.py"


def _resolve_voice_venv_python(venv_dir: Path | None = None) -> str | None:
    """Return path to DATA_DIR/voice-venv/Scripts/python.exe (or bin/python) iff faster_whisper imports cleanly."""
    v_dir = Path(venv_dir) if venv_dir is not None else (DATA_DIR / "voice-venv")
    v_py = v_dir / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    cache_key = f"stt-venv:{v_py}"
    if not v_py.is_file():
        _CLI_PROBE_CACHE.pop(cache_key, None)
        return None
    if _CLI_PROBE_CACHE.get(cache_key) is True:
        return str(v_py)
    neg_until = _STT_NEG_CACHE.get(cache_key, 0.0)
    if neg_until > time.monotonic():
        return None
    script = _stt_worker_script()
    ok = False
    try:
        if script.is_file():
            proc = subprocess.run(
                [str(v_py), str(script), "--probe"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8.0,
            )
            ok = proc.returncode == 0
        else:
            proc = subprocess.run(
                [str(v_py), "-c", "import faster_whisper"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8.0,
            )
            ok = proc.returncode == 0
    except Exception:
        ok = False
    if ok:
        _CLI_PROBE_CACHE[cache_key] = True
        _STT_NEG_CACHE.pop(cache_key, None)
        return str(v_py)
    _STT_NEG_CACHE[cache_key] = time.monotonic() + _STT_NEG_TTL_SECONDS
    return None


def _reset_cli_probe_cache() -> None:
    """Clear cached CLI/venv probe results (used after install or in tests)."""
    _CLI_PROBE_CACHE.clear()
    _STT_NEG_CACHE.clear()


class LocalSttWorker:
    """Warm isolated subprocess wrapper around skydyve/_stt_worker.py (faster-whisper)."""

    def __init__(
        self,
        *,
        venv_dir: Path | None = None,
        timeout: float = 30.0,
        model: str | None = None,
    ) -> None:
        self._venv_dir = venv_dir
        self._timeout = max(5.0, float(timeout))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._model = str(model or os.environ.get("SKYDYVE_WHISPER_MODEL", "base.en")).strip() or "base.en"

    @property
    def model(self) -> str:
        return self._model

    def set_model(self, model: str | None) -> None:
        cleaned = str(model or os.environ.get("SKYDYVE_WHISPER_MODEL", "base.en")).strip() or "base.en"
        with self._lock:
            if cleaned != self._model:
                self._model = cleaned
                self._terminate_locked()

    def available(self) -> bool:
        return _resolve_voice_venv_python(self._venv_dir) is not None

    def _ensure_started_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        v_py = _resolve_voice_venv_python(self._venv_dir)
        if not v_py:
            raise RuntimeError("Isolated voice-venv with faster-whisper is not available.")
        script = _stt_worker_script()
        if not script.is_file():
            raise RuntimeError(f"STT worker script missing: {script}")
        env = dict(os.environ)
        env["SKYDYVE_WHISPER_MODEL"] = self._model
        self._proc = subprocess.Popen(
            [v_py, str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
        )
        return self._proc

    def transcribe(self, wav_path: str | Path) -> dict[str, Any]:
        """Transcribe a WAV file using the warm worker, restarting cleanly once on crash."""
        path_str = str(wav_path)
        with self._lock:
            for attempt in range(2):
                try:
                    proc = self._ensure_started_locked()
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(json.dumps({"wavPath": path_str}) + "\n")
                    proc.stdin.flush()
                    box: list[str] = []

                    def _read_line() -> None:
                        try:
                            box.append(proc.stdout.readline())
                        except Exception:
                            box.append("")

                    rt = threading.Thread(target=_read_line, daemon=True)
                    rt.start()
                    rt.join(timeout=self._timeout)
                    if rt.is_alive():
                        self._terminate_locked()
                        raise TimeoutError(f"Local STT worker timed out after {self._timeout}s")
                    line = box[0] if box else ""
                    if not line:
                        self._terminate_locked()
                        if attempt == 0:
                            continue
                        return {"ok": False, "error": "Local STT worker exited unexpectedly", "transcript": ""}
                    data = json.loads(line)
                    if isinstance(data, dict):
                        return data
                    return {"ok": False, "error": "Invalid STT worker response", "transcript": ""}
                except Exception as exc:
                    self._terminate_locked()
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": str(exc), "transcript": ""}
        return {"ok": False, "error": "Local STT worker failed", "transcript": ""}

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._terminate_locked()


def detect_stt_backends(
    which: Callable[[str], str | None] = shutil.which,
    *,
    stt_command: str | None = None,
    stt_url: str | None = None,
) -> dict[str, Any]:
    """Detect available local/configured speech-to-text backends (with audio-only fallback)."""
    env_cmd = stt_command or os.environ.get("SKYDYVE_STT_CMD")
    env_url = stt_url or os.environ.get("SKYDYVE_STT_URL")
    available: list[str] = []

    if env_cmd:
        available.append("custom")
    for binary in ("whisper-cli", "whisper-cpp", "whisper"):
        if which(binary):
            available.append(binary)
    for mod in ("faster_whisper", "whisper", "vosk"):
        if _has_python_module(mod):
            name = f"python:{mod}"
            if name not in available:
                available.append(name)
    if _resolve_voice_venv_python() is not None:
        available.append("venv:faster_whisper")
    if which("pocketsphinx"):
        available.append("pocketsphinx")
    if env_url:
        available.append("http")
    available.append("audio-only")

    return {
        "active": available[0],
        "available": available,
        "hasLocalTextStt": available[0] != "audio-only",
    }


def _transcribe_http(wav_path: Path, url: str, api_key: str | None = None) -> str:
    boundary = f"----skydyve-{uuid.uuid4().hex}"
    model = os.environ.get("SKYDYVE_STT_MODEL", "whisper-1")
    wav_bytes = wav_path.read_bytes()
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
    body.extend(f"{model}\r\n".encode("utf-8"))
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(
        f'Content-Disposition: form-data; name="file"; filename="{wav_path.name}"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode("ascii")
    )
    body.extend(wav_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))

    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    token = api_key or os.environ.get("SKYDYVE_STT_API_KEY")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=bytes(body), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "text" in parsed:
            return str(parsed["text"]).strip()
    except json.JSONDecodeError:
        pass
    return raw


def transcribe_wav(
    wav_path: Path | str,
    *,
    stt_command: str | None = None,
    stt_url: str | None = None,
    api_key: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    stt_worker: LocalSttWorker | None = None,
    stt_model: str | None = None,
) -> dict[str, Any]:
    """Transcribe a WAV file using the best detected STT backend, or return audio-only fallback."""
    path = Path(wav_path)
    info = detect_stt_backends(which=which, stt_command=stt_command, stt_url=stt_url)
    env_cmd = stt_command or os.environ.get("SKYDYVE_STT_CMD")
    env_url = stt_url or os.environ.get("SKYDYVE_STT_URL")

    # 1. Custom command template (supports {file} placeholder or appends path)
    if env_cmd:
        try:
            tokens = shlex.split(env_cmd)
            if any("{file}" in t for t in tokens):
                cmd = [t.replace("{file}", str(path)) for t in tokens]
            else:
                cmd = [*tokens, str(path)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if proc.returncode == 0:
                return {
                    "engine": "custom",
                    "transcript": proc.stdout.strip(),
                    "audioPath": str(path),
                }
        except Exception:
            pass

    # 2. whisper-cli / whisper-cpp / whisper CLIs
    for binary in ("whisper-cli", "whisper-cpp"):
        if which(binary):
            model = os.environ.get("SKYDYVE_WHISPER_MODEL", "")
            cmd = [binary, "-f", str(path), "-nt"]
            if model:
                cmd.extend(["-m", model])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if proc.returncode == 0 and proc.stdout.strip():
                    return {
                        "engine": binary,
                        "transcript": proc.stdout.strip(),
                        "audioPath": str(path),
                    }
            except Exception:
                pass

    if which("whisper"):
        try:
            out_dir = path.parent
            proc = subprocess.run(
                ["whisper", str(path), "--output_format", "txt", "--output_dir", str(out_dir)],
                capture_output=True,
                text=True,
                timeout=90,
            )
            txt_path = out_dir / f"{path.stem}.txt"
            if proc.returncode == 0 and txt_path.is_file():
                text = txt_path.read_text(encoding="utf-8").strip()
                try:
                    txt_path.unlink()
                except OSError:
                    pass
                return {"engine": "whisper", "transcript": text, "audioPath": str(path)}
        except Exception:
            pass

    # 3. Python faster_whisper
    if _has_python_module("faster_whisper"):
        try:
            from faster_whisper import WhisperModel  # type: ignore

            model_size = str(
                stt_model or os.environ.get("SKYDYVE_WHISPER_MODEL", "base.en")
            ).strip() or "base.en"
            model = WhisperModel(model_size, device="cpu", compute_type="int8")
            segments, _ = model.transcribe(str(path), beam_size=1)
            text = " ".join(seg.text.strip() for seg in segments).strip()
            return {"engine": "faster_whisper", "transcript": text, "audioPath": str(path)}
        except Exception:
            pass

    # 3b. Isolated voice-venv faster_whisper (warm worker when available, else --once subprocess)
    if stt_worker is not None and stt_worker.available():
        try:
            wres = stt_worker.transcribe(path)
            if wres.get("ok"):
                return {
                    "engine": "faster_whisper",
                    "transcript": str(wres.get("transcript") or "").strip(),
                    "audioPath": str(path),
                    "latencyMs": wres.get("durationMs"),
                }
        except Exception:
            pass
    v_py = _resolve_voice_venv_python()
    if v_py:
        script = _stt_worker_script()
        if script.is_file():
            try:
                env = dict(os.environ)
                if stt_model:
                    env["SKYDYVE_WHISPER_MODEL"] = str(stt_model)
                proc = subprocess.run(
                    [v_py, str(script), "--once", str(path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=env,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout.strip().splitlines()[-1])
                    if isinstance(data, dict) and data.get("ok"):
                        return {
                            "engine": "faster_whisper",
                            "transcript": str(data.get("transcript") or "").strip(),
                            "audioPath": str(path),
                            "latencyMs": data.get("durationMs"),
                        }
            except Exception:
                pass

    # 4. Pocketsphinx CLI
    if which("pocketsphinx"):
        try:
            proc = subprocess.run(
                ["pocketsphinx", "single", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {
                    "engine": "pocketsphinx",
                    "transcript": proc.stdout.strip(),
                    "audioPath": str(path),
                }
        except Exception:
            pass

    # 5. Optional HTTP OpenAI-compatible STT endpoint
    if env_url:
        try:
            text = _transcribe_http(path, env_url, api_key=api_key)
            return {"engine": "http", "transcript": text, "audioPath": str(path)}
        except Exception as exc:
            return {
                "engine": "audio-only",
                "transcript": None,
                "audioPath": str(path),
                "warning": f"HTTP STT failed ({exc}); returning raw audio path.",
            }

    # 6. Zero-download multimodal fallback
    return {
        "engine": "audio-only",
        "transcript": None,
        "audioPath": str(path),
        "availableBackends": info["available"],
        "hint": (
            "No local STT engine is installed. Pass audioPath directly to a multimodal agent, "
            "or set SKYDYVE_STT_CMD / SKYDYVE_STT_URL, or install whisper-cli / faster-whisper."
        ),
    }


def strip_wake_word(text: str, wake_word: str | None = None) -> tuple[bool, str]:
    """Strip an optional wake word prefix (with greetings, punctuation, and phonetic variants).

    Returns (matched, cleaned_text). When wake_word is None/empty, always matches.
    """
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return False, ""
    if not wake_word:
        return True, cleaned
    ww_norm = wake_word.strip().lower()
    if ww_norm == "skydyve":
        ww_pattern = r"(?:sky[\s-]*d[iy]ver?|skyd[iy]v[ea]|sky[\s-]*drive)"
    else:
        ww_pattern = re.escape(ww_norm)
    prefix = r"(?:(?:hey|hi|ok|okay|yo|please|um|uh)[\s,.:;!?-]+){0,2}"
    pattern = re.compile(rf"^{prefix}\b{ww_pattern}\b[\s,.:;!?-]*(.*)$", re.IGNORECASE)
    m = pattern.match(cleaned)
    if not m:
        return False, cleaned
    return True, m.group(1).strip()


def _normalize_spoken_url(raw: str) -> str:
    candidate = raw.strip().rstrip(".,!?")
    candidate = re.sub(r"\s+dot\s+", ".", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s+", "", candidate)
    if not re.match(r"^[a-z]+://", candidate, re.IGNORECASE):
        candidate = f"https://{candidate}"
    return candidate


def parse_voice_command(text: str, *, wake_word: str | None = None) -> dict[str, Any]:
    """Parse a spoken phrase into a deterministic background-first Skydyve tool call or agent prompt."""
    matched, cleaned = strip_wake_word(text, wake_word=wake_word)
    if not matched or not cleaned:
        return {"kind": "ignored", "matchedWakeWord": matched, "text": cleaned}

    low = cleaned.lower().rstrip(".,!?")

    if low in ("stop listening", "voice stop", "stop voice", "stop voice mode"):
        return {"kind": "tool", "tool": "voice", "args": {"action": "stop"}, "text": cleaned}

    if any(p in low for p in ("what did you do", "what are you doing", "show history", "memory summary", "recent actions")):
        return {"kind": "tool", "tool": "memory", "args": {"action": "summary"}, "text": cleaned}

    if low in ("status", "skydyve status", "check status"):
        return {"kind": "tool", "tool": "status", "args": {}, "text": cleaned}

    # Media controls via background-safe MPRIS D-Bus
    mpris_map = {
        "play": "play",
        "resume": "play",
        "resume music": "play",
        "pause": "pause",
        "pause music": "pause",
        "play pause": "play_pause",
        "toggle playback": "play_pause",
        "next": "next",
        "next track": "next",
        "next song": "next",
        "skip": "next",
        "previous": "previous",
        "previous track": "previous",
        "previous song": "previous",
    }
    if low in mpris_map:
        return {
            "kind": "tool",
            "tool": "actions",
            "args": {"action": "mpris", "mprisAction": mpris_map[low]},
            "text": cleaned,
        }

    # Browser navigation (100% background-safe CDP)
    m_url = re.match(r"^(?:go to|navigate to|open url|visit)\s+(.+)$", cleaned, re.IGNORECASE)
    if m_url:
        url = _normalize_spoken_url(m_url.group(1))
        return {
            "kind": "tool",
            "tool": "browser",
            "args": {"action": "navigate", "url": url},
            "text": cleaned,
        }

    # Scroll
    if low in ("scroll down", "page down"):
        return {"kind": "tool", "tool": "scroll", "args": {"dy": 600}, "text": cleaned}
    if low in ("scroll up", "page up"):
        return {"kind": "tool", "tool": "scroll", "args": {"dy": -600}, "text": cleaned}

    # Open / launch app (supports "in background")
    m_launch = re.match(r"^(?:open|launch|start)\s+(.+)$", cleaned, re.IGNORECASE)
    if m_launch:
        target = m_launch.group(1).strip().rstrip(".,!?")
        bg = False
        m_bg = re.match(r"^(.+?)\s+(?:in\s+(?:the\s+)?background|background)$", target, re.IGNORECASE)
        if m_bg:
            target = m_bg.group(1).strip()
            bg = True
        if target and " " not in target or (bg and target):
            return {
                "kind": "tool",
                "tool": "launch",
                "args": {"target": target.lower(), "background": bg},
                "text": cleaned,
            }

    # Dictate / type text
    m_type = re.match(r"^(?:type|dictate)\s+(.+)$", cleaned, re.IGNORECASE)
    if m_type:
        return {
            "kind": "tool",
            "tool": "type",
            "args": {"text": m_type.group(1).strip()},
            "text": cleaned,
        }

    return {"kind": "agent_prompt", "text": cleaned}


class VoiceManager:
    """Thread-safe voice input manager enabling simultaneous hands-free control."""

    def __init__(
        self,
        *,
        dispatcher: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        memory: Any = None,
        recorder_fn: Callable[..., dict[str, Any]] | None = None,
        transcribe_fn: Callable[..., dict[str, Any]] | None = None,
        calibrate_fn: Callable[..., dict[str, Any]] | None = None,
        speak_fn: Callable[..., dict[str, Any]] | None = None,
        settings_path: Path | None = None,
        secrets_path: Path | None = None,
        bridge: AgentVoiceBridge | None = None,
        which: Callable[[str], str | None] = shutil.which,
        state_callback: Callable[[], None] | None = None,
        client_info_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._settings_path = settings_path
        if secrets_path is not None:
            self._secrets_path: Path = Path(secrets_path)
        elif settings_path is not None:
            self._secrets_path = Path(settings_path).parent / "voice-secrets.json"
        else:
            self._secrets_path = VOICE_SECRETS_PATH
        settings = load_settings(settings_path)
        self._dispatcher = dispatcher
        self._memory = memory
        self._recorder_fn = recorder_fn or record_utterance
        self._transcribe_fn = transcribe_fn or transcribe_wav
        self._calibrate_fn = calibrate_fn or calibrate_microphone
        self._speak_fn = speak_fn or synthesize_and_play
        self._which = which
        self._lock = threading.RLock()
        self._inbox_cond = threading.Condition(self._lock)
        self._inbox: deque[dict[str, Any]] = deque(maxlen=MAX_INBOX_ITEMS)
        self._dialogue: deque[dict[str, Any]] = deque(maxlen=MAX_DIALOGUE_ITEMS)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._listening = False
        self._ptt_stop_event = threading.Event()
        self._ptt_thread: threading.Thread | None = None
        self._ptt_running = False
        self._speak_stop_event = threading.Event()
        self._speak_thread: threading.Thread | None = None
        self._speak_proc: subprocess.Popen[Any] | None = None
        self._speaking = False
        self._speak_cooldown_until = 0.0
        self._last_tts_engine: str | None = None
        self._state_callback = state_callback
        self._utterance_callback: Callable[[dict[str, Any]], None] | None = None
        self._client_info_provider = client_info_provider
        self._state = "ready"
        self._level = 0.0
        self._last_notify = 0.0
        self._auto_start: bool = bool(settings.get("voiceAutoStart", True))
        self._state = "ready" if self._auto_start else "muted"
        raw_mode = str(settings.get("voiceMode") or "agent").strip().lower()
        self._mode: str = raw_mode if raw_mode in VALID_VOICE_MODES else "agent"
        try:
            self._include_audio: str = _normalize_include_audio(settings.get("voiceIncludeAudio", "auto"))
        except ValueError:
            self._include_audio = "auto"
        self._wake_word: str | None = settings.get("voiceWakeWord")
        self._auto_dispatch: bool = bool(settings.get("voiceAutoDispatch", False))
        self._energy_threshold: float = float(settings.get("voiceEnergyThreshold", 450))
        self._silence_seconds: float = float(settings.get("voiceSilenceSeconds", 1.2))
        self._max_duration: float = float(settings.get("voiceMaxDurationSeconds", 15.0))
        self._stt_command: str | None = settings.get("voiceSttCommand")
        self._stt_url: str | None = None
        self._talk_back: bool = bool(settings.get("voiceTalkBack", True))
        self._tts_command: str | None = settings.get("voiceTtsCommand")
        self._tts_voice: str = str(settings.get("voiceTtsVoice") or DEFAULT_TTS_VOICE)
        self._tts_rate: str = str(settings.get("voiceTtsRate") or DEFAULT_TTS_RATE)
        self._ai_provider: str = str(settings.get("voiceAiProvider") or "auto").strip().lower()
        self._ai_voice: str = str(settings.get("voiceAiVoice") or "").strip()
        self._allow_offline_fallback: bool = bool(settings.get("voiceAllowOfflineFallback", True))
        self._agent_bridge_mode: str = str(settings.get("voiceAgentBridge") or "auto").strip().lower()
        self._agent_command: str | None = settings.get("voiceAgentCommand")
        self._agent_live: bool = bool(settings.get("voiceAgentLive", True))
        self._acp_permission_policy: str = str(settings.get("voiceAcpPermissionPolicy") or "deny").strip().lower()
        self._acp_cwd: str | None = settings.get("voiceAcpCwd")
        self._stt_model: str = str(settings.get("voiceSttModel") or "base.en").strip() or "base.en"
        self._piper_model: str | None = settings.get("voicePiperModel") or None
        self._follow_up_seconds: float = max(0.0, float(settings.get("voiceFollowUpSeconds", 12.0) or 0.0))
        self._follow_up_until: float = 0.0
        self._stream_speak_queue: deque[tuple[str, str]] = deque()
        self._stream_speak_thread: threading.Thread | None = None
        self._streamed_uids: deque[str] = deque(maxlen=24)
        self._finalized_stream_uids: deque[str] = deque(maxlen=24)
        self._stt_worker = LocalSttWorker(model=self._stt_model)
        self._agent_bridge: AgentVoiceBridge = bridge or AgentVoiceBridge(
            mode=self._agent_bridge_mode,
            agent_command=self._agent_command,
            secrets_path=self._secrets_path,
            which=self._which,
            transcribe_fn=self._local_transcribe_for_bridge,
            client_info_provider=self._client_info_provider,
            has_local_stt_fn=lambda: bool(
                detect_stt_backends(
                    which=self._which,
                    stt_command=self._stt_command,
                    stt_url=self._stt_url,
                ).get("hasLocalTextStt")
            ),
            enable_live=self._agent_live,
            permission_policy=self._acp_permission_policy,
            acp_cwd=self._acp_cwd,
        )
        self._last_output_mode: str = "none"
        self._reminder_enabled: bool = bool(settings.get("voiceReminderEnabled", True))
        self._last_error: str | None = None
        self._last_heard: dict[str, Any] | None = None
        self._last_user_text: str = ""
        self._last_reply_text: str = ""

    def set_state_callback(self, callback: Callable[[], None] | None) -> None:
        self._state_callback = callback

    def set_utterance_callback(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        self._utterance_callback = callback

    def _local_transcribe_for_bridge(self, wav_path: str) -> dict[str, Any]:
        try:
            return self._transcribe_fn(
                wav_path,
                stt_command=self._stt_command,
                stt_url=self._stt_url,
                stt_worker=self._stt_worker,
                stt_model=self._stt_model,
            )
        except TypeError:
            try:
                return self._transcribe_fn(
                    wav_path,
                    stt_command=self._stt_command,
                    stt_url=self._stt_url,
                    stt_worker=self._stt_worker,
                )
            except TypeError:
                return self._transcribe_fn(wav_path, stt_command=self._stt_command, stt_url=self._stt_url)

    def _ensure_transcript_for_item(self, item: dict[str, Any], *, prefer_text: bool = False) -> dict[str, Any]:
        """Populate transcript via fast local STT when prefer_text=True or mark deliveryFormat."""
        if not isinstance(item, dict):
            return item
        apath = item.get("audioPath")
        has_tr = bool(item.get("transcript") and str(item.get("transcript")).strip())
        if prefer_text and not has_tr and apath and Path(str(apath)).is_file():
            try:
                stt = self._local_transcribe_for_bridge(str(apath))
                tr = str((stt or {}).get("transcript") or "").strip()
                if tr:
                    item["transcript"] = tr
                    item["engine"] = str((stt or {}).get("engine") or item.get("engine") or "faster_whisper")
                    has_tr = True
            except Exception:
                pass
        if prefer_text:
            item["deliveryFormat"] = "text"
        elif has_tr and apath:
            item["deliveryFormat"] = "audio+text"
        elif apath:
            item["deliveryFormat"] = "audio"
        elif has_tr:
            item["deliveryFormat"] = "text"
        else:
            item["deliveryFormat"] = "none"
        return item

    def set_client_info_provider(self, provider: Callable[[], dict[str, Any]] | None) -> None:
        self._client_info_provider = provider
        setter = getattr(self._agent_bridge, "set_client_info_provider", None)
        if callable(setter):
            setter(provider)

    def _prune_stale_inbox_locked(self) -> None:
        kept: deque[dict[str, Any]] = deque(maxlen=MAX_INBOX_ITEMS)
        for item in self._inbox:
            apath = item.get("audioPath")
            if item.get("transcript") is None and apath and item.get("engine") == "audio-only":
                if not Path(str(apath)).exists():
                    continue
            kept.append(item)
        self._inbox = kept

    def _protected_audio_paths(self) -> set[str]:
        with self._lock:
            return {
                str(item["audioPath"])
                for item in self._inbox
                if item.get("audioPath")
            }

    def _emit_state(self, *, force: bool = True) -> None:
        cb = self._state_callback
        if cb is None:
            return
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_notify) < 0.12:
                return
            self._last_notify = now
        try:
            cb()
        except Exception:
            pass

    def _upsert_dialogue(
        self,
        role: str,
        text: str,
        *,
        entry_id: str | None = None,
        model: str | None = None,
        live: bool = False,
        speaking: bool = False,
    ) -> dict[str, Any]:
        norm_role = "skydyve" if str(role).lower() == "skydyve" else "user"
        cleaned = " ".join(str(text or "").split()).strip()
        if len(cleaned) > 280:
            cleaned = cleaned[:277].rstrip() + "..."
        eid = str(entry_id or f"d-{uuid.uuid4().hex[:8]}")
        now = _utc_now()
        with self._lock:
            existing: dict[str, Any] | None = None
            for item in reversed(self._dialogue):
                if item.get("id") == eid and item.get("role") == norm_role:
                    existing = item
                    break
            if existing is None and norm_role == "user" and live:
                # Keep at most one active live user placeholder so unresolved noise never piles up.
                for item in reversed(self._dialogue):
                    if item.get("role") == "user" and item.get("live"):
                        existing = item
                        existing["id"] = eid
                        break
            if existing is None and norm_role == "user" and not live:
                # Replace the most recent live placeholder for the user if id matches loosely
                if self._dialogue and self._dialogue[-1].get("role") == "user" and self._dialogue[-1].get("live"):
                    existing = self._dialogue[-1]
            if existing is not None:
                existing["text"] = cleaned
                existing["ts"] = now
                existing["live"] = bool(live)
                existing["speaking"] = bool(speaking)
                if model:
                    existing["model"] = str(model)
                record = dict(existing)
            else:
                record = {
                    "id": eid,
                    "role": norm_role,
                    "text": cleaned,
                    "ts": now,
                    "model": str(model or ""),
                    "live": bool(live),
                    "speaking": bool(speaking),
                }
                self._dialogue.append(record)
            if cleaned and not live:
                if norm_role == "user":
                    self._last_user_text = cleaned
                else:
                    self._last_reply_text = cleaned
            return record

    def _primary_model_name(self) -> str:
        provider = self._client_info_provider
        if callable(provider):
            try:
                raw = provider()
                if isinstance(raw, dict) and raw.get("primaryModel"):
                    return str(raw["primaryModel"])
            except Exception:
                pass
        return ""

    def _restore_idle_state(self) -> None:
        with self._lock:
            if self._speaking:
                self._state = "speaking"
            elif self._ptt_running:
                self._state = "capturing"
            elif self._listening and not self._stop_event.is_set():
                self._state = "listening"
            elif not self._auto_start:
                self._state = "muted"
            else:
                self._state = "ready"
            self._level = 0.0

    def _on_level(self, rms: float, speech_started: bool) -> None:
        with self._lock:
            threshold = max(1.0, self._energy_threshold * 4.0)
            self._level = round(min(1.0, float(rms) / threshold), 3)
            changed = False
            if speech_started and self._state != "capturing":
                self._state = "capturing"
                changed = True
        self._emit_state(force=changed)

    def status(self) -> dict[str, Any]:
        rec = detect_audio_recorder(which=self._which)
        stt = detect_stt_backends(
            which=self._which,
            stt_command=self._stt_command,
            stt_url=self._stt_url,
        )
        stt["localSttReady"] = bool(stt.get("hasLocalTextStt"))
        mode = self._mode
        powered_by = {"agent": "model", "hybrid": "model+local", "local": "local"}.get(mode, "model")
        if mode == "agent":
            # Agent mode is primarily powered by the model using Skydyve: raw audio
            # is handed to audio-capable models; local STT gates wake word & serves text-only models.
            stt = {
                **stt,
                "active": "audio-only",
                "localAvailable": list(stt.get("available") or []),
                "deferredToModel": True,
            }
        model_info: dict[str, Any] = {
            "modelConnected": False,
            "connectedModels": [],
            "primaryModel": None,
            "supportsAudio": False,
            "supportsSampling": False,
            "preferredDeliveryFormat": "text",
        }
        provider = self._client_info_provider
        if callable(provider):
            try:
                raw_info = provider()
                if isinstance(raw_info, dict):
                    model_info.update(raw_info)
            except Exception:
                pass
        with self._lock:
            tts_info = detect_tts_backends(
                which=self._which,
                tts_command=self._tts_command,
                ai_provider=self._ai_provider,
                secrets_path=self._secrets_path,
                piper_model=self._piper_model,
            )
            bridge_info = self._agent_bridge.status()
            if not model_info.get("modelConnected") and bridge_info.get("enabled"):
                from skydyve.voice_bridge import negotiate_delivery_format

                model_info["preferredDeliveryFormat"] = negotiate_delivery_format(
                    bridge_info.get("active"),
                    has_transcript=bool(stt.get("hasLocalTextStt")),
                )
            sec_flags = secrets_configured_flags(self._secrets_path)
            return {
                "ok": True,
                "backgroundSafe": True,
                "available": rec is not None,
                "recorder": rec,
                "stt": stt,
                "tts": tts_info,
                "agentBridge": bridge_info,
                "secretsConfigured": sec_flags,
                "talkBack": self._talk_back,
                "speaking": self._speaking,
                "aiProvider": self._ai_provider,
                "aiVoice": self._ai_voice,
                "allowOfflineFallback": self._allow_offline_fallback,
                "voiceOutputMode": self._last_output_mode,
                "ttsVoice": self._tts_voice,
                "ttsRate": self._tts_rate,
                "ttsCommand": self._tts_command,
                "piperModel": self._piper_model,
                "sttModel": self._stt_model,
                "lastTtsEngine": self._last_tts_engine,
                "mode": self._mode,
                "poweredBy": powered_by,
                "agentPowered": self._mode in ("agent", "hybrid") or not stt["hasLocalTextStt"],
                **model_info,
                "includeAudio": self._include_audio,
                "energyThreshold": self._energy_threshold,
                "silenceSeconds": self._silence_seconds,
                "maxDuration": self._max_duration,
                "sttCommand": self._stt_command,
                "listening": self._listening,
                "listeningContinuous": self._listening,
                "pushToTalkRunning": self._ptt_running,
                "state": (
                    "unavailable"
                    if rec is None and self._state in ("ready", "listening", "capturing")
                    else self._state
                ),
                "level": round(float(self._level), 3),
                "autoStart": self._auto_start,
                "wakeWord": self._wake_word,
                "autoDispatch": self._auto_dispatch,
                "followUpSeconds": self._follow_up_seconds,
                "followUpActive": bool(time.monotonic() <= self._follow_up_until),
                "inboxCount": len(self._inbox),
                "reminderEnabled": self._reminder_enabled,
                "lastUserText": self._last_user_text,
                "lastReply": self._last_reply_text,
                "dialogue": [dict(d) for d in self._dialogue],
                "lastHeard": dict(self._last_heard) if isinstance(self._last_heard, dict) else None,
                "lastError": self._last_error,
            }

    def _enqueue_and_maybe_execute(
        self,
        *,
        transcript: str | None,
        audio_path: str | None,
        engine: str,
        duration_ms: int = 0,
        auto_dispatch: bool | None = None,
        wake_word: str | None = None,
        acoustic: dict[str, Any] | None = None,
        include_audio: str | None = None,
        from_ptt: bool = False,
    ) -> dict[str, Any]:
        use_wake = self._wake_word if wake_word is None else wake_word
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
        follow_up = bool(
            not from_ptt
            and use_wake
            and self._follow_up_seconds > 0
            and time.monotonic() <= self._follow_up_until
        )
        if self._mode == "agent":
            do_exec = bool(auto_dispatch) if auto_dispatch is not None else False
        else:
            do_exec = self._auto_dispatch if auto_dispatch is None else bool(auto_dispatch)

        entry: dict[str, Any] = {
            "id": f"v-{uuid.uuid4().hex[:8]}",
            "ts": _utc_now(),
            "engine": engine,
            "transcript": transcript,
            "audioPath": audio_path,
            "durationMs": duration_ms,
            "includeAudio": use_include,
        }
        if from_ptt or follow_up:
            entry["direct"] = True
            if follow_up:
                entry["followUp"] = True
        if acoustic is not None:
            entry["acoustic"] = acoustic
            hints = _build_optimization_hints(
                noise_floor=float(acoustic.get("noiseFloorRms", 0.0)),
                avg_speech=float(acoustic.get("avgSpeechRms", 0.0)),
                peak_rms=float(acoustic.get("peakRms", 0.0)),
                clipped=bool(acoustic.get("clipped", False)),
                threshold=self._energy_threshold,
                suggested_threshold=float(acoustic.get("suggestedThreshold", self._energy_threshold)),
            )
        else:
            hints = []

        if transcript:
            parsed = parse_voice_command(transcript, wake_word=use_wake)
            entry["parsed"] = parsed
            if do_exec and parsed.get("kind") == "tool" and self._dispatcher is not None:
                try:
                    entry["execution"] = self._dispatcher(parsed["tool"], parsed.get("args") or {})
                    entry["executed"] = True
                except Exception as exc:
                    entry["executed"] = False
                    entry["error"] = str(exc)
        else:
            parsed = {"kind": "audio_only", "audioPath": audio_path}
            entry["parsed"] = parsed

        entry["agentHandoff"] = {
            "mode": self._mode,
            "needsTranscription": transcript is None,
            "needsInterpretation": (transcript is None)
            or (self._mode == "agent")
            or (parsed.get("kind") == "agent_prompt"),
            "optimizationHints": hints,
            "recommendedFlow": (
                "Listen to the attached MCP audio block or read audioPath, interpret the user's "
                "intent with memory + desktop/browser context, execute background-first Skydyve tools, "
                "and call voice { action: 'resolve', id, transcript, intent } to log the utterance."
                if transcript is None
                else "Interpret the transcript with memory + desktop/browser context, execute "
                "background-first Skydyve tools, and optionally tune VAD via voice configure."
            ),
            "poweredBy": {"agent": "model", "hybrid": "model+local", "local": "local"}.get(self._mode, "model"),
        }

        with self._lock:
            self._last_heard = entry
            self._inbox.append(entry)
            self._inbox_cond.notify_all()
        if transcript:
            self._upsert_dialogue("user", str(transcript), entry_id=entry["id"], live=False)
        else:
            self._upsert_dialogue(
                "user",
                "Dictating... (awaiting model transcript)",
                entry_id=entry["id"],
                live=True,
            )
        ucb = self._utterance_callback
        if callable(ucb):
            try:
                ucb(dict(entry))
            except Exception:
                pass
        from skydyve.voice_bridge import negotiate_delivery_format

        c_info: dict[str, Any] = {}
        provider = self._client_info_provider
        if callable(provider):
            try:
                raw_ci = provider()
                if isinstance(raw_ci, dict):
                    c_info = raw_ci
            except Exception:
                c_info = {}
        bridge_active = self._agent_bridge.status().get("active") if self._agent_bridge.is_enabled() else None
        supports_audio_hint = (
            bool(c_info.get("primarySupportsAudio"))
            if c_info.get("modelConnected")
            else None
        )
        entry["deliveryFormat"] = negotiate_delivery_format(
            bridge_active,
            supports_audio=supports_audio_hint,
            has_transcript=bool(transcript),
        )
        if self._mode in ("agent", "hybrid") and audio_path and self._agent_bridge.is_enabled():
            has_samp = bool(c_info.get("supportsSampling"))
            # Barge-in: a new utterance interrupts active speech and any in-flight agent turn.
            if self._speaking or self._stream_speak_queue or self._stream_speak_thread is not None:
                self.stop_speaking(restore_state=False)
            try:
                if self._agent_bridge.is_busy():
                    self._agent_bridge.cancel_active(reason="barge-in")
            except Exception:
                pass
            self._agent_bridge.submit(
                entry,
                wake_word=use_wake,
                require_wake_word=(not (from_ptt or follow_up)) and bool(use_wake),
                has_sampling_client=has_samp,
                on_dictate=lambda uid, txt: self.dictate(txt, utterance_id=uid, final=True),
                on_resolve=self._on_bridge_resolve,
                on_discard=self._discard_unmatched,
                on_reply_sentence=self._on_bridge_sentence,
                from_ptt=from_ptt,
                follow_up=follow_up,
            )
        return entry

    def _extend_follow_up_window(self) -> None:
        if self._follow_up_seconds > 0:
            self._follow_up_until = time.monotonic() + self._follow_up_seconds

    def _on_bridge_sentence(self, utterance_id: str, sentence: str) -> None:
        """Queue one streamed agent reply sentence for sequential local TTS + HUD display."""
        text = " ".join(str(sentence or "").split()).strip()
        if not text or "[[NO_WAKE]]" in text:
            return
        with self._lock:
            if utterance_id not in self._streamed_uids:
                self._streamed_uids.append(utterance_id)
            self._stream_speak_queue.append((utterance_id, text))
            thread = self._stream_speak_thread
            if thread is None or not thread.is_alive():
                thread = threading.Thread(
                    target=self._stream_speak_worker,
                    name="skydyve-voice-stream-speak",
                    daemon=True,
                )
                self._stream_speak_thread = thread
                thread.start()

    def _stream_speak_worker(self) -> None:
        """Speak queued streamed sentences in order until the queue drains."""
        while True:
            with self._lock:
                if not self._stream_speak_queue:
                    self._stream_speak_thread = None
                    return
                uid, sentence = self._stream_speak_queue.popleft()
                finalized = uid in self._finalized_stream_uids
            try:
                self.speak(
                    sentence,
                    wait=True,
                    model=self._primary_model_name() or None,
                    utterance_id=uid,
                    _from_stream=True,
                    _append=not finalized,
                    _touch_dialogue=not finalized,
                )
            except Exception:
                pass

    def _on_bridge_resolve(
        self,
        utterance_id: str,
        transcript: str,
        intent: str,
        reply: str,
        audio_base64: str,
    ) -> None:
        reply_clean = str(reply or "").strip()
        with self._lock:
            streamed = utterance_id in self._streamed_uids
            if streamed and utterance_id not in self._finalized_stream_uids:
                self._finalized_stream_uids.append(utterance_id)
        self._extend_follow_up_window()
        if not reply_clean and not audio_base64 and self._talk_back:
            short_intent = str(intent or "").strip()
            reply_clean = short_intent if (short_intent and len(short_intent) <= 80 and short_intent != transcript) else "Done."
        if audio_base64:
            self.resolve(
                utterance_id=utterance_id,
                transcript=transcript,
                intent=intent,
                reply=reply_clean or "[Audio reply]",
                speak=False,
            )
            self.speak(
                reply_clean or "[Audio reply]",
                audio_base64=audio_base64,
                wait=False,
                model=self._agent_bridge.status().get("active") or "",
                utterance_id=utterance_id,
            )
        else:
            self.resolve(
                utterance_id=utterance_id,
                transcript=transcript,
                intent=intent,
                reply=reply_clean or None,
                speak=bool(reply_clean and self._talk_back and not streamed),
            )

    def _discard_unmatched(self, utterance_id: str) -> None:
        """Cleanly drop an unmatched background utterance placeholder (no wake word)."""
        with self._lock:
            self._inbox = deque(
                (item for item in self._inbox if item.get("id") != utterance_id),
                maxlen=MAX_INBOX_ITEMS,
            )
            self._dialogue = deque(
                (d for d in self._dialogue if not (d.get("id") == utterance_id and d.get("live"))),
                maxlen=MAX_DIALOGUE_ITEMS,
            )
        self._emit_state()

    def listen(
        self,
        *,
        timeout: float = 8.0,
        max_duration: float | None = None,
        silence_seconds: float | None = None,
        energy_threshold: float | None = None,
        auto_dispatch: bool | None = None,
        wake_word: str | None = None,
        keep_audio: bool = True,
        include_audio: str | None = None,
        prefer_text: bool = False,
        _stop_event: threading.Event | None = None,
        _from_ptt: bool = False,
    ) -> dict[str, Any]:
        """Record one spoken utterance on demand, transcribe (or return audioPath), and hand off to agent."""
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
        use_threshold = float(energy_threshold if energy_threshold is not None else self._energy_threshold)
        stop_ev = _stop_event if _stop_event is not None else self._stop_event
        with self._lock:
            self._state = "listening" if (self._listening and not self._ptt_running) else "capturing"
            self._level = 0.0
        self._emit_state()
        rec_kwargs = dict(
            timeout=float(timeout),
            max_duration=float(max_duration if max_duration is not None else self._max_duration),
            silence_seconds=float(silence_seconds if silence_seconds is not None else self._silence_seconds),
            energy_threshold=use_threshold,
            stop_event=stop_ev,
            level_callback=self._on_level,
            protected_paths=self._protected_audio_paths(),
        )
        try:
            rec = self._recorder_fn(**rec_kwargs)
        except TypeError:
            rec_kwargs.pop("protected_paths", None)
            try:
                rec = self._recorder_fn(**rec_kwargs)
            except TypeError:
                rec_kwargs.pop("level_callback", None)
                rec = self._recorder_fn(**rec_kwargs)
        if not rec.get("ok"):
            with self._lock:
                self._last_error = rec.get("error", "Recording failed")
            self._restore_idle_state()
            self._emit_state()
            return {"ok": False, "backgroundSafe": True, "error": rec.get("error", "Recording failed")}

        acoustic = {
            "peakRms": rec.get("peakRms", 0.0),
            "noiseFloorRms": rec.get("noiseFloorRms", 0.0),
            "avgSpeechRms": rec.get("avgSpeechRms", 0.0),
            "clipped": bool(rec.get("clipped", False)),
            "suggestedThreshold": rec.get("suggestedThreshold", use_threshold),
        }
        if not rec.get("speechDetected"):
            self._restore_idle_state()
            self._emit_state()
            out_empty: dict[str, Any] = {
                "ok": True,
                "backgroundSafe": True,
                "speechDetected": False,
                "includeAudio": use_include,
                "acoustic": acoustic,
                "message": (
                    "Ambient noise exceeded threshold continuously; auto-raising VAD floor."
                    if rec.get("ambientTooHigh")
                    else "No speech detected before timeout."
                ),
            }
            if rec.get("ambientTooHigh"):
                out_empty["ambientTooHigh"] = True
            return out_empty

        with self._lock:
            self._state = "processing"
            self._level = 0.0
        self._emit_state()
        audio_path = rec.get("audioPath")
        if self._mode == "agent" and not prefer_text:
            # Default: audio-capable models hear raw audio directly;
            # AgentVoiceBridge runs fast local STT in the background for wake-word gating & text-only agents.
            stt = {
                "engine": "audio-only",
                "transcript": None,
                "audioPath": audio_path,
                "poweredBy": "model",
                "deferredToModel": True,
            }
        else:
            stt = self._local_transcribe_for_bridge(audio_path) if audio_path else {"engine": "audio-only", "transcript": None}
        transcript = stt.get("transcript")
        engine = str(stt.get("engine") or "audio-only")
        if transcript and not keep_audio and audio_path:
            try:
                Path(audio_path).unlink()
                audio_path = None
            except OSError:
                pass

        entry = self._enqueue_and_maybe_execute(
            transcript=transcript,
            audio_path=audio_path,
            engine=engine,
            duration_ms=int(rec.get("durationMs", 0)),
            auto_dispatch=auto_dispatch,
            wake_word=wake_word,
            acoustic=acoustic,
            include_audio=use_include,
            from_ptt=_from_ptt,
        )
        self._restore_idle_state()
        self._emit_state()
        out: dict[str, Any] = {
            "ok": True,
            "backgroundSafe": True,
            "speechDetected": True,
            **entry,
        }
        if stt.get("hint"):
            out["hint"] = stt["hint"]
        if stt.get("warning"):
            out["warning"] = stt["warning"]
        return out

    def calibrate(
        self,
        *,
        duration: float = 2.0,
        apply: bool = True,
        persist: bool = False,
        recorder_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Measure ambient room noise and optionally apply/persist the recommended VAD threshold."""
        fn = recorder_fn or self._calibrate_fn
        res = fn(duration=float(duration))
        if not res.get("ok"):
            return {"ok": False, "backgroundSafe": True, "error": res.get("error", "Calibration failed")}

        with self._lock:
            prev = self._energy_threshold
            if apply and res.get("recommendedThreshold") is not None:
                self._energy_threshold = float(res["recommendedThreshold"])
            current = self._energy_threshold

        persisted = False
        if persist and apply:
            settings = load_settings(self._settings_path)
            settings["voiceEnergyThreshold"] = current
            save_settings(settings, path=self._settings_path)
            persisted = True

        return {
            **res,
            "previousThreshold": prev,
            "energyThreshold": current,
            "applied": bool(apply),
            "persisted": persisted,
        }

    def configure(
        self,
        *,
        mode: str | None = None,
        energy_threshold: float | None = None,
        silence_seconds: float | None = None,
        max_duration: float | None = None,
        wake_word: Any = _UNSET,
        auto_dispatch: bool | None = None,
        stt_command: Any = _UNSET,
        stt_url: Any = _UNSET,
        include_audio: Any = None,
        reminder_enabled: bool | None = None,
        auto_start: bool | None = None,
        talk_back: bool | None = None,
        tts_command: Any = _UNSET,
        tts_voice: Any = _UNSET,
        tts_rate: Any = _UNSET,
        ai_provider: Any = _UNSET,
        ai_voice: Any = _UNSET,
        allow_offline_fallback: bool | None = None,
        agent_bridge: Any = _UNSET,
        agent_command: Any = _UNSET,
        agent_live: bool | None = None,
        acp_permission_policy: str | None = None,
        stt_model: Any = _UNSET,
        piper_model: Any = _UNSET,
        follow_up_seconds: float | None = None,
        persist: bool = False,
    ) -> dict[str, Any]:
        """Dynamically tune Voice Mode settings at runtime and optionally persist to settings.json."""
        updates: dict[str, Any] = {}
        with self._lock:
            if mode is not None:
                norm_mode = str(mode).strip().lower()
                if norm_mode not in VALID_VOICE_MODES:
                    raise ValueError(f"Invalid voice mode {mode!r}; expected one of {VALID_VOICE_MODES}.")
                self._mode = norm_mode
                updates["voiceMode"] = norm_mode
            if energy_threshold is not None:
                val = float(energy_threshold)
                if val <= 0:
                    raise ValueError("energyThreshold must be > 0.")
                self._energy_threshold = val
                updates["voiceEnergyThreshold"] = val
            if silence_seconds is not None:
                val = float(silence_seconds)
                if val < 0.2:
                    raise ValueError("silenceSeconds must be >= 0.2.")
                self._silence_seconds = val
                updates["voiceSilenceSeconds"] = val
            if max_duration is not None:
                val = float(max_duration)
                if val < 1.0:
                    raise ValueError("maxDuration must be >= 1.0.")
                self._max_duration = val
                updates["voiceMaxDurationSeconds"] = val
            if wake_word is not _UNSET:
                cleaned_ww = str(wake_word).strip() if wake_word is not None else ""
                self._wake_word = cleaned_ww or None
                updates["voiceWakeWord"] = self._wake_word
            if auto_dispatch is not None:
                self._auto_dispatch = bool(auto_dispatch)
                updates["voiceAutoDispatch"] = self._auto_dispatch
            if stt_command is not _UNSET:
                cleaned_cmd = str(stt_command).strip() if stt_command is not None else ""
                self._stt_command = cleaned_cmd or None
                updates["voiceSttCommand"] = self._stt_command
            if stt_url is not _UNSET:
                cleaned_url = str(stt_url).strip() if stt_url is not None else ""
                self._stt_url = cleaned_url or None
            if include_audio is not None:
                norm_inc = _normalize_include_audio(include_audio)
                self._include_audio = norm_inc
                updates["voiceIncludeAudio"] = norm_inc
            if reminder_enabled is not None:
                self._reminder_enabled = bool(reminder_enabled)
                updates["voiceReminderEnabled"] = self._reminder_enabled
            if auto_start is not None:
                self._auto_start = bool(auto_start)
                updates["voiceAutoStart"] = self._auto_start
            if talk_back is not None:
                self._talk_back = bool(talk_back)
                updates["voiceTalkBack"] = self._talk_back
            if tts_command is not _UNSET:
                cleaned_tts = str(tts_command).strip() if tts_command is not None else ""
                self._tts_command = cleaned_tts or None
                updates["voiceTtsCommand"] = self._tts_command
            if tts_voice is not _UNSET:
                cleaned_v = str(tts_voice).strip() if tts_voice is not None else ""
                self._tts_voice = cleaned_v or DEFAULT_TTS_VOICE
                updates["voiceTtsVoice"] = self._tts_voice
            if tts_rate is not _UNSET:
                cleaned_r = str(tts_rate).strip() if tts_rate is not None else ""
                self._tts_rate = cleaned_r or DEFAULT_TTS_RATE
                updates["voiceTtsRate"] = self._tts_rate
            if ai_provider is not _UNSET:
                cleaned_p = str(ai_provider or "auto").strip().lower()
                if cleaned_p not in ("auto", "gemini", "openai", "elevenlabs", "custom"):
                    raise ValueError(f"Invalid aiProvider {ai_provider!r}.")
                self._ai_provider = cleaned_p
                updates["voiceAiProvider"] = self._ai_provider
            if ai_voice is not _UNSET:
                self._ai_voice = str(ai_voice or "").strip()
                updates["voiceAiVoice"] = self._ai_voice
            if allow_offline_fallback is not None:
                self._allow_offline_fallback = bool(allow_offline_fallback)
                updates["voiceAllowOfflineFallback"] = self._allow_offline_fallback
            if agent_bridge is not _UNSET:
                cleaned_ab = str(agent_bridge or "auto").strip().lower()
                if cleaned_ab not in VALID_AGENT_BRIDGE_MODES:
                    raise ValueError(f"Invalid agentBridge {agent_bridge!r}; expected one of {VALID_AGENT_BRIDGE_MODES}.")
                self._agent_bridge_mode = cleaned_ab
                self._agent_bridge.configure(mode=cleaned_ab)
                updates["voiceAgentBridge"] = cleaned_ab
            if agent_command is not _UNSET:
                cleaned_ac = str(agent_command).strip() if agent_command is not None else ""
                self._agent_command = cleaned_ac or None
                self._agent_bridge.configure(agent_command=self._agent_command)
                updates["voiceAgentCommand"] = self._agent_command
            if agent_live is not None:
                self._agent_live = bool(agent_live)
                self._agent_bridge.configure(enable_live=self._agent_live)
                updates["voiceAgentLive"] = self._agent_live
            if acp_permission_policy is not None:
                cleaned_pol = "allow" if str(acp_permission_policy).strip().lower() == "allow" else "deny"
                self._acp_permission_policy = cleaned_pol
                self._agent_bridge.configure(permission_policy=cleaned_pol)
                updates["voiceAcpPermissionPolicy"] = cleaned_pol
            if stt_model is not _UNSET:
                cleaned_sm = str(stt_model or "base.en").strip() or "base.en"
                self._stt_model = cleaned_sm
                self._stt_worker.set_model(cleaned_sm)
                updates["voiceSttModel"] = self._stt_model
            if piper_model is not _UNSET:
                cleaned_pm = str(piper_model).strip() if piper_model is not None else ""
                self._piper_model = cleaned_pm or None
                updates["voicePiperModel"] = self._piper_model
            if follow_up_seconds is not None:
                val_fu = float(follow_up_seconds)
                if val_fu < 0:
                    raise ValueError("followUpSeconds must be >= 0.")
                self._follow_up_seconds = val_fu
                updates["voiceFollowUpSeconds"] = self._follow_up_seconds

        persisted = False
        if persist and updates:
            settings = load_settings(self._settings_path)
            settings.update(updates)
            save_settings(settings, path=self._settings_path)
            persisted = True
        if auto_start is not None:
            if self._auto_start:
                self.start()
            else:
                self.stop()

        return {**self.status(), "persisted": persisted}

    def connect(
        self,
        *,
        agent_bridge: Any = _UNSET,
        agent_command: Any = _UNSET,
        ai_provider: Any = _UNSET,
        ai_voice: Any = _UNSET,
        api_key: str | None = None,
        voice_api_url: str | None = None,
        allow_offline_fallback: bool | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Plug in agent voice input/output credentials securely (0600 storage, never echoed)."""
        sec_updates: dict[str, str | None] = {}
        prov_norm = (
            str(ai_provider).strip().lower()
            if (ai_provider is not _UNSET and ai_provider is not None)
            else self._ai_provider
        )
        if api_key is not None and str(api_key).strip():
            key_val = str(api_key).strip()
            if prov_norm == "gemini":
                sec_updates["geminiApiKey"] = key_val
            elif prov_norm == "openai":
                sec_updates["openaiApiKey"] = key_val
            elif prov_norm == "elevenlabs":
                sec_updates["elevenlabsApiKey"] = key_val
            elif prov_norm == "custom":
                sec_updates["voiceApiKey"] = key_val
            else:
                # Infer provider from common key prefixes when ai_provider is 'auto'
                if key_val.startswith("AIza"):
                    sec_updates["geminiApiKey"] = key_val
                    prov_norm = "gemini"
                    ai_provider = "gemini"
                elif key_val.startswith("sk-"):
                    sec_updates["openaiApiKey"] = key_val
                    prov_norm = "openai"
                    ai_provider = "openai"
                else:
                    sec_updates["voiceApiKey"] = key_val
        if voice_api_url is not None and str(voice_api_url).strip():
            sec_updates["voiceApiUrl"] = str(voice_api_url).strip()
        if agent_command is not _UNSET and agent_command is not None:
            sec_updates["agentCommand"] = str(agent_command).strip() or None
        if sec_updates and persist:
            save_voice_secrets(sec_updates, path=self._secrets_path)
        return self.configure(
            agent_bridge=agent_bridge,
            agent_command=agent_command,
            ai_provider=ai_provider,
            ai_voice=ai_voice,
            allow_offline_fallback=allow_offline_fallback,
            persist=persist,
        )

    def dictate(
        self,
        text: str,
        *,
        utterance_id: str | None = None,
        final: bool = True,
    ) -> dict[str, Any]:
        """Publish live or final user dictation text to the HUD dialogue bay."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned:
            return {"ok": False, "backgroundSafe": True, "error": "Provide non-empty `text` for voice dictate."}
        record = self._upsert_dialogue(
            "user",
            cleaned,
            entry_id=utterance_id,
            live=not bool(final),
            speaking=False,
        )
        self._emit_state()
        return {"ok": True, "backgroundSafe": True, "entry": record}

    def _set_speak_proc(self, proc: subprocess.Popen[Any] | None) -> None:
        with self._lock:
            self._speak_proc = proc

    def _mark_dialogue_not_speaking(self, entry_id: str | None = None) -> None:
        with self._lock:
            for item in self._dialogue:
                if item.get("role") == "skydyve" and (entry_id is None or item.get("id") == entry_id):
                    item["speaking"] = False

    def speak(
        self,
        text: str = "",
        *,
        audio_path: str | None = None,
        audio_base64: str | None = None,
        voice: str | None = None,
        rate: str | None = None,
        wait: bool = False,
        model: str | None = None,
        utterance_id: str | None = None,
        _from_stream: bool = False,
        _append: bool = False,
        _touch_dialogue: bool = True,
    ) -> dict[str, Any]:
        """Speak a model-powered reply aloud and display it in the HUD dialogue bay."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned and not audio_path and not audio_base64:
            return {"ok": False, "backgroundSafe": True, "error": "Provide `text`, `audioPath`, or `audioBase64` to speak."}

        # Interrupt any active talk-back cleanly before starting a new (non-streamed) turn.
        if not _from_stream:
            self._agent_bridge.stop()
            self.stop_speaking(restore_state=False)

        display_text = cleaned or "[Audio reply]"
        if _from_stream and _append and utterance_id:
            with self._lock:
                for item in reversed(self._dialogue):
                    if item.get("id") == utterance_id and item.get("role") == "skydyve":
                        base = str(item.get("text") or "").strip()
                        if base and cleaned and cleaned in base:
                            display_text = base
                        elif base and base != "[Audio reply]" and cleaned:
                            display_text = f"{base} {cleaned}".strip()
                        break
        use_model = str(model or self._primary_model_name() or "")
        if _touch_dialogue:
            entry = self._upsert_dialogue(
                "skydyve",
                display_text,
                entry_id=utterance_id,
                model=use_model,
                live=False,
                speaking=True,
            )
        else:
            entry = None
            with self._lock:
                for item in reversed(self._dialogue):
                    if item.get("id") == utterance_id and item.get("role") == "skydyve":
                        item["speaking"] = True
                        entry = dict(item)
                        break
            if entry is None:
                entry = self._upsert_dialogue(
                    "skydyve",
                    display_text,
                    entry_id=utterance_id,
                    model=use_model,
                    live=False,
                    speaking=True,
                )
        use_voice = str(voice or self._tts_voice or DEFAULT_TTS_VOICE)
        use_rate = str(rate or self._tts_rate or DEFAULT_TTS_RATE)
        stop_ev = threading.Event()
        with self._lock:
            self._speak_stop_event = stop_ev
            self._speaking = True
            self._state = "speaking"
            self._level = 0.0
        self._emit_state()

        def _do_speak() -> dict[str, Any]:
            result: dict[str, Any]
            try:
                kwargs: dict[str, Any] = {
                    "audio_path": audio_path,
                    "audio_base64": audio_base64,
                    "ai_provider": self._ai_provider,
                    "ai_voice": voice or self._ai_voice,
                    "allow_offline_fallback": self._allow_offline_fallback,
                    "secrets_path": self._secrets_path,
                    "tts_command": self._tts_command,
                    "tts_voice": use_voice,
                    "tts_rate": use_rate,
                    "piper_model": self._piper_model,
                    "which": self._which,
                    "stop_event": stop_ev,
                    "process_cb": self._set_speak_proc,
                }
                try:
                    result = self._speak_fn(cleaned, **kwargs)
                except TypeError:
                    result = self._speak_fn(cleaned)
                if isinstance(result, dict):
                    if result.get("engine"):
                        with self._lock:
                            self._last_tts_engine = str(result["engine"])
                    if result.get("outputMode"):
                        with self._lock:
                            self._last_output_mode = str(result["outputMode"])
                    elif result.get("engine") in ("espeak", "espeak-ng", "spd-say", "festival", "flite", "piper"):
                        with self._lock:
                            self._last_output_mode = "offline-fallback"
                    if not result.get("ok") and result.get("error"):
                        with self._lock:
                            self._last_error = str(result["error"])
            except Exception as exc:
                result = {"ok": False, "engine": None, "text": cleaned, "played": False, "error": str(exc)}
                with self._lock:
                    self._last_error = str(exc)
            finally:
                self._mark_dialogue_not_speaking(entry["id"])
                with self._lock:
                    if self._speak_stop_event is stop_ev:
                        self._speaking = False
                        self._speak_proc = None
                        self._speak_thread = None
                        self._speak_cooldown_until = time.monotonic() + 0.45
                self._restore_idle_state()
                self._emit_state()
            return result

        if wait:
            res = _do_speak()
            return {"backgroundSafe": True, "speaking": False, "entry": entry, **res}

        t = threading.Thread(target=_do_speak, name="skydyve-voice-speak", daemon=True)
        with self._lock:
            self._speak_thread = t
        t.start()
        return {
            "ok": True,
            "backgroundSafe": True,
            "speaking": True,
            "queued": True,
            "text": display_text,
            "model": use_model,
            "entry": entry,
        }

    def stop_speaking(self, *, restore_state: bool = True, cancel_agent: bool = False) -> dict[str, Any]:
        """Stop any currently playing talk-back speech immediately and clear streamed sentences."""
        with self._lock:
            ev = self._speak_stop_event
            ev.set()
            proc = self._speak_proc
            thread = self._speak_thread
            was_speaking = self._speaking
            self._speak_proc = None
            if self._stream_speak_queue:
                self._stream_speak_queue.clear()
                was_speaking = True
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._mark_dialogue_not_speaking()
        with self._lock:
            self._speaking = False
            self._speak_thread = None
        if cancel_agent:
            try:
                self._agent_bridge.cancel_active(reason="barge-in")
            except Exception:
                pass
        if restore_state:
            self._restore_idle_state()
            self._emit_state()
        return {"ok": True, "backgroundSafe": True, "stopped": was_speaking, "speaking": False}

    def resolve(
        self,
        *,
        utterance_id: str | None = None,
        transcript: str | None = None,
        intent: str | None = None,
        reply: str | None = None,
        speak: bool | None = None,
        tool: str | None = None,
        args: dict[str, Any] | None = None,
        execute: bool = False,
        keep_audio: bool = True,
    ) -> dict[str, Any]:
        """Record the agent's transcription/intent/reply for a captured utterance and optionally execute/speak."""
        with self._lock:
            entry: dict[str, Any] | None = None
            if utterance_id:
                for item in self._inbox:
                    if item.get("id") == utterance_id:
                        entry = item
                        break
                if entry is None and isinstance(self._last_heard, dict) and self._last_heard.get("id") == utterance_id:
                    entry = self._last_heard
            if entry is None:
                entry = {
                    "id": utterance_id or f"v-{uuid.uuid4().hex[:8]}",
                    "ts": _utc_now(),
                    "engine": "agent",
                    "transcript": None,
                    "audioPath": None,
                    "durationMs": 0,
                }
            if transcript is not None:
                entry["transcript"] = str(transcript).strip()
            if intent is not None:
                entry["intent"] = str(intent).strip()
            if reply is not None:
                entry["reply"] = str(reply).strip()
            entry["resolvedBy"] = "agent"
            entry["resolvedAt"] = _utc_now()

            if not keep_audio and entry.get("audioPath"):
                p = Path(str(entry["audioPath"]))
                try:
                    if p.exists():
                        p.unlink()
                    entry["audioDeleted"] = True
                    entry["audioPath"] = None
                except OSError:
                    entry["audioDeleted"] = False

            self._last_heard = entry

        with self._lock:
            if entry.get("id") in self._streamed_uids and entry.get("id") not in self._finalized_stream_uids:
                self._finalized_stream_uids.append(str(entry.get("id")))
        if reply is not None and str(reply).strip():
            self._extend_follow_up_window()

        if transcript is not None and str(transcript).strip():
            self._upsert_dialogue("user", str(transcript).strip(), entry_id=entry["id"], live=False)

        reply_clean = str(reply).strip() if reply is not None else ""
        spoke_info: dict[str, Any] | None = None
        if reply_clean:
            use_model = self._primary_model_name()
            should_speak = (
                bool(speak)
                if speak is not None
                else bool(self._talk_back and self._auto_start and self._state != "muted")
            )
            if should_speak:
                spoke_info = self.speak(reply_clean, wait=False, model=use_model, utterance_id=entry["id"])
            else:
                self._upsert_dialogue("skydyve", reply_clean, entry_id=entry["id"], model=use_model, live=False, speaking=False)

        if self._memory is not None:
            try:
                self._memory.record(
                    "voice.resolve",
                    {
                        "id": entry.get("id"),
                        "transcript": entry.get("transcript"),
                        "intent": intent,
                        "reply": reply,
                        "tool": tool,
                    },
                    {"ok": True, "resolvedBy": "agent"},
                    duration_ms=0.0,
                )
            except Exception:
                pass

        if execute and self._dispatcher is not None:
            if tool:
                try:
                    entry["execution"] = self._dispatcher(str(tool), dict(args or {}))
                    entry["executed"] = True
                except Exception as exc:
                    entry["executed"] = False
                    entry["error"] = str(exc)
            elif entry.get("transcript"):
                parsed = parse_voice_command(str(entry["transcript"]), wake_word=None)
                entry["parsed"] = parsed
                if parsed.get("kind") == "tool":
                    try:
                        entry["execution"] = self._dispatcher(parsed["tool"], parsed.get("args") or {})
                        entry["executed"] = True
                    except Exception as exc:
                        entry["executed"] = False
                        entry["error"] = str(exc)

        self._emit_state()
        out = {"ok": True, "backgroundSafe": True, **entry}
        if spoke_info is not None:
            out["spoken"] = True
            out["speaking"] = bool(spoke_info.get("speaking", False))
        return out

    def _listen_loop(self) -> None:
        while not self._stop_event.is_set():
            # Echo guard: never listen to Skydyve's own talk-back speech.
            if self._speaking or time.monotonic() < self._speak_cooldown_until:
                self._stop_event.wait(0.12)
                continue
            try:
                res = self.listen(timeout=4.0, keep_audio=True)
                if self._speaking or time.monotonic() < self._speak_cooldown_until:
                    continue
                if res.get("ambientTooHigh"):
                    suggested = float((res.get("acoustic") or {}).get("suggestedThreshold") or (self._energy_threshold * 1.5))
                    with self._lock:
                        self._energy_threshold = round(min(2500.0, max(self._energy_threshold * 1.35, suggested)), 1)
                    self._emit_state()
                    time.sleep(0.2)
                    continue
                if not res.get("ok"):
                    err = str(res.get("error") or "Recording failed")
                    with self._lock:
                        self._last_error = err
                        if not self._stop_event.is_set():
                            self._state = "error"
                    self._emit_state()
                    time.sleep(0.8)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                    if not self._stop_event.is_set():
                        self._state = "error"
                self._emit_state()
                time.sleep(0.8)
        with self._lock:
            self._listening = False
            self._state = "ready" if self._auto_start else "muted"
            self._level = 0.0
        self._emit_state()

    def start(
        self,
        *,
        wake_word: str | None = None,
        auto_dispatch: bool | None = None,
        energy_threshold: float | None = None,
        silence_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Start continuous background listening for simultaneous voice control."""
        rec = detect_audio_recorder(which=self._which)
        if not rec:
            with self._lock:
                self._last_error = "No microphone recorder found (tried pw-record, arecord, ffmpeg)."
                self._state = "unavailable"
            self._emit_state()
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
                "state": "unavailable",
            }
        with self._lock:
            if wake_word is not None:
                self._wake_word = wake_word.strip() or None
            if auto_dispatch is not None:
                self._auto_dispatch = bool(auto_dispatch)
            if energy_threshold is not None:
                self._energy_threshold = float(energy_threshold)
            if silence_seconds is not None:
                self._silence_seconds = float(silence_seconds)
            if self._listening and self._thread and self._thread.is_alive():
                return {**self.status(), "alreadyListening": True}
            self._stop_event.clear()
            self._last_error = None
            self._listening = True
            self._state = "listening"
            self._level = 0.0
            self._thread = threading.Thread(target=self._listen_loop, name="skydyve-voice", daemon=True)
            self._thread.start()
        self._emit_state()
        return {**self.status(), "started": True}

    def stop(self) -> dict[str, Any]:
        """Stop continuous listening, talk-back speech, and any in-flight push-to-talk capture."""
        shutdown = getattr(self._agent_bridge, "shutdown", None)
        if callable(shutdown):
            shutdown()
        else:
            self._agent_bridge.stop()
        self.stop_speaking(restore_state=False)
        self._stop_event.set()
        self._ptt_stop_event.set()
        self._stt_worker.close()
        with self._lock:
            thread = self._thread
            ptt_thread = self._ptt_thread
            was_listening = self._listening
            self._listening = False
            self._thread = None
            self._ptt_running = False
            self._ptt_thread = None
            self._inbox_cond.notify_all()
        for t in (thread, ptt_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
        self._restore_idle_state()
        self._emit_state()
        return {
            "ok": True,
            "backgroundSafe": True,
            "stopped": was_listening,
            "listening": False,
            "state": self.status().get("state"),
        }

    def _persist_auto_start(self, enabled: bool) -> bool:
        settings = load_settings(self._settings_path)
        settings["voiceAutoStart"] = bool(enabled)
        save_settings(settings, path=self._settings_path)
        return True

    def mute(self, *, persist: bool = True) -> dict[str, Any]:
        """Stop listening and optionally persist mute (voiceAutoStart=false)."""
        self.stop()
        with self._lock:
            self._auto_start = False
            self._state = "muted"
            self._level = 0.0
        if persist:
            self._persist_auto_start(False)
        self._emit_state()
        return {**self.status(), "muted": True, "persisted": bool(persist)}

    def unmute(self, *, persist: bool = True) -> dict[str, Any]:
        """Clear persisted mute and start continuous listening."""
        with self._lock:
            self._auto_start = True
        if persist:
            self._persist_auto_start(True)
        res = self.start()
        return {**self.status(), **res, "muted": False, "persisted": bool(persist)}

    def push_to_talk(self, *, timeout: float = 8.0) -> dict[str, Any]:
        """Capture one utterance in the background without enabling continuous listening."""
        rec = detect_audio_recorder(which=self._which)
        if not rec:
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
        with self._lock:
            if self._listening:
                return {**self.status(), "alreadyListening": True}
            if self._ptt_running and self._ptt_thread and self._ptt_thread.is_alive():
                return {**self.status(), "alreadyListening": True}
        # Push-to-talk is an explicit barge-in: stop talk-back and cancel any in-flight live turn.
        self.stop_speaking(restore_state=False, cancel_agent=True)
        with self._lock:
            self._ptt_stop_event = threading.Event()
            self._ptt_running = True
            self._state = "capturing"
            self._level = 0.0
            ev = self._ptt_stop_event
            thread = threading.Thread(
                target=self._ptt_worker,
                args=(float(timeout), ev),
                name="skydyve-voice-ptt",
                daemon=True,
            )
            self._ptt_thread = thread
            thread.start()
        self._emit_state()
        return {**self.status(), "started": True, "backgroundSafe": True}

    def _ptt_worker(self, timeout: float, ev: threading.Event) -> None:
        try:
            self.listen(timeout=timeout, _stop_event=ev, _from_ptt=True)
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                self._ptt_running = False
                self._ptt_thread = None
            self._restore_idle_state()
            self._emit_state()

    def wait(
        self,
        *,
        timeout: float = 30.0,
        clear: bool = True,
        include_audio: str | None = None,
        prefer_text: bool = False,
    ) -> dict[str, Any]:
        """Block until a pending voice utterance arrives (or timeout), handing it to the model."""
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
        deadline = time.monotonic() + max(0.05, float(timeout))
        matched_item: dict[str, Any] | None = None
        remaining = 0
        timed_out = False
        with self._inbox_cond:
            while True:
                self._prune_stale_inbox_locked()
                if self._inbox:
                    matched_item = dict(self._inbox.popleft() if clear else self._inbox[-1])
                    remaining = len(self._inbox)
                    break
                left = deadline - time.monotonic()
                if left <= 0 or (self._stop_event.is_set() and not self._listening and not self._ptt_running):
                    timed_out = left <= 0
                    remaining = len(self._inbox)
                    break
                self._inbox_cond.wait(timeout=min(left, 1.0))
        if matched_item is not None:
            self._ensure_transcript_for_item(matched_item, prefer_text=bool(prefer_text or use_include == "never"))
            return {
                "ok": True,
                "backgroundSafe": True,
                "received": True,
                "timedOut": False,
                "includeAudio": use_include,
                "remaining": remaining,
                **matched_item,
            }
        return {
            "ok": True,
            "backgroundSafe": True,
            "received": False,
            "timedOut": timed_out,
            "includeAudio": use_include,
            "remaining": remaining,
        }

    def get_audio(
        self,
        *,
        utterance_id: str | None = None,
        include_audio: str | None = "always",
        prefer_text: bool = False,
    ) -> dict[str, Any]:
        """Retrieve a specific (or latest) utterance along with its WAV audio path for model transcription."""
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else "always"
        with self._lock:
            entry: dict[str, Any] | None = None
            if utterance_id:
                for item in reversed(self._inbox):
                    if item.get("id") == utterance_id:
                        entry = dict(item)
                        break
                if entry is None and isinstance(self._last_heard, dict) and self._last_heard.get("id") == utterance_id:
                    entry = dict(self._last_heard)
            elif self._inbox:
                entry = dict(self._inbox[-1])
            elif isinstance(self._last_heard, dict):
                entry = dict(self._last_heard)
        if entry is None:
            return {"ok": False, "backgroundSafe": True, "error": "No matching voice utterance found."}
        self._ensure_transcript_for_item(entry, prefer_text=bool(prefer_text or use_include == "never"))
        apath = entry.get("audioPath")
        exists = bool(apath and Path(str(apath)).is_file())
        return {
            "ok": exists or bool(entry.get("transcript")),
            "backgroundSafe": True,
            "includeAudio": use_include,
            "audioExists": exists,
            **entry,
            **({"error": f"Audio file no longer exists on disk: {apath}"} if (not exists and not entry.get("transcript")) else {}),
        }

    def poll(
        self,
        *,
        limit: int = 20,
        clear: bool = True,
        include_audio: str | None = None,
        prefer_text: bool = False,
    ) -> dict[str, Any]:
        """Read queued voice utterances/commands for the AI agent."""
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
        n = max(1, min(MAX_INBOX_ITEMS, int(limit)))
        with self._lock:
            self._prune_stale_inbox_locked()
            items = [dict(x) for x in list(self._inbox)[-n:]]
            if clear:
                if n >= len(self._inbox):
                    self._inbox.clear()
                else:
                    for _ in range(n):
                        self._inbox.pop()
            remaining = len(self._inbox)
        for item in items:
            self._ensure_transcript_for_item(item, prefer_text=bool(prefer_text or use_include == "never"))
        return {
            "ok": True,
            "backgroundSafe": True,
            "includeAudio": use_include,
            "items": items,
            "count": len(items),
            "remaining": remaining,
        }

    def command(self, text: str, *, execute: bool = True, wake_word: str | None = None) -> dict[str, Any]:
        """Route a transcribed or agent-supplied voice command through Skydyve's parser."""
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("Provide non-empty `text` for voice command.")
        entry = self._enqueue_and_maybe_execute(
            transcript=cleaned,
            audio_path=None,
            engine="text",
            duration_ms=0,
            auto_dispatch=execute,
            wake_word="" if wake_word is None else wake_word,
        )
        return {"ok": True, "backgroundSafe": True, **entry}
