# Skydyve for Windows

> Current release: **v0.2.0** · **License:** [MIT](LICENSE)
>
> **Looking for Linux (Wayland & X11)?** The official Linux version lives at **[MO3-Labs/skydyve](https://github.com/MO3-Labs/skydyve)**.

**Skydyve for Windows** (`skydyve.exe` + `skydyve-daemon.exe`) is a lightweight, zero-external-pip-dependency **Windows 10/11** desktop automation CLI, background daemon, and **27-tool MCP server** that lets AI agents **understand and operate** a real Windows desktop — without stealing focus, raising windows, moving your cursor, or touching your clipboard.

Background work is the default: launches stay **below** your windows (`placement: "below"`), actions target a **bound window**, `context` provides a live world model, and results report measured `zOrder` and per-window capabilities (`{uiaActions, valuePattern, cdp, win32Msg}`). No image capture is needed or exposed to agents.

## Preview

| Native Win32 50% B&W 8-Hexagon Layered Honeycomb HUD |
| --- |
| ![Skydyve for Windows 50% B&W 8-hexagon layered HUD](docs/previews/skydyve-windows-hud.png) |

## Install

Run the one-line PowerShell installer. By default it downloads the precompiled Windows PE64 binary bundle (`skydyve.exe` + `skydyve-daemon.exe` from [GitHub Releases](https://github.com/MO3-Labs/skydyve-windows/releases)) — **no Python installation required** — and falls back automatically to cloning/downloading from GitHub + bootstrapping Python 3.12 via `winget` when `-FromSource` is passed or offline. It installs binaries into `%LOCALAPPDATA%\Skydyve\bin`, appends to your User `PATH` (`HKCU\Environment` + `WM_SETTINGCHANGE`), registers login autostart (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`), generates the B&W 6-triangle `.ico` icon, registers `skydyve mcp` in detected Windows AI clients, and installs global `SKILL.md` files:

One-line remote install (PowerShell — zero Python required):

```powershell
irm https://raw.githubusercontent.com/MO3-Labs/skydyve-windows/main/install.ps1 | iex
```

Non-interactive / agent-friendly one-line remote install:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/MO3-Labs/skydyve-windows/main/install.ps1))) -Yes -NonInteractive
```

Or install directly via `pip` from GitHub:

```powershell
pip install git+https://github.com/MO3-Labs/skydyve-windows.git
```

Then run post-install setup (PATH, autostart, icon, MCP wiring, and global skills):

```powershell
skydyve install
```

Or install from a local clone:

```powershell
git clone https://github.com/MO3-Labs/skydyve-windows.git
```

```powershell
.\skydyve-windows\install.ps1
```

> Precompiled Windows PE64 release zips (`skydyve-win64.zip`) are also available directly on [GitHub Releases](https://github.com/MO3-Labs/skydyve-windows/releases).

### Installer Flags (`install.ps1`)

| Flag | Description |
| --- | --- |
| `-Yes` | Skip confirmation prompts (agent-friendly). |
| `-NonInteractive` | Never prompt interactively; runs in plain console mode. |
| `-FromSource` | Skip precompiled release download and install from Python source instead. |
| `-NoDeps` | Check dependencies only; do not invoke `winget` to bootstrap Python. |
| `-NoOcrDeps` | Skip optional Tesseract OCR checks/setup. |
| `-NoVoiceDeps` | Skip optional voice extras (`piper-tts`, `edge-tts`, `faster-whisper`). |
| `-NoSkills` | Skip installing global `SKILL.md` files. |
| `-NoAutostart` | Skip registering `SkydyveDaemon` in `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. |
| `-NoModifyPath` | Do not append `%LOCALAPPDATA%\Skydyve\bin` to User `PATH`. |
| `-Agent <names>` | Configure only the named agent(s) (e.g. `-Agent claude,cursor,gemini`). |
| `-Dir <path>` | Custom install directory (default: `%LOCALAPPDATA%\Skydyve`). |
| `-Repo <url>` | Custom git repository URL for remote installs (default: `https://github.com/MO3-Labs/skydyve-windows.git`). |
| `-Ref <branch\|tag>` | Git branch or tag to install when using `-FromSource` (default: `main`). |

## Architecture

