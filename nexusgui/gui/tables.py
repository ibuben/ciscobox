"""Табличные модели Qt: порты, VLAN, MAC, LLDP."""

from __future__ import annotations

import re

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QBrush, QColor, QFont

from ..model import LldpNeighbor, MacEntry, Port, Vlan, natural_key

SORT_ROLE = Qt.UserRole + 1

GREY = QColor("#8a8a8a")
STATE_COLORS = {
    "connected": QColor("#2e9d3a"),
    "disabled": GREY,
    "err-disabled": QColor("#c62828"),
    "errdisabled": QColor("#c62828"),
}

FLAG_HELP = "X — выключен (shutdown)\nR — работает (линк поднят)\nS — участник port-channel"


def port_flags(p: Port) -> str:
    """Флаги строки: X — выключен, R — работает, S — участник port-channel."""
    if not p.admin_up:
        return "X"
    return ("R" if p.state == "connected" else "") + ("S" if p.channel else "")

STATE_LABELS = {
    "connected": "up",
    "notconnect": "нет линка",
    "disabled": "выключен",
    "sfpabsent": "нет SFP",
    "xcvrabsent": "нет SFP",
    "err-disabled": "err-disabled",
}


class PortTableModel(QAbstractTableModel):
    HEADERS = ["", "Порт", "Описание", "Состояние", "Режим", "VLAN", "Сосед (LLDP)",
               "Скорость", "Дуплекс", "MTU", "Тип"]
    FLAGS_COL, NAME_COL, STATE_COL, MODE_COL, VLAN_COL, NBR_COL, MTU_COL = 0, 1, 3, 4, 5, 6, 9

    def __init__(self):
        super().__init__()
        self.ports: list[Port] = []
        self.neighbors: dict[str, list[LldpNeighbor]] = {}

    @property
    def items(self) -> list[Port]:
        return self.ports

    def set_ports(self, ports: list[Port], neighbors: dict[str, list[LldpNeighbor]] | None = None) -> None:
        self.beginResetModel()
        self.ports = ports
        self.neighbors = neighbors or {}
        self.endResetModel()

    def _neighbor(self, p: Port) -> str:
        return "; ".join(n.short for n in self.neighbors.get(p.name, []))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.ports)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                return self.HEADERS[section]
            if role == Qt.ToolTipRole and section == self.FLAGS_COL:
                return FLAG_HELP
        return None

    def _cell(self, p: Port, col: int) -> str:
        return [
            port_flags(p),
            p.name,
            p.description,
            STATE_LABELS.get(p.state.lower(), p.state),
            f"{p.mode} → {p.channel}" if p.channel else p.mode,
            p.vlan_summary,
            self._neighbor(p),
            p.speed,
            p.duplex,
            "" if p.mtu is None else f"{p.mtu}" + (" jumbo" if p.mtu > 1500 else ""),
            p.type,
        ][col]

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        p = self.ports[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            return self._cell(p, col)
        if role == SORT_ROLE:
            if col == self.NAME_COL:
                return natural_key(p.name)
            if col == self.VLAN_COL and p.mode == "access":
                return f"{p.access_vlan or 0:05d}"
            if col == self.MTU_COL:
                return f"{p.mtu or 0:05d}"
            return self._cell(p, col).lower()
        if role == Qt.ForegroundRole:
            # Выключенные и служебные интерфейсы — серой строкой целиком.
            if not p.admin_up or not p.editable:
                return QBrush(GREY)
            color = STATE_COLORS.get(p.state.lower())
            if col in (self.FLAGS_COL, self.STATE_COL) and color is not None:
                return QBrush(color)
            if col == self.MTU_COL and p.mtu and p.mtu > 1500:
                return QBrush(QColor("#1f6fd0"))
        if role == Qt.FontRole and col == self.FLAGS_COL:
            f = QFont()
            f.setBold(True)
            return f
        if role == Qt.TextAlignmentRole and col == self.FLAGS_COL:
            return int(Qt.AlignCenter)
        if role == Qt.ToolTipRole:
            if col == self.FLAGS_COL:
                return FLAG_HELP
            if p.channel and col in (self.MODE_COL, self.MTU_COL):
                return f"Порт входит в {p.channel}: режим, VLAN и MTU задаются на {p.channel}"
            if col == self.NBR_COL and self.neighbors.get(p.name):
                return "\n\n".join(
                    f"{n.system_name or n.chassis_id}\nпорт: {n.port_id} {n.port_desc}\n"
                    f"mgmt: {n.mgmt_addr or '—'}\n{n.system_desc}"
                    for n in self.neighbors[p.name]
                )
            if not p.editable:
                return "Этот интерфейс только для просмотра"
            if p.mode == "trunk":
                return f"Разрешённые VLAN: {p.trunk_vlans}"
        return None


class VlanTableModel(QAbstractTableModel):
    HEADERS = ["ID", "Имя", "Состояние", "Порты"]

    def __init__(self):
        super().__init__()
        self.vlans: list[Vlan] = []

    @property
    def items(self) -> list[Vlan]:
        return self.vlans

    def set_vlans(self, vlans: list[Vlan]) -> None:
        self.beginResetModel()
        self.vlans = vlans
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.vlans)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        v = self.vlans[index.row()]
        col = index.column()
        values = [str(v.id), v.name, v.state + (" (shutdown)" if v.shutdown else ""), v.ports]
        if role == Qt.DisplayRole:
            return values[col]
        if role == SORT_ROLE:
            return f"{v.id:05d}" if col == 0 else values[col].lower()
        if role == Qt.ToolTipRole and col == 3:
            return v.ports.replace(", ", "\n")
        return None


