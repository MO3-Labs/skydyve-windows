"""Layer 3: Live Dual-Window Focus-Free Win32 GUI E2E integration test under Wine 10.0 + Xvfb."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows/Wine live GUI test")


def test_dual_window_focus_free_e2e() -> None:
    from skydyve.backends.win32_backend import Win32DesktopBackend
    from skydyve.daemon import SkydyveDaemon
    from skydyve.protocol import DaemonClient, is_daemon_running, send_request
    from skydyve.win32.user32 import user32

    assert user32 is not None
    fixture = str(Path(__file__).resolve().parent / "wine_fixture_app.py")
    pipe = rf"\\.\pipe\skydyve-e2e-{uuid.uuid4().hex[:10]}"
    os.environ["SKYDYVE_DISABLE_HUD"] = "1"

    # 1. Launch User Active Window A in foreground
    proc_a = subprocess.Popen([sys.executable, fixture, "User Active Window A", "60", "60"])
    daemon = SkydyveDaemon(pipe_name=pipe)
    d_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    d_thread.start()

    target_pid: int = 0
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and not is_daemon_running(timeout=0.2, pipe_name=pipe):
            time.sleep(0.05)
        assert is_daemon_running(timeout=0.5, pipe_name=pipe)

        client = DaemonClient(auto_start=False, pipe_name=pipe)
        try:
            # Wait for User Active Window A to appear
            win_a = None
            for _ in range(40):
                wl = client.call("tool", {"name": "windows", "args": {"action": "list"}})
                for w in wl.get("windows") or []:
                    if "User Active Window A" in (w.get("title") or ""):
                        win_a = w
                        break
                if win_a:
                    break
                time.sleep(0.1)
            assert win_a is not None, "User Active Window A failed to appear"

            # Explicitly focus Window A as the simulated active user window
            client.call("tool", {"name": "windows", "args": {"action": "focus", "window": win_a["id"], "raise": True, "force": True}})
            time.sleep(0.15)
            fg_before = int(user32.GetForegroundWindow() or 0)
            assert fg_before != 0

            # Seed clipboard & record cursor pos to verify zero interference
            be = Win32DesktopBackend()
            sentinel_clip = "USER-CLIPBOARD-SENTINEL-999"
            be.clipboard_set(sentinel_clip)
            cursor_before = be.cursor_pos()

            # 2. Launch Target Window B BELOW user's active window
            ln = client.call(
                "tool",
                {
                    "name": "launch",
                    "args": {
                        "target": sys.executable,
                        "args": [fixture, "Target Background App B", "140", "140"],
                        "placement": "below",
                        "waitSeconds": 5.0,
                    },
                },
            )
            assert ln["ok"] is True
            target_pid = int(ln["pid"])
            assert ln["placement"] == "below"
            assert ln["window"] is not None
            win_b_id = ln["window"]["id"]

            # 3. Take semantic snapshot of bound Target Window B
            snap = client.call("tool", {"name": "snapshot", "args": {"window": win_b_id}})
            assert snap.get("ok", True) is not False
            text_out = str(snap.get("text") or "")
            assert "Run Action" in text_out
            assert "Clicks: 0" in text_out

            # Extract refs for EDIT, BUTTON, LISTBOX, SLIDER from snapshot text
            edit_ref = btn_ref = list_ref = slider_ref = None
            for line in text_out.splitlines():
                if "ref=e" not in line:
                    continue
                ref_tok = line.split("ref=")[1].split()[0].rstrip("]")
                low = line.lower()
                if "text" in low and edit_ref is None and "edit" in low:
                    edit_ref = ref_tok
                elif "run action" in low and btn_ref is None:
                    btn_ref = ref_tok
                elif 'list item "gamma"' in low and list_ref is None:
                    list_ref = ref_tok
                elif "slider" in low and slider_ref is None:
                    slider_ref = ref_tok

            assert edit_ref is not None, f"Missing edit ref in:\n{text_out}"
            assert btn_ref is not None, f"Missing button ref in:\n{text_out}"
            assert list_ref is not None, f"Missing listbox item ref in:\n{text_out}"
            assert slider_ref is not None, f"Missing slider ref in:\n{text_out}"

            # 4. Focus-free sequential fill into Window B's EDIT control
            fill_res = client.call(
                "tool",
                {"name": "fill", "args": {"ref": edit_ref, "text": "hello windows", "delayMs": 5}},
            )
            assert fill_res["ok"] is True
            assert fill_res["backgroundSafe"] is True
            assert fill_res.get("readback") == "hello windows"

            # 5. Focus-free click on Window B's BUTTON control
            clk_res = client.call("tool", {"name": "click", "args": {"ref": btn_ref}})
            assert clk_res["ok"] is True
            assert clk_res["backgroundSafe"] is True
            time.sleep(0.1)

            # Verify click counter incremented via fresh snapshot!
            snap2 = client.call("tool", {"name": "snapshot", "args": {"window": win_b_id}})
            assert "Clicks: 1" in str(snap2.get("text") or "")

            # 6. Focus-free ListBox select & Trackbar set_value
            sel_res = client.call("tool", {"name": "select", "args": {"ref": list_ref}})
            assert sel_res["ok"] is True and sel_res["backgroundSafe"] is True

            val_res = client.call("tool", {"name": "set_value", "args": {"ref": slider_ref, "value": 75}})
            assert val_res["ok"] is True and val_res["value"] == 75.0

            # 7. STRICT ZERO-INTERFERENCE ASSERTIONS
            assert int(user32.GetForegroundWindow() or 0) == fg_before, "Foreground window was stolen!"
            assert be.clipboard_get() == sentinel_clip, "User clipboard was modified!"
            assert be.cursor_pos() == cursor_before, "Real mouse pointer moved!"
        finally:
            client.close()
    finally:
        try:
            send_request("shutdown", {}, auto_start=False, pipe_name=pipe)
        except Exception:
            pass
        d_thread.join(timeout=4.0)
        proc_a.terminate()
        try:
            proc_a.wait(timeout=2.0)
        except Exception:
            proc_a.kill()
        if target_pid:
            from skydyve.win32.kernel32 import terminate_pid

            terminate_pid(target_pid)
