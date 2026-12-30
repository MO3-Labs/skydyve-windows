"""Windows installer, doctor diagnostics, MCP client wiring, Registry autostart, and .ico generator."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import struct
import sys
from pathlib import Path
from typing import Any

from skydyve import __version__
from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.tree import get_a11y_status
from skydyve.browser_cdp import find_browser_binary
from skydyve.config import (
    CONFIG_DIR,
    DATA_DIR,
    RUNTIME_DIR,
    ensure_dirs,
    is_frozen,
    load_settings,
    resource_path,
    runtime_environment_info,
)
from skydyve.protocol import is_daemon_running, stop_daemon
from skydyve.voice import detect_audio_player, detect_audio_recorder, detect_tts_backends
from skydyve.win32 import IS_WINDOWS, is_wine, wine_version
from skydyve.win32.user32 import user32
from skydyve.wm import get_default_provider
from skydyve.workspace import WorkspaceManager

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "SkydyveDaemon"
ENV_KEY = r"Environment"
HWND_BROADCAST = 0xFFFF
WM_SETTINGCHANGE = 0x001A


def _user_home(home_dir: Path | None = None) -> Path:
    return Path(home_dir) if home_dir is not None else Path.home()


def _appdata(home_dir: Path | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir) / "AppData" / "Roaming"
    val = os.environ.get("APPDATA", "").strip()
    return Path(val) if val else Path.home() / "AppData" / "Roaming"


def _localappdata(home_dir: Path | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir) / "AppData" / "Local"
    val = os.environ.get("LOCALAPPDATA", "").strip()
    return Path(val) if val else Path.home() / "AppData" / "Local"


def default_bin_dir(home_dir: Path | None = None) -> Path:
    return _localappdata(home_dir) / "Skydyve" / "bin"


def resolve_launcher_command(home_dir: Path | None = None) -> tuple[str, list[str]]:
    """Return (command, args) for registering `skydyve mcp` in MCP agent configs."""
    if is_frozen():
        return str(Path(sys.executable).resolve()), ["mcp"]
    bdir = default_bin_dir(home_dir)
    for cand in (bdir / "skydyve.exe", bdir / "skydyve.cmd"):
        if cand.is_file():
            return str(cand), ["mcp"]
    found = shutil.which("skydyve")
    if found:
        return found, ["mcp"]
    return sys.executable, ["-m", "skydyve", "mcp"]


def resolve_daemon_autostart_command(home_dir: Path | None = None) -> str:
    bdir = default_bin_dir(home_dir)
    daemon_exe = bdir / "skydyve-daemon.exe"
    if daemon_exe.is_file():
        return f'"{daemon_exe}"'
    if is_frozen():
        exe = Path(sys.executable).resolve()
        sib = exe.with_name("skydyve-daemon.exe")
        if sib.is_file():
            return f'"{sib}"'
        return f'"{exe}" serve'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    py = str(pyw) if pyw.is_file() else sys.executable
    return f'"{py}" -m skydyve serve'


def generate_logo_ico(target: Path, size: int = 64) -> bool:
    """Generate a valid Windows .ico file containing the plain B&W 6-triangle Skydyve hexagon logo."""
    from skydyve.overlay import hex_vertices, inset_triangle, point_in_hex

    def _point_in_tri(px: float, py: float, tri: list[tuple[float, float]]) -> bool:
        (x1, y1), (x2, y2), (x3, y3) = tri
        d1 = (px - x2) * (y1 - y2) - (x1 - x2) * (py - y2)
        d2 = (px - x3) * (y2 - y3) - (x2 - x3) * (py - y3)
        d3 = (px - x1) * (y3 - y1) - (x3 - x1) * (py - y1)
        has_neg = (d1 < 0) or (d2 < 0) or (d3 < 0)
        has_pos = (d1 > 0) or (d2 > 0) or (d3 > 0)
        return not (has_neg and has_pos)

    cx = cy = size / 2.0
    r_outer = size * 0.44
    r_inner = size * 0.40
    r_hub = size * 0.06
    verts = hex_vertices(cx, cy, r_inner)
    tris = [inset_triangle([verts[i], verts[(i + 1) % 6], (cx, cy)], max(1.0, size * 0.025)) for i in range(6)]

    # Build bottom-up 32-bit BGRA DIB for ICO
    pixels = bytearray()
    for y in range(size - 1, -1, -1):
        for x in range(size):
            px, py = x + 0.5, y + 0.5
            if not point_in_hex(px, py, cx, cy, r_outer):
                pixels.extend((0, 0, 0, 0))
            elif not point_in_hex(px, py, cx, cy, r_inner):
                pixels.extend((255, 255, 255, 255))
            elif (px - cx) ** 2 + (py - cy) ** 2 <= r_hub ** 2:
                pixels.extend((0, 0, 0, 255))
            elif any(_point_in_tri(px, py, t) for t in tris):
                pixels.extend((255, 255, 255, 255))
            else:
                pixels.extend((0, 0, 0, 255))

    and_stride = ((size + 31) // 32) * 4
    and_mask = b"\x00" * (and_stride * size)
    bmp_header = struct.pack("<IIIHHIIIIII", 40, size, size * 2, 1, 32, 0, len(pixels) + len(and_mask), 0, 0, 0, 0)
    image_data = bmp_header + bytes(pixels) + and_mask
    ico_dir = struct.pack("<HHH", 0, 1, 1)
    dim_byte = 0 if size >= 256 else size
    entry = struct.pack("<BBBBHHII", dim_byte, dim_byte, 0, 0, 1, 32, len(image_data), 6 + 16)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(ico_dir + entry + image_data)
    return True


def _agent_mcp_targets(home_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    home = _user_home(home_dir)
    appdata = _appdata(home_dir)
    return {
        "gemini": {"path": home / ".gemini" / "settings.json", "format": "json", "key": "mcpServers"},
        "antigravity-cli": {"path": home / ".gemini" / "config" / "mcp_config.json", "format": "json", "key": "mcpServers"},
        "antigravity": {"path": home / ".gemini" / "antigravity" / "mcp_config.json", "format": "json", "key": "mcpServers"},
        "antigravity-ide": {"path": home / ".gemini" / "antigravity-ide" / "mcp_config.json", "format": "json", "key": "mcpServers"},
        "claude": {"path": home / ".claude.json", "format": "json", "key": "mcpServers"},
        "claude-desktop": {"path": appdata / "Claude" / "claude_desktop_config.json", "format": "json", "key": "mcpServers"},
        "cursor": {"path": home / ".cursor" / "mcp.json", "format": "json", "key": "mcpServers"},
        "opencode": {"path": home / ".config" / "opencode" / "opencode.json", "format": "json", "key": "mcp"},
        "codex": {"path": home / ".codex" / "config.toml", "format": "toml", "key": "mcp_servers.skydyve"},
    }


def _skill_targets(home_dir: Path | None = None) -> list[Path]:
    home = _user_home(home_dir)
    return [
        home / ".agents" / "skills" / "skydyve" / "SKILL.md",
        home / ".gemini" / "skills" / "skydyve" / "SKILL.md",
        home / ".claude" / "skills" / "skydyve" / "SKILL.md",
        home / ".cursor" / "skills" / "skydyve" / "SKILL.md",
        home / ".codex" / "skills" / "skydyve" / "SKILL.md",
        home / ".config" / "opencode" / "skills" / "skydyve" / "SKILL.md",
    ]


def configure_mcp_clients(
    *,
    agents: list[str] | None = None,
    check_only: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Check or register `skydyve mcp` in detected Windows MCP agent configuration files."""
    targets = _agent_mcp_targets(home_dir)
    selected = [a.lower() for a in agents] if agents else list(targets.keys())
    cmd, args = resolve_launcher_command(home_dir)
    results: dict[str, Any] = {}

    for name in selected:
        spec = targets.get(name)
        if spec is None:
            continue
        cfg_path: Path = spec["path"]
        parent_exists = cfg_path.parent.exists()
        configured = False
        updated = False
        if spec["format"] == "json":
            data: dict[str, Any] = {}
            if cfg_path.is_file():
                try:
                    loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except Exception:
                    data = {}
            root_key = spec["key"]
            section = data.get(root_key) if isinstance(data.get(root_key), dict) else {}
            configured = "skydyve" in section
            if not check_only and (parent_exists or agents):
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                if name == "opencode":
                    section["skydyve"] = {"type": "local", "command": [cmd, *args], "enabled": True}
                else:
                    section["skydyve"] = {"command": cmd, "args": args}
                data[root_key] = section
                cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                configured = True
                updated = True
        else:
            raw = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            configured = "[mcp_servers.skydyve]" in raw
            if not check_only and (parent_exists or agents) and not configured:
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                esc_cmd = cmd.replace("\\", "\\\\")
                args_toml = ", ".join(f'"{a}"' for a in args)
                block = f'\n[mcp_servers.skydyve]\ncommand = "{esc_cmd}"\nargs = [{args_toml}]\n'
                cfg_path.write_text(raw + block, encoding="utf-8")
                configured = True
                updated = True

        results[name] = {
            "path": str(cfg_path),
            "detected": parent_exists or cfg_path.is_file(),
            "configured": configured,
            "updated": updated,
        }

    return {"ok": True, "command": cmd, "args": args, "checkOnly": check_only, "agents": results}


