"""PyInstaller entry point for skydyve.exe (console CLI + MCP stdio)."""

from skydyve.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
