"""Рисует иконку приложения (.ico, несколько размеров) теми же средствами, что иконки в программе."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPen  # noqa: E402


def draw(size: int) -> QImage:
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 64, size / 64)
    # корпус коммутатора
    p.setPen(QPen(QColor("#263238"), 2))
    p.setBrush(QColor("#37474f"))
    p.drawRoundedRect(QRectF(3, 16, 58, 32), 5, 5)
    # порты: зелёные — работают, серый — выключен
    for i in range(6):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#9e9e9e" if i == 4 else "#66bb6a"))
        p.drawRect(QRectF(8 + i * 8.5, 30, 6, 8))
    # индикатор и надпись
    p.setBrush(QColor("#42a5f5"))
    p.drawEllipse(QPointF(10, 22), 2.2, 2.2)
    f = QFont("Segoe UI", 7)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#eceff1"))
    p.drawText(QRectF(14, 17, 44, 10), Qt.AlignRight | Qt.AlignVCenter, "NX")
    p.end()
    return img


def main(out: str) -> None:
    QGuiApplication(sys.argv[:1])
    # Qt пишет в .ico только одно изображение — берём 256, Windows масштабирует сам.
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not draw(256).save(str(path), "ICO"):
        raise SystemExit(f"Не удалось сохранить {path}")
    print(path)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "build/nexus_manager.ico")
