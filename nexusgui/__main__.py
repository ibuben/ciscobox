"""Запуск: python -m nexusgui [--demo]"""

import argparse
import sys


def main() -> int:
    parser = argparse.ArgumentParser(prog="nexusgui", description="GUI для Cisco Nexus 3000")
    parser.add_argument("--demo", action="store_true", help="работать с имитацией коммутатора")
    args = parser.parse_args()

    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from .gui import style
    from .gui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Nexus Manager")
    style.apply_theme(app, QSettings("NexusGUI", "NexusManager").value("dark", False, type=bool))
    win = MainWindow(demo=args.demo)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
