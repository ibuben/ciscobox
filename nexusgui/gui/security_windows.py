"""Окна раздела «Безопасность»: защита портов, STP, DHCP snooping / ARP Inspection."""

from __future__ import annotations

import re

from PySide6.QtCore import QItemSelectionModel, Qt

from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel

from .. import checks
from .. import commands as C
from ..model import Port, Snapshot, natural_key
from ..security import STP_PRIORITY_DEFAULT, DhcpBinding, SecurityConfig, SecurityInfo, StpVlan
from .listwin import ALWAYS, MANY, ListWindow
from .ops_models import GREEN, GREY, ORANGE, RED
from .security_dialogs import DhcpDialog, ProtectionDialog, StpGlobalsDialog, StpPriorityDialog
from .tables import FilterProxy, _SimpleModel


def _info_label() -> QLabel:
    lbl = QLabel()
    lbl.setWordWrap(True)
    lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lbl


class SecurityWindow(ListWindow):
    """Окно, данные которого приходят из main.security (общая загрузка на весь раздел)."""

    def __init__(self, main, model, proxy):
        super().__init__(main, model, proxy)
        main.security_changed.connect(self._on_security)
        main.connection_changed.connect(self._connection_changed)

    def start(self):
        """Вызывается после построения панели: показать данные или запросить их."""
        if self.main.security is not None:
            self._on_security(self.main.security)
        elif self.main.client:
            self.main.load_security()

    def _connection_changed(self):
        self.model.set_items([])
        if self.main.client:
            self.main.load_security()

    def _on_security(self, info: SecurityInfo):
        self.on_security(info)
        self.update_status()
        self.update_actions()

    def on_security(self, info: SecurityInfo):
        pass

    @property
    def sec(self) -> SecurityConfig:
        return self.main.security.config if self.main.security else SecurityConfig()

    def connected(self) -> bool:
        return super().connected() and self.main.security is not None


# =========================================================================== защита портов


def _onoff(v: str, default_text: str = "—") -> str:
    return {"enable": "вкл", "disable": "выкл"}.get(v, default_text)


class PortSecModel(_SimpleModel):
    HEADERS = ["", "Порт", "Описание", "Режим", "STP-тип", "BPDU Guard", "BPDU Filter", "Guard",
               "Storm control", "Port security", "DHCP", "ARP"]
    FLAG_HELP = ("X — выключен\nE — err-disabled (выключен защитой)\nR — работает\n"
                 "S — участник port-channel (защита задаётся на port-channel)")

    def __init__(self):
        super().__init__()
        self.sec = SecurityConfig()

    def set_data(self, ports: list[Port], sec: SecurityConfig):
        self.sec = sec
        self.set_items([p for p in ports if p.editable and (p.is_l2 or p.channel)])

    def values(self, p: Port) -> list[str]:
        ps = self.sec.port(p.name)
        if p.state.lower().startswith("err"):
            flags = "E"
        elif not p.admin_up:
            flags = "X"
        else:
            flags = ("R" if p.state == "connected" else "") + ("S" if p.channel else "")
        edge = ps.stp_type.startswith("edge")
        bg = _onoff(ps.bpduguard, "вкл (глоб.)" if edge and self.sec.bpduguard_default else "—")
        bf = _onoff(ps.bpdufilter, "вкл (глоб.)" if edge and self.sec.bpdufilter_default else "—")
        guard = ps.guard or ("loop (глоб.)" if self.sec.loopguard_default and not edge else "")
        return [flags, p.name, p.description, f"{p.mode} → {p.channel}" if p.channel else p.mode,
                ps.stp_type, bg, bf, guard, ps.storm_summary, ps.psec_summary,
                "trust" if ps.dhcp_trust else "", "trust" if ps.arp_trust else ""]

    def sort_value(self, p: Port, col: int) -> str:
        return natural_key(p.name) if col == 1 else super().sort_value(p, col)

    def foreground(self, p: Port, col: int):
        if p.state.lower().startswith("err"):
            return RED
        if not p.admin_up or p.channel:
            return GREY
        v = self.values(p)[col]
        if col in (10, 11) and v:
            return GREEN
        if col == 6 and v.startswith("вкл"):
            return ORANGE   # BPDU Filter отключает STP на порту
        if col == 0 and v.startswith("R"):
            return GREEN
        return None

    def tooltip(self, p: Port, col: int):
        ps = self.sec.port(p.name)
        if col == 9 and ps.psec_macs:
            return "Закреплённые адреса:\n" + "\n".join(f"{m.mac} VLAN {m.vlan}" + (" (sticky)" if m.sticky else "")
                                                        for m in ps.psec_macs)
        if col == 0 and p.state.lower().startswith("err"):
            return "Порт выключен защитой (err-disabled). Действие «Восстановить» включит его снова."
        return super().tooltip(p, col)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.ToolTipRole and section == 0:
            return self.FLAG_HELP
        return super().headerData(section, orientation, role)


