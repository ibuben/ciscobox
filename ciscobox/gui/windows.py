"""Окна разделов (открываются в рабочей области главного окна)."""

from __future__ import annotations

from PySide6.QtCore import QItemSelectionModel, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import checks, profiles
from .. import commands as C
from ..model import Routing
from ..model import LEVEL_ALARM, LEVEL_WARN, Snapshot
from .listwin import MANY, ONE, ListWindow
from .ops_models import (
    L3Model,
    RouteFilterProxy,
    RouteModel,
    PortChannelModel,
    StatsFilterProxy,
    StatsModel,
    TransceiverFilterProxy,
    TransceiverModel,
)
from .dialogs import StaticRouteDialog
from .security_dialogs import StaticMacDialog
from .style import icon
from .tables import (
    FilterProxy,
    LldpTableModel,
    MacFilterProxy,
    MacTableModel,
    PortTableModel,
    VlanTableModel,
)


def _editable(ports) -> bool:
    return all(p.editable for p in ports)


def _not_members(ports) -> bool:
    return all(p.editable and not p.channel for p in ports)


# =========================================================================== интерфейсы


class PortsWindow(ListWindow):
    key, title, icon_name = "ports", "Интерфейсы", "ports"
    default_size = (1080, 480)
    sort_col = PortTableModel.NAME_COL
    find_placeholder = "Найти: порт, описание, VLAN…"

    def __init__(self, main):
        model = PortTableModel()
        super().__init__(main, model, FilterProxy(model))
        m = self.main
        self.act("enable", "Включить (no shutdown)", lambda: m.port_admin(self.selected(), True), MANY, _editable)
        self.act("disable", "Выключить (shutdown)", lambda: m.port_admin(self.selected(), False), MANY, _editable)
        self.act("comment", "Описание (description)", lambda: m.port_description(self.selected()), MANY, _editable)
        self.act("edit", "Свойства…", self.on_double_click, ONE)
        self.separator()
        self.act("vlan", "Access VLAN", lambda: m.port_access(self.selected()), MANY, _editable, with_text=True)
        self.act("vlan", "Trunk", lambda: m.port_trunk(self.selected()), MANY, _editable, with_text=True)
        self.act("", "MTU", lambda: m.port_mtu(self.selected()), MANY, _editable)
        self.act("pc", "В port-channel…", lambda: m.pc_create(self.selected()), MANY,
                 lambda s: all(C.ETHERNET_RE.match(p.name) and not p.channel for p in s), with_text=True)
        self.act("mac", "MAC-адреса порта", lambda: m.show_port_macs(self.selected()[0].name), ONE)
        self.act("lock", "Защита порта…", lambda: m.open_window("portsec").select_ports(
            [p.name for p in self.selected()]), MANY)
        self.act("enable", "Восстановить err-disabled", lambda: m.err_recover(self.selected()), MANY,
                 lambda s: all(p.state.lower().startswith("err") for p in s), with_text=True)
        self.act("hosts", "Применить профиль…", self.apply_profile, MANY,
                 lambda s: all(p.editable and not p.channel and p.is_l2 for p in s))
        self.finish_toolbar()

    def apply_profile(self):
        from .cluster_windows import apply_profile_to_ports

        apply_profile_to_ports(self.main, self, self.selected())

    def on_snapshot(self, snap: Snapshot):
        self.model.set_ports(snap.ports, snap.neighbors_by_port())
        if not getattr(self, "_sized", False) and snap.ports:
            self.table.resizeColumnsToContents()
            self._sized = True

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            name = sel[0].name
            # SVI, loopback и mgmt0 — в окно IP-интерфейса, остальное — свойства порта.
            if any(i.name == name for i in self.main.snapshot.l3) and not sel[0].editable:
                self.main.open_l3_props(name)
            else:
                self.main.open_port_props(name)

    def status_suffix(self) -> str:
        ports = self.model.ports
        up = sum(1 for p in ports if p.state == "connected")
        down = sum(1 for p in ports if not p.admin_up)
        return f" · R: {up} · X: {down}" if ports else ""


# =========================================================================== VLAN


