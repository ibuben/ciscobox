"""Окна «Где адрес» (ARP + MAC-таблица + LLDP) и «Перескоки MAC»."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel

from .. import locate as L
from ..locate import Endpoint, MacMoveSummary
from ..model import natural_key
from ..transport import CommandError
from .listwin import ALWAYS, ONE, ListWindow
from .ops_models import GREY, ORANGE, RED
from .tables import FilterProxy, _SimpleModel

# =========================================================================== где адрес


class EndpointModel(_SimpleModel):
    HEADERS = ["IP", "MAC", "VLAN", "Порт", "Хост / сосед", "Интерфейс L3", "VRF", "ARP возраст", "Тип"]

    def values(self, e: Endpoint) -> list[str]:
        port = e.port + (f" ({', '.join(m.replace('Ethernet', 'Eth') for m in e.members)})" if e.members else "")
        return [e.ip, e.mac, e.vlan, port, e.host, e.l3_iface, e.vrf, e.arp_age, e.mac_type]

    def sort_value(self, e: Endpoint, col: int) -> str:
        if col == 0:
            ip = L.endpoint_key(e)[0]
            return f"{ip[0]}{ip[1]:012d}"
        if col == 2:
            return e.vlan.zfill(5)
        if col == 3:
            return natural_key(e.port)
        return super().sort_value(e, col)

    def foreground(self, e: Endpoint, col: int):
        if col == 3 and not e.port:
            return GREY
        return None

    def tooltip(self, e: Endpoint, col: int):
        return e.path


class EndpointProxy(FilterProxy):
    def __init__(self, source):
        super().__init__(source)
        self.text = ""
        self.only_ip = False

    def set_text(self, text: str):
        self.text = text
        self.invalidateFilter()

    def set_only_ip(self, on: bool):
        self.only_ip = on
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        e = self.sourceModel().items[row]
        if self.only_ip and not e.ip:
            return False
        return L.match(e, self.text)


class AddressWindow(ListWindow):
    key, title, icon_name = "where", "Где адрес", "find"
    default_size = (1080, 460)
    sort_col = 0
    find_placeholder = "IP, MAC (любой формат), хост, порт…"

    def __init__(self, main):
        model = EndpointModel()
        super().__init__(main, model, EndpointProxy(model))
        self.loaded = False
        self.arp_error = ""
        self.find.setFixedWidth(260)
        self.act("refresh", "Обновить ARP и MAC-таблицу", self.load)
        self.act("edit", "Свойства порта…", self.on_double_click, ONE, lambda s: bool(s[0].port))
        self.act("mac", "Показать в MAC-таблице", self.show_in_mac, ONE)
        self.act("moves", "Перескоки MAC", lambda: self.main.open_window("moves"), ALWAYS)
        self.finish_toolbar()

        self.only_ip = QCheckBox("Только с IP")
        self.only_ip.toggled.connect(self._only_ip)
        self.result = QLabel()
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        row.addWidget(self.only_ip)
        row.addSpacing(12)
        row.addWidget(self.result, 1)
        self.extra.show()
        if main.client:
            QTimer.singleShot(0, self.load)
        main.connection_changed.connect(self._connection_changed)

    def set_find(self, text: str):
        self.proxy.set_text(text)
        self._show_result()

    def _only_ip(self, on: bool):
        self.proxy.set_only_ip(on)
        self._show_result()

    def search(self, text: str):
        self.find.setText(text)

    def _show_result(self):
        self.update_status()
        q = self.proxy.text.strip()
        n = self.proxy.rowCount()
        if not q:
            note = f" ARP недоступен: {self.arp_error}" if self.arp_error else ""
            self.result.setText("Введите IP или MAC: программа покажет VLAN, порт и хост за ним." + note)
            self.result.setStyleSheet("")
            return
        if n == 0:
            self.result.setText(f"«{q}» не найден ни в ARP, ни в MAC-таблице. Устройство молчит дольше "
                                "времени жизни записи или находится в другом сегменте.")
            self.result.setStyleSheet("color: #d32f2f")
            return
        items = [self.model.items[self.proxy.mapToSource(self.proxy.index(i, 0)).row()] for i in range(n)]
        if n == 1 or len({(e.mac, e.port) for e in items}) == 1:
            self.result.setText(items[0].path)
            self.result.setStyleSheet("font-weight: 600")
        else:
            self.result.setText(f"Найдено совпадений: {n}")
            self.result.setStyleSheet("")

    def on_snapshot(self, snap):
        if self.loaded:
            self.load()

    def _connection_changed(self):
        self.loaded = False
        self.model.set_items([])
        if self.main.client:
            self.load()

    def load(self):
        client = self.main.client
        if not client:
            return

        def work():
            try:
                arp, err = client.arp_table(), ""
            except CommandError as e:
                arp, err = [], e.message.splitlines()[0] if e.message else str(e)
            return arp, err, client.mac_table()

        def done(result):
            arp, self.arp_error, macs = result
            self.main.move_tracker.update(macs)
            self.loaded = True
            self.model.set_items(L.endpoints(arp, macs, self.main.snapshot))
            if not getattr(self, "_sized", False):
                self.table.resizeColumnsToContents()
                self._sized = True
            self._show_result()

        self.main.run_task(work, done, "Чтение ARP и MAC-таблицы…")

    def status_suffix(self) -> str:
        items = self.model.items
        return f" · с IP: {sum(1 for e in items if e.ip)}" if items else ""

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1 and sel[0].port:
            self.main.open_port_props(sel[0].port)

    def show_in_mac(self):
        e = self.selected()[0]
        w = self.main.open_window("mac")
        w.find.setText(e.mac)


# =========================================================================== перескоки MAC


class MovesModel(_SimpleModel):
    HEADERS = ["", "MAC", "VLAN", "Перескоков", "Между портами", "Последний", "Когда", "Оценка"]
    FLAG_HELP = "! — частые перескоки: петля или дублирующийся MAC"

    def __init__(self):
        super().__init__()
        self.hosts: dict[str, str] = {}

    def _port(self, name: str) -> str:
        host = self.hosts.get(name)
        return f"{name} ({host})" if host else name

    def values(self, s: MacMoveSummary) -> list[str]:
        when = s.last.when.strftime("%d.%m %H:%M:%S") if s.last.when else ""
        verdict = ("частые перескоки — петля или дубль MAC" if s.flapping
                   else "похоже на миграцию ВМ" if s.count <= 2 else "несколько переездов")
        return ["!" if s.flapping else "", s.mac, s.vlan, str(s.count),
                ", ".join(self._port(p) for p in s.ports), f"{s.last.src} → {s.last.dst}", when, verdict]

    def sort_value(self, s: MacMoveSummary, col: int) -> str:
        if col == 3:
            return f"{s.count:06d}"
        if col == 6:
            return s.last.when.isoformat() if s.last.when else ""
        if col == 0:
            return "0" if s.flapping else "1"
        return super().sort_value(s, col)

    def is_numeric(self, col: int) -> bool:
        return col == 3

    def foreground(self, s: MacMoveSummary, col: int):
        if s.flapping:
            return RED
        if s.count > 2:
            return ORANGE
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.ToolTipRole and orientation == Qt.Horizontal and section == 0:
            return self.FLAG_HELP
        return super().headerData(section, orientation, role)


class MovesWindow(ListWindow):
    key, title, icon_name = "moves", "Перескоки MAC", "moves"
    default_size = (1000, 360)
    sort_col = 0
    find_placeholder = "MAC, порт…"

    def __init__(self, main):
        model = MovesModel()
        super().__init__(main, model, FilterProxy(model))
        self.moves: list = []
        self.act("refresh", "Перечитать журнал", self.load)
        self.act("find", "Где этот адрес?", self.locate, ONE, with_text=True)
        self.act("enable", "Включить уведомления о перескоках", self.enable_notify, ALWAYS, with_text=True)
        self.finish_toolbar()
        self.info = QLabel()
        self.info.setWordWrap(True)
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        row.addWidget(self.info, 1)
        self.extra.show()
        self.log_error = ""
        if main.client:
            QTimer.singleShot(0, self.load)
        main.connection_changed.connect(lambda: main.client and self.load())

    def on_snapshot(self, snap):
        self.model.hosts = {name: host for name, (host, _) in L.port_hosts(snap).items()}
        self._show()

    def load(self):
        client = self.main.client
        if not client:
            return

        def work():
            try:
                return client.mac_move_log(), ""
            except CommandError as e:
                return [], e.message.splitlines()[0] if e.message else str(e)

        def done(result):
            self.moves, self.log_error = result
            self._show()

        self.main.run_task(work, done, "Чтение журнала (MAC_MOVE)…")

    def _show(self):
        moves = self.moves + self.main.move_tracker.moves
        summary = sorted(L.summarize_moves(moves).values(),
                         key=lambda s: (not s.flapping, -(s.last.when.timestamp() if s.last.when else 0)))
        self.model.set_items(summary)
        flapping = sum(1 for s in summary if s.flapping)
        parts = [f"Из журнала коммутатора: {len(self.moves)}, замечено программой: "
                 f"{len(self.main.move_tracker.moves)}."]
        if self.log_error:
            parts.append(f"Журнал недоступен: {self.log_error}.")
        elif not self.moves:
            parts.append("В журнале нет сообщений о перескоках. Если уведомления выключены, их можно "
                         "включить кнопкой на панели.")
        if flapping:
            parts.append(f"⚠ {flapping} MAC перескакивают часто (≥{L.FLAP_COUNT} раз за "
                         f"{int(L.FLAP_WINDOW.total_seconds() // 60)} мин): это петля (например, через "
                         "виртуальный коммутатор хоста) или один MAC у двух устройств.")
        self.info.setText(" ".join(parts))
        self.info.setStyleSheet("color: #d32f2f" if flapping else "")
        self.table.resizeColumnsToContents()
        self.update_status()

    def locate(self):
        s = self.selected()[0]
        self.main.open_window("where").search(s.mac)

    def enable_notify(self):
        self.main.apply("Уведомления о перескоках MAC", ["mac address-table notification mac-move"],
                        ["Коммутатор начнёт писать в журнал сообщение при каждом переезде MAC между портами. "
                         "Миграция ВМ даёт одно сообщение; десятки сообщений по одному MAC — признак петли."])


LOCATE_WINDOW_CLASSES = (AddressWindow, MovesWindow)