def _configurable(ports) -> bool:
    return all(p.editable and not p.channel and p.is_l2 for p in ports)


class PortSecWindow(SecurityWindow):
    key, title, icon_name = "portsec", "Защита портов", "lock"
    default_size = (1180, 480)
    sort_col = 1
    find_placeholder = "Найти: порт, описание…"

    def __init__(self, main):
        model = PortSecModel()
        super().__init__(main, model, FilterProxy(model))
        self.act("refresh", "Перечитать настройки", main.load_security)
        self.act("edit", "Настроить защиту…", self.on_double_click, MANY, _configurable)
        self.separator()
        self.act("lock", "Edge + BPDU Guard", lambda: self.configure(
            {"stp_type": "edge", "bpduguard": "enable"}), MANY, _configurable, with_text=True)
        self.act("shield", "Доверенный (DHCP/ARP)", lambda: self.configure(
            {"dhcp_trust": True, "arp_trust": True}), MANY, _configurable, with_text=True)
        self.act("enable", "Восстановить err-disabled", self.recover, MANY,
                 lambda s: all(p.state.lower().startswith("err") for p in s), with_text=True)
        self.finish_toolbar()
        self.only_err = QCheckBox("только проблемные (err-disabled, BPDU Filter)")
        self.only_err.toggled.connect(lambda _: self._apply_filter())
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        self.info = _info_label()
        row.addWidget(self.info, 1)
        row.addWidget(self.only_err)
        self.extra.show()
        self.start()

    def on_snapshot(self, snap: Snapshot):
        self.model.set_data(snap.ports, self.sec)
        self._apply_filter()

    def on_security(self, info: SecurityInfo):
        self.model.set_data(self.main.snapshot.ports, info.config)
        sec = info.config
        parts = [f"Глобально: BPDU Guard для edge — {'вкл' if sec.bpduguard_default else 'выкл'}",
                 f"Loop Guard — {'вкл' if sec.loopguard_default else 'выкл'}",
                 "errdisable recovery: " + (", ".join(sorted(sec.errdisable_causes)) +
                                            f" через {sec.errdisable_interval} с" if sec.errdisable_causes
                                            else "выключено")]
        self.info.setText(" · ".join(parts) + "  (изменить — окно STP, «Глобальные настройки»)")
        if not getattr(self, "_sized", False) and self.model.items:
            self.table.resizeColumnsToContents()
            self._sized = True
        self._apply_filter()
        if getattr(self, "_pending", None):
            self.select_ports(self._pending)

    def _apply_filter(self):
        if self.only_err.isChecked():
            bad = {p.name for p in self.model.items if p.state.lower().startswith("err")
                   or self.sec.port(p.name).bpdufilter == "enable"}
            self.proxy.setFilterRegularExpression("^(" + "|".join(re.escape(n) for n in bad) + ")$"
                                                  if bad else "^$")
            self.proxy.setFilterKeyColumn(1)
        else:
            self.proxy.setFilterKeyColumn(-1)
            self.proxy.setFilterFixedString(self.find.text())
        self.update_status()

    def set_find(self, text: str):
        if self.only_err.isChecked():
            self.only_err.setChecked(False)
        super().set_find(text)

    def status_suffix(self) -> str:
        err = [p.name for p in self.model.items if p.state.lower().startswith("err")]
        return f" · err-disabled: {', '.join(err)}" if err else ""

    def on_double_click(self):
        sel = self.selected()
        if sel and _configurable(sel):
            self.configure(None)

    def configure(self, preset: dict | None):
        ports = self.selected()
        if not ports or self.main.security is None:
            return
        dlg = ProtectionDialog(ports, self.sec, preset, self)
        if dlg.exec() != ProtectionDialog.Accepted:
            return
        self.main.apply("Защита портов", dlg.commands,
                        checks.protection(ports, dlg.changes, self.sec, self.main.snapshot))

    def recover(self):
        self.main.err_recover(self.selected())

    def select_ports(self, names: list[str]):
        """Выделить порты (переход из окна «Интерфейсы»)."""
        if not self.model.items:
            self._pending = names  # данные ещё грузятся — выделим в on_security
            return
        self._pending = None
        self.only_err.setChecked(False)
        self.find.clear()
        sel = self.table.selectionModel()
        self.table.clearSelection()
        for row in range(self.proxy.rowCount()):
            idx = self.proxy.index(row, 0)
            if self.model.items[self.proxy.mapToSource(idx).row()].name in names:
                sel.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                self.table.scrollTo(idx)


