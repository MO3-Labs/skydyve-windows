"""Layer 1: Core unit tests for Skydyve Windows running under Wine Python 3.12."""

from __future__ import annotations

import ctypes
import io
import json
import math
import os
import socket
import struct
import threading
from pathlib import Path

import pytest

from skydyve.a11y.ocr import encode_bmp_from_bgra, parse_tsv
from skydyve.backends.win32_keys import key_name_to_vk, parse_combo
from skydyve.browser_cdp import (
    BrowserManager,
    CDPError,
    FORBIDDEN_CDP_METHODS,
    decode_ws_frame,
    encode_ws_frame,
    find_browser_binary,
)
from skydyve.config import DEFAULT_SETTINGS, _atomic_write_text, load_settings, save_settings
from skydyve.installer import configure_mcp_clients, generate_logo_ico, install_skills
from skydyve.mcp_server import SKILL_URI, handle_message
from skydyve.memory import SessionMemory
from skydyve.overlay import (
    HUD_HEIGHT,
    HUD_WIDTH,
    clamp_hud_position,
    get_hex_layout,
    hit_test_control_button,
    hit_test_hud,
    point_in_hex,
)
from skydyve.placement import PlacementPolicy, ZOrderMeter, compute_occluded
from skydyve.tools import TOOL_SCHEMAS
from skydyve.user_guard import UserActiveError, UserPriorityGuard
from skydyve.voice import CHUNK_BYTES, compute_rms_s16le, record_utterance, strip_wake_word
from skydyve.win32.types import GUID, INPUT, LASTINPUTINFO, WAVEFORMATEX
from skydyve.window_registry import StableWindowRegistry
from skydyve.wm.base import WmWindow


def test_win64_struct_sizes() -> None:
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(INPUT) == 40
    assert ctypes.sizeof(LASTINPUTINFO) == 8
    assert ctypes.sizeof(WAVEFORMATEX) == 18
    assert ctypes.sizeof(GUID) == 16


def test_atomic_settings_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "settings.json"
    st = dict(DEFAULT_SETTINGS)
    st["hudX"] = 123
    st["hudY"] = 45
    save_settings(st, p)
    loaded = load_settings(p)
    assert loaded["hudX"] == 123
    assert loaded["hudY"] == 45
    assert loaded["zOrderPolicy"] == "background"
    _atomic_write_text(tmp_path / "test.txt", "hello-windows\n")
    assert (tmp_path / "test.txt").read_text(encoding="utf-8") == "hello-windows\n"


def test_win32_key_combos() -> None:
    mods, vk = parse_combo("Control+Shift+t")
    assert 0x11 in mods and 0x10 in mods and vk == ord("T")
    mods2, vk2 = parse_combo("Alt+F4")
    assert mods2 == [0x12] and vk2 == 0x73
    vk_ret, _ = key_name_to_vk("Return")
    assert vk_ret == 0x0D


def test_placement_policy_and_occlusion() -> None:
    pol = PlacementPolicy({"zOrderPolicy": "background", "backgroundPlacement": "below"})
    assert pol.background is True
    assert pol.resolve_launch_placement({}) == "below"
    assert pol.resolve_launch_placement({"workspace": True}) == "hidden"
    refusal = pol.gate_raise("windows.focus", {})
    assert refusal is not None and refusal["needsForeground"] is True
    assert pol.gate_raise("windows.focus", {"raise": True}) is None

    w1 = WmWindow(wm_id="0x1", rect=(0, 0, 800, 600), stack_index=0, focused=True)
    w2 = WmWindow(wm_id="0x2", rect=(100, 100, 400, 300), stack_index=1, focused=False)
    w3 = WmWindow(wm_id="0x3", rect=(900, 0, 300, 300), stack_index=2, focused=False)
    assert compute_occluded([w1, w2, w3], "0x2") is True
    assert compute_occluded([w1, w2, w3], "0x3") is False


def test_user_priority_guard_yield_and_idle_resume() -> None:
    now = [100.0]
    idle = [200]  # user active

    def clock() -> float:
        return now[0]

    def sleeper(dt: float) -> None:
        now[0] += dt

    guard = UserPriorityGuard(
        idle_provider=lambda: idle[0],
        clock=clock,
        sleeper=sleeper,
        idle_threshold_ms=2000,
        yield_wait_seconds=0.3,
    )
    with pytest.raises(UserActiveError):
        guard.ensure_user_idle()
    guard.ensure_user_idle(force=True)

    # Idle-resume aborts immediately if idle counter resets (user returned)
    seq = iter([5000, 6000, 100])
    guard2 = UserPriorityGuard(
        idle_provider=lambda: next(seq, 100),
        clock=clock,
        sleeper=sleeper,
    )
    ready, cur, returned = guard2.wait_until_idle(10000, timeout_seconds=2.0)
    assert ready is False and returned is True and cur == 100


def test_memory_isolation_and_redaction(tmp_path: Path) -> None:
    mem = SessionMemory(session_path=tmp_path / "session.json", history_path=tmp_path / "history.jsonl")
    with mem.context({"agent": "claude", "session": "s1", "run": "r1"}):
        mem.set_target({"id": "w1", "title": "App1"})
        mem.record("fill", {"password": "super-secret-value", "text": "hello"}, {"ok": True})
        assert mem.get_target()["id"] == "w1"
        ev = mem.list_events(limit=1)[0]
        assert "super-secret-value" not in json.dumps(ev)
    with mem.context({"agent": "codex", "session": "s2", "run": "r2"}):
        mem.set_target({"id": "w2", "title": "App2"})
        assert mem.get_target()["id"] == "w2"
    with mem.context({"agent": "claude", "session": "s1", "run": "r1"}):
        assert mem.get_target()["id"] == "w1"


