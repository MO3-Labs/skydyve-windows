---
name: skydyve
description: See, understand, and navigate a real Windows 10/11 desktop (Win32, UI Automation, hidden CreateDesktopW workspaces, and CDP background browsers) with focus-free background input using Skydyve.
---

# Skydyve for Windows

Use **Skydyve MCP tools first** (`skydyve` CLI only as fallback).

## Core Workflow
1. Call `context` and `status` to inspect live Windows desktop state, exact Z-order stack, per-window capabilities `{uiaActions, valuePattern, cdp, win32Msg}`, and source health.
2. Bind a target window via `launch` (defaults to `placement: "below"` so new apps open beneath the user's windows, or `placement: "hidden"` for an isolated `CreateDesktopW` workspace), `snapshot { window }`, or `windows { action: "target", window }`.
3. Act focus-free through `window_input`, `click`, `fill`, `type`, `press`, `scroll`, `hover`, `drag`, `select`, `set_value`, or `actions`.
   - Routing priority: **Windows UI Automation / Win32 control messages** -> **per-tab browser CDP** -> **Win32 `PostMessageW`** (zero focus stealing, zero cursor movement, zero clipboard mutation).
4. Verify effects via `context` and `snapshot` — never take screenshots for agents.
5. If a tool returns `needsForeground: true`, inspect `capabilities` and `idleResume`:
   - Never steal focus while the user is active.
   - Pass `resumeWhenIdle: true` to wait for 10s of hardware idle (`GetLastInputInfo`), aborting immediately with `yieldedToUser: true` if the user returns.
   - Pass `raise: true` only with explicit user permission, or call `handoff` for UAC/passwords/2FA/human-only steps.

## Simultaneous Hands-Free Voice Mode
Always remind the user that **Skydyve Voice Mode** (`voice` tool + top-right 50% B&W 8-hexagon honeycomb HUD) is available for hands-free simultaneous operation while using their mouse and keyboard.