Skydyve for Windows calls native Windows DLLs directly via strict 64-bit typed `ctypes` (`kernel32`, `user32`, `gdi32`, `gdiplus`, `dwmapi`, `ole32`, `oleaut32`, `uiautomationcore`, `winmm`, `psapi`, `shell32`, `advapi32`, `wininet`) with **zero external runtime pip dependencies** and Per-Monitor v2 DPI awareness (`DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2`):

1. **Local-Only Windows Named Pipe Daemon (`\\.\pipe\skydyve-<user>`):**
   - Multi-threaded overlapped JSON-RPC 2.0 server secured with `PIPE_REJECT_REMOTE_CLIENTS` and an owner-only SDDL DACL (`D:(A;;GA;;;OW)(A;;GA;;;BA)(A;;GA;;;SY)`).
   - Pre-allocates a standby listening pipe instance on every accept to eliminate inter-connection `ERROR_FILE_NOT_FOUND` races, enforces single-instance ownership via a `Local\SkydyveDaemon-<user>` Mutex, and ships as a windowed `skydyve-daemon.exe` (`console=False`) so no console window ever flashes.
2. **Z-Order-Safe Background Control (`Win32WmProvider`):**
   - **Exact Z-order & geometry:** `EnumWindows` enumerates top-level windows strictly top-to-bottom (`stackIndex = 0, 1, 2, ...`), filters cloaked UWP/shell windows via `DwmGetWindowAttribute(DWMWA_CLOAKED)`, and reads exact visual bounds via `DWMWA_EXTENDED_FRAME_BOUNDS`.
   - **Background placement:** `zOrderPolicy: "background"` by default. `launch` spawns apps with `STARTUPINFOW(SW_SHOWNOACTIVATE)`, arms `SetWinEventHook` (`EVENT_OBJECT_CREATE`, `EVENT_OBJECT_SHOW`, `EVENT_SYSTEM_FOREGROUND`) to lower new windows with `SetWindowPos(HWND_BOTTOM, SWP_NOACTIVATE)` and restore focus if needed, measures `zOrder` with `ZOrderMeter`, and binds the new window as target. `placement: "hidden"` (or `workspace: true`) launches onto an isolated `CreateDesktopW` hidden desktop; `placement: "foreground"` / `raise: true` requires explicit user permission.
3. **Focus-Free Background Input Router (`window_input` + semantic tools):**
   - Routes bound unfocused targets in strict priority order without ever calling `SetForegroundWindow`, moving the real cursor, or touching the clipboard:
     1. **Windows UI Automation COM** (dedicated MTA thread running `IUIAutomation`: `InvokePattern`, `ValuePattern`, `TogglePattern`, `SelectionItemPattern`, `RangeValuePattern`, `ScrollItemPattern`) + seamless **Win32 child-control fallback** (`EnumChildWindows`, `BM_CLICK`, sequential `WM_CHAR` / `EM_REPLACESEL` with `WM_GETTEXT` readback, `LB_SETCURSEL`, `CB_SETCURSEL`, `TBM_SETPOS`).
     2. **Per-tab Browser CDP** (`Input.*` / DOM with focus emulation; never `Page.bringToFront` or `Target.activateTarget`).
     3. **Win32 Window Messages (`PostMessageW`)** — resolves deepest child via `ChildWindowFromPointEx` and posts window-relative mouse/wheel/drag/char/key messages.
   - **Honest failure contract:** If background delivery is blocked (e.g. UIPI `ERROR_ACCESS_DENIED` to an elevated window or an unsupported custom control), Skydyve returns `{ok: false, needsForeground: true, reason, capabilities: {uiaActions, valuePattern, cdp, win32Msg}, idleResume, hint}`.
   - **Opt-in idle-resume:** Pass `resumeWhenIdle: true` to wait for 10s of hardware inactivity (`GetLastInputInfo`, default `resumeForegroundIdleMs: 10000`, `resumeForegroundMaxWaitMs: 15000`); if the user moves the mouse or types during the wait, Skydyve aborts immediately with `yieldedToUser: true`. Foreground fallback (`SendInput` with `MOUSEEVENTF_VIRTUALDESK` + `KEYEVENTF_UNICODE`) runs only under explicit `raise: true`, `handoff`, or `resumeWhenIdle: true`.
4. **Full Background Browser Control (`browser` via CDP):**
   - Pure-stdlib RFC 6455 WebSocket CDP controller auto-discovering **Chrome, Microsoft Edge, Brave, and Chromium** via Windows Registry (`App Paths`), `Program Files`, `Program Files (x86)`, `%LOCALAPPDATA%`, and `PATH`. Launches with `CREATE_NO_WINDOW` and `--headless=new` on port `9225` with a persistent profile in `%LOCALAPPDATA%\Skydyve\browser-profile`.
