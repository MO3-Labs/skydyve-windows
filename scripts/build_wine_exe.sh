#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export WINEPREFIX="${WINEPREFIX:-$ROOT/.wine-build}"
export WINEARCH="win64"
export WINEDEBUG="${WINEDEBUG:--all}"

PY_WIN='C:\Program Files\Python312\python.exe'
PY_EXE_UNIX="$WINEPREFIX/drive_c/Program Files/Python312/python.exe"

mkdir -p "$WINEPREFIX"
if [ ! -f "$PY_EXE_UNIX" ]; then
  echo "=== Initializing Wine 64-bit build prefix & silently installing Python 3.12.8 amd64 ==="
  xvfb-run -a wineboot --init
  /usr/lib/x86_64-linux-gnu/wine/wineserver -w
  INST="/tmp/python-3.12.8-amd64.exe"
  if [ ! -f "$INST" ]; then
    curl -fsSL "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -o "$INST"
  fi
  xvfb-run -a wine64 "Z:$INST" /quiet InstallAllUsers=1 PrependPath=1 Include_test=0 Include_doc=0 Include_tcltk=0
  /usr/lib/x86_64-linux-gnu/wine/wineserver -w
fi

echo "=== Ensuring PyInstaller is installed in Wine Python ==="
xvfb-run -a wine64 "$PY_WIN" -m pip install --quiet pyinstaller

echo "=== Compiling dist/skydyve/skydyve.exe and skydyve-daemon.exe via PyInstaller in Wine ==="
cd "$ROOT"
xvfb-run -a wine64 "$PY_WIN" -m PyInstaller --noconfirm --clean "Z:$ROOT/build/skydyve.spec"
/usr/lib/x86_64-linux-gnu/wine/wineserver -w

ls -lh "$ROOT/dist/skydyve/skydyve.exe" "$ROOT/dist/skydyve/skydyve-daemon.exe"
file "$ROOT/dist/skydyve/skydyve.exe" "$ROOT/dist/skydyve/skydyve-daemon.exe"
echo "=== BUILD COMPLETE ==="
