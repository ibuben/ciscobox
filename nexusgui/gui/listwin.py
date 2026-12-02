"""Базовое окно-список: панель иконок, поиск, таблица, строка состояния."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QSizePolicy,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .style import icon

if TYPE_CHECKING:
    from .main_window import MainWindow

# Когда действие доступно: всегда (при подключении), при выделении одной/нескольких строк.
ALWAYS, ONE, MANY = "always", "one", "many"


def make_table(proxy, sort_col: int = 0) -> QTableView:
    t = QTableView()
    t.setModel(proxy)
    t.setSortingEnabled(True)
    t.sortByColumn(sort_col, Qt.AscendingOrder)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.ExtendedSelection)
    t.setAlternatingRowColors(True)
    t.setShowGrid(False)
    t.setWordWrap(False)
    t.verticalHeader().setVisible(False)
    t.verticalHeader().setDefaultSectionSize(19)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
    t.horizontalHeader().setStretchLastSection(True)
    t.horizontalHeader().setHighlightSections(False)
    t.setContextMenuPolicy(Qt.CustomContextMenu)
    return t


class ListWindow(QWidget):
    """Окно раздела. Наследник задаёт model/proxy и добавляет действия через act()."""

    key = ""
    title = ""
    icon_name = ""
    default_size = (900, 420)
    sort_col = 0
    find_placeholder = "Найти"

    def __init__(self, main: "MainWindow", model, proxy):
        super().__init__()
        self.main = main
        self.model = model
        self.proxy = proxy
        self._actions: list[tuple[QAction, str, Callable | None]] = []

        self.toolbar = QToolBar()
        self.toolbar.setIconSize(QSize(16, 16))
        self.toolbar.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self.table = make_table(proxy, self.sort_col)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._selection_changed())
        self.table.doubleClicked.connect(lambda _: self.on_double_click())
        self.table.customContextMenuRequested.connect(self._context_menu)
        for sig in (proxy.modelReset, proxy.rowsInserted, proxy.rowsRemoved, proxy.layoutChanged):
            sig.connect(lambda *_: self.update_status())

        self.find = QLineEdit(placeholderText=self.find_placeholder, clearButtonEnabled=True)
        self.find.setFixedWidth(200)
        self.find.textChanged.connect(self.set_find)

        self.extra = QWidget()  # строка дополнительных фильтров (по необходимости)
        self.extra.hide()
        self.status = QLabel(objectName="listStatus")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 0)
        lay.setSpacing(2)
        lay.addWidget(self.toolbar)
        lay.addWidget(self.extra)
        lay.addWidget(self.table)
        lay.addWidget(self.status)

        main.state_changed.connect(self.update_actions)
        main.snapshot_changed.connect(self._on_snapshot)

    # ------------------------------------------------------------------ построение

    def act(self, icon_name: str, text: str, slot: Callable, need: str = ALWAYS,
            check: Callable[[list], bool] | None = None, with_text: bool = False) -> QAction:
        a = QAction(icon(icon_name) if icon_name else QIcon(), text, self)
        a.setToolTip(text)
        a.triggered.connect(lambda *_: slot())
        self.toolbar.addAction(a)
        if with_text or not icon_name:
            btn = self.toolbar.widgetForAction(a)
            btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if icon_name else Qt.ToolButtonTextOnly)
        self._actions.append((a, need, check))
        return a

    def separator(self):
        self.toolbar.addSeparator()

    def finish_toolbar(self):
        """Распорка и поле поиска справа — вызывается после добавления действий."""
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.toolbar.addWidget(spacer)
        self.toolbar.addWidget(self.find)

    # ------------------------------------------------------------------ данные

    def items(self) -> list:
        return self.model.items

    def selected(self) -> list:
        rows = {self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()}
        items = self.items()
        return [items[r] for r in sorted(rows) if r < len(items)]

    def set_find(self, text: str):
        self.proxy.setFilterFixedString(text)

    def _on_snapshot(self, snap):
        self.on_snapshot(snap)
        self.update_status()
        self.update_actions()

    def on_snapshot(self, snap):
        """Наследник переносит данные снимка в модель."""

    def on_double_click(self):
        """Наследник открывает свойства выбранной строки."""

    # ------------------------------------------------------------------ состояние

    def connected(self) -> bool:
        return self.main.client is not None and not self.main.busy

    def update_actions(self):
        ok = self.connected()
        sel = self.selected()
        for a, need, check in self._actions:
            enabled = ok and (need == ALWAYS or (need == ONE and len(sel) == 1) or (need == MANY and sel))
            if enabled and check is not None:
                enabled = bool(check(sel))
            a.setEnabled(bool(enabled))

    def update_status(self):
        total = self.model.rowCount()
        shown = self.proxy.rowCount()
        n = len(self.table.selectionModel().selectedRows())
        text = f"{shown} элементов" + (f" из {total}" if shown != total else "")
        if n:
            text += f" (выбрано {n})"
        self.status.setText(text + self.status_suffix())

    def status_suffix(self) -> str:
        return ""

    def _selection_changed(self):
        self.update_actions()
        self.update_status()

    def _context_menu(self, pos):
        menu = QMenu(self)
        for a, _, _ in self._actions:
            menu.addAction(a)
        if not menu.isEmpty():
            menu.exec(self.table.viewport().mapToGlobal(pos))
