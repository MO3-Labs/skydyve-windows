"""Zero-dependency Chrome DevTools Protocol (CDP) background browser controller for Skydyve."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from skydyve.config import BROWSER_PROFILE_DIR, SCREENSHOTS_DIR, ensure_dirs

DEFAULT_CDP_PORT = 9225
FORBIDDEN_CDP_METHODS = ("Page.bringToFront", "Target.activateTarget")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_BROWSER_CANDIDATES = (
    "chrome",
    "chrome.exe",
    "msedge",
    "msedge.exe",
    "brave",
    "brave.exe",
    "chromium",
    "chromium.exe",
    "google-chrome",
    "brave-browser",
    "chromium-browser",
)

_WINDOWS_BROWSER_SUBPATHS = (
    ("Google", "Chrome", "Application", "chrome.exe"),
    ("Microsoft", "Edge", "Application", "msedge.exe"),
    ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ("Chromium", "Application", "chrome.exe"),
)


class CDPError(RuntimeError):
    """Raised when CDP connection, WebSocket framing, or browser command execution fails."""


def encode_ws_frame(
    payload: bytes | str,
    opcode: int = 0x1,
    *,
    mask: bytes | None = None,
    fin: bool = True,
) -> bytes:
    """Encode a single RFC 6455 client-to-server WebSocket frame (masked by default)."""
    data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(data)
    header = bytearray([first])

    if mask is None:
        mask = os.urandom(4)
    elif len(mask) != 4:
        raise ValueError("WebSocket mask must be exactly 4 bytes")
    mask_bit = 0x80 if mask else 0x00

    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return bytes(header) + masked


def decode_ws_frame(data: bytes) -> tuple[int, bool, bytes, int]:
    """Decode one RFC 6455 WebSocket frame from a bytes buffer.

    Returns (opcode, fin, payload, bytes_consumed). Raises CDPError if truncated.
    """
    if len(data) < 2:
        raise CDPError("Incomplete WebSocket frame header")
    b0, b1 = data[0], data[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    offset = 2

    if length == 126:
        if len(data) < offset + 2:
            raise CDPError("Incomplete 16-bit WebSocket payload length")
        length = struct.unpack("!H", data[offset : offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(data) < offset + 8:
            raise CDPError("Incomplete 64-bit WebSocket payload length")
        length = struct.unpack("!Q", data[offset : offset + 8])[0]
        offset += 8

    mask_key = b""
    if masked:
        if len(data) < offset + 4:
            raise CDPError("Incomplete WebSocket mask key")
        mask_key = data[offset : offset + 4]
        offset += 4

    if len(data) < offset + length:
        raise CDPError("Incomplete WebSocket payload")
    payload = data[offset : offset + length]
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload, offset + length


def read_ws_frame(recv_exact: Callable[[int], bytes]) -> tuple[int, bool, bytes]:
    """Read a single RFC 6455 WebSocket frame using `recv_exact(n)`."""
    head = recv_exact(2)
    b0, b1 = head[0], head[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F

    if length == 126:
        length = struct.unpack("!H", recv_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(8))[0]

    mask_key = recv_exact(4) if masked else b""
    payload = recv_exact(length) if length > 0 else b""
    if masked and payload:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload


class _CDPWebSocket:
    """Minimal pure-stdlib RFC 6455 WebSocket client for localhost CDP endpoints."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._next_id = 1
        self._lock = threading.Lock()
        self._connect(ws_url, timeout)

    def _connect(self, ws_url: str, timeout: float) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise CDPError(f"Only ws:// CDP endpoints are supported, got: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        sock.sendall(req.encode("ascii"))

        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise CDPError("CDP WebSocket handshake closed unexpectedly")
            resp.extend(chunk)
            if len(resp) > 65536:
                sock.close()
                raise CDPError("CDP WebSocket handshake header too large")

        header_end = resp.index(b"\r\n\r\n") + 4
        header_text = bytes(resp[:header_end]).decode("latin-1")
        self._buf = bytearray(resp[header_end:])

        lines = header_text.split("\r\n")
        if not lines or " 101" not in lines[0]:
            sock.close()
            raise CDPError(f"CDP WebSocket upgrade failed: {lines[0] if lines else 'empty'}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            sock.close()
            raise CDPError("Invalid Sec-WebSocket-Accept from CDP endpoint")

        self._sock = sock

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CDPError("CDP WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _recv_message(self) -> str:
        assert self._sock is not None
        chunks: list[bytes] = []
        while True:
            opcode, fin, payload = read_ws_frame(self._recv_exact)
            if opcode == 0x8:  # Close
                raise CDPError("CDP WebSocket closed by browser")
            if opcode == 0x9:  # Ping -> Pong
                self._sock.sendall(encode_ws_frame(payload, opcode=0xA))
                continue
            if opcode == 0xA:  # Pong
                continue
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if method in FORBIDDEN_CDP_METHODS:
            raise CDPError(f"Refusing forbidden CDP method: {method}")
        with self._lock:
            if self._sock is None:
                raise CDPError("CDP WebSocket is not connected")
            if timeout is not None:
                self._sock.settimeout(timeout)
            msg_id = self._next_id
            self._next_id += 1
            payload = {"id": msg_id, "method": method, "params": params or {}}
            self._sock.sendall(encode_ws_frame(json.dumps(payload), opcode=0x1))

            while True:
                raw = self._recv_message()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") != msg_id:
                    continue
                if "error" in msg:
                    err = msg["error"]
                    detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise CDPError(f"CDP {method} failed: {detail}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    def close(self) -> None:
        with self._lock:
            sock = self._sock
            self._sock = None
            if sock is not None:
                try:
                    sock.sendall(encode_ws_frame(b"", opcode=0x8))
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass


def _find_windows_registry_browser(exe_name: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, None)
                if isinstance(val, str) and val.strip() and os.path.isfile(val.strip().strip('"')):
                    return val.strip().strip('"')
        except OSError:
            continue
    return None


def find_browser_binary(preferred: str | None = None) -> str | None:
    """Locate an installed Chromium-based browser binary (PATH, Windows Registry, Program Files, LocalAppData)."""
    if preferred:
        if os.path.isfile(preferred):
            return preferred
        found = shutil.which(preferred)
        if found:
            return found
    for name in _BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        for exe_name in ("chrome.exe", "msedge.exe", "brave.exe"):
            reg_path = _find_windows_registry_browser(exe_name)
            if reg_path:
                return reg_path
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for root in roots:
            if not root:
                continue
            for parts in _WINDOWS_BROWSER_SUBPATHS:
                cand = Path(root).joinpath(*parts)
                if cand.is_file():
                    return str(cand)
    return None


def _default_http_json(url: str, *, method: str = "GET", timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw


_SNAPSHOT_JS = r"""
((interactiveOnly, findQuery, maxItems) => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width >= 2 && rect.height >= 2;
  };
  const isInteractive = (el) => {
    const tag = el.tagName.toLowerCase();
    if (['a', 'button', 'input', 'select', 'textarea', 'summary', 'option'].includes(tag)) return true;
    const role = (el.getAttribute('role') || '').toLowerCase();
    if (['button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio', 'switch', 'tab', 'menuitem', 'combobox', 'option', 'slider'].includes(role)) return true;
    if (el.isContentEditable) return true;
    const ti = el.getAttribute('tabindex');
    if (ti !== null && parseInt(ti, 10) >= 0) return true;
    return false;
  };
  const labelFor = (el) => {
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (aria) return aria;
    const ph = (el.getAttribute('placeholder') || '').trim();
    if (ph) return ph;
    const title = (el.getAttribute('title') || '').trim();
    const txt = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
    if (el.tagName.toLowerCase() === 'input' && (el.type || '').toLowerCase() === 'password') {
      return ph || 'password';
    }
    return (txt || title || '').slice(0, 80);
  };
  const selector = interactiveOnly
    ? 'a, button, input, select, textarea, summary, [role], [contenteditable="true"], [tabindex]'
    : 'h1, h2, h3, h4, p, li, a, button, input, select, textarea, summary, label, [role], [contenteditable="true"], [tabindex]';
  document.querySelectorAll('[data-skydyve-ref]').forEach((n) => n.removeAttribute('data-skydyve-ref'));
  const needle = (findQuery || '').toLowerCase();
  const nodes = Array.from(document.querySelectorAll(selector));
  const lines = [];
  const refs = [];
  let idx = 1;
  let truncated = false;
  for (const el of nodes) {
    if (!isVisible(el)) continue;
    const inter = isInteractive(el);
    if (interactiveOnly && !inter) continue;
    const tag = el.tagName.toLowerCase();
    const role = (el.getAttribute('role') || tag).toLowerCase();
    const lbl = labelFor(el);
    if (!lbl && !inter) continue;
    if (needle && !(`${role} ${lbl} ${el.getAttribute('href') || ''}`.toLowerCase().includes(needle))) continue;
    if (lines.length >= maxItems) {
      truncated = true;
      break;
    }
    const rect = el.getBoundingClientRect();
    const cx = Math.round(rect.left + rect.width / 2);
    const cy = Math.round(rect.top + rect.height / 2);
    const ref = `b${idx++}`;
    el.setAttribute('data-skydyve-ref', ref);
    refs.push(ref);
    const extras = [];
    if (tag === 'input') extras.push(`type="${(el.type || 'text').toLowerCase()}"`);
    if (tag === 'a' && el.getAttribute('href')) extras.push(`href="${el.getAttribute('href').slice(0, 60)}"`);
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if ((el.type || '').toLowerCase() === 'password') {
        if (el.value) extras.push('value="<redacted>"');
      } else if (el.value) {
        extras.push(`value="${String(el.value).slice(0, 40).replace(/"/g, "'")}"`);
      }
    }
    const extraStr = extras.length ? ' ' + extras.join(' ') : '';
    const safeLbl = lbl.replace(/"/g, "'");
    lines.push(`  ${role} "${safeLbl}"${extraStr} [ref=${ref} x=${cx} y=${cy}]`);
  }
  return {
    title: document.title || '',
    url: location.href || '',
    lines,
    refs,
    count: refs.length,
    truncated,
  };
})
"""

_KEY_MAP: dict[str, tuple[str, str, int]] = {
    "enter": ("Enter", "Enter", 13),
    "return": ("Enter", "Enter", 13),
    "tab": ("Tab", "Tab", 9),
    "escape": ("Escape", "Escape", 27),
    "esc": ("Escape", "Escape", 27),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46),
    "space": (" ", "Space", 32),
    "arrowup": ("ArrowUp", "ArrowUp", 38),
    "up": ("ArrowUp", "ArrowUp", 38),
    "arrowdown": ("ArrowDown", "ArrowDown", 40),
    "down": ("ArrowDown", "ArrowDown", 40),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37),
    "left": ("ArrowLeft", "ArrowLeft", 37),
    "arrowright": ("ArrowRight", "ArrowRight", 39),
    "right": ("ArrowRight", "ArrowRight", 39),
    "home": ("Home", "Home", 36),
    "end": ("End", "End", 35),
    "pageup": ("PageUp", "PageUp", 33),
    "pagedown": ("PageDown", "PageDown", 34),
}


def _parse_key_combo(combo: str) -> tuple[str, str, int, int, str]:
    """Parse key combo like 'Control+Enter' into (key, code, vk, modifiers, text)."""
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("Empty key combo")
    modifiers = 0
    for mod in parts[:-1]:
        low = mod.lower()
        if low in ("alt", "option"):
            modifiers |= 1
        elif low in ("ctrl", "control"):
            modifiers |= 2
        elif low in ("meta", "super", "cmd", "command"):
            modifiers |= 4
        elif low == "shift":
            modifiers |= 8
    raw_key = parts[-1]
    mapped = _KEY_MAP.get(raw_key.lower())
    if mapped:
        key, code, vk = mapped
        text = "\r" if key == "Enter" else (" " if key == " " else "")
        return key, code, vk, modifiers, text
    if len(raw_key) == 1:
        ch = raw_key
        vk = ord(ch.upper())
        code = f"Key{ch.upper()}" if ch.isalpha() else (f"Digit{ch}" if ch.isdigit() else ch)
        text = ch if (modifiers & (1 | 2 | 4)) == 0 else ""
        return ch, code, vk, modifiers, text
    return raw_key, raw_key, 0, modifiers, ""


class BrowserManager:
    """Manages a background Chromium-based browser over pure-stdlib CDP."""

    def __init__(
        self,
        default_port: int = DEFAULT_CDP_PORT,
        profile_dir: Path | None = None,
        *,
        http_json: Callable[..., Any] | None = None,
        ws_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.default_port = int(default_port)
        self.profile_dir = Path(profile_dir) if profile_dir is not None else BROWSER_PROFILE_DIR
        self._http_json = http_json or _default_http_json
        self._ws_factory = ws_factory or (lambda url: _CDPWebSocket(url))
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[Any] | None = None
        self._owned = False
        self._port: int | None = None
        self._headless = True
        self._binary: str | None = None
        self._active_tab_id: str | None = None
        self._ws_pool: dict[str, Any] = {}
        self._event_client: BrowserEventClient | None = None

    def _base_url(self, port: int | None = None) -> str:
        p = port if port is not None else (self._port or self.default_port)
        return f"http://127.0.0.1:{p}"

    def _is_cdp_alive(self, port: int) -> bool:
        try:
            ver = self._http_json(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
            return isinstance(ver, dict) and bool(ver.get("Browser") or ver.get("webSocketDebuggerUrl"))
        except Exception:
            return False

    def _pick_free_port(self) -> int:
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _port_occupied_by_non_cdp(self, port: int) -> bool:
        try:
            ver = self._http_json(f"http://127.0.0.1:{port}/json/version", timeout=1.0)
            return not (isinstance(ver, dict) and bool(ver.get("Browser") or ver.get("webSocketDebuggerUrl")))
        except urllib.error.HTTPError:
            return True
        except Exception:
            return False

    def _wait_for_cdp(self, port: int, timeout: float = 10.0, *, stderr_fh: Any = None) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                ver = self._http_json(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
                if isinstance(ver, dict) and (ver.get("Browser") or ver.get("webSocketDebuggerUrl")):
                    return ver
            except Exception as exc:
                last_err = exc
            time.sleep(0.15)
        extra = ""
        if stderr_fh is not None:
            try:
                stderr_fh.seek(0)
                snippet = stderr_fh.read().decode("utf-8", errors="replace").strip()
                if snippet:
                    extra = f"; stderr: {snippet[:240]}"
            except Exception:
                pass
        raise CDPError(f"CDP endpoint on port {port} did not become ready within {timeout}s ({last_err}{extra})")

    def start(
        self,
        *,
        port: int | None = None,
        headless: bool = True,
        binary: str | None = None,
        url: str | None = None,
        wait_seconds: float = 10.0,
    ) -> dict[str, Any]:
        import tempfile

        with self._lock:
            explicit_port = port is not None
            target_port = int(port or self._port or self.default_port)
            if self._is_cdp_alive(target_port):
                self._port = target_port
                self._start_event_client()
                if url:
                    self.navigate(url)
                return {**self.status(), "alreadyRunning": True}

            if not explicit_port and self._port_occupied_by_non_cdp(target_port):
                target_port = self._pick_free_port()

            exe = find_browser_binary(binary)
            if not exe:
                raise CDPError(
                    "No Chromium-based browser found (tried google-chrome, brave-browser, chromium, chromium-browser)."
                )

            self.profile_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                exe,
                f"--remote-debugging-port={target_port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
            ]
            if headless:
                cmd.append("--headless=new")
            cmd.append(url or "about:blank")

            stderr_fh = tempfile.TemporaryFile()
            try:
                popen_kwargs: dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": stderr_fh,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = (
                        getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                    )
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kwargs)
                self._proc = proc
                self._owned = True
                self._port = target_port
                self._headless = bool(headless)
                self._binary = exe
                self._active_tab_id = None

                try:
                    self._wait_for_cdp(target_port, timeout=wait_seconds, stderr_fh=stderr_fh)
                except Exception:
                    self.stop()
                    raise
            finally:
                try:
                    stderr_fh.close()
                except Exception:
                    pass
            self._start_event_client()

            return {**self.status(), "started": True}

    def _start_event_client(self) -> None:
        """Attach the long-lived CDP event client so page events are never missed."""
        try:
            self.event_client.start()
        except Exception:
            pass

    def connect(self, port: int | None = None) -> dict[str, Any]:
        with self._lock:
            target_port = int(port or self.default_port)
            ver = self._wait_for_cdp(target_port, timeout=3.0)
            self._port = target_port
            self._owned = False
            self._proc = None
            self._headless = False
            self._start_event_client()
            return {
                **self.status(),
                "browser": ver.get("Browser"),
                "attached": True,
            }

    def _close_pooled_ws(self, tab_id: str | None = None) -> None:
        if tab_id is not None:
            ws = self._ws_pool.pop(tab_id, None)
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            return
        for ws in list(self._ws_pool.values()):
            try:
                ws.close()
            except Exception:
                pass
        self._ws_pool.clear()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._close_pooled_ws()
            client = self._event_client
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            proc = self._proc
            owned = self._owned
            self._proc = None
            self._owned = False
            self._port = None
            self._active_tab_id = None
            if proc is not None and owned:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
                return {"ok": True, "stopped": True, "owned": True, "backgroundSafe": True}
            return {"ok": True, "stopped": False, "detached": True, "backgroundSafe": True}

    def status(self) -> dict[str, Any]:
        with self._lock:
            port = self._port or self.default_port
            alive = self._port is not None and self._is_cdp_alive(self._port)
            tabs_count = 0
            if alive:
                try:
                    tabs_count = len(self._raw_pages())
                except Exception:
                    tabs_count = 0
            return {
                "ok": True,
                "backgroundSafe": True,
                "running": alive,
                "connected": alive,
                "owned": self._owned if alive else False,
                "headless": self._headless if alive else None,
                "port": port if alive else None,
                "defaultPort": self.default_port,
                "pid": self._proc.pid if (self._proc and self._proc.poll() is None and alive) else None,
                "binary": self._binary or find_browser_binary(),
                "profileDir": str(self.profile_dir),
                "tabsCount": tabs_count,
                "activeTabId": self._active_tab_id,
            }

    def _ensure_connected(self) -> int:
        if self._port is not None and self._is_cdp_alive(self._port):
            return self._port
        if self._is_cdp_alive(self.default_port):
            self._port = self.default_port
            return self._port
        raise CDPError("No CDP browser running. Call browser { action: 'start' } or navigate to a URL first.")

    def _raw_pages(self) -> list[dict[str, Any]]:
        port = self._ensure_connected()
        data = self._http_json(f"http://127.0.0.1:{port}/json/list", timeout=5.0)
        if not isinstance(data, list):
            return []
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]

    def tabs(self) -> dict[str, Any]:
        with self._lock:
            pages = self._raw_pages()
            active_id = self._active_tab_id
            if not active_id and pages:
                active_id = pages[0].get("id")
                self._active_tab_id = active_id
            out = [
                {
                    "id": p.get("id"),
                    "title": p.get("title", ""),
                    "url": p.get("url", ""),
                    "active": p.get("id") == active_id,
                }
                for p in pages
            ]
            return {"ok": True, "backgroundSafe": True, "tabs": out}

    def _resolve_page(self, tab_id: str | None = None) -> dict[str, Any]:
        pages = self._raw_pages()
        if not pages:
            created = self.open_tab("about:blank")
            pages = self._raw_pages()
            if not pages:
                raise CDPError(f"No open browser pages available (open_tab returned {created})")
        if tab_id:
            for p in pages:
                if p.get("id") == tab_id:
                    self._active_tab_id = tab_id
                    return p
            raise CDPError(f"Browser tab not found: {tab_id!r}")
        if self._active_tab_id:
            for p in pages:
                if p.get("id") == self._active_tab_id:
                    return p
        self._active_tab_id = pages[0].get("id")
        return pages[0]

    def _with_page_ws(self, tab_id: str | None, fn: Callable[[Any, dict[str, Any]], Any]) -> Any:
        page = self._resolve_page(tab_id)
        tid = str(page.get("id") or "")
        ws_url = page.get("webSocketDebuggerUrl")
        if not ws_url:
            raise CDPError(f"Tab {tid!r} does not expose a webSocketDebuggerUrl")
        last_exc: Exception | None = None
        for attempt in range(2):
            ws = self._ws_pool.get(tid) if tid else None
            reused = ws is not None
            if ws is None:
                ws = self._ws_factory(ws_url)
                if tid:
                    self._ws_pool[tid] = ws
            try:
                return fn(ws, page)
            except (CDPError, OSError) as exc:
                last_exc = exc
                self._close_pooled_ws(tid)
                if not reused or attempt == 1:
                    raise
        raise last_exc or CDPError("CDP WebSocket command failed")

    def _compact_tab(self, page: dict[str, Any], *, title: str | None = None, url: str | None = None) -> dict[str, Any]:
        return {
            "id": page.get("id"),
            "title": title if title is not None else page.get("title", ""),
            "url": url if url is not None else page.get("url", ""),
        }

    def _enable_focus_emulation(self, ws: Any) -> bool:
        """Enable per-tab focus emulation without activating the tab/window."""
        if getattr(ws, "_skydyve_focus_emulated", False):
            return True
        try:
            ws.send_command("Emulation.setFocusEmulationEnabled", {"enabled": True})
            try:
                setattr(ws, "_skydyve_focus_emulated", True)
            except Exception:
                pass
            return True
        except Exception:
            return False

    def resolve_tab_for_window(
        self,
        *,
        title: str = "",
        app: str = "",
        url: str = "",
        tab_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a bound desktop browser window to a background CDP tab without activating."""
        try:
            if tab_id:
                return self._resolve_page(str(tab_id))
            pages = self._raw_pages()
        except Exception:
            return None
        if not pages:
            return None
        if url:
            for p in pages:
                if str(p.get("url") or "") == url:
                    return p
        needle = (title or "").strip().lower()
        if needle:
            for p in pages:
                pt = str(p.get("title") or "").strip().lower()
                if pt and (needle in pt or pt in needle):
                    return p
            for p in pages:
                pu = str(p.get("url") or "").lower()
                if needle and needle in pu:
                    return p
        # A single page in Skydyve's own browser is a safe target.
        if len(pages) == 1:
            return pages[0]
        if self._active_tab_id:
            for p in pages:
                if p.get("id") == self._active_tab_id:
                    return p
        return None

    def window_capability(
        self,
        *,
        title: str = "",
        app: str = "",
        url: str = "",
        tab_id: str | None = None,
    ) -> dict[str, Any]:
        tab = self.resolve_tab_for_window(title=title, app=app, url=url, tab_id=tab_id)
        if tab is None:
            return {"available": False, "reason": "no-attached-cdp-tab"}
        return {
            "available": True,
            "tabId": tab.get("id"),
            "tab": self._compact_tab(tab),
        }

    def open_tab(self, url: str = "about:blank") -> dict[str, Any]:
        with self._lock:
            port = self._ensure_connected()
            encoded = urllib.parse.quote(url, safe=":/?&=#%+")
            endpoint = f"http://127.0.0.1:{port}/json/new?{encoded}"
            try:
                created = self._http_json(endpoint, method="PUT", timeout=5.0)
            except urllib.error.HTTPError:
                created = self._http_json(endpoint, method="GET", timeout=5.0)
            if not isinstance(created, dict) or not created.get("id"):
                raise CDPError(f"Unexpected response opening tab: {created!r}")
            self._active_tab_id = created["id"]
            return {
                "ok": True,
                "backgroundSafe": True,
                "tab": self._compact_tab(created),
            }

    def close_tab(self, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            port = self._ensure_connected()
            page = self._resolve_page(tab_id)
            tid = str(page["id"])
            self._close_pooled_ws(tid)
            self._http_json(f"http://127.0.0.1:{port}/json/close/{tid}", timeout=5.0)
            if self._active_tab_id == tid:
                self._active_tab_id = None
            return {"ok": True, "backgroundSafe": True, "closedTabId": tid}

    def navigate(
        self,
        url: str,
        *,
        tab_id: str | None = None,
        wait_seconds: float = 10.0,
    ) -> dict[str, Any]:
        with self._lock:
            if not url:
                raise ValueError("Provide a non-empty `url`.")
            if self._port is None or not self._is_cdp_alive(self._port):
                if not self._is_cdp_alive(self.default_port):
                    self.start(headless=True)
                else:
                    self._port = self.default_port

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                ws.send_command("Page.enable")
                ws.send_command("Page.navigate", {"url": url})
                deadline = time.monotonic() + max(0.5, wait_seconds)
                title = page.get("title", "")
                final_url = url
                while time.monotonic() < deadline:
                    try:
                        ev = ws.send_command(
                            "Runtime.evaluate",
                            {
                                "expression": "({ready: document.readyState, title: document.title, url: location.href})",
                                "returnByValue": True,
                            },
                            timeout=3.0,
                        )
                        val = (ev.get("result") or {}).get("value") or {}
                        if isinstance(val, dict):
                            title = val.get("title", title)
                            final_url = val.get("url", final_url)
                            if val.get("ready") in ("interactive", "complete") and final_url != "about:blank":
                                break
                    except Exception:
                        pass
                    time.sleep(0.15)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page, title=title, url=final_url),
                }

            return self._with_page_ws(tab_id, _do)

    def _eval_value(self, ws: Any, expression: str, *, await_promise: bool = True) -> Any:
        res = ws.send_command(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if res.get("exceptionDetails"):
            exc = res["exceptionDetails"]
            msg = exc.get("text") or str(exc)
            raise CDPError(f"JS evaluation error: {msg}")
        return (res.get("result") or {}).get("value")

    def snapshot(
        self,
        *,
        tab_id: str | None = None,
        interactive: bool = True,
        find: str | None = None,
        max_items: int = 100,
    ) -> dict[str, Any]:
        with self._lock:
            expr = f"{_SNAPSHOT_JS}({json.dumps(bool(interactive))}, {json.dumps(find or '')}, {int(max_items)})"

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                data = self._eval_value(ws, expr)
                if not isinstance(data, dict):
                    raise CDPError("Unexpected snapshot result from CDP")
                title = data.get("title", "")
                url = data.get("url", "")
                lines = data.get("lines") or []
                header = f'page "{title}" url="{url}" [tab={page.get("id")} source=cdp]'
                text = "\n".join([header, *lines]) if lines else header + "\n  (no matching elements)"
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page, title=title, url=url),
                    "text": text,
                    "refs": data.get("refs") or [],
                    "count": int(data.get("count", 0)),
                    "truncated": bool(data.get("truncated", False)),
                }

            return self._with_page_ws(tab_id, _do)

    def _locate_js_selector(self, ref: str | None, selector: str | None) -> str:
        if ref:
            return f'[data-skydyve-ref={json.dumps(str(ref))}]'
        if selector:
            return str(selector)
        raise ValueError("Provide `ref`, `selector`, or (`x`, `y`).")

    def click(
        self,
        *,
        ref: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
        tab_id: str | None = None,
        button: str = "left",
        double: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            btn = button.lower() if button.lower() in ("left", "right", "middle") else "left"
            click_count = 2 if double else 1

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                tx, ty = x, y
                if tx is None or ty is None:
                    css = self._locate_js_selector(ref, selector)
                    js = (
                        f"(() => {{"
                        f"  const el = document.querySelector({json.dumps(css)});"
                        f"  if (!el) return null;"
                        f"  el.scrollIntoView({{block: 'center', inline: 'center'}});"
                        f"  const r = el.getBoundingClientRect();"
                        f"  if (r.width === 0 && r.height === 0) {{ el.click(); return {{direct: true}}; }}"
                        f"  return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};"
                        f"}})()"
                    )
                    pos = self._eval_value(ws, js)
                    if not isinstance(pos, dict):
                        raise CDPError(f"Element not found: {ref or selector!r}")
                    if pos.get("direct"):
                        return {
                            "ok": True,
                            "backgroundSafe": True,
                            "focusEmulated": emulated,
                            "verified": True,
                            "method": "cdp-dom-click",
                            "tab": self._compact_tab(page),
                            "ref": ref,
                        }
                    tx, ty = float(pos["x"]), float(pos["y"])

                ws.send_command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tx, "y": ty})
                ws.send_command(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": tx, "y": ty, "button": btn, "clickCount": click_count},
                )
                ws.send_command(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": tx, "y": ty, "button": btn, "clickCount": click_count},
                )
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": True,
                    "method": "cdp-mouse",
                    "tab": self._compact_tab(page),
                    "ref": ref,
                    "x": round(tx, 1),
                    "y": round(ty, 1),
                }

            return self._with_page_ws(tab_id, _do)

    @staticmethod
    def _dispatch_char_sequential(ws: Any, text: str, *, delay_ms: float = 20.0) -> None:
        """Stream literal text character-by-character over CDP without bulk insert."""
        payload = str(text)
        total = len(payload)
        sleep_s = max(0.0, float(delay_ms)) / 1000.0
        for idx, ch in enumerate(payload):
            if ch in ("\n", "\r"):
                ws.send_command(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyDown",
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13,
                        "text": "\r",
                    },
                )
                ws.send_command(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13,
                    },
                )
            elif ch == "\t":
                # Use Input.insertText for literal tab characters so focus never jumps out of inputs/textareas.
                ws.send_command("Input.insertText", {"text": "\t"})
            else:
                ws.send_command("Input.insertText", {"text": ch})
            if sleep_s > 0 and idx + 1 < total:
                time.sleep(sleep_s)

    def fill(
        self,
        *,
        ref: str | None = None,
        selector: str | None = None,
        text: str = "",
        clear: bool = True,
        tab_id: str | None = None,
        sequential: bool = True,
        delay_ms: float = 20.0,
    ) -> dict[str, Any]:
        payload = str(text)
        with self._lock:
            css = self._locate_js_selector(ref, selector)
            if sequential and payload:
                focus_clear_js = (
                    f"(() => {{"
                    f"  const el = document.querySelector({json.dumps(css)});"
                    f"  if (!el) return {{ok: false}};"
                    f"  el.scrollIntoView({{block: 'center'}});"
                    f"  el.focus();"
                    f"  const shouldClear = {json.dumps(bool(clear))};"
                    f"  let existing = '';"
                    f"  if (el.isContentEditable) {{"
                    f"    if (shouldClear) el.textContent = '';"
                    f"    else {{"
                    f"      existing = String(el.textContent || '');"
                    f"      const r = document.createRange(); r.selectNodeContents(el); r.collapse(false);"
                    f"      const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);"
                    f"    }}"
                    f"  }} else {{"
                    f"    if (shouldClear) {{"
                    f"      const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
                    f"      const desc = Object.getOwnPropertyDescriptor(proto, 'value');"
                    f"      if (desc && desc.set) desc.set.call(el, ''); else el.value = '';"
                    f"      el.dispatchEvent(new Event('input', {{bubbles: true}}));"
                    f"    }} else {{"
                    f"      existing = String(el.value || '');"
                    f"      if (typeof el.setSelectionRange === 'function') {{"
                    f"        const n = existing.length; el.setSelectionRange(n, n);"
                    f"      }}"
                    f"    }}"
                    f"  }}"
                    f"  return {{ok: true, tag: el.tagName.toLowerCase(), existing}};"
                    f"}})()"
                )

                def _do_seq(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                    emulated = self._enable_focus_emulation(ws)
                    prep = self._eval_value(ws, focus_clear_js)
                    if not isinstance(prep, dict) or not prep.get("ok"):
                        raise CDPError(f"Input element not found: {ref or selector!r}")
                    existing = str(prep.get("existing") or "")
                    expected = payload if clear else (existing + payload)
                    self._dispatch_char_sequential(ws, payload, delay_ms=delay_ms)
                    verify_js = (
                        f"(() => {{"
                        f"  const el = document.querySelector({json.dumps(css)});"
                        f"  if (!el) return {{ok: false}};"
                        f"  el.dispatchEvent(new Event('change', {{bubbles: true}}));"
                        f"  const actual = el.isContentEditable ? String(el.textContent || '') : String(el.value || '');"
                        f"  return {{ok: true, verified: actual === {json.dumps(expected)}, length: actual.length}};"
                        f"}})()"
                    )
                    res = self._eval_value(ws, verify_js)
                    verified = bool(res.get("verified", True)) if isinstance(res, dict) else False
                    return {
                        "ok": True,
                        "backgroundSafe": True,
                        "focusEmulated": emulated,
                        "verified": verified,
                        "sequential": True,
                        "method": "cdp-fill",
                        "tab": self._compact_tab(page),
                        "ref": ref,
                        "length": len(payload),
                    }

                return self._with_page_ws(tab_id, _do_seq)

            js = (
                f"(() => {{"
                f"  const el = document.querySelector({json.dumps(css)});"
                f"  if (!el) return {{ok: false}};"
                f"  el.scrollIntoView({{block: 'center'}});"
                f"  el.focus();"
                f"  const val = {json.dumps(payload)};"
                f"  const shouldClear = {json.dumps(bool(clear))};"
                f"  let expected = val;"
                f"  let actual = '';"
                f"  if (el.isContentEditable) {{"
                f"    expected = shouldClear ? val : String(el.textContent || '') + val;"
                f"    el.textContent = expected;"
                f"    actual = String(el.textContent || '');"
                f"  }} else {{"
                f"    expected = shouldClear ? val : String(el.value || '') + val;"
                f"    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
                f"    const desc = Object.getOwnPropertyDescriptor(proto, 'value');"
                f"    if (desc && desc.set) desc.set.call(el, expected); else el.value = expected;"
                f"    actual = String(el.value || '');"
                f"  }}"
                f"  el.dispatchEvent(new Event('input', {{bubbles: true}}));"
                f"  el.dispatchEvent(new Event('change', {{bubbles: true}}));"
                f"  return {{ok: true, tag: el.tagName.toLowerCase(), verified: actual === expected, length: actual.length}};"
                f"}})()"
            )

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                res = self._eval_value(ws, js)
                if not isinstance(res, dict) or not res.get("ok"):
                    raise CDPError(f"Input element not found: {ref or selector!r}")
                verified = bool(res.get("verified", True))
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": verified,
                    "sequential": False,
                    "method": "cdp-fill",
                    "tab": self._compact_tab(page),
                    "ref": ref,
                    "length": len(payload),
                }

            return self._with_page_ws(tab_id, _do)

    def press(self, key: str, *, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            k, code, vk, modifiers, text = _parse_key_combo(key)

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                down_params: dict[str, Any] = {
                    "type": "keyDown",
                    "key": k,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                    "modifiers": modifiers,
                }
                if text:
                    down_params["text"] = text
                ws.send_command("Input.dispatchKeyEvent", down_params)
                ws.send_command(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                        "modifiers": modifiers,
                    },
                )
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": True,
                    "method": "cdp-key",
                    "key": key,
                    "tab": self._compact_tab(page),
                }

            return self._with_page_ws(tab_id, _do)

    def insert_text(self, text: str, *, tab_id: str | None = None, delay_ms: float = 20.0) -> dict[str, Any]:
        """Insert literal text sequentially into the page's focused element via CDP.

        Tab-scoped; never activates the tab or window. Focus emulation is enabled on the
        page target so DOM focus works while the OS window stays unfocused.
        """
        payload = str(text)
        with self._lock:
            read_js = (
                "(() => { const el = document.activeElement;"
                " if (!el) return {found: false, value: ''};"
                " let v = '';"
                " if ('value' in el) v = String(el.value || '');"
                " else v = String(el.innerText || el.textContent || '');"
                " return {found: true, tag: el.tagName ? el.tagName.toLowerCase() : '', value: v}; })()"
            )

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                before = self._eval_value(ws, read_js)
                self._dispatch_char_sequential(ws, payload, delay_ms=delay_ms)
                after = self._eval_value(ws, read_js)
                before_val = str((before or {}).get("value") or "") if isinstance(before, dict) else ""
                after_val = str((after or {}).get("value") or "") if isinstance(after, dict) else ""
                verified = bool(after_val == before_val + payload or payload in after_val)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": verified,
                    "sequential": True,
                    "method": "cdp-input-text",
                    "tab": self._compact_tab(page),
                    "length": len(payload),
                }

            return self._with_page_ws(tab_id, _do)

    def scroll(
        self,
        *,
        dx: float = 0.0,
        dy: float = 600.0,
        tab_id: str | None = None,
        ref: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if ref or selector:
                css = self._locate_js_selector(ref, selector)
                js = (
                    f"(() => {{ const el = document.querySelector({json.dumps(css)});"
                    f" if (!el) return {{ok: false}}; el.scrollIntoView({{block: 'center'}});"
                    f" const r = el.getBoundingClientRect();"
                    f" return {{ok: true, x: window.scrollX, y: window.scrollY, ex: r.left, ey: r.top}}; }})()"
                )
            elif x is not None and y is not None:
                js = (
                    f"(() => {{ const el = document.elementFromPoint({float(x)}, {float(y)});"
                    f" if (!el) return {{ok: false}};"
                    f" let p = el; while (p) {{ if (p.scrollHeight > p.clientHeight + 1) {{ p.scrollTop += {float(dy)}; p.scrollLeft += {float(dx)}; return {{ok: true, x: p.scrollLeft, y: p.scrollTop}}; }} p = p.parentElement; }}"
                    f" window.scrollBy({float(dx)}, {float(dy)}); return {{ok: true, x: window.scrollX, y: window.scrollY}}; }})()"
                )
            else:
                js = f"(() => {{ window.scrollBy({float(dx)}, {float(dy)}); return {{ok: true, x: window.scrollX, y: window.scrollY}}; }})()"

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                pos = self._eval_value(ws, js)
                ok = not isinstance(pos, dict) or bool(pos.get("ok", True))
                return {
                    "ok": bool(ok),
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": bool(ok),
                    "method": "cdp-scroll",
                    "tab": self._compact_tab(page),
                    "position": pos,
                }

            return self._with_page_ws(tab_id, _do)

    def hover(
        self,
        *,
        ref: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
        tab_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                tx, ty = x, y
                if tx is None or ty is None:
                    css = self._locate_js_selector(ref, selector)
                    js = (
                        f"(() => {{ const el = document.querySelector({json.dumps(css)}); if (!el) return null;"
                        f" el.scrollIntoView({{block: 'center', inline: 'center'}}); const r = el.getBoundingClientRect();"
                        f" return {{x: r.left + r.width / 2, y: r.top + r.height / 2}}; }})()"
                    )
                    pos = self._eval_value(ws, js)
                    if not isinstance(pos, dict):
                        raise CDPError(f"Element not found: {ref or selector!r}")
                    tx, ty = float(pos["x"]), float(pos["y"])
                ws.send_command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tx, "y": ty})
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": True,
                    "method": "cdp-hover",
                    "tab": self._compact_tab(page),
                    "ref": ref,
                    "x": round(tx, 1),
                    "y": round(ty, 1),
                }
            return self._with_page_ws(tab_id, _do)

    def drag(
        self,
        *,
        from_ref: str | None = None,
        to_ref: str | None = None,
        from_selector: str | None = None,
        to_selector: str | None = None,
        x1: float | None = None,
        y1: float | None = None,
        x2: float | None = None,
        y2: float | None = None,
        button: str = "left",
        tab_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            btn = button.lower() if button.lower() in ("left", "right", "middle") else "left"

            def _pos(ws: Any, rx: float | None, ry: float | None, ref: str | None, sel: str | None) -> tuple[float, float]:
                if rx is not None and ry is not None:
                    return float(rx), float(ry)
                css = self._locate_js_selector(ref, sel)
                js = (
                    f"(() => {{ const el = document.querySelector({json.dumps(css)}); if (!el) return null;"
                    f" el.scrollIntoView({{block: 'center', inline: 'center'}}); const r = el.getBoundingClientRect();"
                    f" return {{x: r.left + r.width / 2, y: r.top + r.height / 2}}; }})()"
                )
                pos = self._eval_value(ws, js)
                if not isinstance(pos, dict):
                    raise CDPError(f"Element not found: {ref or sel!r}")
                return float(pos["x"]), float(pos["y"])

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                emulated = self._enable_focus_emulation(ws)
                fx, fy = _pos(ws, x1, y1, from_ref, from_selector)
                tx, ty = _pos(ws, x2, y2, to_ref, to_selector)
                ws.send_command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fx, "y": fy})
                ws.send_command("Input.dispatchMouseEvent", {"type": "mousePressed", "x": fx, "y": fy, "button": btn, "clickCount": 1})
                for i in range(1, 9):
                    t = i / 8.0
                    ws.send_command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fx + (tx - fx) * t, "y": fy + (ty - fy) * t, "button": btn, "buttons": 1})
                ws.send_command("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": tx, "y": ty, "button": btn, "clickCount": 1})
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "focusEmulated": emulated,
                    "verified": True,
                    "method": "cdp-drag",
                    "tab": self._compact_tab(page),
                    "from": [round(fx, 1), round(fy, 1)],
                    "to": [round(tx, 1), round(ty, 1)],
                }
            return self._with_page_ws(tab_id, _do)

    def text(self, *, tab_id: str | None = None, max_chars: int = 8000) -> dict[str, Any]:
        with self._lock:
            js = (
                f"(() => {{"
                f"  const t = (document.body && document.body.innerText) ? document.body.innerText.trim() : '';"
                f"  return {{title: document.title || '', url: location.href || '', total: t.length, text: t.slice(0, {int(max_chars)})}};"
                f"}})()"
            )

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                res = self._eval_value(ws, js)
                if not isinstance(res, dict):
                    raise CDPError("Unexpected text result from CDP")
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page, title=res.get("title"), url=res.get("url")),
                    "text": res.get("text", ""),
                    "totalChars": int(res.get("total", 0)),
                    "truncated": int(res.get("total", 0)) > int(max_chars),
                }

            return self._with_page_ws(tab_id, _do)

    def eval(self, expression: str, *, tab_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if not expression:
                raise ValueError("Provide a non-empty `expression`.")

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                val = self._eval_value(ws, expression, await_promise=True)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page),
                    "value": val,
                }

            return self._with_page_ws(tab_id, _do)

    def screenshot(self, *, tab_id: str | None = None, output_path: Path | None = None) -> dict[str, Any]:
        with self._lock:
            ensure_dirs()
            target = (
                Path(output_path)
                if output_path is not None
                else SCREENSHOTS_DIR / f"browser-{int(time.time() * 1000)}.png"
            )
            target.parent.mkdir(parents=True, exist_ok=True)

            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                ws.send_command("Page.enable")
                res = ws.send_command("Page.captureScreenshot", {"format": "png"}, timeout=15.0)
                b64 = res.get("data")
                if not isinstance(b64, str) or not b64:
                    raise CDPError("CDP Page.captureScreenshot returned empty data")
                raw = base64.b64decode(b64)
                target.write_bytes(raw)
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "path": str(target),
                    "bytes": len(raw),
                    "tab": self._compact_tab(page),
                }

            return self._with_page_ws(tab_id, _do)


# ---------------------------------------------------------------------------
# Event-capable CDP connection, browser event client, DOM/AX helpers
# ---------------------------------------------------------------------------

_DOM_QUERY_JS = r"""
((selector, xpath, pierce, attrs, styles, maxNodes, visibleOnly) => {
  const out = [];
  const errors = [];
  let truncated = false;
  const roots = [];
  const collectRoots = (root, path) => {
    roots.push({root, path});
    if (!pierce) return;
    let nodes;
    try { nodes = root.querySelectorAll('*'); } catch (e) { return; }
    for (const el of nodes) {
      if (el.shadowRoot) collectRoots(el.shadowRoot, `${path} >> shadow(${el.tagName.toLowerCase()})`);
      const tag = el.tagName.toLowerCase();
      if (tag === 'iframe' || tag === 'frame') {
        try {
          if (el.contentDocument) collectRoots(el.contentDocument, `${path} >> iframe(${el.name || el.id || '?'})`);
        } catch (e) { errors.push('cross-origin-iframe'); }
      }
    }
  };
  collectRoots(document, 'document');
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 1 && r.height >= 1;
  };
  const safeText = (el) => {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'password') return '<redacted>';
    if (el.getAttribute && el.getAttribute('data-skydyve-password') === '1') return '<redacted>';
    let t = el.innerText || el.textContent || '';
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const v = el.value || '';
      t = type === 'password' ? '<redacted>' : v;
    }
    return String(t || '').replace(/\s+/g, ' ').trim().slice(0, 200);
  };
  let idx = 0;
  for (const {root, path} of roots) {
    let found = [];
    try {
      if (xpath) {
        const res = root.ownerDocument ? root.ownerDocument.evaluate(xpath, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null)
          : document.evaluate(xpath, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
        for (let i = 0; i < res.snapshotLength; i++) found.push(res.snapshotItem(i));
      } else if (selector) {
        found = Array.from(root.querySelectorAll(selector));
      }
    } catch (e) { errors.push(String(e).slice(0, 120)); continue; }
    for (const el of found) {
      if (out.length >= maxNodes) { truncated = true; break; }
      if (!el || el.nodeType !== 1) continue;
      const visible = isVisible(el);
      if (visibleOnly && !visible) continue;
      const rect = el.getBoundingClientRect();
      const attrObj = {};
      if (attrs && attrs.length) {
        for (const name of attrs) {
          if (name.toLowerCase() === 'value' && (el.type || '').toLowerCase() === 'password') { attrObj[name] = '<redacted>'; continue; }
          const v = el.getAttribute(name);
          if (v !== null) attrObj[name] = String(v).slice(0, 200);
        }
      } else {
        for (const a of Array.from(el.attributes || []).slice(0, 20)) {
          if (a.name === 'value' && (el.type || '').toLowerCase() === 'password') { attrObj[a.name] = '<redacted>'; continue; }
          attrObj[a.name] = String(a.value).slice(0, 160);
        }
      }
      const styleObj = {};
      if (styles && styles.length) {
        const cs = window.getComputedStyle(el);
        for (const sn of styles) styleObj[sn] = String(cs.getPropertyValue(sn) || '').slice(0, 120);
      }
      const tag = el.tagName.toLowerCase();
      out.push({
        ref: `dom${++idx}`,
        tag,
        role: (el.getAttribute('role') || tag).toLowerCase(),
        id: el.id || '',
        text: safeText(el),
        attrs: attrObj,
        styles: styleObj,
        rect: {x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height)},
        path: path,
        visible,
      });
    }
    if (truncated) break;
  }
  return {ok: true, matches: out, count: out.length, truncated, errors: Array.from(new Set(errors)).slice(0, 5)};
})
"""

_MUTATION_OBSERVER_JS = r"""
(() => {
  if (window.__skydyveMutationInstalled) return true;
  window.__skydyveMutationInstalled = true;
  let pending = 0;
  let added = 0;
  let removed = 0;
  let attrs = 0;
  let timer = null;
  const flush = () => {
    timer = null;
    try {
      if (typeof window.__skydyveMutation === 'function') {
        window.__skydyveMutation(JSON.stringify({path: location.href, added: added, removed: removed, attrs: attrs}));
      }
    } catch (e) {}
    added = 0; removed = 0; attrs = 0; pending = 0;
  };
  const schedule = () => {
    if (timer === null) timer = setTimeout(flush, 40);
  };
  try {
    const obs = new MutationObserver((records) => {
      for (const r of records.slice(0, 100)) {
        if (r.type === 'childList') {
          added += r.addedNodes ? r.addedNodes.length : 0;
          removed += r.removedNodes ? r.removedNodes.length : 0;
        } else if (r.type === 'attributes') {
          attrs += 1;
        }
        pending += 1;
      }
      schedule();
    });
    obs.observe(document.documentElement || document, {subtree: true, childList: true, attributes: true, characterData: false});
  } catch (e) {}
  return true;
})()
"""


class _CDPEventConnection:
    """Threaded CDP WebSocket: routes command responses by id, dispatches events."""

    def __init__(
        self,
        ws_url: str,
        *,
        on_event: Callable[[str, dict[str, Any], str | None], None] | None = None,
        label: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        import socket

        self.ws_url = ws_url
        self.label = label
        self._on_event = on_event
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._conn: _CDPWebSocket | None = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._closed = False
        self._reader: threading.Thread | None = None

    def connect(self) -> None:
        self._conn = _CDPWebSocket(self.ws_url, timeout=self._timeout)
        self._conn._connect(self.ws_url, self._timeout)
        self._sock = self._conn._sock
        self._reader = threading.Thread(target=self._read_loop, name=f"cdp-events-{self.label or 'conn'}", daemon=True)
        self._reader.start()

    @property
    def closed(self) -> bool:
        return self._closed

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            if self._closed:
                raise CDPError("CDP event connection closed")
            try:
                chunk = self._sock.recv(65536)
            except TimeoutError:
                # The underlying socket inherits the short connect timeout. An idle CDP
                # event stream is normal; keep waiting until data arrives or close().
                continue
            if not chunk:
                raise CDPError("CDP event connection socket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _recv_message(self) -> str:
        chunks: list[bytes] = []
        while True:
            opcode, fin, payload = read_ws_frame(self._recv_exact)
            if opcode == 0x8:
                raise CDPError("CDP event connection closed by browser")
            if opcode == 0x9:
                try:
                    assert self._sock is not None
                    self._sock.sendall(encode_ws_frame(payload, opcode=0xA))
                except OSError:
                    pass
                continue
            if opcode == 0xA:
                continue
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def _read_loop(self) -> None:
        while not self._closed:
            try:
                raw = self._recv_message()
            except Exception:
                break
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if "id" in msg:
                mid = msg.get("id")
                with self._pending_lock:
                    item = self._pending.pop(mid, None)
                if item is not None:
                    ev, box = item
                    box["msg"] = msg
                    ev.set()
            elif "method" in msg:
                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if self._on_event is not None:
                    try:
                        self._on_event(method, params, self.label)
                    except Exception:
                        pass
        self._closed = True
        with self._pending_lock:
            for ev, box in self._pending.values():
                box["error"] = CDPError("CDP connection closed")
                ev.set()
            self._pending.clear()

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        if self._closed or self._sock is None:
            raise CDPError("CDP event connection is not connected")
        with self._send_lock:
            mid = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            with self._pending_lock:
                self._pending[mid] = (ev, box)
            payload = {"id": mid, "method": method, "params": params or {}}
            try:
                self._sock.sendall(encode_ws_frame(json.dumps(payload), opcode=0x1))
            except OSError as exc:
                with self._pending_lock:
                    self._pending.pop(mid, None)
                raise CDPError(f"CDP {method} send failed: {exc}") from exc
        if not ev.wait(timeout if timeout is not None else self._timeout):
            with self._pending_lock:
                self._pending.pop(mid, None)
            raise CDPError(f"CDP {method} timed out")
        if "error" in box:
            raise box["error"]
        msg = box.get("msg") or {}
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise CDPError(f"CDP {method} failed: {detail}")
        result = msg.get("result")
        return result if isinstance(result, dict) else {}

    def close(self) -> None:
        self._closed = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.sendall(encode_ws_frame(b"", opcode=0x8))
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class BrowserEventClient:
    """Persistent CDP event client (separate sockets from sync command pool).

    Never calls Page.bringToFront or Target.activateTarget.
    """

    FORBIDDEN_METHODS = FORBIDDEN_CDP_METHODS

    def __init__(
        self,
        manager: "BrowserManager",
        *,
        callback: Callable[[dict[str, Any]], None] | None = None,
        max_events: int = 500,
        poll_interval: float = 0.6,
    ) -> None:
        self.manager = manager
        self._callback = callback
        self.max_events = max(20, int(max_events))
        self.poll_interval = max(0.1, float(poll_interval))
        self._lock = threading.RLock()
        self._manage_lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        self._browser_conn: _CDPEventConnection | None = None
        self._page_conns: dict[str, _CDPEventConnection] = {}
        self._inflight: dict[str, int] = {}
        self._port: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._methods_sent: list[str] = []

    # ------------------------------------------------------------ lifecycle
    def set_callback(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._callback = callback

    def start(self) -> bool:
        try:
            port = self.manager._ensure_connected()
        except Exception:
            return False
        self._port = port
        self._connect_browser(port)
        self._discover_pages(port)
        self._stop.clear()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._poll_loop, name="cdp-event-poller", daemon=True)
            self._thread.start()
        return bool(self._browser_conn or self._page_conns)

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                port = self._port or self.manager._port or self.manager.default_port
                if not self.manager._is_cdp_alive(port):
                    self._close_connections()
                    self._stop.wait(min(2.0, self.poll_interval * 3))
                    continue
                self._discover_pages(port)
            except Exception:
                pass
            self._stop.wait(self.poll_interval)

    def _connect_browser(self, port: int) -> None:
        with self._manage_lock:
            existing = self._browser_conn
            if existing is not None and not existing.closed:
                return
            if existing is not None:
                try:
                    existing.close()
                except Exception:
                    pass
                self._browser_conn = None
            try:
                ver = self.manager._http_json(f"http://127.0.0.1:{port}/json/version", timeout=3.0)
                ws_url = ver.get("webSocketDebuggerUrl") if isinstance(ver, dict) else None
                if not ws_url:
                    return
                conn = _CDPEventConnection(
                    ws_url,
                    on_event=lambda m, p, label: self._dispatch(m, p, label),
                    label="browser",
                )
                conn.connect()
                try:
                    self._send(conn, "Target.setDiscoverTargets", {"discover": True})
                    self._send(conn, "Browser.setDownloadBehavior", {"behavior": "default"})
                except Exception:
                    pass
                with self._lock:
                    self._browser_conn = conn
            except Exception:
                self._browser_conn = None

    def _discover_pages(self, port: int) -> None:
        with self._manage_lock:
            pages = self.manager._raw_pages()
            live_ids = {str(p.get("id")) for p in pages if p.get("id")}
            with self._lock:
                for tid in list(self._page_conns):
                    conn = self._page_conns[tid]
                    stale = tid not in live_ids or bool(getattr(conn, "closed", False))
                    if not stale:
                        continue
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self._page_conns.pop(tid, None)
                    if tid not in live_ids:
                        self._emit({"type": "tabClosed", "tabId": tid, "summary": f"tab closed {tid}"})
            for p in pages:
                tid = str(p.get("id") or "")
                if not tid:
                    continue
                with self._lock:
                    current = self._page_conns.get(tid)
                    if current is not None and not bool(getattr(current, "closed", False)):
                        continue
                ws_url = p.get("webSocketDebuggerUrl")
                if not ws_url:
                    continue
                try:
                    conn = _CDPEventConnection(
                        ws_url,
                        on_event=lambda m, pr, label, _tid=tid: self._dispatch(m, pr, _tid),
                        label=tid,
                    )
                    conn.connect()
                    self._setup_page(conn, p)
                    with self._lock:
                        self._page_conns[tid] = conn
                        self._emit(
                            {
                                "type": "tabCreated",
                                "tabId": tid,
                                "tab": {"id": tid, "title": p.get("title", ""), "url": p.get("url", "")},
                                "summary": f"tab attached {p.get('title', '')}",
                            }
                        )
                except Exception:
                    continue

    def _setup_page(self, conn: _CDPEventConnection, page: dict[str, Any]) -> None:
        for method, params in (
            ("Page.enable", {}),
            ("Runtime.enable", {}),
            ("Log.enable", {}),
            ("Network.enable", {}),
            ("DOM.enable", {}),
            ("Accessibility.enable", {}),
        ):
            try:
                self._send(conn, method, params)
            except Exception:
                pass
        try:
            self._send(conn, "Runtime.addBinding", {"name": "__skydyveMutation"})
        except Exception:
            pass
        try:
            self._send(
                conn,
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": _MUTATION_OBSERVER_JS},
            )
            self._send(
                conn,
                "Runtime.evaluate",
                {"expression": _MUTATION_OBSERVER_JS, "returnByValue": True},
            )
        except Exception:
            pass

    def _send(self, conn: _CDPEventConnection, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method in self.FORBIDDEN_METHODS:
            raise CDPError(f"Refusing forbidden CDP method: {method}")
        self._methods_sent.append(method)
        return conn.send(method, params)

    def methods_sent(self) -> list[str]:
        return list(self._methods_sent)

    def _close_connections(self) -> None:
        with self._lock:
            b = self._browser_conn
            self._browser_conn = None
            pages = list(self._page_conns.values())
            self._page_conns.clear()
        for c in [b, *pages]:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass

    def close(self) -> None:
        self._stop.set()
        self._close_connections()

    def stop(self) -> None:
        self.close()

    # ------------------------------------------------------------ events
    def _emit(self, ev: dict[str, Any]) -> None:
        ev.setdefault("ts", time.time())
        with self._lock:
            self._events.append(ev)
            if len(self._events) > self.max_events:
                del self._events[: len(self._events) - self.max_events]
            cb = self._callback
        if cb is not None:
            try:
                cb(ev)
            except Exception:
                pass

    def _dispatch(self, method: str, params: dict[str, Any], tab_id: str | None) -> None:
        tid = tab_id if tab_id and tab_id != "browser" else None
        ev: dict[str, Any] | None = None
        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId"):
                url = str(frame.get("url") or "")[:300]
                ev = {"type": "navigation", "tabId": tid, "url": url, "summary": f"navigated {url[:80]}"}
        elif method == "Runtime.bindingCalled":
            if params.get("name") == "__skydyveMutation":
                payload_raw = str(params.get("payload") or "{}")
                try:
                    data = json.loads(payload_raw)
                except json.JSONDecodeError:
                    data = {}
                ev = {
                    "type": "mutation",
                    "tabId": tid,
                    "url": str(data.get("path") or "")[:200],
                    "added": int(data.get("added") or 0),
                    "removed": int(data.get("removed") or 0),
                    "attrs": int(data.get("attrs") or 0),
                    "summary": f"dom mutation +{int(data.get('added') or 0)}/-{int(data.get('removed') or 0)}",
                }
        elif method == "Runtime.consoleAPICalled":
            if str(params.get("type") or "").lower() == "error":
                args = params.get("args") or []
                text = " ".join(str(a.get("value", a.get("description", ""))) for a in args if isinstance(a, dict))[:200]
                ev = {"type": "consoleError", "tabId": tid, "message": text, "summary": f"console error: {text[:80]}"}
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = str(details.get("text") or (details.get("exception") or {}).get("description") or "exception")[:200]
            ev = {"type": "exception", "tabId": tid, "message": text, "summary": f"exception: {text[:80]}"}
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if str(entry.get("level") or "").lower() in ("error", "warning"):
                text = str(entry.get("text") or "")[:200]
                ev = {"type": "consoleError", "tabId": tid, "level": entry.get("level"), "message": text, "summary": f"log {entry.get('level')}: {text[:80]}"}
        elif method == "Network.requestWillBeSent":
            with self._lock:
                self._inflight[tid or "?"] = self._inflight.get(tid or "?", 0) + 1
        elif method == "Network.loadingFinished":
            key = tid or "?"
            with self._lock:
                self._inflight[key] = max(0, self._inflight.get(key, 1) - 1)
                if self._inflight[key] == 0:
                    ev = {"type": "networkIdle", "tabId": tid, "summary": "network idle"}
        elif method == "Network.loadingFailed":
            key = tid or "?"
            with self._lock:
                self._inflight[key] = max(0, self._inflight.get(key, 1) - 1)
            ev = {
                "type": "requestFailed",
                "tabId": tid,
                "requestId": params.get("requestId"),
                "errorText": str(params.get("errorText") or "")[:160],
                "summary": f"request failed: {str(params.get('errorText') or '')[:80]}",
            }
        elif method == "Network.requestWillBeSentExtraInfo":
            return  # headers dropped by design
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            try:
                status = int(resp.get("status") or 0)
            except (TypeError, ValueError):
                status = 0
            if status >= 400:
                url = str(resp.get("url") or "")[:300]
                ev = {
                    "type": "responseError",
                    "tabId": tid,
                    "status": status,
                    "url": url,
                    "summary": f"HTTP {status} {url[:80]}",
                }
        elif method == "Page.javascriptDialogOpening":
            ev = {
                "type": "dialog",
                "tabId": tid,
                "dialogType": str(params.get("type") or "")[:40],
                "message": str(params.get("message") or "")[:200],
                "summary": f"js dialog {params.get('type')}: {str(params.get('message') or '')[:80]}",
            }
        elif method == "Browser.downloadWillBegin":
            suggested = str(params.get("suggestedFilename") or "")[:160]
            ev = {"type": "download", "tabId": tid, "filename": suggested, "summary": f"download {suggested}"}
        elif method == "Target.targetCreated":
            info = params.get("targetInfo") or {}
            if info.get("type") == "page":
                ev = {"type": "tabCreated", "tabId": info.get("targetId"), "tab": {"id": info.get("targetId"), "title": info.get("title", ""), "url": info.get("url", "")}, "summary": "tab created"}
        elif method == "Target.targetDestroyed":
            ev = {"type": "tabClosed", "tabId": params.get("targetId"), "summary": "tab closed"}
        if ev is not None:
            if tid and "tabId" not in ev:
                ev["tabId"] = tid
            self._emit(ev)

    def drain_events(self, *, since: float | None = None, clear: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                dict(e)
                for e in self._events
                if since is None or float(e.get("ts", 0.0)) > float(since)
            ]
            if clear:
                self._events.clear()
        return items


class _BrowserDomAxMixin:
    """DOM/AX/events methods mixed into BrowserManager (defined below for clarity)."""

    _event_client: BrowserEventClient | None

    @property
    def event_client(self) -> BrowserEventClient:
        with self._lock:
            if getattr(self, "_event_client", None) is None:
                self._event_client = BrowserEventClient(self)
            return self._event_client

    def dom(
        self,
        *,
        tab_id: str | None = None,
        selector: str | None = None,
        xpath: str | None = None,
        pierce: bool = True,
        attrs: list[str] | None = None,
        styles: list[str] | None = None,
        max_nodes: int = 50,
        visible_only: bool = True,
    ) -> dict[str, Any]:
        if not selector and not xpath:
            raise ValueError("Provide `selector` or `xpath` for browser dom.")
        max_nodes = max(1, min(200, int(max_nodes or 50)))
        expr = _DOM_QUERY_JS + (
            f"({json.dumps(selector or '')}, {json.dumps(xpath or '')}, {json.dumps(bool(pierce))}, "
            f"{json.dumps(list(attrs or []))}, {json.dumps(list(styles or []))}, {max_nodes}, {json.dumps(bool(visible_only))})"
        )
        with self._lock:
            def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
                data = self._eval_value(ws, expr)
                if not isinstance(data, dict):
                    raise CDPError("Unexpected DOM query result from CDP")
                matches = data.get("matches") or []
                return {
                    "ok": True,
                    "backgroundSafe": True,
                    "tab": self._compact_tab(page),
                    "count": int(data.get("count", len(matches))),
                    "truncated": bool(data.get("truncated", False)),
                    "matches": matches[:max_nodes],
                    "errors": data.get("errors") or [],
                }

            return self._with_page_ws(tab_id, _do)

    def ax(
        self,
        *,
        tab_id: str | None = None,
        max_nodes: int = 200,
        interactive_only: bool = False,
        find: str | None = None,
    ) -> dict[str, Any]:
        max_nodes = max(1, min(1000, int(max_nodes or 200)))
        needle = (find or "").strip().lower()

        def _do(ws: Any, page: dict[str, Any]) -> dict[str, Any]:
            ws.send_command("Accessibility.enable")
            res = ws.send_command("Accessibility.getFullAXTree", {})
            raw_nodes = res.get("nodes") if isinstance(res, dict) else []
            raw_nodes = raw_nodes if isinstance(raw_nodes, list) else []
            by_id: dict[str, dict[str, Any]] = {}
            children_map: dict[str, list[str]] = {}
            order: list[str] = []
            for node in raw_nodes:
                if not isinstance(node, dict):
                    continue
                nid = str(node.get("nodeId") or node.get("backendDOMNodeId") or len(order))
                role = ((node.get("role") or {}).get("value") if isinstance(node.get("role"), dict) else node.get("role")) or ""
                name = ((node.get("name") or {}).get("value") if isinstance(node.get("name"), dict) else node.get("name")) or ""
                val_raw = node.get("value")
                val = (val_raw.get("value") if isinstance(val_raw, dict) else val_raw)
                props: dict[str, Any] = {}
                for p in node.get("properties") or []:
                    if isinstance(p, dict) and p.get("name"):
                        pv = p.get("value") or {}
                        props[str(p["name"])] = pv.get("value") if isinstance(pv, dict) else pv
                role_s = str(role)
                if role_s.lower() in ("password", "textbox") and (props.get("protected") or role_s.lower() == "password"):
                    if val is not None:
                        val = "<redacted>"
                name_s = str(name or "").strip()
                role_low = role_s.lower()
                interactive_roles = {
                    "button", "link", "textbox", "checkbox", "radio", "combobox", "listbox",
                    "menuitem", "tab", "slider", "switch", "spinbutton", "searchbox", "option",
                }
                if interactive_only and role_low not in interactive_roles and not props.get("focusable"):
                    continue
                if needle and needle not in name_s.lower() and needle not in role_low:
                    continue
                if len(by_id) >= max_nodes:
                    break
                compact: dict[str, Any] = {
                    "nodeId": nid,
                    "role": role_s,
                    "name": name_s[:200],
                }
                if val not in (None, ""):
                    compact["value"] = str(val)[:200]
                for key in ("checked", "disabled", "focused", "selected", "expanded", "required", "invalid"):
                    if key in props and props[key] not in (None, False):
                        compact[key] = props[key] if not isinstance(props[key], (dict, list)) else str(props[key])[:80]
                bounds = None
                try:
                    if node.get("backendDOMNodeId") is not None:
                        box = ws.send_command("DOM.getBoxModel", {"backendNodeId": node["backendDOMNodeId"]})
                        content = (box.get("model") or {}).get("content") if isinstance(box, dict) else None
                        if isinstance(content, list) and len(content) >= 8:
                            xs = content[0::2]
                            ys = content[1::2]
                            bounds = {
                                "x": round(min(xs)),
                                "y": round(min(ys)),
                                "w": round(max(xs) - min(xs)),
                                "h": round(max(ys) - min(ys)),
                            }
                except Exception:
                    bounds = None
                if bounds is not None:
                    compact["bounds"] = bounds
                by_id[nid] = compact
                order.append(nid)
                for cid in node.get("childIds") or []:
                    children_map.setdefault(nid, []).append(str(cid))
                # Also infer parent links when childIds absent
            # Build tree from roots (nodes not referenced as children), fallback to flat list.
            child_ids = {c for cs in children_map.values() for c in cs}
            roots = [nid for nid in order if nid not in child_ids and by_id.get(nid, {}).get("role") not in ("none", "ignored")]

            def build(nid: str, depth: int = 0) -> dict[str, Any] | None:
                node = by_id.get(nid)
                if node is None or depth > 60:
                    return None
                out = dict(node)
                kids = [build(cid, depth + 1) for cid in children_map.get(nid, []) if cid in by_id]
                kids = [k for k in kids if k is not None]
                if kids:
                    out["children"] = kids
                return out

            tree = [t for t in (build(r) for r in roots[:50]) if t is not None]
            if not tree:
                tree = [dict(by_id[nid]) for nid in order[:max_nodes]]
            return {
                "ok": True,
                "backgroundSafe": True,
                "tab": self._compact_tab(page),
                "count": len(by_id),
                "truncated": len(raw_nodes) > max_nodes,
                "nodes": tree[:max_nodes],
            }

        with self._lock:
            return self._with_page_ws(tab_id, _do)

    def events(
        self,
        *,
        since: float | None = None,
        clear: bool = False,
        ensure_started: bool = True,
    ) -> dict[str, Any]:
        client = self.event_client
        if ensure_started:
            try:
                client.start()
            except Exception:
                pass
        items = client.drain_events(since=since, clear=clear)
        return {
            "ok": True,
            "backgroundSafe": True,
            "count": len(items),
            "events": items,
            "methodsSent": client.methods_sent()[-40:],
        }


# Attach DOM/AX/events methods to BrowserManager (defined above).
BrowserManager.event_client = _BrowserDomAxMixin.event_client  # type: ignore[attr-defined]
BrowserManager.dom = _BrowserDomAxMixin.dom  # type: ignore[attr-defined]
BrowserManager.ax = _BrowserDomAxMixin.ax  # type: ignore[attr-defined]
BrowserManager.events = _BrowserDomAxMixin.events  # type: ignore[attr-defined]
