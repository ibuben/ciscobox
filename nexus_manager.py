"""Точка входа для сборки exe (PyInstaller): в nexusgui/__main__.py относительные импорты."""

import sys

from nexusgui.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
