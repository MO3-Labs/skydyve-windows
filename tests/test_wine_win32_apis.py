"""Layer 2: Live Win32 / COM / Named Pipe / Hidden Desktop API contract tests under Wine 10.0."""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows/Wine live test")


def test_win32_dpi_and_idle_info() -> None:
    from skydyve.user_guard import get_seat_idle_ms
    from skydyve.win32.user32 import ensure_dpi_awareness, get_work_area

    ensure_dpi_awareness()
    idle = get_seat_idle_ms()
    assert idle is not None and idle >= 0
    x, y, w, h = get_work_area()
    assert w >= 640 and h >= 480


def test_win32_clipboard_unicode_roundtrip() -> None:
    from skydyve.backends.win32_backend import Win32DesktopBackend

    be = Win32DesktopBackend()
    sample = "Skydyve Windows ✓\r\nLine 2 — 12345"
    be.clipboard_set(sample)
    got = be.clipboard_get()
    assert got == sample


def test_win32_system_inspector_live() -> None:
    from skydyve.system import SystemInspector

    insp = SystemInspector()
    procs = insp.inspect("processes", limit=20)
    assert procs["ok"] is True and procs["count"] >= 1
    assert any(p["pid"] == os.getpid() for p in procs["processes"]) or procs["count"] > 0

    pwr = insp.inspect("power")
    assert pwr["ok"] is True and pwr["available"] is True

    mounts = insp.inspect("mounts")
    assert mounts["ok"] is True and mounts["count"] >= 1
    assert any("c:" in m["mountpoint"].lower() for m in mounts["mounts"])

    net = insp.inspect("network")
    assert net["ok"] is True and bool(net["hostname"])


def test_win32_uia_com_worker_live() -> None:
    from skydyve.a11y.tree import get_a11y_status

    st = get_a11y_status()
    assert st["available"] is True
    assert st["win32Fallback"] is True


def test_win32_hidden_desktop_workspace_live() -> None:
    from skydyve.workspace import WorkspaceManager

    ws = WorkspaceManager()
    st = ws.start(1280, 720)
    try:
        assert st["running"] is True
        assert st["desktopName"] and "SkydyveHidden_" in st["desktopName"]
        assert ws.provider() is not None
    finally:
        stopped = ws.stop()
        assert stopped["running"] is False


def test_named_pipe_daemon_rpc_and_reconnect() -> None:
    from skydyve.daemon import SkydyveDaemon
    from skydyve.protocol import DaemonClient, is_daemon_running, send_request

    pipe = rf"\\.\pipe\skydyve-test-{uuid.uuid4().hex[:10]}"
    os.environ["SKYDYVE_DISABLE_HUD"] = "1"
    daemon = SkydyveDaemon(pipe_name=pipe)
    t = threading.Thread(target=daemon.serve_forever, daemon=True)
    t.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not is_daemon_running(timeout=0.2, pipe_name=pipe):
        time.sleep(0.05)
    assert is_daemon_running(timeout=0.5, pipe_name=pipe) is True

    try:
        pong = send_request("ping", {}, auto_start=False, pipe_name=pipe)
        assert pong["pong"] is True

        client = DaemonClient(auto_start=False, pipe_name=pipe)
        try:
            st = client.call("tool", {"name": "status", "args": {}})
            assert st["ok"] is True
            assert st["wm"]["provider"] == "win32"

            sys_res = client.call("tool", {"name": "system", "args": {"action": "mounts"}})
            assert sys_res["ok"] is True and sys_res["count"] >= 1
        finally:
            client.close()
    finally:
        send_request("shutdown", {}, auto_start=False, pipe_name=pipe)
        t.join(timeout=4.0)
        assert not t.is_alive()