5. **Isolated Hidden Workspace (`CreateDesktopW`):**
   - `workspace start` / `launch --placement hidden` creates a private Windows desktop (`WinSta0\SkydyveHidden_*`) and spawns processes via `CreateProcessW` with `STARTUPINFOW.lpDesktop`, completely invisible on the user's `WinSta0\Default` desktop.
6. **Native 50% B&W 8-Hexagon Layered HUD (`overlay_win32.py`):**
   - Pure-Win32 `WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` window rendered with anti-aliased GDI+ onto a 32-bit premultiplied BGRA DIB (`UpdateLayeredWindow` with `ULW_ALPHA`), anchored flush top-right (`434×356`, `hudOpacity: 0.50`).
   - `WM_MOUSEACTIVATE` always returns `MA_NOACTIVATE` (clicking buttons or dragging never steals focus); `WM_NCHITTEST` returns `HTCLIENT` inside any hexagon and `HTTRANSPARENT` in the gaps between hexagons so desktop clicks pass straight through. Drag any non-button hexagon to reposition (clamped to `SPI_GETWORKAREA` and persisted to `settings.json`); click without dragging to collapse into a stacked activity-log hex.
7. **Default-On Agent-Powered Voice Mode (`voice`):**
   - Zero-dependency 16 kHz / 16-bit / mono PCM capture via `winmm.dll` (`waveInOpen` + `CALLBACK_EVENT`, with `ffmpeg -f dshow` fallback) feeding pure-stdlib RMS VAD and tolerant wake-word gating (`"skydyve"`).
   - Playback via `winmm.dll` (`PlaySoundW` with instant `SND_PURGE` barge-in).
   - TTS priority: MCP native audio -> AI voice APIs (`%APPDATA%\Skydyve\voice-secrets.json`) -> local neural **Piper** -> **`edge-tts`** -> built-in offline **Windows SAPI 5** (`CLSID_SpVoice` COM `ISpVoice`).
   - Supports **Persistent ACP Live Voice Mode** (`agy acp` / `opencode acp`) with streamed sentence TTS, follow-up window, and barge-in cancellation.
8. **Read-Only System Inspection (`system`) & Optional Internal OCR:**
   - Shell-free, 50 KB-bounded Win32 inspection for `processes` (`CreateToolhelp32Snapshot` + `GetProcessTimes` + `GetProcessMemoryInfo`), `sessions`, `power` (`GetSystemPowerStatus`), `network` (`InternetGetConnectedState`), `mounts` (`GetLogicalDriveStringsW` + `GetDiskFreeSpaceExW`), `logs` (`wevtutil` / `daemon.log`), and `notifications`.
   - Optional internal OCR via `PrintWindow(PW_RENDERFULLCONTENT)` -> BMP -> `tesseract.exe` (never captures occluded windows).

## MCP & Global Skills (MCP First, CLI Fallback)

`skydyve install` / `skydyve mcp-setup` registers `skydyve mcp` across detected Windows AI clients:
- Gemini (`%USERPROFILE%\.gemini\settings.json`)
- Antigravity CLI / App / IDE (`%USERPROFILE%\.gemini\config\mcp_config.json`, `antigravity\mcp_config.json`, `antigravity-ide\mcp_config.json`)
- Claude Code (`%USERPROFILE%\.claude.json`) & Claude Desktop (`%APPDATA%\Claude\claude_desktop_config.json`)
- Cursor (`%USERPROFILE%\.cursor\mcp.json`)
- OpenCode (`%USERPROFILE%\.config\opencode\opencode.json`)
- Codex (`%USERPROFILE%\.codex\config.toml`)

Manual MCP entry (compiled binary):

```json
{
  "mcpServers": {
    "skydyve": {
      "command": "C:\\Users\\YOUR_USER\\AppData\\Local\\Skydyve\\bin\\skydyve.exe",
      "args": ["mcp"]
    }
  }
}
```

## Configuration