def install_skills(*, home_dir: Path | None = None) -> dict[str, Any]:
    src = resource_path("SKILL.md")
    content = src.read_text(encoding="utf-8") if src.is_file() else "# Skydyve for Windows\n"
    installed: list[str] = []
    for dest in _skill_targets(home_dir):
        if dest.parent.parent.parent.exists() or ".agents" in str(dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            installed.append(str(dest))
    return {"ok": True, "installed": installed}


def set_login_autostart(enable: bool = True, *, home_dir: Path | None = None) -> dict[str, Any]:
    if not IS_WINDOWS:
        return {"ok": False, "error": "Windows registry unavailable"}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                cmd = resolve_daemon_autostart_command(home_dir)
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                return {"ok": True, "enabled": True, "command": cmd}
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass
            return {"ok": True, "enabled": False}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def ensure_user_path(bin_dir: Path) -> dict[str, Any]:
    if not IS_WINDOWS:
        return {"ok": False, "error": "Windows registry unavailable"}
    try:
        import winreg

        target = str(bin_dir.resolve())
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                cur, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                cur, reg_type = "", winreg.REG_EXPAND_SZ
            parts = [p for p in str(cur).split(";") if p.strip()]
            if any(p.rstrip("\\").lower() == target.rstrip("\\").lower() for p in parts):
                return {"ok": True, "added": False, "path": target}
            new_val = ";".join([*parts, target])
            winreg.SetValueEx(key, "Path", 0, reg_type, new_val)
        if user32 is not None:
            try:
                env_str = ctypes.create_unicode_buffer("Environment")
                user32.SendMessageTimeoutW(
                    ctypes.c_void_p(HWND_BROADCAST),
                    WM_SETTINGCHANGE,
                    0,
                    ctypes.addressof(env_str),
                    0x0002,
                    1000,
                    None,
                )
            except Exception:
                pass
        return {"ok": True, "added": True, "path": target}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def doctor() -> dict[str, Any]:
    """Run comprehensive read-only Windows diagnostics for `skydyve doctor`."""
    wm = get_default_provider()
    tts = detect_tts_backends()
    return {
        "ok": True,
        "version": __version__,
        "runtime": runtime_environment_info(),
        "paths": {
            "configDir": str(CONFIG_DIR),
            "dataDir": str(DATA_DIR),
            "runtimeDir": str(RUNTIME_DIR),
        },
        "daemon": {"running": is_daemon_running()},
        "wm": wm.status(),
        "a11y": get_a11y_status(),
        "workspace": WorkspaceManager.is_available(),
        "ocr": {"available": ocr_mod.is_available(), "binary": ocr_mod.find_tesseract()},
        "browser": {"binary": find_browser_binary()},
        "voice": {
            "recorder": detect_audio_recorder(),
            "player": detect_audio_player(),
            "tts": tts,
        },
        "mcp": configure_mcp_clients(check_only=True),
        "settings": load_settings(),
    }


def run_install(
    *,
    agents: list[str] | None = None,
    no_skills: bool = False,
    no_autostart: bool = False,
    no_modify_path: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    ensure_dirs()
    bdir = default_bin_dir(home_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    ico_path = DATA_DIR / "skydyve.ico"
    ico_ok = generate_logo_ico(ico_path, size=64)

    # Create skydyve.cmd shim if running from Python source
    shim_path = bdir / "skydyve.cmd"
    if not is_frozen() and not (bdir / "skydyve.exe").is_file():
        shim_path.write_text(f'@echo off\r\n"{sys.executable}" -m skydyve %*\r\n', encoding="utf-8")

    path_res = {"ok": True, "skipped": True} if no_modify_path else ensure_user_path(bdir)
    auto_res = {"ok": True, "skipped": True} if no_autostart else set_login_autostart(True, home_dir=home_dir)
    mcp_res = configure_mcp_clients(agents=agents, check_only=False, home_dir=home_dir)
    skills_res = {"ok": True, "skipped": True} if no_skills else install_skills(home_dir=home_dir)
    return {
        "ok": True,
        "binDir": str(bdir),
        "icon": str(ico_path) if ico_ok else None,
        "path": path_res,
        "autostart": auto_res,
        "mcp": mcp_res,
        "skills": skills_res,
    }


def run_uninstall(*, home_dir: Path | None = None) -> dict[str, Any]:
    stop_daemon()
    auto_res = set_login_autostart(False, home_dir=home_dir)
    removed_skills: list[str] = []
    for p in _skill_targets(home_dir):
        if p.is_file():
            try:
                p.unlink()
                removed_skills.append(str(p))
            except OSError:
                pass
    return {"ok": True, "autostart": auto_res, "removedSkills": removed_skills}
