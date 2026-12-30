"""Optional local OCR fallback powered by Tesseract TSV output and Win32 PrintWindow BMP capture."""

from __future__ import annotations

import ctypes
import os
import shutil
import struct
import subprocess
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skydyve.win32 import IS_WINDOWS
from skydyve.win32.gdi import gdi32
from skydyve.win32.types import BI_RGB, BITMAPINFO, DIB_RGB_COLORS, PW_RENDERFULLCONTENT, SRCCOPY
from skydyve.win32.user32 import user32


@dataclass
class OcrItem:
    ref: str
    text: str
    x: int
    y: int
    w: int
    h: int
    cx: int
    cy: int
    conf: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "text": self.text,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "cx": self.cx,
            "cy": self.cy,
            "conf": round(self.conf, 1),
        }

    def format_line(self) -> str:
        return f'text "{self.text}" [ref={self.ref} x={self.cx} y={self.cy}]'


def find_tesseract() -> str | None:
    found = shutil.which("tesseract")
    if found:
        return found
    if IS_WINDOWS:
        for base in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not base:
                continue
            cand = Path(base) / "Tesseract-OCR" / "tesseract.exe"
            if cand.is_file():
                return str(cand)
    return None


def is_available() -> bool:
    return find_tesseract() is not None


def _finalize_group(
    words: list[dict[str, Any]],
    ref_index: int,
    offset: tuple[int, int],
    scale_x: float,
    scale_y: float,
) -> OcrItem:
    off_x, off_y = offset
    sx = scale_x if scale_x > 0 else 1.0
    sy = scale_y if scale_y > 0 else 1.0

    left = min(w["left"] for w in words)
    top = min(w["top"] for w in words)
    right = max(w["left"] + w["width"] for w in words)
    bottom = max(w["top"] + w["height"] for w in words)

    x = int(round(off_x + left / sx))
    y = int(round(off_y + top / sy))
    width = max(1, int(round((right - left) / sx)))
    height = max(1, int(round((bottom - top) / sy)))
    avg_conf = sum(w["conf"] for w in words) / len(words)
    text = " ".join(w["text"] for w in words)

    return OcrItem(
        ref=f"o{ref_index}",
        text=text,
        x=x,
        y=y,
        w=width,
        h=height,
        cx=x + width // 2,
        cy=y + height // 2,
        conf=avg_conf,
    )