class VlansWindow(ListWindow):
    key, title, icon_name = "vlans", "VLAN", "vlan"
    default_size = (720, 380)

    def __init__(self, main):
        model = VlanTableModel()
        super().__init__(main, model, FilterProxy(model))
        m = self.main
        self.act("add", "Создать VLAN", m.vlan_create)
        self.act("remove", "Удалить VLAN", lambda: m.vlan_delete(self.selected()), MANY,
                 lambda s: all(v.id != 1 for v in s))
        self.act("edit", "Переименовать", self.on_double_click, ONE)
        self.finish_toolbar()

    def on_snapshot(self, snap: Snapshot):
        self.model.set_vlans(snap.vlans)
        self.table.resizeColumnToContents(0)
        self.table.resizeColumnToContents(1)

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.vlan_rename(sel[0])


# =========================================================================== IP-адреса


class IpWindow(ListWindow):
    key, title, icon_name = "ip", "IP-адреса", "ip"
    default_size = (920, 340)
    sort_col = 1
    find_placeholder = "Найти: интерфейс, адрес, VRF…"

    def __init__(self, main):
        model = L3Model()
        super().__init__(main, model, FilterProxy(model))
        m = self.main
        editable = lambda s: all(i.editable for i in s)  # noqa: E731
        self.act("add", "Создать SVI или loopback", m.l3_create)
        self.act("remove", "Удалить интерфейс", lambda: m.l3_delete(self.selected()), MANY,
                 lambda s: all(i.deletable for i in s))
        self.act("enable", "Включить (no shutdown)", lambda: m.l3_admin(self.selected(), True), MANY, editable)
        self.act("disable", "Выключить (shutdown)", lambda: m.l3_admin(self.selected(), False), MANY, editable)
        self.act("comment", "Описание (description)", lambda: m.l3_description(self.selected()), MANY, editable)
        self.act("edit", "Свойства…", self.on_double_click, ONE)
        self.finish_toolbar()
        self.error = ""

    def on_snapshot(self, snap: Snapshot):
        self.model.set_items(snap.l3)
        self.error = snap.l3_error
        if not getattr(self, "_sized", False) and snap.l3:
            self.table.resizeColumnsToContents()
            self._sized = True

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.open_l3_props(sel[0].name)

    def status_suffix(self) -> str:
        items = self.model.items
        n = sum(len(i.addresses) for i in items)
        text = f" · адресов: {n}" if items else ""
        return text + (f" · {self.error}" if self.error else "")


# =========================================================================== маршруты


