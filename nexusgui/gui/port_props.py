"""Окно свойств интерфейса: вкладки слева, кнопки справа, флаги внизу."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import checks
from .. import commands as C
from ..model import MEMBER_FLAGS, Port, Snapshot
from .style import icon
from .tables import STATE_LABELS

if TYPE_CHECKING:
    from .main_window import MainWindow


def _ro(text: str = "") -> QLineEdit:
    w = QLineEdit(text)
    w.setReadOnly(True)
    w.setFrame(False)
    w.setStyleSheet("background: transparent")
    return w


def _vlan_combo(snap: Snapshot) -> QComboBox:
    c = QComboBox()
    c.setEditable(True)
    for v in snap.vlans:
        c.addItem(f"{v.id} — {v.name}", v.id)
    return c


def _set_vlan(combo: QComboBox, vid: int | None):
    idx = combo.findData(vid)
    if idx >= 0:
        combo.setCurrentIndex(idx)
    else:
        combo.setEditText("" if vid is None else str(vid))


def _get_vlan(combo: QComboBox) -> str:
    return combo.currentText().split("—")[0].strip()


class PortPropsWindow(QWidget):
    default_size = (640, 430)
    icon_name = "ports"

    def __init__(self, main: "MainWindow", name: str):
        super().__init__()
        self.main = main
        self.name = name
        self.key = f"props:{name}"
        self.title = f"Интерфейс <{name}>"
        self.port: Port | None = None

        # ---------------- вкладка «Общие»
        self.f_name = _ro(name)
        self.f_desc = QLineEdit()
        self.f_desc.setMaxLength(254)
        self.f_mtu = QComboBox()
        self.f_mtu.setEditable(True)
        self.f_type = _ro()
        self.f_speed = _ro()
        self.f_channel = _ro()
        general = QWidget()
        form = QFormLayout(general)
        form.addRow("Имя:", self.f_name)
        form.addRow("Описание:", self.f_desc)
        form.addRow("MTU:", self.f_mtu)
        form.addRow("Тип:", self.f_type)
        form.addRow("Скорость / дуплекс:", self.f_speed)
        form.addRow("Port-channel:", self.f_channel)

        # ---------------- вкладка «Switchport»
        self.rb_access = QRadioButton("access")
        self.rb_trunk = QRadioButton("trunk")
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.rb_access)
        self.mode_group.addButton(self.rb_trunk)
        self.rb_access.toggled.connect(self._mode_toggled)
        self.f_access = _vlan_combo(main.snapshot)
        self.f_native = _vlan_combo(main.snapshot)
        self.f_allowed = QLineEdit()
        self.f_allowed.setPlaceholderText("all или 10,20,30-35")
        self.sw_note = QLabel()
        self.sw_note.setWordWrap(True)
        self.sw_note.setStyleSheet("color: #8a6d00")
        switchport = QWidget()
        sform = QFormLayout(switchport)
        modes = QHBoxLayout()
        modes.addWidget(self.rb_access)
        modes.addWidget(self.rb_trunk)
        modes.addStretch(1)
        sform.addRow("Режим:", modes)
        sform.addRow("Access VLAN:", self.f_access)
        sform.addRow("Native VLAN:", self.f_native)
        sform.addRow("Allowed VLAN:", self.f_allowed)
        sform.addRow(self.sw_note)

        # ---------------- вкладки «Статус» и «Трафик»
        self.status_text = QPlainTextEdit(readOnly=True)
        self.traffic_text = QPlainTextEdit(readOnly=True)

        self.tabs = QTabWidget()
        self.tabs.addTab(general, "Общие")
        self.tabs.addTab(switchport, "Switchport")
        self.tabs.addTab(self.status_text, "Статус")
        self.tabs.addTab(self.traffic_text, "Трафик")

        # ---------------- кнопки справа
        self.b_ok = QPushButton("OK", clicked=self.on_ok)
        self.b_cancel = QPushButton("Отмена", clicked=self.close_window)
        self.b_apply = QPushButton("Применить", clicked=self.on_apply)
        self.b_enable = QPushButton(icon("enable"), "Включить", clicked=lambda: self._admin(True))
        self.b_disable = QPushButton(icon("disable"), "Выключить", clicked=lambda: self._admin(False))
        self.b_mac = QPushButton(icon("mac"), "MAC-адреса", clicked=lambda: main.show_port_macs(self.name))
        self.b_ip = QPushButton(icon("ip"), "IP-адреса…", clicked=lambda: main.open_l3_props(self.name))
        right = QVBoxLayout()
        for b in (self.b_ok, self.b_cancel, self.b_apply):
            right.addWidget(b)
        right.addSpacing(10)
        for b in (self.b_enable, self.b_disable, self.b_mac, self.b_ip):
            right.addWidget(b)
        right.addStretch(1)

        self.flags = QLabel()
        self.flags.setObjectName("listStatus")
        body = QHBoxLayout()
        body.addWidget(self.tabs, 1)
        body.addLayout(right)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 2)
        lay.addLayout(body)
        lay.addWidget(self.flags)

        main.snapshot_changed.connect(self.on_snapshot)
        main.state_changed.connect(self._update_buttons)
        self.on_snapshot(main.snapshot, force=True)

    # ------------------------------------------------------------------ загрузка

    def _find_port(self, snap: Snapshot) -> Port | None:
        return next((p for p in snap.ports if p.name == self.name), None)

    def on_snapshot(self, snap: Snapshot, force: bool = False):
        port = self._find_port(snap)
        if port is None:
            self.flags.setText("интерфейс не найден на коммутаторе")
            self.port = None
            self._update_buttons()
            return
        dirty = self.port is not None and bool(self.build_commands(quiet=True))
        self.port = port
        if force or not dirty:
            self._load_form(port, snap)
        self._load_status(port, snap)
        self._update_buttons()

    def _load_form(self, p: Port, snap: Snapshot):
        self.f_desc.setText(p.description)
        self.f_mtu.clear()
        jumbo = snap.jumbo_mtu
        self.f_mtu.addItem(f"{C.MTU_DEFAULT}", C.MTU_DEFAULT)
        self.f_mtu.addItem(f"{jumbo} (jumbo)", jumbo)
        idx = self.f_mtu.findData(p.mtu)
        if idx >= 0:
            self.f_mtu.setCurrentIndex(idx)
        else:
            self.f_mtu.setEditText(str(p.mtu or ""))
        # Произвольный MTU допустим только на routed-портах.
        self.f_mtu.setEditable(not p.is_l2)
        self.f_type.setText(p.type)
        self.f_speed.setText(f"{p.speed} / {p.duplex}")
        self.f_channel.setText(p.channel or "—")
        for combo in (self.f_access, self.f_native):
            current = _get_vlan(combo)
            combo.blockSignals(True)
            combo.clear()
            for v in snap.vlans:
                combo.addItem(f"{v.id} — {v.name}", v.id)
            combo.setEditText(current)
            combo.blockSignals(False)
        self.rb_trunk.setChecked(p.mode == "trunk")
        self.rb_access.setChecked(p.mode != "trunk")
        _set_vlan(self.f_access, p.access_vlan)
        _set_vlan(self.f_native, p.native_vlan)
        self.f_allowed.setText(p.trunk_vlans if p.mode == "trunk" else "")

        member = bool(p.channel)
        l2_editable = p.editable and p.is_l2 and not member
        for w in (self.rb_access, self.rb_trunk, self.f_access, self.f_native, self.f_allowed):
            w.setEnabled(l2_editable)
        self.f_mtu.setEnabled(p.editable and not member)
        self.f_desc.setEnabled(p.editable)
        if member:
            self.sw_note.setText(f"Порт входит в {p.channel}: режим, VLAN и MTU задаются на {p.channel}.")
        elif not p.is_l2:
            self.sw_note.setText("Интерфейс не в режиме switchport (routed): адреса — кнопка «IP-адреса…».")
        else:
            self.sw_note.setText("Allowed VLAN задаёт список целиком. Чтобы добавить VLAN к транку, "
                                 "удобнее кнопка «Trunk» в окне «Интерфейсы» (действие «Добавить»).")
        self._mode_toggled()

    def _load_status(self, p: Port, snap: Snapshot):
        flags = ["enabled" if p.admin_up else "disabled"]
        if p.state == "connected":
            flags.append("running")
        if p.channel:
            flags.append(f"slave ({p.channel})")
        self.flags.setText("   ".join(flags) + f"   ·   {STATE_LABELS.get(p.state.lower(), p.state)}")

        lines = [f"Состояние: {p.state}", f"Режим: {p.mode}", f"VLAN: {p.vlan_summary}",
                 f"MTU: {p.mtu}", f"Тип: {p.type}"]
        pc = next((c for c in snap.port_channels if c.name == p.name), None)
        if pc:
            lines.append("Участники: " + ", ".join(f"{m} ({MEMBER_FLAGS.get(f, f)})" for m, f in pc.members))
        nbrs = snap.neighbors_by_port().get(p.name, [])
        for n in nbrs:
            lines += ["", f"LLDP-сосед: {n.system_name or n.chassis_id}", f"  порт: {n.port_id} {n.port_desc}",
                      f"  mgmt: {n.mgmt_addr or '—'}", f"  {n.system_desc}"]
        self.status_text.setPlainText("\n".join(lines))

        s = snap.stats.get(p.name)
        if s:
            pct = lambda v: "" if v is None else f" ({v:.1f}%)"  # noqa: E731
            self.traffic_text.setPlainText("\n".join([
                f"In:  {s.in_bps / 1e6:,.1f} Мбит/с{pct(s.in_pct)}".replace(",", " "),
                f"Out: {s.out_bps / 1e6:,.1f} Мбит/с{pct(s.out_pct)}".replace(",", " "),
                "",
                f"CRC: {s.crc}", f"In errors: {s.in_errors}", f"Out errors: {s.out_errors}",
                f"In discards: {s.in_discards}", f"Out discards: {s.out_discards}",
                "", f"Последний флап: {s.last_flap}", f"Счётчики сброшены: {s.cleared}",
            ]))

    def _mode_toggled(self):
        trunk = self.rb_trunk.isChecked()
        enabled = self.rb_trunk.isEnabled()
        self.f_access.setEnabled(enabled and not trunk)
        self.f_native.setEnabled(enabled and trunk)
        self.f_allowed.setEnabled(enabled and trunk)

    def _update_buttons(self):
        ok = self.main.client is not None and not self.main.busy and self.port is not None
        editable = ok and self.port.editable
        for b in (self.b_ok, self.b_apply):
            b.setEnabled(editable)
        self.b_enable.setEnabled(editable and not self.port.admin_up)
        self.b_disable.setEnabled(editable and self.port.admin_up)
        self.b_mac.setEnabled(ok)
        self.b_ip.setVisible(self.port is not None and self.port.mode == "routed")

    # ------------------------------------------------------------------ команды

    def build_commands(self, quiet: bool = False) -> list[str]:
        """Команды для изменённых полей. quiet — без исключений (для проверки «есть ли правки»)."""
        p = self.port
        if p is None or not p.editable:
            return []
        try:
            cmds: list[str] = []
            if self.f_desc.text().strip() != p.description:
                cmds += C.port_description([p.name], self.f_desc.text())
            if not p.channel:
                mtu = self._mtu_value()
                if p.mtu is not None and str(mtu) != str(p.mtu):
                    cmds += C.port_mtu([p], mtu, self.main.snapshot.jumbo_mtu)
            if p.is_l2 and not p.channel:
                if self.rb_access.isChecked():
                    vlan = _get_vlan(self.f_access)
                    if p.mode != "access" or vlan != str(p.access_vlan):
                        cmds += C.port_access([p.name], vlan)
                else:
                    native = _get_vlan(self.f_native)
                    allowed = self.f_allowed.text().strip()
                    changed_native = native != str(p.native_vlan or "")
                    changed_allowed = allowed.replace(" ", "") != p.trunk_vlans.replace(" ", "")
                    if p.mode != "trunk" or changed_native or changed_allowed:
                        cmds += C.port_trunk([p.name], native or None,
                                             allowed if (changed_allowed or p.mode != "trunk") else "",
                                             C.TRUNK_REPLACE)
            return C.merge_blocks(cmds)
        except C.ValidationError:
            if quiet:
                return ["?"]  # есть правки, пусть и некорректные
            raise

    def _warnings(self) -> list[str]:
        p, snap = self.port, self.main.snapshot
        out = []
        if p.is_l2 and not p.channel:
            if self.rb_access.isChecked() and (p.mode != "access" or _get_vlan(self.f_access) != str(p.access_vlan)):
                out += checks.access([p], _get_vlan(self.f_access), snap.vlans)
            if self.rb_trunk.isChecked() and (p.mode != "trunk" or
                                              self.f_allowed.text().replace(" ", "") != p.trunk_vlans.replace(" ", "")):
                out += checks.trunk([p], C.TRUNK_REPLACE)
        new_mtu = self._mtu_value()
        if isinstance(new_mtu, int) and p.mtu is not None and new_mtu != p.mtu:
            out += checks.mtu([p], new_mtu, snap)
        return out

    def _mtu_value(self) -> int | str:
        """«9216 (jumbo)» → 9216; нечисловой ввод возвращается как есть (его отклонит проверка)."""
        text = self.f_mtu.currentText().strip()
        m = re.match(r"\d+", text)
        return int(m.group()) if m else text

    def on_apply(self) -> bool:
        try:
            cmds = self.build_commands()
        except C.ValidationError as e:
            QMessageBox.warning(self, self.title, str(e))
            return False
        if not cmds:
            return True
        return self.main.apply(self.title, cmds, self._warnings())

    def on_ok(self):
        if self.on_apply():
            self.close_window()

    def _admin(self, up: bool):
        if self.port:
            self.main.port_admin([self.port], up)

    def close_window(self):
        sub = self.parentWidget()
        (sub or self).close()
