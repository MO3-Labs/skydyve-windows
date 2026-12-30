"""Backend factory returning the native Win32DesktopBackend."""

from __future__ import annotations

from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.win32_backend import Win32DesktopBackend

__all__ = ["BackendError", "DesktopBackend", "Win32DesktopBackend", "create_backend"]


def create_backend(session_type: str | None = None) -> DesktopBackend:
    del session_type
    return Win32DesktopBackend()
