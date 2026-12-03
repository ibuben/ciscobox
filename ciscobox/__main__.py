"""Запуск: python -m ciscobox [--demo]"""

import argparse
import sys


def _migrate_settings(QSettings) -> None:
    """Однократно переносит настройки из реестра прежней версии (NexusGUI/NexusManager)."""
    new = QSettings("CiscoBox", "CiscoBox")
    if new.allKeys():
        return
    old = QSettings("NexusGUI", "NexusManager")
    for key in old.allKeys():
        new.setValue(key, old.value(key))
    new.sync()


def main() -> int:
    parser = argparse.ArgumentParser(prog="ciscobox", description="GUI для Cisco Nexus 3000")
    parser.add_argument("--demo", action="store_true", help="работать с имитацией коммутатора")
    args = parser.parse_args()

    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from .gui import style
    from .gui.main_window import MainWindow

    _migrate_settings(QSettings)
    app = QApplication(sys.argv)
    app.setApplicationName("CiscoBox")
    app.setDesktopFileName("ciscobox")   # Linux: связывает окно с ciscobox.desktop
    app.setWindowIcon(style.app_icon())
    style.apply_theme(app, QSettings("CiscoBox", "CiscoBox").value("dark", False, type=bool))
    win = MainWindow(demo=args.demo)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
