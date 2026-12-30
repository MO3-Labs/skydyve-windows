"""Windows Known Folders, Named Pipe paths, frozen-resource resolution, and settings."""

from __future__ import annotations

import getpass
import json
import logging
import os
import re
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from skydyve.win32 import IS_WINDOWS, is_wine, wine_version

PROCESS_NAME: str = "Skydyve"
APP_USER_MODEL_ID: str = "MO3Labs.Skydyve"


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller-compiled .exe."""
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """Return base directory for bundled resources (PyInstaller _MEIPASS or repo root)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(str(meipass))
    return Path(__file__).resolve().parent.parent


def resource_path(relative: str) -> Path:
    """Resolve a bundled resource path cleanly in both dev and frozen .exe modes."""
    cand = resource_root() / relative
    if cand.exists():
        return cand
    pkg_cand = Path(__file__).resolve().parent / relative
    if pkg_cand.exists():
        return pkg_cand
    return cand


def set_process_name(name: str = PROCESS_NAME, *, with_glib: bool = False) -> bool:
    """Set Windows console title and AppUserModelID for clean taskbar/toast identity."""
    del with_glib
    if not IS_WINDOWS:
        return False
    ok = False
    try:
        from skydyve.win32.kernel32 import kernel32

        if kernel32 is not None:
            ok = bool(kernel32.SetConsoleTitleW(name))
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        if hasattr(shell32, "SetCurrentProcessExplicitAppUserModelID"):
            shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
            shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
            shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass
    return ok


def _sanitized_user() -> str:
    raw = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not raw:
        try:
            raw = getpass.getuser()
        except Exception:
            raw = "user"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_")
    return cleaned[:40] or "user"


def _win_config_dir() -> Path:
    override = os.environ.get("SKYDYVE_CONFIG_DIR", "").strip()
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / "Skydyve"
    return Path.home() / "AppData" / "Roaming" / "Skydyve"


def _win_data_dir() -> Path:
    override = os.environ.get("SKYDYVE_DATA_DIR", "").strip()
    if override:
        return Path(override)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Skydyve"
    return Path.home() / "AppData" / "Local" / "Skydyve"


def _win_runtime_dir() -> Path:
    override = os.environ.get("SKYDYVE_RUNTIME_DIR", "").strip()
    if override:
        return Path(override)
    return _win_data_dir() / "run"


_PIPE_PREFIX = "\\\\.\\pipe\\"


def _normalize_pipe_name(raw: str) -> str:
    val = raw.strip()
    if val.lower().startswith(_PIPE_PREFIX):
        return val
    return _PIPE_PREFIX + val.lstrip("\\")


def _pipe_name() -> str:
    override = os.environ.get("SKYDYVE_PIPE_NAME", "").strip()
    if override:
        return _normalize_pipe_name(override)
    return f"{_PIPE_PREFIX}skydyve-{_sanitized_user()}"


def _mutex_name() -> str:
    override = os.environ.get("SKYDYVE_MUTEX_NAME", "").strip()
    if override:
        return override
    return f"Local\\SkydyveDaemon-{_sanitized_user()}"


CONFIG_DIR: Path = _win_config_dir()
DATA_DIR: Path = _win_data_dir()
RUNTIME_DIR: Path = _win_runtime_dir()

PIPE_NAME: str = _pipe_name()
MUTEX_NAME: str = _mutex_name()

SETTINGS_PATH: Path = CONFIG_DIR / "settings.json"
VOICE_SECRETS_PATH: Path = CONFIG_DIR / "voice-secrets.json"
RESTORE_TOKEN_PATH: Path = DATA_DIR / "restore-token"
LOG_PATH: Path = DATA_DIR / "daemon.log"
HISTORY_PATH: Path = DATA_DIR / "history.jsonl"
SESSION_PATH: Path = DATA_DIR / "session.json"
WINDOW_REGISTRY_PATH: Path = DATA_DIR / "window-registry.json"
VOICE_CONVERSATION_PATH: Path = DATA_DIR / "voice-conversation-id"
BROWSER_PROFILE_DIR: Path = DATA_DIR / "browser-profile"

SOCKET_PATH: Path = RUNTIME_DIR / "skydyve.pipe"  # Compatibility reference path
PID_PATH: Path = RUNTIME_DIR / "daemon.pid"
SCREENSHOTS_DIR: Path = RUNTIME_DIR / "screenshots"
VOICE_DIR: Path = RUNTIME_DIR / "voice"

DEFAULT_A11Y_ENV: dict[str, str] = {}

