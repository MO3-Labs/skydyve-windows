"""Skydyve for Windows CLI entry point (`skydyve` / `python -m skydyve`)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from skydyve import __version__
from skydyve.config import set_process_name
from skydyve.installer import configure_mcp_clients, doctor, run_install, run_uninstall
from skydyve.mcp_server import run_stdio_server
from skydyve.protocol import (
    DaemonError,
    compute_tool_timeout,
    is_daemon_running,
    send_request,
    start_daemon_background,
    stop_daemon,
)
from skydyve.tui import run_install_tui
from skydyve.win32.user32 import ensure_dpi_awareness


def _print_result(data: Any, *, json_out: bool = False) -> None:
    if isinstance(data, dict) and "text" in data and not json_out and len(data) <= 6:
        print(data["text"])
        return
    print(json.dumps(data, indent=2, default=str))


def _meta_from_args(ns: argparse.Namespace) -> dict[str, Any] | None:
    meta: dict[str, Any] = {}
    for k in ("agent", "session", "run"):
        v = getattr(ns, k, None)
        if v:
            meta[k] = str(v)
    return meta or None


def _dispatch_tool(tool: str, args: dict[str, Any], ns: argparse.Namespace) -> int:
    if getattr(ns, "json", None):
        extra = json.loads(ns.json)
        if isinstance(extra, dict):
            args.update(extra)
    try:
        res = send_request(
            "tool",
            {"name": tool, "args": args},
            timeout=compute_tool_timeout(tool, args),
            meta=_meta_from_args(ns),
        )
    except DaemonError as exc:
        _print_result({"ok": False, "error": str(exc)}, json_out=True)
        return 1
    _print_result(res, json_out=bool(getattr(ns, "json_out", False)))
    return 0 if (not isinstance(res, dict) or res.get("ok", True) is not False) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skydyve", description="Skydyve for Windows desktop automation CLI & MCP server")
    p.add_argument("--version", action="version", version=f"skydyve {__version__}")
    p.add_argument("--agent", default=None)
    p.add_argument("--session", default=None)
    p.add_argument("--run", default=None)
    p.add_argument("--json", default=None, help="Raw JSON argument object merged into the tool call")
    p.add_argument("--json-out", action="store_true", help="Always output structured JSON")

    sub = p.add_subparsers(dest="command")

    sub.add_parser("serve", help="Run the persistent Windows Named Pipe daemon")
    sub.add_parser("mcp", help="Run the stdio MCP JSON-RPC 2.0 server")
    sub.add_parser("doctor", help="Inspect Windows backend, UIA, Named Pipe, OCR, browser, voice, and MCP config")

    ms = sub.add_parser("mcp-setup", help="Register `skydyve mcp` in detected Windows AI clients")
    ms.add_argument("--check", action="store_true")
    ms.add_argument("-a", "--agent", dest="mcp_agents", action="append", default=None)

    inst = sub.add_parser("install", help="Install Skydyve shims, autostart, MCP entries, and SKILL.md")
    inst.add_argument("-y", "--yes", action="store_true")
    inst.add_argument("--plain", action="store_true")
    inst.add_argument("--non-interactive", action="store_true")
    inst.add_argument("--no-skills", action="store_true")
    inst.add_argument("--no-autostart", action="store_true")
    inst.add_argument("--no-modify-path", action="store_true")
    inst.add_argument("-a", "--agent", dest="inst_agents", action="append", default=None)

    uninst = sub.add_parser("uninstall", help="Uninstall Skydyve autostart and global skills")
    uninst.add_argument("--plain", action="store_true")

    dmn = sub.add_parser("daemon", help="Manage the background Skydyve daemon")
    dmn.add_argument("daemon_action", choices=["start", "stop", "status", "restart"])

    resm = sub.add_parser("resume", help="Resume a pending human handoff")
    resm.add_argument("handoff_id", nargs="?", default=None)

    hud = sub.add_parser("hud", help="Inspect or control the Windows 8-hexagon HUD")
    hud.add_argument("hud_action", choices=["state", "mute", "unmute", "push-to-talk", "replay-greeting", "dismiss-greeting"])

    # Tool subcommands
    sub.add_parser("status")

    ctx = sub.add_parser("context")
    ctx.add_argument("--since", type=int, default=None)
    ctx.add_argument("--include", default=None)
    ctx.add_argument("--max-events", type=int, default=50)
    ctx.add_argument("--window", default=None)

    sys_p = sub.add_parser("system")
    sys_p.add_argument("action", nargs="?", default="all")
    sys_p.add_argument("--pid", type=int, default=None)
    sys_p.add_argument("--filter", default=None)
    sys_p.add_argument("--limit", type=int, default=50)
    sys_p.add_argument("--unit", default=None)
    sys_p.add_argument("--lines", type=int, default=40)

    win_p = sub.add_parser("windows")
    win_p.add_argument("action", nargs="?", default="list")
    win_p.add_argument("window", nargs="?", default=None)
    win_p.add_argument("--workspace", action="store_true")
    win_p.add_argument("--raise", dest="do_raise", action="store_true")
    win_p.add_argument("--force", action="store_true")

    ln_p = sub.add_parser("launch")
    ln_p.add_argument("target")
    ln_p.add_argument("--placement", default=None)
    ln_p.add_argument("--workspace", action="store_true")
    ln_p.add_argument("--raise", dest="do_raise", action="store_true")
    ln_p.add_argument("--wait", type=float, default=3.0)

    sn_p = sub.add_parser("snapshot")
    sn_p.add_argument("--window", default=None)
    sn_p.add_argument("--interactive", action="store_true")
    sn_p.add_argument("--find", default=None)
    sn_p.add_argument("--diff", action="store_true")
    sn_p.add_argument("--ocr", default=None)
    sn_p.add_argument("--workspace", action="store_true")

    wi_p = sub.add_parser("window-input")
    wi_p.add_argument("action")
    wi_p.add_argument("--window", default=None)
    wi_p.add_argument("--ref", default=None)
    wi_p.add_argument("--selector", default=None)
    wi_p.add_argument("--text", default=None)
    wi_p.add_argument("--combo", default=None)
    wi_p.add_argument("--x", type=float, default=None)
    wi_p.add_argument("--y", type=float, default=None)
    wi_p.add_argument("--require-background", action="store_true")
    wi_p.add_argument("--resume-when-idle", action="store_true")
    wi_p.add_argument("--raise", dest="do_raise", action="store_true")

    clk = sub.add_parser("click")
    clk.add_argument("ref", nargs="?", default=None)
    clk.add_argument("--x", type=float, default=None)
    clk.add_argument("--y", type=float, default=None)
    clk.add_argument("--window", default=None)
    clk.add_argument("--button", default="left")
    clk.add_argument("--double", action="store_true")

    fl = sub.add_parser("fill")
    fl.add_argument("ref")
    fl.add_argument("text")
    fl.add_argument("--window", default=None)
    fl.add_argument("--paste", action="store_true")

    tp = sub.add_parser("type")
    tp.add_argument("text")
    tp.add_argument("--ref", default=None)
    tp.add_argument("--window", default=None)
    tp.add_argument("--paste", action="store_true")

    pr = sub.add_parser("press")
    pr.add_argument("combo")
    pr.add_argument("--window", default=None)

    mem = sub.add_parser("memory")
    mem.add_argument("action", nargs="?", default="summary")
    mem.add_argument("window", nargs="?", default=None)
    mem.add_argument("--task", default=None)
    mem.add_argument("--note", default=None)
    mem.add_argument("--limit", type=int, default=25)
    mem.add_argument("--raise", dest="do_raise", action="store_true")
    mem.add_argument("--resume-when-idle", action="store_true")

    br = sub.add_parser("browser")
    br.add_argument("action", nargs="?", default="status")
    br.add_argument("arg1", nargs="?", default=None)
    br.add_argument("arg2", nargs="?", default=None)
    br.add_argument("--selector", default=None)
    br.add_argument("--port", type=int, default=None)
    br.add_argument("--headed", action="store_true")

    vc = sub.add_parser("voice")
    vc.add_argument("action", nargs="?", default="status")
    vc.add_argument("text", nargs="?", default=None)
    vc.add_argument("--wait", action="store_true")
    vc.add_argument("--duration", type=float, default=2.0)
    vc.add_argument("--persist", action="store_true")

    ws = sub.add_parser("workspace")
    ws.add_argument("action", nargs="?", default="status")
    ws.add_argument("--width", type=int, default=1920)
    ws.add_argument("--height", type=int, default=1080)

    cb = sub.add_parser("clipboard")
    cb.add_argument("action", nargs="?", default="get")
    cb.add_argument("text", nargs="?", default=None)

    ho = sub.add_parser("handoff")
    ho.add_argument("message")
    ho.add_argument("--timeout", type=float, default=300.0)

    wf = sub.add_parser("wait-for")
    wf.add_argument("--text", default=None)
    wf.add_argument("--text-gone", default=None)
    wf.add_argument("--app", default=None)
    wf.add_argument("--event", default=None)
    wf.add_argument("--since", type=int, default=None)
    wf.add_argument("--timeout", type=float, default=10.0)

    rs = sub.add_parser("run-steps")
    rs.add_argument("steps_json")

    return p


def main(argv: list[str] | None = None) -> int:
    ensure_dpi_awareness()
    set_process_name()
    parser = build_parser()
    ns = parser.parse_args(argv)
    cmd = ns.command

    if not cmd:
        parser.print_help()
        return 0
    if cmd == "serve":
        from skydyve.daemon import run_daemon

        run_daemon()
        return 0
    if cmd == "mcp":
        run_stdio_server()
        return 0
    if cmd == "doctor":
        _print_result(doctor(), json_out=True)
        return 0
    if cmd == "mcp-setup":
        _print_result(configure_mcp_clients(agents=ns.mcp_agents, check_only=ns.check), json_out=True)
        return 0
    if cmd == "install":
        steps = [
            {"label": "Create Windows AppData dirs & .ico logo", "status": "pending"},
            {"label": "Install launcher & User PATH", "status": "pending"},
            {"label": "Register MCP clients & global SKILL.md", "status": "pending"},
        ]

        def _exec(cb: Any) -> dict[str, Any]:
            cb(0, "running", "")
            res = run_install(
                agents=ns.inst_agents,
                no_skills=ns.no_skills,
                no_autostart=ns.no_autostart,
                no_modify_path=ns.no_modify_path,
            )
            cb(0, "done", str(res.get("icon") or "ready"))
            cb(1, "done", str(res.get("binDir")))
            cb(2, "done", "configured")
            return res

        out = run_install_tui(
            f"Skydyve for Windows v{__version__} Installer",
            steps,
            _exec,
            plain=bool(ns.plain or ns.non_interactive or ns.json_out),
        )
        if ns.json_out:
            _print_result(out, json_out=True)
        return 0
    if cmd == "uninstall":
        out = run_uninstall()
        _print_result(out, json_out=True)
        return 0
    if cmd == "daemon":
        act = ns.daemon_action
        if act == "status":
            _print_result({"ok": True, "running": is_daemon_running()}, json_out=True)
            return 0
        if act == "start":
            ok = start_daemon_background()
            _print_result({"ok": ok, "running": is_daemon_running()}, json_out=True)
            return 0 if ok else 1
        if act == "stop":
            ok = stop_daemon()
            _print_result({"ok": ok, "running": is_daemon_running()}, json_out=True)
            return 0 if ok else 1
        if act == "restart":
            stop_daemon()
            ok = start_daemon_background()
            _print_result({"ok": ok, "running": is_daemon_running()}, json_out=True)
            return 0 if ok else 1
    if cmd == "resume":
        _print_result(send_request("resume", {"id": ns.handoff_id}), json_out=True)
        return 0
    if cmd == "hud":
        act = ns.hud_action
        if act == "state":
            _print_result(send_request("overlay_state", {}), json_out=True)
            return 0
        act_map = {
            "mute": "mute",
            "unmute": "unmute",
            "push-to-talk": "pushToTalk",
            "replay-greeting": "replayGreeting",
            "dismiss-greeting": "dismissGreeting",
        }
        _print_result(send_request("overlay_action", {"action": act_map[act]}), json_out=True)
        return 0

    if cmd == "status":
        return _dispatch_tool("status", {}, ns)
    if cmd == "context":
        args: dict[str, Any] = {"maxEvents": ns.max_events}
        if ns.since is not None:
            args["since"] = ns.since
        if ns.include:
            args["include"] = [x.strip() for x in ns.include.split(",") if x.strip()]
        if ns.window:
            args["window"] = ns.window
        return _dispatch_tool("context", args, ns)
    if cmd == "system":
        args = {"action": ns.action, "limit": ns.limit, "lines": ns.lines}
        if ns.pid is not None:
            args["pid"] = ns.pid
        if ns.filter:
            args["filter"] = ns.filter
        if ns.unit:
            args["unit"] = ns.unit
        return _dispatch_tool("system", args, ns)
    if cmd == "windows":
        args = {"action": ns.action, "workspace": ns.workspace, "raise": ns.do_raise, "force": ns.force}
        if ns.window:
            args["window"] = ns.window
        return _dispatch_tool("windows", args, ns)
    if cmd == "launch":
        args = {"target": ns.target, "waitSeconds": ns.wait, "workspace": ns.workspace, "raise": ns.do_raise}
        if ns.placement:
            args["placement"] = ns.placement
        return _dispatch_tool("launch", args, ns)
    if cmd == "snapshot":
        args = {"interactive": ns.interactive, "diff": ns.diff, "workspace": ns.workspace}
        if ns.window:
            args["window"] = ns.window
        if ns.find:
            args["find"] = ns.find
        if ns.ocr:
            args["ocr"] = ns.ocr
        return _dispatch_tool("snapshot", args, ns)
    if cmd == "window-input":
        args = {
            "action": ns.action,
            "requireBackground": ns.require_background,
            "resumeWhenIdle": ns.resume_when_idle,
            "raise": ns.do_raise,
        }
        for k in ("window", "ref", "selector", "text", "combo", "x", "y"):
            v = getattr(ns, k, None)
            if v is not None:
                args[k] = v
        return _dispatch_tool("window_input", args, ns)
    if cmd == "click":
        args = {"button": ns.button, "double": ns.double}
        for k in ("ref", "x", "y", "window"):
            v = getattr(ns, k, None)
            if v is not None:
                args[k] = v
        return _dispatch_tool("click", args, ns)
    if cmd == "fill":
        args = {"ref": ns.ref, "text": ns.text, "paste": ns.paste}
        if ns.window:
            args["window"] = ns.window
        return _dispatch_tool("fill", args, ns)
    if cmd == "type":
        args = {"text": ns.text, "paste": ns.paste}
        if ns.ref:
            args["ref"] = ns.ref
        if ns.window:
            args["window"] = ns.window
        return _dispatch_tool("type", args, ns)
    if cmd == "press":
        args = {"combo": ns.combo}
        if ns.window:
            args["window"] = ns.window
        return _dispatch_tool("press", args, ns)
    if cmd == "memory":
        args = {"action": ns.action, "limit": ns.limit, "raise": ns.do_raise, "resumeWhenIdle": ns.resume_when_idle}
        if ns.window:
            args["window"] = ns.window
        if ns.task:
            args["task"] = ns.task
        if ns.note:
            args["note"] = ns.note
        return _dispatch_tool("memory", args, ns)
    if cmd == "browser":
        args = {"action": ns.action}
        if ns.action == "navigate" and ns.arg1:
            args["url"] = ns.arg1
        elif ns.action == "click" and ns.arg1:
            args["ref"] = ns.arg1
        elif ns.action == "fill" and ns.arg1 and ns.arg2 is not None:
            args["ref"] = ns.arg1
            args["text"] = ns.arg2
        elif ns.action == "eval" and ns.arg1:
            args["expression"] = ns.arg1
        if ns.selector:
            args["selector"] = ns.selector
        if ns.port is not None:
            args["port"] = ns.port
        if ns.headed:
            args["headed"] = True
        return _dispatch_tool("browser", args, ns)
    if cmd == "voice":
        args = {"action": ns.action.replace("-", "_"), "wait": ns.wait, "duration": ns.duration, "persist": ns.persist}
        if ns.text:
            args["text"] = ns.text
        return _dispatch_tool("voice", args, ns)
    if cmd == "workspace":
        return _dispatch_tool("workspace", {"action": ns.action, "width": ns.width, "height": ns.height}, ns)
    if cmd == "clipboard":
        args = {"action": ns.action}
        if ns.text is not None:
            args["text"] = ns.text
        return _dispatch_tool("clipboard", args, ns)
    if cmd == "handoff":
        return _dispatch_tool("handoff", {"message": ns.message, "timeout": ns.timeout}, ns)
    if cmd == "wait-for":
        args = {"timeout": ns.timeout}
        if ns.text:
            args["text"] = ns.text
        if ns.text_gone:
            args["textGone"] = ns.text_gone
        if ns.app:
            args["app"] = ns.app
        if ns.event:
            args["event"] = ns.event
        if ns.since is not None:
            args["since"] = ns.since
        return _dispatch_tool("wait_for", args, ns)
    if cmd == "run-steps":
        return _dispatch_tool("run_steps", {"steps": json.loads(ns.steps_json)}, ns)

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
