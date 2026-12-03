"""Модели таблиц: счётчики, трансиверы, port-channel."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor

from ..model import (
    L3_KINDS,
    ROUTE_FLAG_HELP,
    L3Interface,
    LEVEL_ALARM,
    LEVEL_WARN,
    MEMBER_FLAGS,
    Port,
    PortChannel,
    RouteEntry,
    Transceiver,
    natural_key,
)
from .tables import FilterProxy, _SimpleModel

RED = QColor("#d32f2f")
ORANGE = QColor("#e67e00")
GREEN = QColor("#2e9d3a")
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




class L3Model(_SimpleModel):
    HEADERS = ["", "Интерфейс", "IP-адреса", "VRF", "Состояние", "Описание", "MTU", "Тип"]
    FLAG_HELP = ("X — выключен (shutdown)\nR — работает (up)\n"
                 "M — только просмотр (mgmt0)")

    def values(self, it: L3Interface) -> list[str]:
        flags = "X" if not it.admin_up else ("R" if it.is_up else "")
        if not it.editable:
            flags += "M"
        return [flags, it.name, it.addr_summary or "—", it.vrf,
                "выключен" if not it.admin_up else it.oper or "down",
                it.description, str(it.mtu or ""), L3_KINDS.get(it.kind, it.kind)]

    def sort_value(self, it: L3Interface, col: int) -> str:
        if col == 1:
            return f"{_L3_SORT.index(it.kind)}{natural_key(it.name)}"
        if col == 2 and it.primary:
            return ".".join(f"{int(x):03d}" for x in it.primary.address.split("."))
        return super().sort_value(it, col)

    def foreground(self, it: L3Interface, col: int):
        if not it.admin_up or not it.editable:
            return GREY
        if col in (0, 4):
            return GREEN if it.is_up else RED
        return None

    def tooltip(self, it: L3Interface, col: int):
        if col == 2 and it.addresses:
            return "\n".join(a.cidr + (" — secondary" if a.secondary else " — основной") for a in it.addresses)
        return super().tooltip(it, col)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.ToolTipRole and section == 0:
            return self.FLAG_HELP
        return super().headerData(section, orientation, role)


_L3_SORT = ["mgmt", "loopback", "svi", "routed", "other"]


class RouteModel(_SimpleModel):
    HEADERS = ["", "Назначение", "Шлюз", "Интерфейс", "Дистанция", "Метрика", "Протокол", "VRF",
               "Время", "Имя"]

    def values(self, r: RouteEntry) -> list[str]:
        return [r.flags, r.prefix, r.nexthop, r.iface, "" if r.pref is None else str(r.pref),
                "" if r.metric is None else str(r.metric), r.protocol, r.vrf,
                "неактивен" if r.inactive else r.uptime, r.name]

    def sort_value(self, r: RouteEntry, col: int) -> str:
        if col == 1:
            net = r.network
            return f"{int(net.network_address):010d}{net.prefixlen:02d}" if net else r.prefix
        if col == 2 and r.nexthop:
            return ".".join(f"{int(x):03d}" for x in r.nexthop.split("/")[0].split("."))
        if col in (4, 5):
            return f"{int(self.values(r)[col] or 0):010d}"
        return super().sort_value(r, col)

    def is_numeric(self, col: int) -> bool:
        return col in (4, 5)

    def foreground(self, r: RouteEntry, col: int):
        if r.inactive:
            return RED if col in (0, 8) else GREY
        if not r.best:
            return GREY
        if col == 0:
            return {"S": QColor("#1f5fbf"), "C": GREEN, "L": GREY}.get(r.flags[-1], ORANGE)
        return None

    def tooltip(self, r: RouteEntry, col: int):
        if r.inactive:
            return "Маршрут есть в конфигурации, но не установлен в таблицу: шлюз недостижим."
        return super().tooltip(r, col)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.ToolTipRole and section == 0:
            return ROUTE_FLAG_HELP
        return super().headerData(section, orientation, role)


class RouteFilterProxy(FilterProxy):
    def __init__(self, source: RouteModel):
        super().__init__(source)
        self.vrf = ""
        self.proto = ""
        self.hide_local = True

    def set_filters(self, vrf: str, proto: str, hide_local: bool):
        self.vrf, self.proto, self.hide_local = vrf, proto, hide_local
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        r: RouteEntry = self.sourceModel().items[row]
        if self.vrf and r.vrf != self.vrf:
            return False
        if self.proto and r.proto_base != self.proto:
            return False
        if self.hide_local and r.proto_base == "local":
            return False
        return super().filterAcceptsRow(row, parent)