# =========================================================================== STP


class StpModel(_SimpleModel):
    HEADERS = ["", "VLAN", "Имя", "Корень (приоритет / MAC)", "Корневой порт", "Стоимость", "Приоритет моста"]

    def __init__(self):
        super().__init__()
        self.names: dict[int, str] = {}
        self.sec = SecurityConfig()

    def values(self, s: StpVlan) -> list[str]:
        prio = self.sec.priority(s.vlan)
        return ["R" if s.is_root else "", str(s.vlan), self.names.get(s.vlan, ""),
                f"{s.root_priority} / {s.root_mac}", "этот коммутатор" if s.is_root else s.root_port,
                str(s.cost), f"{prio}" + ("" if prio != STP_PRIORITY_DEFAULT else " (по умолч.)")]

    def sort_value(self, s: StpVlan, col: int) -> str:
        if col in (1, 5):
            return f"{int(self.values(s)[col]):08d}"
        return super().sort_value(s, col)

    def foreground(self, s: StpVlan, col: int):
        if s.is_root and col in (0, 4):
            return GREEN
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.ToolTipRole and section == 0:
            return "R — этот коммутатор корень STP во VLAN"
        return super().headerData(section, orientation, role)


class StpWindow(SecurityWindow):
    key, title, icon_name = "stp", "STP", "stp"
    default_size = (860, 420)
    sort_col = 1
    find_placeholder = "Найти: VLAN, порт…"

    def __init__(self, main):
        model = StpModel()
        super().__init__(main, model, FilterProxy(model))
        self.act("refresh", "Перечитать", main.load_security)
        self.act("edit", "Приоритет моста…", self.on_double_click, MANY)
        self.act("config", "Глобальные настройки STP и errdisable…", self.edit_globals, ALWAYS, with_text=True)
        self.finish_toolbar()
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        self.info = _info_label()
        row.addWidget(self.info, 1)
        self.extra.show()
        self.stp: list[StpVlan] = []
        self.start()

    def on_snapshot(self, snap: Snapshot):
        self.model.names = {v.id: v.name for v in snap.vlans}
        self.model.set_items(list(self.model.items))

    def on_security(self, info: SecurityInfo):
        self.stp = info.stp
        self.model.sec = info.config
        self.model.names = {v.id: v.name for v in self.main.snapshot.vlans}
        self.model.set_items(info.stp)
        sec = info.config
        root = [s.vlan for s in info.stp if s.is_root]
        text = (f"Режим: <b>{sec.stp_mode}</b> · корень в VLAN: {C.compress_vlans(root) if root else 'нигде'}"
                f" · BPDU Guard для edge: {'вкл' if sec.bpduguard_default else 'выкл'}"
                f" · BPDU Filter для edge: {'вкл' if sec.bpdufilter_default else 'выкл'}"
                f" · Loop Guard: {'вкл' if sec.loopguard_default else 'выкл'}"
                f" · errdisable recovery: {', '.join(sorted(sec.errdisable_causes)) or 'выкл'}"
                f" ({sec.errdisable_interval} с)")
        if info.stp_error:
            text += f"<br><span style='color:#d32f2f'>show spanning-tree root: {info.stp_error}</span>"
        elif not info.stp and sec.stp_mode == "mst":
            text += "<br>Режим MST: таблица по VLAN не показывается."
        self.info.setText(text)
        self.table.resizeColumnsToContents()

    def on_double_click(self):
        vlans = [s.vlan for s in self.selected()]
        if not vlans or self.main.security is None:
            return
        dlg = StpPriorityDialog(vlans, self.sec, self)
        if dlg.exec() == StpPriorityDialog.Accepted:
            self.main.apply("Приоритет STP", dlg.commands,
                            checks.stp_change(self.sec, self.stp, self.sec.stp_mode, vlans, dlg.priority))

    def edit_globals(self):
        if self.main.security is None:
            return
        dlg = StpGlobalsDialog(self.sec, self)
        if dlg.exec() == StpGlobalsDialog.Accepted:
            warnings = checks.stp_change(self.sec, self.stp, dlg.mode_key, [], None)
            if dlg.bpduguard.isChecked() and not self.sec.bpduguard_default:
                edge_sw = [p for p in self.main.snapshot.ports
                           if self.sec.port(p.name).stp_type.startswith("edge")]
                warnings += checks.protection(edge_sw, {"bpduguard": "enable"}, self.sec, self.main.snapshot)
            self.main.apply("STP и errdisable", dlg.commands, warnings)


