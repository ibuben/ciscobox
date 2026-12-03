"""Оформление в духе классических сетевых утилит: светло-серая палитра, компактные
списки, маленькие цветные иконки. Иконки рисуются кодом — без внешних файлов."""

from __future__ import annotations

import math
import sys

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QApplication

LIGHT = {
    "window": "#ececec", "base": "#ffffff", "alt": "#f6f6f6", "text": "#1a1a1a",
    "button": "#e4e4e4", "highlight": "#3a78d4", "hl_text": "#ffffff", "mid": "#b8b8b8",
    "mdi": "#a9a9a9", "menu_bg": "#f4f4f4", "disabled": "#9a9a9a", "header": "#e6e6e6",
}
DARK = {
    "window": "#2d2d30", "base": "#1e1e1e", "alt": "#252526", "text": "#e6e6e6",
    "button": "#3a3a3d", "highlight": "#2f6fc4", "hl_text": "#ffffff", "mid": "#555555",
    "mdi": "#151515", "menu_bg": "#252526", "disabled": "#7a7a7a", "header": "#333337",
}


current = LIGHT


def apply_theme(app: QApplication, dark: bool = False) -> dict:
    global current
    c = current = DARK if dark else LIGHT
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.Window, QColor(c["window"]))
    pal.setColor(QPalette.WindowText, QColor(c["text"]))
    pal.setColor(QPalette.Base, QColor(c["base"]))
    pal.setColor(QPalette.AlternateBase, QColor(c["alt"]))
    pal.setColor(QPalette.Text, QColor(c["text"]))
    pal.setColor(QPalette.Button, QColor(c["button"]))
    pal.setColor(QPalette.ButtonText, QColor(c["text"]))
    pal.setColor(QPalette.Highlight, QColor(c["highlight"]))
    pal.setColor(QPalette.HighlightedText, QColor(c["hl_text"]))
    pal.setColor(QPalette.ToolTipBase, QColor(c["base"]))
    pal.setColor(QPalette.ToolTipText, QColor(c["text"]))
    pal.setColor(QPalette.PlaceholderText, QColor(c["disabled"]))
    pal.setColor(QPalette.Mid, QColor(c["mid"]))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor(c["disabled"]))
    app.setPalette(pal)
    if sys.platform == "win32":
        app.setFont(QFont("Segoe UI", 9))
    # В Linux и macOS остаётся системный шрифт: Segoe UI там нет, а подмена выглядит хуже.
    app.setStyleSheet(f"""
        QTableView {{ gridline-color: {c['mid']}; selection-background-color: {c['highlight']}; }}
        QHeaderView::section {{ background: {c['header']}; padding: 2px 6px; border: 0;
                                border-right: 1px solid {c['mid']}; border-bottom: 1px solid {c['mid']}; }}
        QToolBar {{ spacing: 2px; padding: 1px; border: 0; }}
        QToolBar QToolButton {{ padding: 2px; }}
        QMdiArea {{ background: {c['mdi']}; }}
        QTreeWidget#sideMenu {{ background: {c['menu_bg']}; border: 0; border-right: 1px solid {c['mid']}; }}
        QTreeWidget#sideMenu::item {{ height: 22px; padding-left: 2px; }}
        QLabel#listStatus {{ color: {c['disabled']}; padding: 1px 4px; }}
    """)
    return c


# =========================================================================== иконки

ICON_SIZE = 16
_cache: dict[str, QIcon] = {}