class RoutesWindow(ListWindow):
    key, title, icon_name = "routes", "Маршруты", "route"
    default_size = (1000, 460)
    sort_col = 1
    find_placeholder = "Найти: сеть, шлюз, интерфейс…"

    def __init__(self, main):
        model = RouteModel()
        super().__init__(main, model, RouteFilterProxy(model))
        self.routing = Routing()
        self.loaded = False
        self.lookup_text = ""
        self.act("refresh", "Обновить таблицу маршрутов", self.load)
        self.act("add", "Добавить статический маршрут", self.add_route)
        self.act("remove", "Удалить статический маршрут", self.delete_routes, MANY,
                 lambda s: all(self.routing.static_of(r) for r in s))
        self.act("edit", "Изменить статический маршрут", self.on_double_click, ONE,
                 lambda s: self.routing.static_of(s[0]) is not None)
        self.finish_toolbar()

        self.vrf = QComboBox(minimumContentsLength=12)
        self.proto = QComboBox(minimumContentsLength=10)
        self.hide_local = QCheckBox("скрыть local /32", checked=True)
        self.dest = QLineEdit(placeholderText="IP-адрес", clearButtonEnabled=True)
        self.dest.setFixedWidth(150)
        self.dest.returnPressed.connect(self.do_lookup)
        go = QPushButton("Куда пойдёт пакет?", clicked=self.do_lookup)
        for w in (self.vrf, self.proto):
            w.currentIndexChanged.connect(lambda _: self._filters_changed())
        self.hide_local.toggled.connect(lambda _: self._filters_changed())
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        row.addWidget(QLabel("VRF:"))
        row.addWidget(self.vrf)
        row.addWidget(QLabel("Протокол:"))
        row.addWidget(self.proto)
        row.addWidget(self.hide_local)
        row.addStretch(1)
        row.addWidget(self.dest)
        row.addWidget(go)
        self.extra.show()
        self._fill_combos()
        if main.client:
            QTimer.singleShot(0, self.load)
        main.connection_changed.connect(self._connection_changed)

    # ------------------------------------------------------------------ данные

    def _fill_combos(self):
        rows = self.model.items
        vrfs = sorted({r.vrf for r in rows} | set(self.main.snapshot.vrfs))
        protos = sorted({r.proto_base for r in rows})
        for combo, items in ((self.vrf, vrfs), (self.proto, protos)):
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("все", "")
            for it in items:
                combo.addItem(it, it)
            combo.setCurrentIndex(max(combo.findData(current), 0))
            combo.blockSignals(False)
        self._filters_changed()

    def _filters_changed(self):
        self.proxy.set_filters(self.vrf.currentData() or "", self.proto.currentData() or "",
                               self.hide_local.isChecked())
        self.update_status()

    def on_snapshot(self, snap):
        if self.loaded:  # после изменений адресов и статики таблица меняется
            self.load()

    def _connection_changed(self):
        self.loaded = False
        self.routing = Routing()
        self.model.set_items([])
        if self.main.client:
            self.load()

    def load(self):
        client = self.main.client
        if not client:
            return

        def done(routing: Routing):
            self.loaded = True
            self.routing = routing
            self.model.set_items(routing.rows())
            self._fill_combos()
            self.table.resizeColumnsToContents()
            self.update_status()
            self.update_actions()

        self.main.run_task(client.routing, done, "Чтение show ip route vrf all…")

    def status_suffix(self) -> str:
        rows = self.model.items
        if not rows:
            return ""
        inactive = sum(1 for r in rows if r.inactive)
        text = f" · статических: {len(self.routing.statics)}"
        if inactive:
            text += f" · неактивных: {inactive}"
        return text + (f" · {self.lookup_text}" if self.lookup_text else "")

    def do_lookup(self):
        ip = self.dest.text().strip()
        vrf = self.vrf.currentData() or checks.connection_vrf(self.main.snapshot, self.main.host)
        hits = self.routing.lookup(ip, vrf)
        self.table.clearSelection()
        if not ip:
            self.lookup_text = ""
        elif not hits:
            self.lookup_text = f"{ip}: маршрута нет в VRF {vrf} — пакет будет отброшен"
        else:
            via = "; ".join(f"{r.nexthop or 'connected'} ({r.iface})" for r in hits)
            self.lookup_text = f"{ip} → {hits[0].prefix} через {via}, {hits[0].protocol}"
            sel = self.table.selectionModel()
            for row in range(self.proxy.rowCount()):
                idx = self.proxy.index(row, 0)
                item = self.model.items[self.proxy.mapToSource(idx).row()]
                if any(item.prefix == h.prefix and item.nexthop == h.nexthop and item.vrf == h.vrf
                       for h in hits):
                    sel.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                    self.table.scrollTo(idx)
        self.update_status()

    # ------------------------------------------------------------------ изменения

    def _interfaces(self) -> list[str]:
        return [i.name for i in self.main.snapshot.l3]

    def _client_ip(self) -> str:
        return getattr(self.main, "client_ip", "")

    def add_route(self):
        m = self.main
        dlg = StaticRouteDialog(m.snapshot.vrfs, self._interfaces(),
                                vrf=self.vrf.currentData() or "default", parent=self)
        if dlg.exec() != StaticRouteDialog.Accepted:
            return
        warnings = checks.route_add(dlg.vrf_name, dlg.prefix_value, dlg.nexthop.text().strip(),
                                    self.routing, m.snapshot, m.host, self._client_ip())
        m.apply("Добавить маршрут", dlg.commands, warnings)

    def on_double_click(self):
        sel = self.selected()
        static = self.routing.static_of(sel[0]) if len(sel) == 1 else None
        if static is None:
            return
        m = self.main
        dlg = StaticRouteDialog(m.snapshot.vrfs, self._interfaces(), static, parent=self)
        if dlg.exec() != StaticRouteDialog.Accepted:
            return
        if dlg.same_route:
            warnings = ["Маршрут будет удалён и сразу добавлен заново — на долю секунды трафик по нему "
                        "прервётся."]
            warnings += checks.route_delete([static], self.routing, m.snapshot, m.host, self._client_ip())
        else:
            # Старая строка удаляется в этих же командах — проверяем без неё.
            others = Routing(self.routing.routes, [s for s in self.routing.statics if s is not static])
            warnings = checks.route_add(dlg.vrf_name, dlg.prefix_value, dlg.nexthop.text().strip(),
                                        others, m.snapshot, m.host, self._client_ip())
        m.apply("Изменить маршрут", dlg.commands, warnings)

    def delete_routes(self):
        statics = []
        for r in self.selected():
            st = self.routing.static_of(r)
            if st is not None and st not in statics:
                statics.append(st)
        try:
            cmds = C.static_delete(statics)
        except C.ValidationError as e:
            QMessageBox.warning(self, self.title, str(e))
            return
        m = self.main
        m.apply("Удалить маршруты", cmds,
                checks.route_delete(statics, self.routing, m.snapshot, m.host, self._client_ip()))


