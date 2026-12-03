"""Точка входа для сборки exe (PyInstaller): в ciscobox/__main__.py относительные импорты."""

import sys

from ciscobox.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
