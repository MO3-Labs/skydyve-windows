"""Typed winmm.dll audio capture/playback and SAPI5 COM TTS bindings."""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from typing import Callable

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.com import (
    CLSCTX_ALL,
    COINIT_MULTITHREADED,
    co_create_instance,
    com_release,
    com_vtable_fn,
    ole32,
)
from skydyve.win32.kernel32 import is_valid_handle, kernel32
from skydyve.win32.types import HRESULT, WAVEFORMATEX, WAVEHDR

WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_PCM = 1
CALLBACK_EVENT = 0x00050000
WHDR_DONE = 0x00000001
MMSYSERR_NOERROR = 0

SND_SYNC = 0x0000
SND_ASYNC = 0x0001
SND_NODEFAULT = 0x0002
SND_PURGE = 0x0040
SND_FILENAME = 0x00020000

CLSID_SPVOICE = "{96749377-3391-11D2-9EE3-00C04F797396}"
IID_ISPVOICE = "{6C44DF74-72B9-4992-A1EC-EF996E0422D4}"
SPF_ASYNC = 1
SPF_PURGEBEFORESPEAK = 2

winmm = None
if IS_WINDOWS:
    try:
        winmm = ctypes.WinDLL("winmm", use_last_error=True)
        winmm.waveInGetNumDevs.argtypes = []
        winmm.waveInGetNumDevs.restype = wintypes.UINT

        winmm.waveOutGetNumDevs.argtypes = []
        winmm.waveOutGetNumDevs.restype = wintypes.UINT

        winmm.waveInOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        winmm.waveInOpen.restype = wintypes.UINT

        winmm.waveInPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        winmm.waveInPrepareHeader.restype = wintypes.UINT

        winmm.waveInUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        winmm.waveInUnprepareHeader.restype = wintypes.UINT

        winmm.waveInAddBuffer.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        winmm.waveInAddBuffer.restype = wintypes.UINT

        winmm.waveInStart.argtypes = [wintypes.HANDLE]
        winmm.waveInStart.restype = wintypes.UINT

        winmm.waveInStop.argtypes = [wintypes.HANDLE]
        winmm.waveInStop.restype = wintypes.UINT

        winmm.waveInReset.argtypes = [wintypes.HANDLE]
        winmm.waveInReset.restype = wintypes.UINT

        winmm.waveInClose.argtypes = [wintypes.HANDLE]
        winmm.waveInClose.restype = wintypes.UINT

        winmm.PlaySoundW.argtypes = [wintypes.LPCWSTR, wintypes.HMODULE, wintypes.DWORD]
        winmm.PlaySoundW.restype = wintypes.BOOL
    except OSError:
        winmm = None


def wave_in_device_count() -> int:
    if winmm is None:
        return 0
    try:
        return int(winmm.waveInGetNumDevs())
    except Exception:
        return 0


def wave_out_device_count() -> int:
    if winmm is None:
        return 0
    try:
        return int(winmm.waveOutGetNumDevs())
    except Exception:
        return 0


def play_wav_file(path: str, *, wait: bool = True) -> bool:
    """Play a WAV file via winmm PlaySoundW (non-blocking or synchronous)."""
    if winmm is None:
        return False
    flags = SND_FILENAME | SND_NODEFAULT | (SND_SYNC if wait else SND_ASYNC)
    return bool(winmm.PlaySoundW(path, None, flags))


def stop_wav_playback() -> bool:
    """Immediately purge/stop active PlaySoundW playback (barge-in)."""
    if winmm is None:
        return False
    return bool(winmm.PlaySoundW(None, None, SND_PURGE))


