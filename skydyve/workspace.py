"""Isolated Windows hidden desktop workspace using CreateDesktopW + STARTUPINFO.lpDesktop."""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
from ctypes import wintypes
from typing import Any

from skydyve.backends.base import BackendError
from skydyve.backends.win32_backend import Win32DesktopBackend
from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import is_valid_handle, kernel32, pid_alive, terminate_pid
from skydyve.win32.types import DESKTOP_ALL, PROCESS_INFORMATION, STARTF_USESHOWWINDOW, STARTUPINFOW, SW_SHOWNORMAL
from skydyve.win32.user32 import user32
from skydyve.wm.win32_wm import Win32WmProvider


class WorkspaceManager:
    """Manages an isolated hidden Windows desktop (CreateDesktopW) invisible to the user."""

    def __init__(self, *, auto_restart: bool | None = None, restart_delay: float = 0.5) -> None:
        del auto_restart, restart_delay
        self._lock = threading.RLock()
        self._hdesk: int = 0
        self.desktop_name: str | None = None
        self.display: str | None = None  # Compatibility alias for status/context
        self.size: tuple[int, int] | None = None
        self.backend: Win32DesktopBackend | None = None
        self.wm_provider: Win32WmProvider | None = None
        self._tracked_pids: set[int] = set()

    @staticmethod
    def is_available() -> dict[str, bool]:
        ok = bool(IS_WINDOWS and user32 is not None)
        return {"createDesktop": ok, "win32": ok}

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._hdesk and self.desktop_name)

    def start(self, width: int = 1920, height: int = 1080) -> dict[str, Any]:
        with self._lock:
            if self.is_running():
                return self.status()
            if not IS_WINDOWS or user32 is None:
                raise BackendError("Hidden desktop workspace requires Windows")
            name = f"SkydyveHidden_{os.getpid()}_{int(time.time() * 1000) % 100000}"
            hdesk = user32.CreateDesktopW(name, None, None, 0, DESKTOP_ALL, None)
            if not is_valid_handle(hdesk):
                err = ctypes.get_last_error()
                raise BackendError(f"CreateDesktopW({name!r}) failed: winerror={err}")
            self._hdesk = int(hdesk)
            self.desktop_name = name
            self.display = f"WinSta0\\{name}"
            self.size = (max(640, int(width)), max(480, int(height)))
            self.backend = Win32DesktopBackend()
            self.wm_provider = Win32WmProvider(desktop_handle=self._hdesk)
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            for pid in list(self._tracked_pids):
                if pid_alive(pid):
                    terminate_pid(pid)
            self._tracked_pids.clear()
            if self._hdesk and user32 is not None:
                try:
                    user32.CloseDesktop(wintypes.HANDLE(self._hdesk))
                except Exception:
                    pass
            self._hdesk = 0
            self.desktop_name = None
            self.display = None
            self.size = None
            self.backend = None
            self.wm_provider = None
            return self.status()

    def launch_command(self, cmd: list[str], *, cwd: str | None = None) -> int:
        """Spawn a process bound to the hidden desktop via CreateProcessW + STARTUPINFO.lpDesktop."""
        with self._lock:
            if not self.is_running():
                self.start()
            assert self.desktop_name is not None
            if kernel32 is None:
                raise BackendError("CreateProcessW unavailable")
            cmdline = subprocess.list2cmdline(cmd)
            si = STARTUPINFOW()
            si.cb = ctypes.sizeof(STARTUPINFOW)
            si.lpDesktop = f"WinSta0\\{self.desktop_name}"
            si.dwFlags = STARTF_USESHOWWINDOW
            si.wShowWindow = SW_SHOWNORMAL
            pi = PROCESS_INFORMATION()
            cmd_buf = ctypes.create_unicode_buffer(cmdline)
            ok = kernel32.CreateProcessW(
                None,
                cmd_buf,
                None,
                None,
                False,
                0,
                None,
                cwd,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                err = ctypes.get_last_error()
                raise BackendError(f"CreateProcessW on hidden desktop failed: winerror={err}")
            pid = int(pi.dwProcessId)
            kernel32.CloseHandle(pi.hThread)
            kernel32.CloseHandle(pi.hProcess)
            self._tracked_pids.add(pid)
            return pid

    def ensure_backend(self) -> Win32DesktopBackend:
        with self._lock:
            if not self.is_running() or self.backend is None:
                self.start()
            assert self.backend is not None
            return self.backend

    def provider(self) -> Win32WmProvider | None:
        with self._lock:
            if not self.is_running():
                return None
            return self.wm_provider

    def isolated_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        with self._lock:
            if not self.is_running():
                self.start()
            env = dict(os.environ if base_env is None else base_env)
            if self.desktop_name:
                env["SKYDYVE_HIDDEN_DESKTOP"] = self.desktop_name
            return env

    def track_pid(self, pid: int) -> None:
        if pid > 0:
            with self._lock:
                self._tracked_pids.add(int(pid))

    def owns_pid(self, pid: int) -> bool:
        with self._lock:
            return bool(self.is_running() and pid > 0 and int(pid) in self._tracked_pids)

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = [p for p in self._tracked_pids if pid_alive(p)]
            self._tracked_pids = set(alive)
            return {
                "running": self.is_running(),
                "display": self.display,
                "desktopName": self.desktop_name,
                "size": list(self.size) if self.size else None,
                "trackedPids": sorted(self._tracked_pids),
                "available": self.is_available(),
            }