def test_mcp_protocol_27_tools() -> None:
    assert len(TOOL_SCHEMAS) == 27
    init = handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert init is not None and init["result"]["serverInfo"]["name"] == "skydyve"
    lst = handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert lst is not None and len(lst["result"]["tools"]) == 27
    sk = handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": SKILL_URI}})
    assert sk is not None and "Skydyve for Windows" in sk["result"]["contents"][0]["text"]
    call = handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "status", "arguments": {}}},
        dispatcher=lambda name, args: {"ok": True, "tool": name},
    )
    assert call is not None and call["result"]["isError"] is False


def test_cdp_ws_framing_and_forbidden_methods() -> None:
    frame = encode_ws_frame('{"id":1,"method":"Runtime.evaluate"}', mask=b"\x12\x34\x56\x78")
    op, fin, payload, consumed = decode_ws_frame(frame)
    assert op == 0x1 and fin is True and consumed == len(frame)
    assert json.loads(payload.decode("utf-8"))["method"] == "Runtime.evaluate"
    assert "Page.bringToFront" in FORBIDDEN_CDP_METHODS
    assert "Target.activateTarget" in FORBIDDEN_CDP_METHODS
    mgr = BrowserManager()
    assert callable(find_browser_binary)
    assert mgr.status()["running"] is False


def test_voice_vad_and_wake_word(tmp_path: Path) -> None:
    # Build synthetic 16 kHz PCM stream: 200ms silence + 500ms tone + 1400ms silence
    silence = b"\x00\x00" * (CHUNK_BYTES // 2)
    tone_samples = [int(8000 * math.sin(2 * math.pi * 440 * i / 16000.0)) for i in range(CHUNK_BYTES // 2)]
    tone = struct.pack(f"<{len(tone_samples)}h", *tone_samples)
    assert compute_rms_s16le(tone) > 4000.0
    stream = io.BytesIO(silence * 2 + tone * 5 + silence * 15)
    out_wav = tmp_path / "utt.wav"
    res = record_utterance(
        output_path=out_wav,
        pcm_stream=stream,
        energy_threshold=450.0,
        silence_seconds=1.0,
        timeout=3.0,
    )
    assert res["ok"] is True and res["speechDetected"] is True and out_wav.is_file()
    matched, cmd = strip_wake_word("skydyve check status", "skydyve")
    assert matched is True and "check status" in cmd


def test_ocr_tsv_and_bmp_encoder() -> None:
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t20\t40\t16\t92.5\tSave\n"
        "5\t1\t1\t1\t1\t2\t56\t20\t36\t16\t91.0\tFile\n"
    )
    items = parse_tsv(tsv, min_conf=45.0, offset=(100, 200))
    assert len(items) == 1 and items[0].text == "Save File" and items[0].x == 110 and items[0].y == 220
    bmp = encode_bmp_from_bgra(bytes([255, 0, 0, 255] * 4), 2, 2)
    assert bmp[:2] == b"BM" and len(bmp) > 54


def test_hud_geometry_and_hit_testing() -> None:
    layout = get_hex_layout(HUD_WIDTH)
    assert len(layout) == 8
    for h in layout:
        assert point_in_hex(h["cx"], h["cy"], h["cx"], h["cy"], h["r"]) is True
        assert hit_test_hud(h["cx"], h["cy"], collapsed=False) == h["id"]
    # Top-left corner of HUD bounding box is outside all hexagons -> gap (None -> HTTRANSPARENT)
    assert hit_test_hud(2.0, 2.0, collapsed=False) is None
    # Control button hit-test
    ctrl = next(h for h in layout if h["id"] == "controls")
    assert hit_test_control_button(ctrl["cx"], ctrl["cy"], voice_listening=True) == "pushToTalk"
    assert hit_test_control_button(ctrl["cx"], ctrl["cy"] - 23.0, voice_listening=True) == "mute"
    assert hit_test_control_button(ctrl["cx"], ctrl["cy"] - 23.0, voice_listening=False) == "unmute"
    cx, cy = clamp_hud_position(5000, -50, (0, 0, 1920, 1040))
    assert cx == 1920 - HUD_WIDTH and cy == 0


def test_installer_mcp_wiring_and_ico(tmp_path: Path) -> None:
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".gemini").mkdir()
    res = configure_mcp_clients(agents=["cursor", "gemini"], check_only=False, home_dir=tmp_path)
    assert res["ok"] is True
    assert res["agents"]["cursor"]["configured"] is True
    assert res["agents"]["gemini"]["configured"] is True
    sk = install_skills(home_dir=tmp_path)
    assert sk["ok"] is True and len(sk["installed"]) >= 1
    ico = tmp_path / "skydyve.ico"
    assert generate_logo_ico(ico, size=48) is True
    raw = ico.read_bytes()
    assert raw[:4] == b"\x00\x00\x01\x00" and len(raw) > 200