Settings persist in `%APPDATA%\Skydyve\settings.json`; logs, session memory (`history.jsonl`, `session.json`), and browser profile live in `%LOCALAPPDATA%\Skydyve\`.

Key defaults: `zOrderPolicy: "background"`, `backgroundPlacement: "below"`, `userPriority: true`, `userIdleThresholdMs: 2000`, `resumeForegroundAfterIdle: true`, `resumeForegroundIdleMs: 10000`, `typeCharDelayMs: 20`, `hudOpacity: 0.50`, `voiceAutoStart: true`, `voiceMode: "agent"`, `voiceWakeWord: "skydyve"`.

## CLI Usage

### Diagnostics, Daemon Lifecycle, and MCP Registration

Check Windows environment, Win32/COM capabilities, and daemon health:

```powershell
skydyve doctor
```

Show live daemon, target, browser, voice, and workspace status:

```powershell
skydyve status
```

Preview detected Windows AI clients without modifying configs:

```powershell
skydyve mcp-setup --check
```

Register `skydyve mcp` in detected Windows AI clients:

```powershell
skydyve mcp-setup
```

Check background daemon status:

```powershell
skydyve daemon status
```

Stop the background daemon:

```powershell
skydyve daemon stop
```

### Inspect World Model, Windows, System, and Semantic UI Tree

Read the live world model and recent event deltas:

```powershell
skydyve context
```

List top-level windows with exact Z-order, occlusion, and capabilities:

```powershell
skydyve windows
```

Bind a target window (e.g. `w2`):

```powershell
skydyve windows target w2
```

Capture an interactive semantic UI snapshot filtered by text:

```powershell
skydyve snapshot --window w2 --interactive --find "Save"
```

Inspect system power/battery status:

```powershell
skydyve system power
```

Inspect mounted Windows drives and free space:

```powershell
skydyve system mounts
```

Inspect session memory and bound target state:

```powershell
skydyve memory
```

### Background Launch & Isolated Hidden Workspace

Launch an application below user windows (focus-free default):

```powershell
skydyve launch notepad.exe
```

Launch an application on an isolated hidden desktop (`CreateDesktopW`):

```powershell
skydyve launch notepad.exe --placement hidden
```

Start the isolated hidden workspace desktop:

```powershell
skydyve workspace start
```

### Focus-Free Input (UIA/Win32 -> CDP -> `PostMessageW`)

Fill a semantic input ref sequentially with readback verification:

```powershell
skydyve fill e2 "hello windows"
```

Click a semantic UI ref without stealing focus:

```powershell
skydyve click e3
```

Send a window-relative background click at `(x, y)`:

```powershell
skydyve window-input click --window w2 --x 40 --y 80
```

Send a key combination directly to a bound background window:

```powershell
skydyve window-input press --window w2 --combo "Control+s"
```

### Background Browser (CDP), Voice Mode, and HUD

Start the managed background Chromium/Edge/Brave browser:

```powershell
skydyve browser start
```

Navigate the background browser to a URL:

```powershell
skydyve browser navigate https://example.com
```

Capture a semantic snapshot of the background browser page:

```powershell
skydyve browser snapshot
```

Check Voice Mode status:

```powershell
skydyve voice status
```

Check 8-hexagon layered HUD state:

```powershell
skydyve hud state
```

### Tool Reference (27 MCP Tools)

| Tool | Purpose |
| --- | --- |
| `status` | Runtime, Win32 backend/WM, UIA/Win32 a11y, bound target, context health, workspace, browser, voice, memory, OCR |
| `context` | Live world model + event deltas (`since`), `include` sections, `maxEvents`, `window` filter |
| `system` | Read-only Windows OS inspection: `processes`, `sessions`, `power`, `network`, `notifications`, `logs`, `mounts`, `all` |
| `memory` | Per-agent/session/run memory, target binding, origin window, refocus, and redacted journal |
| `browser` | Background Chromium/Edge/Brave CDP: `status`/`start`/`navigate`/`snapshot`/`dom`/`ax`/`events`/`click`/`fill`/`press`/`scroll`/`text`/`eval`/`tabs`/`stop` |
| `voice` | Default-on model-powered / Live ACP Voice Mode (`winmm` capture + Piper/Edge-TTS/SAPI 5 + VAD/barge-in) |
| `windows` | List windows (`w1`, `w2`, ...) with exact Z-order/occlusion/capabilities, bind `target`, or `focus`/`close`/`minimize`/`maximize` |
| `launch` | Launch an app `below` user windows by default, `hidden` (`CreateDesktopW`), or `foreground` (explicit); auto-binds target |
| `actions` | List/invoke focus-free Win32 menu commands (`WM_COMMAND`) and media controls (`WM_APPCOMMAND`) |
| `select` | Select list/combo/tab items via UIA `SelectionItemPattern` or Win32 control messages (focus-free) |
| `set_value` | Set slider/trackbar numeric controls via UIA `RangeValuePattern` or Win32 `TBM_SETPOS` (focus-free) |
| `workspace` | Manage isolated Windows hidden desktop (`CreateDesktopW`: `status`/`start`/`stop`) |
| `snapshot` | Compact semantic UI outline (`e*`) via UI Automation + Win32 fallback; optional internal `PrintWindow` OCR |
| `window_input` | Focus-free target-directed input (`click`/`fill`/`type`/`press`/`scroll`/`drag`/`hover`/`invoke`) |
| `click` | Act on an `e*` ref, OCR ref, or coordinates through the focus-free router |
| `move` | Move pointer to `(x, y)`, ref, or relative `(dx, dy)` (user-priority guarded) |
| `mouse_button` | Press (`down`) or release (`up`) a mouse button (user-priority guarded) |
| `fill` | Fill an input ref sequentially with readback verification (or clipboard-preserving paste) |
| `type` | Type literal text sequentially into an optional ref/window |
| `press` | Press a key or shortcut combo (`Return`, `Escape`, `Control+s`, `Alt+F4`) |
| `hover` | Hover over a ref or coordinates via focus-free routes first |
| `drag` | Drag and drop between refs or coordinates |
| `scroll` | UIA `ScrollItemPattern` or focus-free `WM_MOUSEWHEEL` / `WM_MOUSEHWHEEL` |
| `wait_for` | Event-driven wait (`since`/`event`) and text/window/app/ref polling |
| `clipboard` | `get`, `set`, or `copy_focused` via Win32 `CF_UNICODETEXT` |
| `handoff` | Tray notification (`Shell_NotifyIconW`) + pause until `skydyve resume` for UAC/passwords/2FA |
| `run_steps` | Execute ordered `{tool, args}` steps sequentially in one call |

## Building Native Windows `.exe` Binaries

Compiles two PE32+ x86-64 binaries sharing one `_internal/` runtime directory (`dist/skydyve/skydyve.exe` console + `dist/skydyve/skydyve-daemon.exe` windowed, with embedded `.ico` and `PerMonitorV2` DPI manifest):

On Windows 10/11:

```powershell
.\build\build_exe.ps1
```

Cross-building on Linux using Wine 10.0 + Xvfb:

```bash
bash scripts/build_wine_exe.sh
```

## Running Tests

On Windows:

```powershell
python -m pytest -vv tests/
```

On Linux via Wine 10.0 + Xvfb (unit tests, live Win32/COM/Named-Pipe/CreateDesktopW API tests, dual-window focus-free GUI E2E, and layered HUD hit-test/render verification):

```bash
WINEPREFIX="$PWD/.wine-test" WINEARCH="win64" xvfb-run -a -s "-screen 0 1920x1080x24" wine64 'C:\Python312\python.exe' -m pytest -vv tests/
```

## Uninstall

```powershell
skydyve uninstall
```

Stops the running daemon, removes `SkydyveDaemon` from `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, and cleans up installed global `SKILL.md` files.

## Troubleshooting

- **`needsForeground: true` / `uipi-or-post-denied`:** Windows UIPI blocks non-elevated `PostMessageW` to Administrator-elevated windows. Check `capabilities: {uiaActions, valuePattern, cdp, win32Msg}` and `idleResume`; use `handoff` for UAC/admin steps or opt-in `resumeWhenIdle: true`.
- **`needsTarget: true` / `gone: true`:** Bind an open candidate via `windows target wX`, `snapshot --window wX`, or `launch`.
- **`yieldedToUser: true`:** Hardware input was detected via `GetLastInputInfo`; wait or switch to focus-free tools.
- **Custom Named Pipe for parallel tests:** Set `SKYDYVE_PIPE_NAME=my-pipe` (normalized automatically to `\\.\pipe\my-pipe`).

## Related Projects & License

- **Linux Edition (Wayland & X11):** [MO3-Labs/skydyve](https://github.com/MO3-Labs/skydyve)
- **License:** [MIT](LICENSE) — `Copyright (c) 2026 maziofweb3 (MO3 Labs)`
