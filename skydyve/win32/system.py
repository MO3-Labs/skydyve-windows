"""Typed Win32 system-inspection bindings (processes, memory, power, disks, WTS sessions)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.kernel32 import is_valid_handle, kernel32, query_process_image
from skydyve.win32.types import (
    FILETIME,
    PROCESS_MEMORY_COUNTERS,
    PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESSENTRY32W,
    SYSTEM_POWER_STATUS,
)

TH32CS_SNAPPROCESS = 0x00000002

psapi = None
wtsapi32 = None
wininet = None

if IS_WINDOWS:
    if kernel32 is not None:
        kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]
        kernel32.GetSystemPowerStatus.restype = wintypes.BOOL

        kernel32.GetLogicalDriveStringsW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
        kernel32.GetLogicalDriveStringsW.restype = wintypes.DWORD

        kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetDriveTypeW.restype = wintypes.UINT

        kernel32.GetDiskFreeSpaceExW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
        ]
        kernel32.GetDiskFreeSpaceExW.restype = wintypes.BOOL

        kernel32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        kernel32.GetVolumeInformationW.restype = wintypes.BOOL

    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    except OSError:
        psapi = None

    try:
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wtsapi32.WTSFreeMemory.restype = None
    except OSError:
        wtsapi32 = None

    try:
        wininet = ctypes.WinDLL("wininet", use_last_error=True)
        wininet.InternetGetConnectedState.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
        wininet.InternetGetConnectedState.restype = wintypes.BOOL
    except OSError:
        wininet = None


def _filetime_to_100ns(ft: FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def snapshot_processes() -> list[dict[str, Any]]:
    """Enumerate running Windows processes via CreateToolhelp32Snapshot + times/RSS."""
    if kernel32 is None:
        return []
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not is_valid_handle(snap):
        return []
    out: list[dict[str, Any]] = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(wintypes.HANDLE(snap), ctypes.byref(pe)):
            return out
        while True:
            pid = int(pe.th32ProcessID)
            ppid = int(pe.th32ParentProcessID)
            comm = pe.szExeFile
            cpu_100ns = 0
            rss = 0
            exe = ""
            if pid > 0:
                h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if is_valid_handle(h):
                    try:
                        c_ft, e_ft, k_ft, u_ft = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                        if kernel32.GetProcessTimes(
                            wintypes.HANDLE(h),
                            ctypes.byref(c_ft),
                            ctypes.byref(e_ft),
                            ctypes.byref(k_ft),
                            ctypes.byref(u_ft),
                        ):
                            cpu_100ns = _filetime_to_100ns(k_ft) + _filetime_to_100ns(u_ft)
                        if psapi is not None:
                            pmc = PROCESS_MEMORY_COUNTERS()
                            pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
                            if psapi.GetProcessMemoryInfo(wintypes.HANDLE(h), ctypes.byref(pmc), pmc.cb):
                                rss = int(pmc.WorkingSetSize)
                    finally:
                        kernel32.CloseHandle(wintypes.HANDLE(h))
                exe = query_process_image(pid)
            out.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "comm": comm,
                    "threads": int(pe.cntThreads),
                    "rss": rss,
                    "cmdline": exe or comm,
                    "_cpu100ns": cpu_100ns,
                }
            )
            if not kernel32.Process32NextW(wintypes.HANDLE(snap), ctypes.byref(pe)):
                break
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(snap))
    return out


def get_power_status() -> dict[str, Any]:
    if kernel32 is None:
        return {"available": False}
    sps = SYSTEM_POWER_STATUS()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
        return {"available": False}
    ac = int(sps.ACLineStatus) & 0xFF
    pct = int(sps.BatteryLifePercent) & 0xFF
    flag = int(sps.BatteryFlag) & 0xFF
    life = int(sps.BatteryLifeTime)
    on_battery = ac == 0
    state = "charging" if (flag & 8) else ("no-battery" if (flag & 128) else ("discharging" if on_battery else "ac"))
    return {
        "available": True,
        "onBattery": on_battery,
        "acLineStatus": ac,
        "percentage": None if pct == 255 else pct,
        "state": state,
        "timeToEmpty": None if life == 0xFFFFFFFF else life,
        "batterySaver": bool(sps.SystemStatusFlag),
    }


_DRIVE_TYPES = {
    0: "unknown",
    1: "no_root_dir",
    2: "removable",
    3: "fixed",
    4: "remote",
    5: "cdrom",
    6: "ramdisk",
}


def list_mounts() -> list[dict[str, Any]]:
    if kernel32 is None:
        return []
    buf = ctypes.create_unicode_buffer(1024)
    n = kernel32.GetLogicalDriveStringsW(len(buf) - 1, buf)
    if n <= 0:
        return []
    raw = buf[:n]
    drives = [d for d in raw.split("\x00") if d]
    mounts: list[dict[str, Any]] = []
    for drv in drives:
        dtype = _DRIVE_TYPES.get(int(kernel32.GetDriveTypeW(drv)), "unknown")
        fs_buf = ctypes.create_unicode_buffer(64)
        vol_buf = ctypes.create_unicode_buffer(128)
        fs_name = ""
        vol_name = ""
        if kernel32.GetVolumeInformationW(drv, vol_buf, len(vol_buf), None, None, None, fs_buf, len(fs_buf)):
            fs_name = fs_buf.value
            vol_name = vol_buf.value
        avail = ctypes.c_ulonglong(0)
        total = ctypes.c_ulonglong(0)
        free = ctypes.c_ulonglong(0)
        has_space = bool(
            kernel32.GetDiskFreeSpaceExW(drv, ctypes.byref(avail), ctypes.byref(total), ctypes.byref(free))
        )
        mounts.append(
            {
                "mountpoint": drv,
                "device": drv,
                "fstype": fs_name or dtype,
                "driveType": dtype,
                "label": vol_name,
                "totalBytes": int(total.value) if has_space else None,
                "freeBytes": int(free.value) if has_space else None,
                "availableBytes": int(avail.value) if has_space else None,
            }
        )
    return mounts


def get_internet_connected_state() -> dict[str, Any]:
    if wininet is None:
        return {"connected": None, "flags": 0}
    flags = wintypes.DWORD(0)
    ok = bool(wininet.InternetGetConnectedState(ctypes.byref(flags), 0))
    return {"connected": ok, "flags": int(flags.value)}
