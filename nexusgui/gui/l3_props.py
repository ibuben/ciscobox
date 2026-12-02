"""Окно свойств L3-интерфейса (SVI, loopback, routed-порт, mgmt0): адреса, VRF, описание."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import checks
from .. import commands as C
from ..model import L3_KINDS, L3Interface, Snapshot
from .port_props import _ro
from .style import icon

if TYPE_CHECKING:
    from .main_window import MainWindow


class L3PropsWindow(QWidget):
    default_size = (600, 420)
    icon_name = "ip"

    def __init__(self, main: "MainWindow", name: str):
        super().__init__()
        self.main = main
        self.name = name
        self.key = f"l3:{name}"
        self.title = f"IP-интерфейс <{name}>"
        self.it: L3Interface | None = None

        self.f_name = _ro(name)
        self.f_kind = _ro()
        self.f_desc = QLineEdit()
        self.f_desc.setMaxLength(254)
        self.f_vrf = QComboBox()
        self.f_vrf.setEditable(True)
        self.f_primary = QLineEdit()
        self.f_primary.setPlaceholderText("10.0.10.1/24 или 10.0.10.1 255.255.255.0; пусто — без адреса")
        self.f_secondary = QPlainTextEdit()
        self.f_secondary.setPlaceholderText("по одному адресу в строке, например 10.0.11.1/24")
        self.f_secondary.setFixedHeight(70)
        self.f_mtu = QLineEdit()
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: #8a6d00")
        general = QWidget()
        form = QFormLayout(general)
        form.addRow("Имя:", self.f_name)
        form.addRow("Тип:", self.f_kind)
        form.addRow("Описание:", self.f_desc)
        form.addRow("VRF:", self.f_vrf)
        form.addRow("Основной адрес:", self.f_primary)
        form.addRow("Вторичные адреса:", self.f_secondary)
        form.addRow("MTU:", self.f_mtu)
        form.addRow(self.note)

        self.status_text = QPlainTextEdit(readOnly=True)
        self.tabs = QTabWidget()
        self.tabs.addTab(general, "Общие")
        self.tabs.addTab(self.status_text, "Статус")

        self.b_ok = QPushButton("OK", clicked=self.on_ok)
        self.b_cancel = QPushButton("Отмена", clicked=self.close_window)
        self.b_apply = QPushButton("Применить", clicked=self.on_apply)
        self.b_enable = QPushButton(icon("enable"), "Включить", clicked=lambda: self._admin(True))
        self.b_disable = QPushButton(icon("disable"), "Выключить", clicked=lambda: self._admin(False))
        self.b_port = QPushButton(icon("ports"), "Порт…", clicked=lambda: main.open_port_props(self.name))
        right = QVBoxLayout()
        for b in (self.b_ok, self.b_cancel, self.b_apply):
            right.addWidget(b)
        right.addSpacing(10)
        for b in (self.b_enable, self.b_disable, self.b_port):
            right.addWidget(b)
        right.addStretch(1)

        self.flags = QLabel(objectName="listStatus")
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

    def on_snapshot(self, snap: Snapshot, force: bool = False):
        it = next((i for i in snap.l3 if i.name == self.name), None)
        if it is None:
            self.it = None
            self.flags.setText("интерфейс не найден на коммутаторе")
            self._update_buttons()
            return
        dirty = self.it is not None and bool(self.build_commands(quiet=True))
        self.it = it
        if force or not dirty:
            self._load_form(it, snap)
        self._load_status(it)
        self._update_buttons()

    def _load_form(self, it: L3Interface, snap: Snapshot):
        self.f_kind.setText(L3_KINDS.get(it.kind, it.kind))
        self.f_desc.setText(it.description)
        self.f_vrf.clear()
        self.f_vrf.addItems(snap.vrfs or ["default"])
        self.f_vrf.setCurrentText(it.vrf)
        self.f_primary.setText(it.primary.cidr if it.primary else "")
        self.f_secondary.setPlainText("\n".join(a.cidr for a in it.secondaries))
        self.f_mtu.setText(str(it.mtu or ""))
        for w in (self.f_desc, self.f_vrf, self.f_primary, self.f_secondary):
            w.setEnabled(it.editable)
        # MTU здесь только у SVI; у портов — в свойствах порта (с учётом jumbo/L2-правил).
        self.f_mtu.setEnabled(it.kind == "svi")
        notes = []
        if not it.editable:
            notes.append("mgmt0 только для просмотра: обычно через него идёт само подключение.")
        if it.kind == "routed":
            notes.append("MTU, скорость и прочие настройки порта — кнопка «Порт…».")
        if it.kind == "svi" and snap.jumbo_mtu_known:
            notes.append(f"Jumbo MTU коммутатора: {snap.jumbo_mtu}.")
        self.note.setText(" ".join(notes))
        self.b_port.setVisible(it.kind == "routed")

    def _load_status(self, it: L3Interface):
        flags = ["enabled" if it.admin_up else "disabled"]
        if it.is_up:
            flags.append("running")
        if not it.editable:
            flags.append("read-only")
        self.flags.setText("   ".join(flags) + f"   ·   VRF {it.vrf}")
        lines = [f"Состояние: {'выключен' if not it.admin_up else it.oper}", f"VRF: {it.vrf}",
                 f"MTU: {it.mtu or '—'}", ""]
        for a in it.addresses:
            lines.append(f"{'secondary' if a.secondary else 'основной'}: {a.cidr}")
        if not it.addresses:
            lines.append("IP-адрес не назначен")
        self.status_text.setPlainText("\n".join(lines))

    def _update_buttons(self):
        ok = self.main.client is not None and not self.main.busy and self.it is not None
        editable = ok and self.it.editable
        for b in (self.b_ok, self.b_apply):
            b.setEnabled(editable)
        self.b_enable.setEnabled(editable and not self.it.admin_up)
        self.b_disable.setEnabled(editable and self.it.admin_up)

    # ------------------------------------------------------------------ команды

    def _form_addresses(self) -> tuple[str, list[str]]:
        primary = C.check_ip(self.f_primary.text()) if self.f_primary.text().strip() else ""
        return primary, C.check_ip_list(self.f_secondary.toPlainText())

    def build_commands(self, quiet: bool = False) -> list[str]:
        it = self.it
        if it is None or not it.editable:
            return []
        try:
            cmds: list[str] = []
            if self.f_desc.text().strip() != it.description:
                cmds += C.l3_description([it.name], self.f_desc.text())
            if it.kind == "svi" and self.f_mtu.text().strip() != str(it.mtu or ""):
                cmds += C.l3_mtu(it.name, self.f_mtu.text())
            primary, secondaries = self._form_addresses()
            cmds += C.l3_addresses(it.name, it.vrf, it.primary.cidr if it.primary else None,
                                   [a.cidr for a in it.secondaries],
                                   self.f_vrf.currentText(), primary, secondaries)
            return C.merge_blocks(cmds)
        except C.ValidationError:
            if quiet:
                return ["?"]
            raise

    def on_apply(self) -> bool:
        try:
            cmds = self.build_commands()
            primary, secondaries = self._form_addresses()
        except C.ValidationError as e:
            QMessageBox.warning(self, self.title, str(e))
            return False
        if not cmds:
            return True
        cidrs = ([primary] if primary else []) + secondaries
        warnings = checks.l3_change(self.it, C.check_vrf(self.f_vrf.currentText()), cidrs,
                                    self.main.snapshot, self.main.host)
        return self.main.apply(self.title, cmds, warnings)

    def on_ok(self):
        if self.on_apply():
            self.close_window()

    def _admin(self, up: bool):
        if self.it:
            self.main.l3_admin([self.it], up)

    def close_window(self):
        sub = self.parentWidget()
        (sub or self).close()