# =========================================================================== port-channel


class PortChannelWindow(ListWindow):
    key, title, icon_name = "pc", "Port-channel", "pc"
    default_size = (900, 320)

    def __init__(self, main):
        model = PortChannelModel()
        super().__init__(main, model, FilterProxy(model))
        m = self.main
        self.act("add", "Создать port-channel", lambda: m.pc_create([]))
        self.act("remove", "Удалить port-channel", lambda: m.pc_delete(self.selected()[0]), ONE)
        self.act("edit", "Свойства port-channel…", self.on_double_click, ONE)
        self.separator()
        self.act("enable", "Добавить порты", lambda: m.pc_add(self.selected()[0]), ONE, with_text=True)
        self.act("disable", "Убрать порты", lambda: m.pc_remove(self.selected()[0]), ONE,
                 lambda s: bool(s[0].members), with_text=True)
        self.finish_toolbar()
        self.lacp = ""

    def on_snapshot(self, snap: Snapshot):
        self.model.ports = {p.name: p for p in snap.ports}
        self.model.set_items(snap.port_channels)
        self.table.resizeColumnsToContents()
        self.lacp = {True: "включён", False: "выключен", None: "?"}[snap.lacp_enabled]

    def status_suffix(self) -> str:
        return f" · feature lacp: {self.lacp}" if self.lacp else ""

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.open_port_props(sel[0].name)


# =========================================================================== MAC


class MacWindow(ListWindow):
    key, title, icon_name = "mac", "MAC-таблица", "mac"
    default_size = (720, 460)
    find_placeholder = "MAC в любом формате, порт…"

    def __init__(self, main):
        model = MacTableModel()
        super().__init__(main, model, MacFilterProxy(model))
        self.loaded = False
        self.act("refresh", "Обновить MAC-таблицу", self.load)
        self.act("add", "Добавить статический MAC…", lambda: self.add_static())
        self.act("remove", "Удалить статический MAC", self.delete_static, MANY,
                 lambda s: all(self._static_editable(e) for e in s))
        self.act("lock", "Закрепить за портом (static)", self.pin, MANY,
                 lambda s: all(e.type == "dynamic" and self._port_ok(e.port) and e.vlan.isdigit() for e in s),
                 with_text=True)
        self.finish_toolbar()

        self.port = QComboBox(minimumContentsLength=14)
        self.vlan = QComboBox(minimumContentsLength=10)
        self.port.currentIndexChanged.connect(lambda _: self._filters_changed())
        self.vlan.currentIndexChanged.connect(lambda _: self._filters_changed())
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        row.addWidget(QLabel("Порт:"))
        row.addWidget(self.port)
        row.addWidget(QLabel("VLAN:"))
        row.addWidget(self.vlan)
        row.addStretch(1)
        self.extra.show()
        self._fill_combos(main.snapshot)
        if main.client:
            QTimer.singleShot(0, self.load)
        main.connection_changed.connect(self._connection_changed)

    def set_find(self, text: str):
        self.proxy.set_text(text)
        self.update_status()

    def _filters_changed(self):
        self.proxy.set_port(self.port.currentData() or "")
        self.proxy.set_vlan(self.vlan.currentData() or "")
        self.update_status()

    def _fill_combos(self, snap: Snapshot):
        for combo, items in (
            (self.port, [(p.name, p.name) for p in snap.ports]),
            (self.vlan, [(f"{v.id} — {v.name}", str(v.id)) for v in snap.vlans]),
        ):
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("все", "")
            for label, data in items:
                combo.addItem(label, data)
            combo.setCurrentIndex(max(combo.findData(current), 0))
            combo.blockSignals(False)
        self._filters_changed()

    def set_port(self, name: str):
        idx = self.port.findData(name)
        self.port.setCurrentIndex(max(idx, 0))

    # ------------------------------------------------------------------ статические MAC

    def _port_ok(self, name: str) -> bool:
        p = next((p for p in self.main.snapshot.ports if p.name == name), None)
        return p is not None and p.editable and not p.channel and p.mode != "routed"

    def _static_editable(self, e) -> bool:
        return e.type == "static" and e.vlan.isdigit() and self._port_ok(e.port)

    def add_static(self, mac: str = "", vlan: str = "", port: str = ""):
        snap = self.main.snapshot
        dlg = StaticMacDialog(snap.ports, snap.vlans, mac, vlan, port or (self.port.currentData() or ""), self)
        if dlg.exec() != StaticMacDialog.Accepted:
            return
        from ..security import normalize_mac
        warnings = checks.static_mac(normalize_mac(dlg.mac.text()), int(dlg.vlan_id), dlg.port.currentText(),
                                     self.model.items)
        self.main.apply("Статический MAC", dlg.commands, warnings)

    def pin(self):
        entries = self.selected()
        try:
            cmds = [c for e in entries for c in C.static_mac_add(e.mac, e.vlan, e.port)]
        except C.ValidationError as e:
            QMessageBox.warning(self, self.title, str(e))
            return
        self.main.apply("Закрепить MAC за портом", cmds,
                        ["Адреса останутся привязаны к этим портам и после перезагрузки (после сохранения "
                         "конфигурации). Если устройство переключат в другой порт, оно не будет работать, "
                         "пока запись не удалят."])

    def delete_static(self):
        try:
            cmds = C.static_mac_delete([(e.mac, e.vlan, e.port) for e in self.selected()])
        except C.ValidationError as e:
            QMessageBox.warning(self, self.title, str(e))
            return
        self.main.apply("Удалить статический MAC", cmds)

    def on_snapshot(self, snap: Snapshot):
        self._fill_combos(snap)
        if self.loaded:  # после изменений перечитываем — адреса могли переехать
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

        def done(entries):
            self.loaded = True
            self.main.move_tracker.update(entries)
            self.model.set_items(entries)
            self.table.resizeColumnsToContents()
            self.update_status()

        self.main.run_task(client.mac_table, done, "Чтение show mac address-table…")