DEFAULT_SETTINGS: dict[str, Any] = {
    "autoEnableA11y": True,
    "autoRestartRemoteAccess": True,
    "remoteAccessOnDemand": True,
    "remoteAccessIdleTimeoutSeconds": 0.0,
    "autoRestartWorkspace": True,
    "defaultOcrMode": "auto",
    "snapshotDepth": 10,
    "snapshotMaxItems": 100,
    "ocrMinConfidence": 45,
    "userPriority": True,
    "userIdleThresholdMs": 2000,
    "yieldWaitSeconds": 0.8,
    "settingsVersion": 2,
    "voiceReminderEnabled": True,
    "voiceAutoStart": True,
    "voiceOverlayEnabled": True,
    "voiceGreetingEnabled": True,
    "voiceMode": "agent",
    "voiceIncludeAudio": "auto",
    "voiceWakeWord": "skydyve",
    "voiceEnergyThreshold": 450,
    "voiceSilenceSeconds": 1.2,
    "voiceMaxDurationSeconds": 15.0,
    "voiceAutoDispatch": False,
    "voiceSttCommand": None,
    "voiceTalkBack": True,
    "voiceTtsCommand": None,
    "voiceTtsVoice": "en-US-GuyNeural",
    "voiceTtsRate": "+0%",
    "voiceAiProvider": "auto",
    "voiceAiVoice": "",
    "voiceAllowOfflineFallback": True,
    "voiceAgentBridge": "auto",
    "voiceAgentCommand": None,
    "voiceAgentLive": True,
    "voiceAcpPermissionPolicy": "deny",
    "voiceSttModel": "base.en",
    "voicePiperModel": None,
    "voiceFollowUpSeconds": 12.0,
    "typeCharDelayMs": 20,
    "hudOpacity": 0.50,
    "hudX": None,
    "hudY": None,
    "zOrderPolicy": "background",
    "backgroundPlacement": "below",
    "focusLeaseIdleMs": 1500,
    "focusLeaseMaxMs": 3000,
    "resumeForegroundAfterIdle": True,
    "resumeForegroundIdleMs": 10000,
    "resumeForegroundMaxWaitMs": 15000,
    "keepBelowWatch": True,
    "zOrderSettleMs": 200,
    "contextMaxEvents": 1000,
    "contextReconcileMs": 1000,
    "contextProcsIntervalMs": 500,
}


def get_pipe_name() -> str:
    """Resolve current Named Pipe endpoint (honors runtime SKYDYVE_PIPE_NAME override)."""
    override = os.environ.get("SKYDYVE_PIPE_NAME", "").strip()
    if override:
        return _normalize_pipe_name(override)
    return PIPE_NAME


def configure_logging(log_path: Path | None = None, *, level: int = logging.INFO) -> logging.Logger:
    """Configure rotating file logger identifying Skydyve daemon activity."""
    target = Path(log_path) if log_path is not None else LOG_PATH
    logger = logging.getLogger("skydyve")
    logger.setLevel(level)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(target.resolve())
        for existing in logger.handlers:
            if isinstance(existing, RotatingFileHandler) and getattr(existing, "baseFilename", None) == resolved:
                return logger
        handler = RotatingFileHandler(target, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s [Skydyve pid=%(process)d] %(levelname)s %(name)s: %(message)s")
        )
        logger.addHandler(handler)
        logger.propagate = False
    except OSError:
        pass
    return logger


def ensure_dirs() -> None:
    """Create Skydyve Windows AppData/LocalAppData directories."""
    for d in (CONFIG_DIR, DATA_DIR, RUNTIME_DIR, SCREENSHOTS_DIR, VOICE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def detect_session_type() -> str:
    """Return active desktop session identifier ('win32' on Windows)."""
    override = os.environ.get("SKYDYVE_BACKEND", "").strip().lower()
    if override in ("win32", "windows"):
        return "win32"
    return "win32" if IS_WINDOWS else "unknown"


def runtime_environment_info() -> dict[str, Any]:
    """Return diagnostic Windows/Wine/frozen runtime metadata."""
    return {
        "platform": sys.platform,
        "sessionType": detect_session_type(),
        "frozen": is_frozen(),
        "wine": is_wine(),
        "wineVersion": wine_version(),
        "pipeName": get_pipe_name(),
    }


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Atomically write text with retry on transient Windows sharing/AV locks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(6):
            try:
                os.replace(tmp_name, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """Load persisted settings merged with defaults."""
    target = path or SETTINGS_PATH
    data = dict(DEFAULT_SETTINGS)
    try:
        if target.exists():
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                if "settingsVersion" not in loaded:
                    if loaded.get("voiceWakeWord") is None:
                        loaded["voiceWakeWord"] = "skydyve"
                    loaded["settingsVersion"] = 2
                data.update(loaded)
    except (OSError, json.JSONDecodeError):
        pass
    return data


def save_settings(settings: dict[str, Any], path: Path | None = None) -> None:
    """Atomically write settings JSON."""
    target = path or SETTINGS_PATH
    payload = dict(settings)
    payload["settingsVersion"] = 2
    _atomic_write_text(target, json.dumps(payload, indent=2) + "\n", mode=0o600)


def load_restore_token(path: Path | None = None) -> str | None:
    target = path or RESTORE_TOKEN_PATH
    try:
        if target.exists():
            token = target.read_text(encoding="utf-8").strip()
            return token or None
    except OSError:
        pass
    return None


def save_restore_token(token: str, path: Path | None = None) -> None:
    target = path or RESTORE_TOKEN_PATH
    _atomic_write_text(target, token.strip() + "\n", mode=0o600)


def clear_restore_token(path: Path | None = None) -> None:
    target = path or RESTORE_TOKEN_PATH
    try:
        target.unlink()
    except OSError:
        pass
