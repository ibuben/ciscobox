"""Вкладки «Счётчики», «Трансиверы», «Port-channel»."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import commands as C
from ..model import (
    LEVEL_ALARM,
    LEVEL_WARN,
    MEMBER_FLAGS,
    Port,
    PortChannel,
    PortStats,
    Snapshot,
    Transceiver,
    natural_key,
)
from .tables import FilterProxy, _SimpleModel

if TYPE_CHECKING:
    from .main_window import MainWindow

RED = QColor("#e53935")
ORANGE = QColor("#fb8c00")
GREEN = QColor("#43a047")
GREY = QColor("#8a8a8a")


def _mbps(bps: int) -> str:
    return f"{bps / 1e6:,.1f}".replace(",", " ")


def _pct(v: float | None) -> str:
    return "" if v is None else f"{v:.1f}"


def _fmt(v: float | None, digits: int = 2) -> str:
    return "" if v is None else f"{v:.{digits}f}"


# =========================================================================== счётчики


class StatsModel(_SimpleModel):
    HEADERS = ["Порт", "Описание", "Состояние", "In, Мбит/с", "Out, Мбит/с", "In, %", "Out, %",
               "CRC", "In errors", "Out errors", "In discards", "Out discards",
               "Последний флап", "Сброс счётчиков"]
    ERR_COLS = (7, 8, 9)
    DISC_COLS = (10, 11)

    def values(self, item) -> list[str]:
        p, s = item
        return [p.name, p.description, p.state, _mbps(s.in_bps), _mbps(s.out_bps),
                _pct(s.in_pct), _pct(s.out_pct), str(s.crc), str(s.in_errors), str(s.out_errors),
                str(s.in_discards), str(s.out_discards), s.last_flap, s.cleared]

    def _num(self, item, col: int) -> float:
        p, s = item
        return [0, 0, 0, s.in_bps, s.out_bps, s.in_pct or 0, s.out_pct or 0, s.crc, s.in_errors,
                s.out_errors, s.in_discards, s.out_discards][col]

    def is_numeric(self, col: int) -> bool:
        return 3 <= col <= 11

    def sort_value(self, item, col: int) -> str:
        if col == 0:
            return natural_key(item[0].name)
        if self.is_numeric(col):
            return f"{self._num(item, col):020.3f}"
        return super().sort_value(item, col)

    def foreground(self, item, col: int):
        p, s = item
        v = self._num(item, col) if self.is_numeric(col) else 0
        if col in self.ERR_COLS and v:
            return RED
        if col in self.DISC_COLS and v:
            return ORANGE
        if col in (5, 6) and v >= 80:
            return ORANGE
        if col == 2:
            return GREEN if p.state == "connected" else GREY if p.state == "disabled" else None
        return None


class StatsTab(QWidget):
    AUTO_SECONDS = 30

    def __init__(self, main: "MainWindow"):
        super().__init__()
        self.main = main
        self.model = StatsModel()
        self.proxy = StatsFilterProxy(self.model)
        from .main_window import _table

        self.table = _table(self.proxy)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self.update_actions())
        flt = QLineEdit(placeholderText="Фильтр: порт, описание…")
        flt.textChanged.connect(self.proxy.setFilterFixedString)
        self.only_bad = QCheckBox("Только с ошибками / дропами")
        self.only_bad.toggled.connect(self.proxy.set_only_bad)
        self.auto = QCheckBox(f"Автообновление ({self.AUTO_SECONDS} с)")
        self.timer = QTimer(self, interval=self.AUTO_SECONDS * 1000, timeout=self._auto_refresh)
        self.auto.toggled.connect(lambda on: self.timer.start() if on else self.timer.stop())
        self.btn_refresh = QPushButton("Обновить", clicked=main.refresh)
        self.btn_clear = QPushButton("Сбросить счётчики выбранных", clicked=self.on_clear_selected)
        self.btn_clear_all = QPushButton("Сбросить все", clicked=self.on_clear_all)
        self.summary = QLabel()

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(flt, 1)
        for w in (self.only_bad, self.auto, self.btn_refresh, self.btn_clear, self.btn_clear_all):
            top.addWidget(w)
        lay.addLayout(top)
        lay.addWidget(self.table)
        lay.addWidget(self.summary)
        note = QLabel("Скорости — средние за load-interval коммутатора (по умолчанию 30 с). "
                      "Ошибки и дропы — накопленные с момента последнего сброса.")
        note.setStyleSheet("color: #8a8a8a")
        lay.addWidget(note)

    def update_snapshot(self, snap: Snapshot):
        items = [(p, snap.stats[p.name]) for p in snap.ports if p.name in snap.stats]
        self.model.set_items(items)
        self.table.resizeColumnsToContents()
        bad_err = [p.name for p, s in items if s.error_total]
        bad_disc = [p.name for p, s in items if s.discard_total]
        parts = [f"Интерфейсов: {len(items)}"]
        if bad_err:
            parts.append(f"с ошибками: {len(bad_err)} ({', '.join(bad_err[:6])}{'…' if len(bad_err) > 6 else ''})")
        if bad_disc:
            parts.append(f"с дропами: {len(bad_disc)}")
        self.summary.setText(" · ".join(parts))

    def selected(self) -> list[Port]:
        rows = {self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()}
        return [self.model.items[r][0] for r in sorted(rows)]

    def update_actions(self, idle: bool = True, connected: bool = True):
        idle = idle and not self.main._busy
        connected = connected and self.main.client is not None
        sel = self.selected()
        self.btn_refresh.setEnabled(idle and connected)
        self.btn_clear.setEnabled(idle and connected and bool(sel) and all(p.editable for p in sel))
        self.btn_clear_all.setEnabled(idle and connected)

    def _auto_refresh(self):
        if self.isVisible() and self.main.client and not self.main._busy:
            self.main.refresh()

    def on_clear_selected(self):
        try:
            cmds = C.clear_counters([p.name for p in self.selected()])
        except C.ValidationError as e:
            QMessageBox.warning(self, "Счётчики", str(e))
            return
        self.main.run_exec("Сбросить счётчики", cmds)

    def on_clear_all(self):
        self.main.run_exec("Сбросить счётчики", C.clear_counters(None),
                           ["Будут обнулены счётчики ошибок и трафика на ВСЕХ интерфейсах. "
                            "История ошибок для диагностики будет потеряна."])


class StatsFilterProxy(FilterProxy):
    def __init__(self, source):
        super().__init__(source)
        self.only_bad = False

    def set_only_bad(self, on: bool):
        self.only_bad = on
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        if self.only_bad:
            _, s = self.sourceModel().items[row]
            if not (s.error_total or s.discard_total):
                return False
        return super().filterAcceptsRow(row, parent)


# =========================================================================== трансиверы

LEVEL_TEXT = {0: "норма", LEVEL_WARN: "предупреждение", LEVEL_ALARM: "АВАРИЯ"}


class TransceiverModel(_SimpleModel):
    HEADERS = ["Порт", "Описание", "Тип", "Производитель", "Part number", "Serial",
               "Темп., °C", "Напр., V", "Ток, mA", "Tx, dBm", "Rx, dBm", "Статус"]

    def __init__(self):
        super().__init__()
        self.descriptions: dict[str, str] = {}
        self.up_ports: set[str] = set()

    def level(self, t: Transceiver) -> int:
        return t.level_for(t.port in self.up_ports)

    def status(self, t: Transceiver) -> str:
        if not t.present:
            return "нет модуля"
        if not t.has_dom:
            return "нет DOM"
        if t.port not in self.up_ports and t.no_light and not self.level(t):
            return "нет сигнала (порт down)"
        return LEVEL_TEXT[self.level(t)]

    def _metric(self, t: Transceiver, key: str, digits: int, low: bool = True) -> str:
        v = t.worst(key, low)
        text = _fmt(v, digits)
        if len(t.lanes) > 1 and v is not None:
            text += f" ({len(t.lanes)} lanes)"
        return text

    def values(self, t: Transceiver) -> list[str]:
        if not t.present:
            return [t.port, self.descriptions.get(t.port, ""), "", "", "", "", "", "", "", "", "", "нет модуля"]
        return [t.port, self.descriptions.get(t.port, ""), t.type, t.vendor, t.part, t.serial,
                self._metric(t, "temperature", 1, low=False), self._metric(t, "voltage", 2),
                self._metric(t, "current", 1, low=False), self._metric(t, "tx_pwr", 2),
                self._metric(t, "rx_pwr", 2), self.status(t)]

    def is_numeric(self, col: int) -> bool:
        return 6 <= col <= 10

    def sort_value(self, t: Transceiver, col: int) -> str:
        if col == 0:
            return natural_key(t.port)
        if col == 11:
            return str(9 - self.level(t) if t.present else 9)
        if self.is_numeric(col):
            key = ["temperature", "voltage", "current", "tx_pwr", "rx_pwr"][col - 6]
            v = t.worst(key)
            return f"{(v if v is not None else -999) + 1000:012.3f}"
        return super().sort_value(t, col)

    def foreground(self, t: Transceiver, col: int):
        if not t.present:
            return GREY
        level = self.level(t)
        if col == 11 and t.port not in self.up_ports and not level:
            return GREY
        if col == 11 or (col >= 6 and level):
            return {LEVEL_ALARM: RED, LEVEL_WARN: ORANGE}.get(level, GREEN if col == 11 else None)
        return None

    def tooltip(self, t: Transceiver, col: int):
        lines = []
        if t.issues:
            lines += t.issues
        if len(t.lanes) > 1:
            for lane in t.lanes:
                lines.append(f"lane {lane.number}: Tx {_fmt(lane.values.get('tx_pwr'))} dBm, "
                             f"Rx {_fmt(lane.values.get('rx_pwr'))} dBm")
        return "\n".join(lines) or self.values(t)[col]


class TransceiverTab(QWidget):
    def __init__(self, main: "MainWindow"):
        super().__init__()
        self.main = main
        self.loaded = False
        self.model = TransceiverModel()
        self.proxy = TransceiverFilterProxy(self.model)
        from .main_window import _table

        self.table = _table(self.proxy)
        flt = QLineEdit(placeholderText="Фильтр: порт, тип, part number, serial…")
        flt.textChanged.connect(self.proxy.setFilterFixedString)
        self.only_bad = QCheckBox("Только проблемные")
        self.only_bad.toggled.connect(self.proxy.set_only_bad)
        self.show_empty = QCheckBox("Показывать порты без модуля")
        self.show_empty.toggled.connect(self.proxy.set_show_empty)
        self.btn_refresh = QPushButton("Обновить", clicked=self.load)
        self.summary = QLabel()

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(flt, 1)
        for w in (self.only_bad, self.show_empty, self.btn_refresh):
            top.addWidget(w)
        lay.addLayout(top)
        lay.addWidget(self.table)
        lay.addWidget(self.summary)
        note = QLabel("Для многолинейных модулей (QSFP) показано худшее значение, по каждой линии — "
                      "во всплывающей подсказке. Пороги берутся из самого модуля.")
        note.setStyleSheet("color: #8a8a8a")
        lay.addWidget(note)

    def reset(self):
        self.loaded = False
        self.model.set_items([])
        self.summary.clear()

    def load(self):
        client = self.main.client
        if not client:
            return

        def done(items: list[Transceiver]):
            self.loaded = True
            self.model.descriptions = {p.name: p.description for p in self.main.snapshot.ports}
            self.model.up_ports = {p.name for p in self.main.snapshot.ports if p.state == "connected"}
            self.model.set_items(items)
            self.table.resizeColumnsToContents()
            present = [t for t in items if t.present]
            warn = [t.port for t in present if self.model.level(t) == LEVEL_WARN]
            alarm = [t.port for t in present if self.model.level(t) == LEVEL_ALARM]
            text = f"Модулей: {len(present)}"
            if alarm:
                text += f" · авария: {', '.join(alarm)}"
            if warn:
                text += f" · предупреждение: {', '.join(warn)}"
            self.summary.setText(text)

        self.main.run_task(client.transceivers, done, "Чтение show interface transceiver details…")

    def update_actions(self):
        self.btn_refresh.setEnabled(self.main.client is not None and not self.main._busy)


class TransceiverFilterProxy(FilterProxy):
    def __init__(self, source):
        super().__init__(source)
        self.only_bad = False
        self.show_empty = False

    def set_only_bad(self, on: bool):
        self.only_bad = on
        self.invalidateFilter()

    def set_show_empty(self, on: bool):
        self.show_empty = on
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        t: Transceiver = self.sourceModel().items[row]
        if not t.present and not self.show_empty:
            return False
        if self.only_bad and not self.sourceModel().level(t):
            return False
        return super().filterAcceptsRow(row, parent)


# =========================================================================== port-channel


class PortChannelModel(_SimpleModel):
    HEADERS = ["Port-channel", "Описание", "Состояние", "Протокол", "Режим", "VLAN", "MTU", "Участники"]

    def __init__(self):
        super().__init__()
        self.ports: dict[str, Port] = {}

    def values(self, pc: PortChannel) -> list[str]:
        p = self.ports.get(pc.name, Port(pc.name))
        members = ", ".join(f"{m} ({MEMBER_FLAGS.get(f, f)})" for m, f in pc.members) or "нет"
        return [pc.name, p.description, "up" if pc.is_up else "down",
                "LACP" if pc.is_lacp else "статический", p.mode, p.vlan_summary,
                str(p.mtu or ""), members]

    def sort_value(self, pc: PortChannel, col: int) -> str:
        return f"{pc.group:05d}" if col == 0 else super().sort_value(pc, col)

    def foreground(self, pc: PortChannel, col: int):
        if col == 2:
            return GREEN if pc.is_up else RED
        if col == 7 and any(f not in ("P", "U") for _, f in pc.members):
            return ORANGE
        return None


class PortChannelTab(QWidget):
    def __init__(self, main: "MainWindow"):
        super().__init__()
        self.main = main
        self.model = PortChannelModel()
        self.proxy = FilterProxy(self.model)
        from .main_window import _table

        self.table = _table(self.proxy)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self.update_actions())
        self.btn_create = QPushButton("Создать…", clicked=main.on_pc_create)
        self.btn_add = QPushButton("Добавить порты…", clicked=main.on_pc_add)
        self.btn_remove = QPushButton("Убрать порты…", clicked=main.on_pc_remove)
        self.btn_delete = QPushButton("Удалить", clicked=main.on_pc_delete)
        self.status = QLabel()
        self.status.setWordWrap(True)

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(self.status, 1)
        for b in (self.btn_create, self.btn_add, self.btn_remove, self.btn_delete):
            top.addWidget(b)
        lay.addLayout(top)
        lay.addWidget(self.table)
        note = QLabel("Флаги участников: «в бандле» — передаёт трафик; suspended — порт не согласовал LACP "
                      "или его настройки отличаются от port-channel; individual — сосед не отвечает по LACP.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #8a8a8a")
        lay.addWidget(note)

    def update_snapshot(self, snap: Snapshot):
        self.model.ports = {p.name: p for p in snap.ports}
        self.model.set_items(snap.port_channels)
        self.table.resizeColumnsToContents()
        lacp = {True: "включён", False: "выключен (включится при создании LACP port-channel)",
                None: "состояние неизвестно"}[snap.lacp_enabled]
        self.status.setText(f"Port-channel: {len(snap.port_channels)} · feature lacp: {lacp}")

    def selected(self) -> list[PortChannel]:
        rows = {self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()}
        return [self.model.items[r] for r in sorted(rows)]

    def update_actions(self):
        ok = self.main.client is not None and not self.main._busy
        n = len(self.selected())
        self.btn_create.setEnabled(ok)
        for b in (self.btn_add, self.btn_remove, self.btn_delete):
            b.setEnabled(ok and n == 1)
