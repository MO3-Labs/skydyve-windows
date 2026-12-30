"""Windows Named Pipe IPC primitives with PIPE_REJECT_REMOTE_CLIENTS and owner DACL."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import is_valid_handle, kernel32
from skydyve.win32.types import INVALID_HANDLE_VALUE, OVERLAPPED, SECURITY_ATTRIBUTES

PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_OVERLAPPED = 0x40000000
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3

ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_CONNECTED = 535
ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102

# Owner + Builtin Admins + SYSTEM full access, no remote/anonymous access
OWNER_ONLY_SDDL = "D:(A;;GA;;;OW)(A;;GA;;;BA)(A;;GA;;;SY)"

advapi32 = None
if IS_WINDOWS:
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    except OSError:
        advapi32 = None


def build_owner_security_attributes() -> tuple[SECURITY_ATTRIBUTES | None, ctypes.c_void_p | None]:
    """Create SECURITY_ATTRIBUTES restricting pipe access to owner/admin/system."""
    if advapi32 is None:
        return None, None
    sd = ctypes.c_void_p()
    ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        OWNER_ONLY_SDDL,
        1,  # SDDL_REVISION_1
        ctypes.byref(sd),
        None,
    )
    if not ok or not sd.value:
        return None, None
    sa = SECURITY_ATTRIBUTES(
        nLength=ctypes.sizeof(SECURITY_ATTRIBUTES),
        lpSecurityDescriptor=sd.value,
        bInheritHandle=False,
    )
    return sa, sd


def free_security_descriptor(sd: ctypes.c_void_p | None) -> None:
    if sd is not None and sd.value and kernel32 is not None:
        try:
            kernel32.LocalFree(sd)
        except Exception:
            pass


def create_server_pipe(pipe_name: str, *, buf_size: int = 65536) -> int:
    """Create a local-only overlapped Named Pipe server instance."""
    if kernel32 is None:
        raise OSError("Named pipes require Windows")
    sa, sd = build_owner_security_attributes()
    try:
        sa_ptr = ctypes.byref(sa) if sa is not None else None
        h = kernel32.CreateNamedPipeW(
            pipe_name,
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_UNLIMITED_INSTANCES,
            buf_size,
            buf_size,
            0,
            sa_ptr,
        )
        if not is_valid_handle(h):
            # Fallback without custom SDDL if restricted environment rejects it
            h = kernel32.CreateNamedPipeW(
                pipe_name,
                PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                PIPE_UNLIMITED_INSTANCES,
                buf_size,
                buf_size,
                0,
                None,
            )
        if not is_valid_handle(h):
            err = ctypes.get_last_error()
            raise OSError(f"CreateNamedPipeW({pipe_name!r}) failed: winerror={err}")
        return int(h)
    finally:
        free_security_descriptor(sd)


def connect_server_pipe(pipe_handle: int, stop_event_handle: int, *, poll_ms: int = 200) -> bool:
    """Wait for a client to connect to `pipe_handle`, aborting cleanly when `stop_event_handle` signals."""
    if kernel32 is None:
        return False
    evt = kernel32.CreateEventW(None, True, False, None)
    if not is_valid_handle(evt):
        raise OSError(f"CreateEventW failed: winerror={ctypes.get_last_error()}")
    try:
        ov = OVERLAPPED()
        ov.hEvent = evt
        ok = kernel32.ConnectNamedPipe(wintypes.HANDLE(pipe_handle), ctypes.byref(ov))
        if ok:
            return True
        err = ctypes.get_last_error()
        if err == ERROR_PIPE_CONNECTED:
            return True
        if err != ERROR_IO_PENDING:
            return False

        handles = (wintypes.HANDLE * 2)(wintypes.HANDLE(evt), wintypes.HANDLE(stop_event_handle))
        while True:
            res = kernel32.WaitForMultipleObjects(2, handles, False, poll_ms)
            if res == WAIT_OBJECT_0:
                transferred = wintypes.DWORD(0)
                if kernel32.GetOverlappedResult(wintypes.HANDLE(pipe_handle), ctypes.byref(ov), ctypes.byref(transferred), False):
                    return True
                return False
            if res == WAIT_OBJECT_0 + 1:
                kernel32.CancelIoEx(wintypes.HANDLE(pipe_handle), ctypes.byref(ov))
                return False
            if res != WAIT_TIMEOUT:
                kernel32.CancelIoEx(wintypes.HANDLE(pipe_handle), ctypes.byref(ov))
                return False
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(evt))


def open_client_pipe(pipe_name: str, *, timeout: float = 2.0) -> int:
    """Connect to an existing Named Pipe server with timeout."""
    if kernel32 is None:
        raise OSError("Named pipes require Windows")
    deadline = time.monotonic() + max(0.05, float(timeout))
    while True:
        h = kernel32.CreateFileW(
            pipe_name,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            None,
        )
        if is_valid_handle(h):
            return int(h)
        err = ctypes.get_last_error()
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if err == ERROR_PIPE_BUSY and remaining_ms > 0:
            kernel32.WaitNamedPipeW(pipe_name, min(remaining_ms, 250))
            continue
        if err == ERROR_FILE_NOT_FOUND:
            raise FileNotFoundError(f"Pipe not found: {pipe_name}")
        if remaining_ms <= 0:
            raise TimeoutError(f"Timed out connecting to pipe {pipe_name} (winerror={err})")
        raise OSError(f"CreateFileW({pipe_name!r}) failed: winerror={err}")


def pipe_read_chunk(pipe_handle: int, max_bytes: int = 65536, *, timeout: float | None = 60.0) -> bytes:
    """Read up to `max_bytes` from an overlapped pipe handle with timeout."""
    if kernel32 is None:
        return b""
    evt = kernel32.CreateEventW(None, True, False, None)
    if not is_valid_handle(evt):
        raise OSError("CreateEventW failed")
    try:
        buf = ctypes.create_string_buffer(max_bytes)
        read_n = wintypes.DWORD(0)
        ov = OVERLAPPED()
        ov.hEvent = evt
        ok = kernel32.ReadFile(wintypes.HANDLE(pipe_handle), buf, max_bytes, ctypes.byref(read_n), ctypes.byref(ov))
        if ok:
            return buf.raw[: read_n.value]
        err = ctypes.get_last_error()
        if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
            return b""
        if err != ERROR_IO_PENDING:
            raise OSError(f"ReadFile failed: winerror={err}")
        wait_ms = 0xFFFFFFFF if timeout is None else max(1, int(timeout * 1000))
        res = kernel32.WaitForSingleObject(wintypes.HANDLE(evt), wait_ms)
        if res == WAIT_TIMEOUT:
            kernel32.CancelIoEx(wintypes.HANDLE(pipe_handle), ctypes.byref(ov))
            raise TimeoutError("Named pipe read timed out")
        if res != WAIT_OBJECT_0:
            kernel32.CancelIoEx(wintypes.HANDLE(pipe_handle), ctypes.byref(ov))
            raise OSError(f"WaitForSingleObject failed: {res}")
        if not kernel32.GetOverlappedResult(wintypes.HANDLE(pipe_handle), ctypes.byref(ov), ctypes.byref(read_n), False):
            err2 = ctypes.get_last_error()
            if err2 in (ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_OPERATION_ABORTED):
                return b""
            raise OSError(f"GetOverlappedResult(read) failed: winerror={err2}")
        return buf.raw[: read_n.value]
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(evt))


def pipe_write_all(pipe_handle: int, data: bytes, *, timeout: float | None = 30.0) -> None:
    """Write all bytes to an overlapped pipe handle."""
    if kernel32 is None:
        raise OSError("Named pipes require Windows")
    view = memoryview(data)
    offset = 0
    total = len(data)
    while offset < total:
        evt = kernel32.CreateEventW(None, True, False, None)
        if not is_valid_handle(evt):
            raise OSError("CreateEventW failed")
        try:
            chunk = bytes(view[offset:])
            written = wintypes.DWORD(0)
            ov = OVERLAPPED()
            ov.hEvent = evt
            ok = kernel32.WriteFile(
                wintypes.HANDLE(pipe_handle),
                chunk,
                len(chunk),
                ctypes.byref(written),
                ctypes.byref(ov),
            )
            if not ok:
                err = ctypes.get_last_error()
                if err != ERROR_IO_PENDING:
                    raise OSError(f"WriteFile failed: winerror={err}")
                wait_ms = 0xFFFFFFFF if timeout is None else max(1, int(timeout * 1000))
                res = kernel32.WaitForSingleObject(wintypes.HANDLE(evt), wait_ms)
                if res == WAIT_TIMEOUT:
                    kernel32.CancelIoEx(wintypes.HANDLE(pipe_handle), ctypes.byref(ov))
                    raise TimeoutError("Named pipe write timed out")
                if not kernel32.GetOverlappedResult(wintypes.HANDLE(pipe_handle), ctypes.byref(ov), ctypes.byref(written), False):
                    raise OSError(f"GetOverlappedResult(write) failed: winerror={ctypes.get_last_error()}")
            if written.value == 0:
                raise OSError("Named pipe write returned 0 bytes")
            offset += int(written.value)
        finally:
            kernel32.CloseHandle(wintypes.HANDLE(evt))


def close_pipe(pipe_handle: int | None, *, disconnect: bool = False) -> None:
    if not is_valid_handle(pipe_handle) or kernel32 is None:
        return
    if disconnect:
        try:
            kernel32.FlushFileBuffers(wintypes.HANDLE(pipe_handle))
        except Exception:
            pass
        try:
            kernel32.DisconnectNamedPipe(wintypes.HANDLE(pipe_handle))
        except Exception:
            pass
    try:
        kernel32.CloseHandle(wintypes.HANDLE(pipe_handle))
    except Exception:
        pass