class FilterProxy(QSortFilterProxyModel):
    def __init__(self, source):
        super().__init__()
        self.setSourceModel(source)
        self.setSortRole(SORT_ROLE)
        self.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.setFilterKeyColumn(-1)


class _SimpleModel(QAbstractTableModel):
    """Таблица только для чтения: строки задаются функцией values(item)."""

    HEADERS: list[str] = []

    def __init__(self):
        super().__init__()
        self.items: list = []

    def set_items(self, items: list) -> None:
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def values(self, item) -> list[str]:
        raise NotImplementedError

    def sort_value(self, item, col: int) -> str:
        return self.values(item)[col].lower()

    def foreground(self, item, col: int) -> QColor | None:
        return None

    def tooltip(self, item, col: int) -> str | None:
        return self.values(item)[col]

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        item = self.items[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            return self.values(item)[col]
        if role == Qt.ToolTipRole:
            return self.tooltip(item, col)
        if role == SORT_ROLE:
            return self.sort_value(item, col)
        if role == Qt.ForegroundRole:
            color = self.foreground(item, col)
            return QBrush(color) if color is not None else None
        if role == Qt.TextAlignmentRole and self.is_numeric(col):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None

    def is_numeric(self, col: int) -> bool:
        return False


class MacTableModel(_SimpleModel):
    HEADERS = ["MAC", "VLAN", "Порт", "Тип", "Возраст"]

    def values(self, e: MacEntry) -> list[str]:
        return [e.mac, e.vlan, e.port, e.type, e.age]

    def sort_value(self, e: MacEntry, col: int) -> str:
        if col == 1:
            return e.vlan.zfill(5)
        if col == 2:
            return natural_key(e.port)
        return super().sort_value(e, col)


class LldpTableModel(_SimpleModel):
    HEADERS = ["Локальный порт", "Устройство", "Порт соседа", "Описание порта соседа",
               "Mgmt-адрес", "Возможности", "Chassis ID", "Система"]

    def values(self, n: LldpNeighbor) -> list[str]:
        return [n.local_port, n.system_name, n.port_id, n.port_desc, n.mgmt_addr,
                n.capabilities, n.chassis_id, n.system_desc]

    def sort_value(self, n: LldpNeighbor, col: int) -> str:
        return natural_key(n.local_port) if col == 0 else super().sort_value(n, col)


_MAC_SEP_RE = re.compile(r"[\s:.\-]")
_HEX_RE = re.compile(r"^[0-9a-f]+$")


class MacFilterProxy(FilterProxy):
    """Фильтр MAC-таблицы: MAC в любом формате (0050.56aa…, 00:50:56:…, 005056…),
    плюс точный выбор порта и VLAN."""

    def __init__(self, source: MacTableModel):
        super().__init__(source)
        self.text = ""
        self.port = ""
        self.vlan = ""

    def set_text(self, text: str):
        self.text = text.strip().lower()
        self.invalidateFilter()

    def set_port(self, port: str):
        self.port = port
        self.invalidateFilter()

    def set_vlan(self, vlan: str):
        self.vlan = vlan
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        e: MacEntry = self.sourceModel().items[row]
        if self.port and e.port != self.port:
            return False
        if self.vlan and e.vlan != self.vlan:
            return False
        if not self.text:
            return True
        if self.text in f"{e.mac} {e.mac_colon} {e.vlan} {e.port.lower()} {e.type}":
            return True
        hex_only = _MAC_SEP_RE.sub("", self.text)
        return bool(hex_only) and bool(_HEX_RE.match(hex_only)) and hex_only in e.mac_hex