# =========================================================================== LLDP


class LldpWindow(ListWindow):
    key, title, icon_name = "lldp", "LLDP-соседи", "lldp"
    default_size = (1000, 320)

    def __init__(self, main):
        model = LldpTableModel()
        super().__init__(main, model, FilterProxy(model))
        self.act("edit", "Свойства локального порта…", self.on_double_click, ONE)
        self.finish_toolbar()
        self.error = ""

    def on_snapshot(self, snap: Snapshot):
        self.model.set_items(snap.lldp)
        self.table.resizeColumnsToContents()
        self.error = snap.lldp_error

    def status_suffix(self) -> str:
        return f" · ⚠ {self.error}" if self.error else ""

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.open_port_props(sel[0].local_port)


# =========================================================================== счётчики


class StatsWindow(ListWindow):
    key, title, icon_name = "stats", "Счётчики", "stats"
    default_size = (1150, 460)
    AUTO_SECONDS = 30

    def __init__(self, main):
        model = StatsModel()
        super().__init__(main, model, StatsFilterProxy(model))
        m = self.main
        self.act("refresh", "Обновить", m.refresh)
        self.act("remove", "Сбросить счётчики выбранных", self.clear_selected, MANY,
                 lambda s: all(p.editable for p, _ in s), with_text=True)
        self.act("", "Сбросить все", self.clear_all)
        self.separator()
        self.only_bad = QCheckBox("Только с ошибками")
        self.only_bad.toggled.connect(self.proxy.set_only_bad)
        self.auto = QCheckBox(f"Авто {self.AUTO_SECONDS} с")
        self.timer = QTimer(self, interval=self.AUTO_SECONDS * 1000, timeout=self._auto)
        self.auto.toggled.connect(lambda on: self.timer.start() if on else self.timer.stop())
        self.toolbar.addWidget(self.only_bad)
        self.toolbar.addWidget(self.auto)
        self.finish_toolbar()
        self.bad = ""

    def on_snapshot(self, snap: Snapshot):
        items = [(p, snap.stats[p.name]) for p in snap.ports if p.name in snap.stats]
        self.model.set_items(items)
        if not getattr(self, "_sized", False) and items:
            self.table.resizeColumnsToContents()
            self._sized = True
        err = sum(1 for _, s in items if s.error_total)
        disc = sum(1 for _, s in items if s.discard_total)
        self.bad = (f" · с ошибками: {err}" if err else "") + (f" · с дропами: {disc}" if disc else "")

    def status_suffix(self) -> str:
        return self.bad

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.open_port_props(sel[0][0].name)

    def _auto(self):
        if self.isVisible() and self.main.client and not self.main.busy:
            self.main.refresh()

    def clear_selected(self):
        try:
            cmds = C.clear_counters([p.name for p, _ in self.selected()])
        except C.ValidationError as e:
            QMessageBox.warning(self, "Счётчики", str(e))
            return
        self.main.run_exec("Сбросить счётчики", cmds)

    def clear_all(self):
        self.main.run_exec("Сбросить счётчики", C.clear_counters(None),
                           ["Будут обнулены счётчики ошибок и трафика на ВСЕХ интерфейсах. "
                            "История ошибок для диагностики будет потеряна."])