def parse_tsv(
    tsv_text: str,
    min_conf: float = 45.0,
    offset: tuple[int, int] = (0, 0),
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> list[OcrItem]:
    """Parse Tesseract TSV output into grouped, clickable screen-coordinate OcrItems."""
    lines = tsv_text.splitlines()
    if len(lines) < 2:
        return []

    header = lines[0].split("\t")
    idx_map = {name: i for i, name in enumerate(header)}
    required = ("level", "page_num", "block_num", "par_num", "line_num", "left", "top", "width", "height", "conf", "text")
    if not all(col in idx_map for col in required):
        return []

    by_line: dict[tuple[int, int, int, int], list[dict[str, Any]]] = {}
    for raw in lines[1:]:
        cols = raw.split("\t")
        if len(cols) < len(header):
            continue
        try:
            level = int(cols[idx_map["level"]])
            if level != 5:
                continue
            conf = float(cols[idx_map["conf"]])
            text = cols[idx_map["text"]].strip()
            if not text or conf < min_conf:
                continue
            key = (
                int(cols[idx_map["page_num"]]),
                int(cols[idx_map["block_num"]]),
                int(cols[idx_map["par_num"]]),
                int(cols[idx_map["line_num"]]),
            )
            word = {
                "left": int(cols[idx_map["left"]]),
                "top": int(cols[idx_map["top"]]),
                "width": int(cols[idx_map["width"]]),
                "height": int(cols[idx_map["height"]]),
                "conf": conf,
                "text": text,
            }
            if word["width"] <= 0 or word["height"] <= 0:
                continue
            by_line.setdefault(key, []).append(word)
        except (ValueError, IndexError):
            continue

    items: list[OcrItem] = []
    ref_idx = 1
    for _line_key in sorted(by_line.keys()):
        words = sorted(by_line[_line_key], key=lambda w: w["left"])
        group: list[dict[str, Any]] = []
        for word in words:
            if not group:
                group.append(word)
                continue
            prev = group[-1]
            gap = word["left"] - (prev["left"] + prev["width"])
            avg_h = max(8.0, (prev["height"] + word["height"]) / 2.0)
            split_threshold = max(24.0, 1.8 * avg_h)
            if gap > split_threshold:
                items.append(_finalize_group(group, ref_idx, offset, scale_x, scale_y))
                ref_idx += 1
                group = [word]
            else:
                group.append(word)
        if group:
            items.append(_finalize_group(group, ref_idx, offset, scale_x, scale_y))
            ref_idx += 1

    items.sort(key=lambda it: (it.y // 12, it.x))
    for i, item in enumerate(items, start=1):
        item.ref = f"o{i}"
    return items


def encode_bmp_from_bgra(bgra: bytes, width: int, height: int) -> bytes:
    """Encode top-down 32-bit BGRA bytes into a standard 24-bit BMP without Pillow."""
    row_stride = ((width * 3 + 3) // 4) * 4
    pad = b"\x00" * (row_stride - width * 3)
    rows = bytearray()
    for y in range(height - 1, -1, -1):
        base = y * width * 4
        row = bytearray()
        for x in range(width):
            p = base + x * 4
            row.extend(bgra[p : p + 3])
        rows.extend(row)
        rows.extend(pad)
    img_size = len(rows)
    file_size = 54 + img_size
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack("<IIIHHIIIIII", 40, width, height, 1, 24, 0, img_size, 2835, 2835, 0, 0)
    return file_header + dib_header + bytes(rows)


def capture_hwnd_bmp(hwnd: int) -> tuple[bytes, int, int, int, int] | None:
    """Capture a visible Win32 window via PrintWindow(PW_RENDERFULLCONTENT) into pure BMP bytes."""
    if not IS_WINDOWS or user32 is None or gdi32 is None or not hwnd:
        return None
    rc = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
        return None
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        return None

    scr_dc = user32.GetDC(None)
    if not scr_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(scr_dc)
    if not mem_dc:
        user32.ReleaseDC(None, scr_dc)
        return None

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(bmi.bmiHeader)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    bits = ctypes.c_void_p(0)
    hbmp = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    if not hbmp or not bits.value:
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, scr_dc)
        return None

    old = gdi32.SelectObject(mem_dc, hbmp)
    try:
        ok = bool(user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, PW_RENDERFULLCONTENT))
        if not ok:
            ok = bool(user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 0))
        if not ok:
            win_dc = user32.GetDC(wintypes.HWND(hwnd))
            if win_dc:
                try:
                    gdi32.BitBlt(mem_dc, 0, 0, w, h, win_dc, 0, 0, SRCCOPY)
                finally:
                    user32.ReleaseDC(wintypes.HWND(hwnd), win_dc)
        raw = ctypes.string_at(bits.value, w * h * 4)
        bmp = encode_bmp_from_bgra(raw, w, h)
        return bmp, int(rc.left), int(rc.top), w, h
    finally:
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, scr_dc)


def run_ocr_bmp_bytes(
    bmp_bytes: bytes,
    min_conf: float = 45.0,
    offset: tuple[int, int] = (0, 0),
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    timeout: float = 15.0,
) -> list[OcrItem]:
    tess = find_tesseract()
    if not tess:
        return []
    kwargs: dict[str, Any] = {"input": bmp_bytes, "capture_output": True, "timeout": timeout}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run([tess, "stdin", "stdout", "--psm", "11", "tsv"], **kwargs)
    if proc.returncode != 0:
        return []
    return parse_tsv(
        proc.stdout.decode("utf-8", errors="replace"),
        min_conf=min_conf,
        offset=offset,
        scale_x=scale_x,
        scale_y=scale_y,
    )


def run_ocr(
    image_path: str | Path,
    min_conf: float = 45.0,
    offset: tuple[int, int] = (0, 0),
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    timeout: float = 15.0,
) -> list[OcrItem]:
    tess = find_tesseract()
    if not tess:
        return []
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run([tess, str(image_path), "stdout", "--psm", "11", "tsv"], **kwargs)
    if proc.returncode != 0:
        return []
    return parse_tsv(proc.stdout, min_conf=min_conf, offset=offset, scale_x=scale_x, scale_y=scale_y)