class WinMMRecorder:
    """Zero-dependency 16 kHz / 16-bit / mono PCM microphone stream using winmm waveIn."""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        sample_width: int = 2,
        chunk_bytes: int = 3200,
        num_buffers: int = 4,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.sample_width = sample_width
        self.chunk_bytes = chunk_bytes
        self.num_buffers = max(2, num_buffers)
        self._stop = threading.Event()
        self._hwave = wintypes.HANDLE(0)
        self._event = wintypes.HANDLE(0)
        self._buffers: list[ctypes.Array[ctypes.c_char]] = []
        self._headers: list[WAVEHDR] = []

    def stop(self) -> None:
        self._stop.set()
        if kernel32 is not None and is_valid_handle(self._event.value):
            try:
                kernel32.SetEvent(self._event)
            except Exception:
                pass

    def stream(self, on_chunk: Callable[[bytes], None]) -> None:
        """Open default mic and stream PCM chunks until stop() is called."""
        if winmm is None or kernel32 is None:
            raise OSError("winmm audio capture requires Windows")
        if wave_in_device_count() <= 0:
            raise OSError("No Windows audio input devices detected")

        self._stop.clear()
        evt = kernel32.CreateEventW(None, False, False, None)
        if not is_valid_handle(evt):
            raise OSError("CreateEventW failed for audio capture")
        self._event = wintypes.HANDLE(evt)

        wfx = WAVEFORMATEX()
        wfx.wFormatTag = WAVE_FORMAT_PCM
        wfx.nChannels = self.channels
        wfx.nSamplesPerSec = self.sample_rate
        wfx.wBitsPerSample = self.sample_width * 8
        wfx.nBlockAlign = self.channels * self.sample_width
        wfx.nAvgBytesPerSec = self.sample_rate * wfx.nBlockAlign
        wfx.cbSize = 0

        hwave = wintypes.HANDLE(0)
        rc = winmm.waveInOpen(
            ctypes.byref(hwave),
            WAVE_MAPPER,
            ctypes.byref(wfx),
            int(evt),
            0,
            CALLBACK_EVENT,
        )
        if rc != MMSYSERR_NOERROR:
            kernel32.CloseHandle(self._event)
            self._event = wintypes.HANDLE(0)
            raise OSError(f"waveInOpen failed: mmresult={rc}")
        self._hwave = hwave

        try:
            self._buffers = [ctypes.create_string_buffer(self.chunk_bytes) for _ in range(self.num_buffers)]
            self._headers = []
            for buf in self._buffers:
                hdr = WAVEHDR()
                hdr.lpData = ctypes.addressof(buf)
                hdr.dwBufferLength = self.chunk_bytes
                if winmm.waveInPrepareHeader(hwave, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR)) != MMSYSERR_NOERROR:
                    raise OSError("waveInPrepareHeader failed")
                if winmm.waveInAddBuffer(hwave, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR)) != MMSYSERR_NOERROR:
                    raise OSError("waveInAddBuffer failed")
                self._headers.append(hdr)

            if winmm.waveInStart(hwave) != MMSYSERR_NOERROR:
                raise OSError("waveInStart failed")

            while not self._stop.is_set():
                kernel32.WaitForSingleObject(self._event, 150)
                if self._stop.is_set():
                    break
                for buf, hdr in zip(self._buffers, self._headers):
                    if hdr.dwFlags & WHDR_DONE:
                        recorded = int(hdr.dwBytesRecorded)
                        if recorded > 0:
                            on_chunk(buf.raw[:recorded])
                        hdr.dwBytesRecorded = 0
                        hdr.dwFlags &= ~WHDR_DONE
                        winmm.waveInAddBuffer(hwave, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
        finally:
            try:
                winmm.waveInReset(hwave)
            except Exception:
                pass
            for hdr in self._headers:
                try:
                    winmm.waveInUnprepareHeader(hwave, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                except Exception:
                    pass
            try:
                winmm.waveInClose(hwave)
            except Exception:
                pass
            self._hwave = wintypes.HANDLE(0)
            if is_valid_handle(self._event.value):
                kernel32.CloseHandle(self._event)
                self._event = wintypes.HANDLE(0)


def sapi_available() -> bool:
    """Probe whether SAPI 5 SpVoice COM server can be instantiated."""
    if ole32 is None:
        return False
    ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    ptr = None
    try:
        ptr = co_create_instance(CLSID_SPVOICE, IID_ISPVOICE, CLSCTX_ALL)
        return bool(ptr.value)
    except Exception:
        return False
    finally:
        com_release(ptr)
        ole32.CoUninitialize()


def sapi_speak(text: str, *, wait: bool = True) -> bool:
    """Speak text using native Windows SAPI 5 ISpVoice::Speak (vtable slot 20)."""
    if ole32 is None or not text.strip():
        return False
    ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    ptr = None
    try:
        ptr = co_create_instance(CLSID_SPVOICE, IID_ISPVOICE, CLSCTX_ALL)
        # ISpVoice::Speak is vtable slot 20 on IID_ISPVOICE (IUnknown[3] + ISpEventSource[10] + ISpVoice methods[7])
        speak_fn = com_vtable_fn(ptr, 20, HRESULT, wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.ULONG))
        flags = 0 if wait else (SPF_ASYNC | SPF_PURGEBEFORESPEAK)
        hr = speak_fn(ptr, text, flags, None)
        return hr == 0
    except Exception:
        return False
    finally:
        com_release(ptr)
        ole32.CoUninitialize()