# =========================================================================== DHCP snooping / ARP


class BindingModel(_SimpleModel):
    HEADERS = ["MAC", "IP", "VLAN", "Порт", "Аренда, с", "Тип"]

    def values(self, b: DhcpBinding) -> list[str]:
        return [b.mac, b.ip, str(b.vlan), b.iface, b.lease, b.type]

    def sort_value(self, b: DhcpBinding, col: int) -> str:
        if col == 1:
            return ".".join(f"{int(x):03d}" for x in b.ip.split("."))
        if col == 2:
            return f"{b.vlan:05d}"
        if col == 3:
            return natural_key(b.iface)
        return super().sort_value(b, col)


class DhcpWindow(SecurityWindow):
    key, title, icon_name = "dhcp", "DHCP snooping / ARP", "shield"
    default_size = (820, 400)
    find_placeholder = "Найти: MAC, IP, порт…"

    def __init__(self, main):
        model = BindingModel()
        super().__init__(main, model, FilterProxy(model))
        self.act("refresh", "Перечитать", main.load_security)
        self.act("config", "Настроить snooping и ARP Inspection…", self.configure, ALWAYS, with_text=True)
        self.finish_toolbar()
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        self.info = _info_label()
        row.addWidget(self.info, 1)
        self.extra.show()
        self.start()

    def on_security(self, info: SecurityInfo):
        sec = info.config
        self.model.set_items(info.bindings)
        trusted = [n for n, ps in sorted(sec.ports.items(), key=lambda kv: natural_key(kv[0])) if ps.dhcp_trust]
        arp_trusted = [n for n, ps in sec.ports.items() if ps.arp_trust]
        on = sec.dhcp_snooping and sec.dhcp_vlans
        lines = [
            f"DHCP snooping: <b>{'вкл' if sec.dhcp_snooping else 'выкл'}</b>"
            f" · VLAN: {C.compress_vlans(sec.dhcp_vlans) or '—'}"
            f" · ARP Inspection в VLAN: {C.compress_vlans(sec.arp_vlans) or '—'}",
            f"Доверенные порты DHCP: {', '.join(trusted) or 'нет'}"
            + (f" · ARP: {', '.join(sorted(arp_trusted, key=natural_key))}" if arp_trusted else ""),
        ]
        if "dhcp" not in sec.features:
            lines.append("feature dhcp выключен — таблица binding недоступна.")
        elif info.bindings_error:
            lines.append(f"<span style='color:#d32f2f'>{info.bindings_error}</span>")
        if on:
            bad = checks.dhcp_untrusted_vlans(sec.dhcp_vlans, self.main.snapshot.ports, sec)
            if bad:
                lines.append(f"<span style='color:#e67e00'>В VLAN {C.compress_vlans(bad)} нет доверенного "
                             "порта — DHCP-ответы извне туда не пройдут.</span>")
        self.info.setText("<br>".join(lines))
        self.table.resizeColumnsToContents()

    def configure(self):
        if self.main.security is None:
            return
        dlg = DhcpDialog(self.sec, self)
        if dlg.exec() == DhcpDialog.Accepted:
            snooping, vlans, arp = dlg.values
            self.main.apply("DHCP snooping / ARP Inspection", dlg.commands,
                            checks.dhcp_change(self.sec, snooping, vlans, arp, self.main.snapshot, self.main.host))


SECURITY_WINDOW_CLASSES = (PortSecWindow, StpWindow, DhcpWindow)

