"""PyInstaller entry point for skydyve-daemon.exe (windowed background daemon + HUD)."""

from skydyve.daemon import run_daemon

if __name__ == "__main__":
    run_daemon()
