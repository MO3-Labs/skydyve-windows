# -*- mode: python ; coding: utf-8 -*-
"""Multi-binary PyInstaller COLLECT spec building skydyve.exe + skydyve-daemon.exe sharing _internal/."""

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
MANIFEST = str(ROOT / "build" / "skydyve.manifest")
ICO_PATH = ROOT / "skydyve" / "assets" / "skydyve.ico"

# Generate crisp 6-triangle B&W .ico before bundling if missing
if not ICO_PATH.is_file():
    import sys
    sys.path.insert(0, str(ROOT))
    from skydyve.installer import generate_logo_ico
    generate_logo_ico(ICO_PATH, size=64)

datas = [
    (str(ROOT / "SKILL.md"), "."),
    (str(ROOT / "skydyve" / "assets" / "skydyve.svg"), "skydyve/assets"),
    (str(ICO_PATH), "skydyve/assets"),
]

hiddenimports = [
    "skydyve.win32",
    "skydyve.win32.types",
    "skydyve.win32.kernel32",
    "skydyve.win32.user32",
    "skydyve.win32.gdi",
    "skydyve.win32.dwm",
    "skydyve.win32.com",
    "skydyve.win32.pipes",
    "skydyve.win32.audio",
    "skydyve.win32.system",
    "skydyve.overlay_win32",
    "skydyve.a11y.uia_com",
    "skydyve.wm.win32_wm",
    "skydyve.backends.win32_backend",
    "skydyve.backends.win32_input",
    "skydyve.backends.win32_keys",
]

a_cli = Analysis(
    [str(ROOT / "build" / "entry_cli.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc"],
    noarchive=False,
)
pyz_cli = PYZ(a_cli.pure)
exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="skydyve",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=str(ICO_PATH),
    manifest=MANIFEST,
)

a_daemon = Analysis(
    [str(ROOT / "build" / "entry_daemon.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc"],
    noarchive=False,
)
pyz_daemon = PYZ(a_daemon.pure)
exe_daemon = EXE(
    pyz_daemon,
    a_daemon.scripts,
    [],
    exclude_binaries=True,
    name="skydyve-daemon",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ICO_PATH),
    manifest=MANIFEST,
)

coll = COLLECT(
    exe_cli,
    a_cli.binaries,
    a_cli.datas,
    exe_daemon,
    a_daemon.binaries,
    a_daemon.datas,
    strip=False,
    upx=False,
    name="skydyve",
)