# =========================================================================== трансиверы


class TransceiverWindow(ListWindow):
    key, title, icon_name = "xcvr", "Трансиверы", "xcvr"
    default_size = (1150, 460)

    def __init__(self, main):
        model = TransceiverModel()
        super().__init__(main, model, TransceiverFilterProxy(model))
        self.loaded = False
        self.act("refresh", "Обновить (show interface transceiver details)", self.load)
        self.separator()
        self.only_bad = QCheckBox("Только проблемные")
        self.only_bad.toggled.connect(self.proxy.set_only_bad)
        self.show_empty = QCheckBox("Порты без модуля")
        self.show_empty.toggled.connect(self.proxy.set_show_empty)
        self.toolbar.addWidget(self.only_bad)
        self.toolbar.addWidget(self.show_empty)
        self.finish_toolbar()
        self.summary = ""
        if main.client:
            QTimer.singleShot(0, self.load)
        main.connection_changed.connect(self._connection_changed)

    def _connection_changed(self):
        self.loaded = False
        self.model.set_items([])
        if self.main.client:
            self.load()

    def on_snapshot(self, snap: Snapshot):
        self.model.descriptions = {p.name: p.description for p in snap.ports}
        self.model.up_ports = {p.name for p in snap.ports if p.state == "connected"}
        self.model.layoutChanged.emit()

    def load(self):
        client = self.main.client
        if not client:
            return

        def done(items):
            self.loaded = True
            self.on_snapshot(self.main.snapshot)
            self.model.set_items(items)
            self.table.resizeColumnsToContents()
            present = [t for t in items if t.present]
            alarm = [t.port for t in present if self.model.level(t) == LEVEL_ALARM]
            warn = [t.port for t in present if self.model.level(t) == LEVEL_WARN]
            self.summary = (f" · авария: {', '.join(alarm)}" if alarm else "") + \
                           (f" · предупреждение: {', '.join(warn)}" if warn else "")
            self.update_status()

        self.main.run_task(client.transceivers, done, "Чтение show interface transceiver details…")

    def status_suffix(self) -> str:
        return self.summary

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.open_port_props(sel[0].port)


# =========================================================================== журнал


class LogWindow(QWidget):
    key, title, icon_name = "log", "Журнал", "log"
    default_size = (760, 320)

    def __init__(self, main):
        super().__init__()
        self.main = main
        self.view = QPlainTextEdit(readOnly=True)
        self.view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.view.setPlainText("\n".join(main.log_lines))
        clear = QPushButton(icon("remove"), "Очистить", clicked=self._clear)
        top = QHBoxLayout()
        top.addWidget(QLabel("Подключения, изменения и ошибки текущего сеанса. Полная история — "
                             f"{profiles.app_dir() / 'audit.log'}"), 1)
        top.addWidget(clear)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.addLayout(top)
        lay.addWidget(self.view)
        main.log_added.connect(self.view.appendPlainText)

    def _clear(self):
        self.main.log_lines.clear()
        self.view.clear()


from .checkpoint_windows import CHECKPOINT_WINDOW_CLASSES  # noqa: E402 - окна разделов в своих модулях
from .cluster_windows import CLUSTER_WINDOW_CLASSES  # noqa: E402
from .locate_windows import LOCATE_WINDOW_CLASSES  # noqa: E402
from .security_windows import SECURITY_WINDOW_CLASSES  # noqa: E402

WINDOW_CLASSES = {cls.key: cls for cls in (
    PortsWindow, VlansWindow, IpWindow, RoutesWindow, PortChannelWindow, MacWindow, LldpWindow,
    StatsWindow, TransceiverWindow, LogWindow, *SECURITY_WINDOW_CLASSES, *CLUSTER_WINDOW_CLASSES,
    *LOCATE_WINDOW_CLASSES, *CHECKPOINT_WINDOW_CLASSES,
)}
