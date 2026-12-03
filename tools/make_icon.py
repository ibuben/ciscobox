"""Рисует иконку приложения: .ico для Windows-exe или .png для ярлыка в Linux (по расширению)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtGui import QGuiApplication  # noqa: E402

from ciscobox.gui.style import draw_app_icon  # noqa: E402


def main(out: str) -> None:
    QGuiApplication(sys.argv[:1])
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Qt пишет в .ico только одно изображение — берём 256, Windows масштабирует сам.
    fmt = "ICO" if path.suffix.lower() == ".ico" else "PNG"
    if not draw_app_icon(256).save(str(path), fmt):
        raise SystemExit(f"Не удалось сохранить {path}")
    print(path)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "build/ciscobox.ico")