def _pen(color: str, width: float = 2.0) -> QPen:
    pen = QPen(QColor(color), width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    return pen


def _draw(name: str, p: QPainter) -> None:  # noqa: C901 - набор простых рисунков
    s = ICON_SIZE
    if name == "add":
        p.setPen(_pen("#1f5fbf", 3.2))
        p.drawLine(QPointF(8, 2.5), QPointF(8, 13.5))
        p.drawLine(QPointF(2.5, 8), QPointF(13.5, 8))
    elif name == "remove":
        p.setPen(_pen("#d32f2f", 3.2))
        p.drawLine(QPointF(2.5, 8), QPointF(13.5, 8))
    elif name == "enable":
        p.setPen(_pen("#2e9d3a", 3.0))
        p.drawPolyline([QPointF(2.5, 8.5), QPointF(6.5, 12.5), QPointF(13.5, 3.5)])
    elif name == "disable":
        p.setPen(_pen("#d32f2f", 3.0))
        p.drawLine(QPointF(3, 3), QPointF(13, 13))
        p.drawLine(QPointF(13, 3), QPointF(3, 13))
    elif name == "comment":
        p.setPen(_pen("#9a7b00", 1.2))
        p.setBrush(QColor("#ffe36e"))
        p.drawRect(QRectF(2, 2, 12, 12))
        p.setPen(_pen("#9a7b00", 1.0))
        for y in (5.5, 8, 10.5):
            p.drawLine(QPointF(4.5, y), QPointF(11.5, y))
    elif name == "edit":
        p.setPen(_pen("#5d4037", 1.2))
        p.setBrush(QColor("#ffb74d"))
        path = QPainterPath(QPointF(3, 13))
        for x, y in ((4, 10), (11, 3), (13, 5), (6, 12), (3, 13)):
            path.lineTo(x, y)
        p.drawPath(path)
    elif name == "refresh":
        p.setPen(_pen("#1f5fbf", 2.0))
        p.drawArc(QRectF(3, 3, 10, 10), 40 * 16, 280 * 16)
        p.setBrush(QColor("#1f5fbf"))
        p.setPen(Qt.NoPen)
        p.drawPolygon([QPointF(10.5, 1.5), QPointF(14.5, 5.5), QPointF(9.5, 6.5)])
    elif name == "filter":
        p.setPen(_pen("#555555", 1.2))
        p.setBrush(QColor("#9e9e9e"))
        p.drawPolygon([QPointF(2, 3), QPointF(14, 3), QPointF(9.5, 8.5), QPointF(9.5, 13),
                       QPointF(6.5, 14), QPointF(6.5, 8.5)])
    elif name == "save":
        p.setPen(_pen("#1f3f7f", 1.2))
        p.setBrush(QColor("#4f7fd0"))
        p.drawRect(QRectF(2, 2, 12, 12))
        p.setBrush(QColor("#ffffff"))
        p.drawRect(QRectF(4.5, 2, 7, 4.5))
        p.setBrush(QColor("#dfe8f7"))
        p.drawRect(QRectF(4, 9, 8, 5))
    elif name in ("connect", "disconnect"):
        color = "#2e9d3a" if name == "connect" else "#d32f2f"
        p.setPen(_pen(color, 2.0))
        p.drawLine(QPointF(2, 8), QPointF(5, 8))
        p.drawLine(QPointF(11, 8), QPointF(14, 8))
        p.setBrush(QColor(color))
        p.drawRoundedRect(QRectF(5, 4.5, 3, 7), 1, 1)
        if name == "connect":
            p.drawRoundedRect(QRectF(8, 4.5, 3, 7), 1, 1)
        else:
            p.drawRoundedRect(QRectF(9.5, 4.5, 3, 7), 1, 1)
    elif name == "ports":
        p.setPen(_pen("#37474f", 1.0))
        for i in range(3):
            p.setBrush(QColor("#4caf50" if i != 1 else "#cfd8dc"))
            p.drawRect(QRectF(1.5 + i * 4.6, 5, 3.6, 6))
    elif name == "vlan":
        p.setPen(_pen("#6a1b9a", 1.2))
        p.setBrush(QColor("#ce93d8"))
        p.drawPolygon([QPointF(2, 4), QPointF(10, 4), QPointF(14, 8), QPointF(10, 12), QPointF(2, 12)])
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QPointF(10, 8), 1.4, 1.4)
    elif name == "pc":
        p.setPen(_pen("#00695c", 2.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(1.5, 5, 7.5, 6), 3, 3)
        p.drawRoundedRect(QRectF(7, 5, 7.5, 6), 3, 3)
    elif name == "mac":
        p.setPen(_pen("#455a64", 1.0))
        p.setBrush(QColor("#eceff1"))
        p.drawRect(QRectF(2, 2, 12, 12))
        for y in (5, 8, 11):
            p.drawLine(QPointF(4, y), QPointF(12, y))
        p.drawLine(QPointF(7, 3), QPointF(7, 13))
    elif name == "lldp":
        p.setPen(_pen("#1565c0", 1.6))
        p.drawLine(QPointF(4.5, 11.5), QPointF(11.5, 4.5))
        p.setBrush(QColor("#64b5f6"))
        p.drawEllipse(QPointF(4, 12), 2.5, 2.5)
        p.drawEllipse(QPointF(12, 4), 2.5, 2.5)
    elif name == "stats":
        p.setPen(Qt.NoPen)
        for i, (h, col) in enumerate(((5, "#ef6c00"), (9, "#fb8c00"), (12, "#ffa726"))):
            p.setBrush(QColor(col))
            p.drawRect(QRectF(2 + i * 4.3, 14 - h, 3.3, h))
    elif name == "xcvr":
        p.setPen(_pen("#424242", 1.0))
        p.setBrush(QColor("#bdbdbd"))
        p.drawRect(QRectF(1.5, 5, 9, 6))
        p.setPen(_pen("#e53935", 1.6))
        p.drawLine(QPointF(10.5, 8), QPointF(14.5, 8))
    elif name == "config":
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#607d8b"))
        for i in range(8):
            a = math.radians(i * 45)
            p.drawEllipse(QPointF(8 + 5 * math.cos(a), 8 + 5 * math.sin(a)), 1.8, 1.8)
        p.drawEllipse(QPointF(8, 8), 5, 5)
        p.setBrush(QColor("#eceff1"))
        p.drawEllipse(QPointF(8, 8), 2, 2)
    elif name == "log":
        p.setPen(_pen("#5d4037", 1.0))
        p.setBrush(QColor("#fff8e1"))
        p.drawRect(QRectF(3, 1.5, 10, 13))
        for y in (4.5, 7, 9.5, 12):
            p.drawLine(QPointF(5, y), QPointF(11, y))
    elif name == "windows":
        p.setPen(_pen("#37474f", 1.0))
        p.setBrush(QColor("#90caf9"))
        p.drawRect(QRectF(1.5, 1.5, 9, 7))
        p.setBrush(QColor("#bbdefb"))
        p.drawRect(QRectF(5.5, 7.5, 9, 7))
    elif name == "ip":
        # глобус: круг, экватор и меридиан
        p.setPen(_pen("#1565c0", 1.3))
        p.setBrush(QColor("#bbdefb"))
        p.drawEllipse(QPointF(8, 8), 6, 6)
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(8, 8), 2.6, 6)
        p.drawLine(QPointF(2, 8), QPointF(14, 8))
    elif name == "route":
        # развилка: стрелка вверх-вправо и ответвление
        p.setPen(_pen("#2e7d32", 1.8))
        p.drawLine(QPointF(4, 14), QPointF(4, 8))
        p.drawLine(QPointF(4, 8), QPointF(12, 3))
        p.drawLine(QPointF(4, 8), QPointF(13, 10))
        p.setBrush(QColor("#2e7d32"))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(12, 3), 2, 2)
        p.drawEllipse(QPointF(13, 10), 2, 2)
    elif name == "shield":
        path = QPainterPath(QPointF(8, 1.5))
        for x, y in ((14, 3.5), (13.2, 9), (8, 14.5), (2.8, 9), (2, 3.5), (8, 1.5)):
            path.lineTo(x, y)
        p.setPen(_pen("#1b5e20", 1.2))
        p.setBrush(QColor("#66bb6a"))
        p.drawPath(path)
        p.setPen(_pen("#ffffff", 1.6))
        p.drawPolyline([QPointF(5.2, 8), QPointF(7.3, 10.2), QPointF(10.8, 5.8)])
    elif name == "lock":
        p.setPen(_pen("#6d4c41", 1.8))
        p.setBrush(Qt.NoBrush)
        p.drawArc(QRectF(4.5, 1.5, 7, 8), 0, 180 * 16)
        p.drawLine(QPointF(4.5, 5.5), QPointF(4.5, 7.5))
        p.drawLine(QPointF(11.5, 5.5), QPointF(11.5, 7.5))
        p.setPen(_pen("#8d6e00", 1.0))
        p.setBrush(QColor("#ffca28"))
        p.drawRoundedRect(QRectF(3, 7, 10, 7.5), 1.5, 1.5)
    elif name == "stp":
        p.setPen(_pen("#4e342e", 1.3))
        p.drawLine(QPointF(8, 4), QPointF(3.5, 12))
        p.drawLine(QPointF(8, 4), QPointF(12.5, 12))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#e53935"))
        p.drawEllipse(QPointF(8, 3.5), 2.6, 2.6)
        p.setBrush(QColor("#1e88e5"))
        p.drawEllipse(QPointF(3.5, 12.5), 2.3, 2.3)
        p.drawEllipse(QPointF(12.5, 12.5), 2.3, 2.3)
    elif name == "hosts":
        # стойка серверов: три юнита с индикаторами
        p.setPen(_pen("#37474f", 1.0))
        for i in range(3):
            p.setBrush(QColor("#90a4ae"))
            p.drawRect(QRectF(2, 1.5 + i * 4.5, 12, 3.6))
            p.setBrush(QColor("#66bb6a" if i != 1 else "#ffa726"))
            p.drawEllipse(QPointF(11.5, 3.3 + i * 4.5), 0.9, 0.9)
    elif name == "find":
        p.setPen(_pen("#1565c0", 2.0))
        p.setBrush(QColor("#e3f2fd"))
        p.drawEllipse(QPointF(6.5, 6.5), 4.3, 4.3)
        p.setPen(_pen("#1565c0", 2.6))
        p.drawLine(QPointF(9.8, 9.8), QPointF(14, 14))
    elif name == "moves":
        # две стрелки навстречу: адрес переезжает между портами
        p.setPen(_pen("#e65100", 1.8))
        p.drawLine(QPointF(2, 5), QPointF(13, 5))
        p.drawPolyline([QPointF(10, 2.5), QPointF(13, 5), QPointF(10, 7.5)])
        p.drawLine(QPointF(14, 11), QPointF(3, 11))
        p.drawPolyline([QPointF(6, 8.5), QPointF(3, 11), QPointF(6, 13.5)])
    elif name == "checkpoint":
        # флажок на древке
        p.setPen(_pen("#4e342e", 1.6))
        p.drawLine(QPointF(4, 2), QPointF(4, 14.5))
        p.setPen(_pen("#1b5e20", 1.0))
        p.setBrush(QColor("#43a047"))
        p.drawPolygon([QPointF(4.5, 2.5), QPointF(13.5, 5), QPointF(4.5, 8)])
    elif name == "undo":
        p.setPen(_pen("#c62828", 2.0))
        p.setBrush(Qt.NoBrush)
        p.drawArc(QRectF(3.5, 4, 10, 9), 90 * 16, -250 * 16)
        p.setBrush(QColor("#c62828"))
        p.setPen(Qt.NoPen)
        p.drawPolygon([QPointF(1.5, 4.5), QPointF(7, 1), QPointF(7, 8)])
    elif name == "mac_port":
        _draw("mac", p)
    else:  # пустая серая точка — на случай опечатки
        p.setBrush(QColor("#9e9e9e"))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(s / 2, s / 2), 3, 3)


