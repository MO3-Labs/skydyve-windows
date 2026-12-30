"""Canonical Skydyve key-name to Windows Virtual-Key (VK_*) and scan-code mapping."""

from __future__ import annotations

from skydyve.win32.user32 import user32

VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "return": 0x0D,
    "enter": 0x0D,
    "shift": 0x10,
    "shift_l": 0xA0,
    "shift_r": 0xA1,
    "control": 0x11,
    "ctrl": 0x11,
    "control_l": 0xA2,
    "control_r": 0xA3,
    "alt": 0x12,
    "alt_l": 0xA4,
    "alt_r": 0xA5,
    "pause": 0x13,
    "caps_lock": 0x14,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "page_up": 0x21,
    "prior": 0x21,
    "page_down": 0x22,
    "next": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "print": 0x2C,
    "print_screen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "super": 0x5B,
    "super_l": 0x5B,
    "win": 0x5B,
    "meta": 0x5B,
    "super_r": 0x5C,
    "menu": 0x5D,
    "num_lock": 0x90,
    "scroll_lock": 0x91,
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "media_play_pause": 0xB3,
    "minus": 0xBD,
    "equal": 0xBB,
    "plus": 0xBB,
    "comma": 0xBC,
    "period": 0xBE,
    "slash": 0xBF,
    "semicolon": 0xBA,
    "apostrophe": 0xDE,
    "bracketleft": 0xDB,
    "bracketright": 0xDD,
    "backslash": 0xDC,
    "grave": 0xC0,
}

for _i in range(1, 25):
    VK_MAP[f"f{_i}"] = 0x6F + _i

MODIFIER_VKS: set[int] = {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}

EXTENDED_VKS: set[int] = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E,
    0x5B, 0x5C, 0x5D, 0xA3, 0xA5, 0x90,
}


def key_name_to_vk(token: str) -> tuple[int, bool]:
    """Return (vk_code, needs_shift) for a canonical key token."""
    raw = token.strip()
    if not raw:
        raise ValueError("Empty key token")
    low = raw.lower()
    if low in VK_MAP:
        return VK_MAP[low], False
    if len(raw) == 1:
        ch = raw
        if "a" <= ch.lower() <= "z":
            return ord(ch.upper()), ch.isupper()
        if "0" <= ch <= "9":
            return ord(ch), False
        if user32 is not None:
            packed = int(user32.VkKeyScanW(ch))
            if packed != -1:
                vk = packed & 0xFF
                shift = bool((packed >> 8) & 1)
                return vk, shift
    raise ValueError(f"Unknown Windows key token: {token!r}")


def parse_combo(combo: str) -> tuple[list[int], int]:
    """Parse a combo string like 'Control+Shift+T' into (modifier_vks, main_vk)."""
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("Empty key combo")
    mods: list[int] = []
    for tok in parts[:-1]:
        vk, _ = key_name_to_vk(tok)
        if vk not in mods:
            mods.append(vk)
    main_vk, needs_shift = key_name_to_vk(parts[-1])
    if needs_shift and 0x10 not in mods and 0xA0 not in mods and 0xA1 not in mods:
        mods.append(0x10)
    return mods, main_vk


def vk_to_scancode(vk: int) -> int:
    if user32 is None:
        return 0
    return int(user32.MapVirtualKeyW(int(vk), 0))


def make_key_lparam(vk: int, *, keyup: bool = False, repeat: int = 1) -> int:
    sc = vk_to_scancode(vk) & 0xFF
    lp = (repeat & 0xFFFF) | (sc << 16)
    if vk in EXTENDED_VKS:
        lp |= 1 << 24
    if keyup:
        lp |= (1 << 30) | (1 << 31)
    return lp