def icon(name: str) -> QIcon:
    if name not in _cache:
        pm = QPixmap(ICON_SIZE * 2, ICON_SIZE * 2)
        pm.setDevicePixelRatio(2)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        _draw(name, p)
        p.end()
        _cache[name] = QIcon(pm)
    return _cache[name]


def draw_app_icon(size: int) -> QPixmap:
    """Иконка приложения: корпус коммутатора с портами."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 64, size / 64)
    p.setPen(QPen(QColor("#263238"), 2))
    p.setBrush(QColor("#37474f"))
    p.drawRoundedRect(QRectF(3, 16, 58, 32), 5, 5)
    # порты: зелёные — работают, серый — выключен
    for i in range(6):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#9e9e9e" if i == 4 else "#66bb6a"))
        p.drawRect(QRectF(8 + i * 8.5, 30, 6, 8))
    p.setBrush(QColor("#42a5f5"))
    p.drawEllipse(QPointF(10, 22), 2.2, 2.2)
    f = QFont()
    f.setPixelSize(9)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#eceff1"))
    p.drawText(QRectF(14, 17, 44, 10), Qt.AlignRight | Qt.AlignVCenter, "NX")
    p.end()
    return pm


def app_icon() -> QIcon:
    """Иконка окна: в Linux её больше неоткуда взять (у exe в Windows она вшита)."""
    ic = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        ic.addPixmap(draw_app_icon(size))
    return ic


def brush(color: str) -> QBrush:
    return QBrush(QColor(color))
