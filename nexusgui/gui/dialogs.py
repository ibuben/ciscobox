"""Диалоги: подключение, подтверждение команд, редактирование портов и VLAN."""

from __future__ import annotations

import html

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QRadioButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
)

from .. import commands as C
from .. import profiles
from ..model import Port, Vlan
from ..transport import DEFAULT_PORTS, METHOD_LABELS, ConnectionParams


def _buttons(dialog: QDialog, ok_text: str = "OK") -> QDialogButtonBox:
    box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    box.button(QDialogButtonBox.Ok).setText(ok_text)
    box.button(QDialogButtonBox.Cancel).setText("Отмена")
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    return box


class ValidatingDialog(QDialog):
    """Диалог, который строит команды в build() и не закрывается при ошибке проверки."""

    commands: list[str] = []

    def build(self) -> list[str]:
        raise NotImplementedError

    def accept(self):
        try:
            self.commands = self.build()
        except C.ValidationError as e:
            QMessageBox.warning(self, "Проверьте ввод", str(e))
            return
        super().accept()


# --------------------------------------------------------------------------- подключение


class ConnectDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Подключение к коммутатору")
        self.setMinimumWidth(420)
        self.params: ConnectionParams | None = None
        self.profiles = profiles.load_profiles()

        self.host = QComboBox()
        self.host.setEditable(True)
        self.host.addItems([p["host"] for p in self.profiles])
        self.host.currentTextChanged.connect(self._fill_from_profile)

        self.method = QComboBox()
        for key, label in METHOD_LABELS.items():
            self.method.addItem(label, key)
        self.method.currentIndexChanged.connect(self._method_changed)

        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(DEFAULT_PORTS["nxapi"])
        self.user = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.verify = QCheckBox("Проверять TLS-сертификат")
        self.remember = QCheckBox("Запомнить пароль (Windows Credential Manager)")
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #8a6d00")

        form = QFormLayout()
        form.addRow("Адрес (mgmt IP):", self.host)
        form.addRow("Протокол:", self.method)
        form.addRow("Порт:", self.port)
        form.addRow("Пользователь:", self.user)
        form.addRow("Пароль:", self.password)
        form.addRow("", self.verify)
        form.addRow("", self.remember)

        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.hint)
        lay.addWidget(_buttons(self, "Подключиться"))

        if self.profiles:
            self._fill_from_profile(self.profiles[0]["host"])
        self._method_changed()

    def _fill_from_profile(self, host: str):
        prof = next((p for p in self.profiles if p.get("host") == host), None)
        if not prof:
            return
        idx = self.method.findData(prof.get("method", "nxapi"))
        if idx >= 0:
            self.method.setCurrentIndex(idx)
        self.port.setValue(int(prof.get("port") or DEFAULT_PORTS[prof.get("method", "nxapi")]))
        self.user.setText(prof.get("username", ""))
        self.verify.setChecked(bool(prof.get("verify_tls")))
        pw = profiles.get_password(host, prof.get("username", ""))
        self.password.setText(pw or "")
        self.remember.setChecked(pw is not None)

    def _method_changed(self):
        m = self.method.currentData()
        if self.port.value() in DEFAULT_PORTS.values():
            self.port.setValue(DEFAULT_PORTS[m])
        self.verify.setEnabled(m == "nxapi")
        self.hint.setText({
            "nxapi": "На коммутаторе должно быть включено: conf t → feature nxapi",
            "ssh": "Нужен feature ssh (обычно включён по умолчанию).",
            "telnet": "Telnet передаёт пароль открытым текстом. Используйте только для "
                      "первичной настройки (например, чтобы включить feature nxapi).",
        }[m])

    def accept(self):
        host = self.host.currentText().strip()
        if not host or not self.user.text().strip():
            QMessageBox.warning(self, "Подключение", "Укажите адрес и пользователя.")
            return
        method = self.method.currentData()
        self.params = ConnectionParams(
            host=host,
            username=self.user.text().strip(),
            password=self.password.text(),
            method=method,
            port=self.port.value(),
            verify_tls=self.verify.isChecked(),
        )
        profiles.save_profile({
            "host": host, "method": method, "port": self.port.value(),
            "username": self.params.username, "verify_tls": self.params.verify_tls,
        })
        profiles.set_password(host, self.params.username,
                              self.params.password if self.remember.isChecked() else None)
        super().accept()


# --------------------------------------------------------------------------- подтверждение


class ConfirmDialog(QDialog):
    """Показывает команды, которые будут отправлены, и предупреждения."""

    def __init__(self, title: str, commands: list[str], warnings: list[str] | None = None, parent=None,
                 rollback: tuple[bool, int, str | None] | None = None):
        """rollback = (включён по умолчанию, минуты, название ожидающего изменения или None)."""
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 440)
        self.auto_rollback: QCheckBox | None = None
        self.rollback_minutes = QSpinBox(minimum=2, maximum=60, suffix=" мин")
        lay = QVBoxLayout(self)
        for w in warnings or []:
            lbl = QLabel("⚠ " + w)
            lbl.setWordWrap(True)
            lbl.setStyleSheet("color: #b00020; font-weight: 600")
            lay.addWidget(lbl)
        lay.addWidget(QLabel("На коммутатор будут отправлены команды (running-config):"))
        text = QPlainTextEdit("\n".join(commands))
        text.setReadOnly(True)
        text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        lay.addWidget(text)
        lay.addWidget(QLabel("В startup-config изменения попадут только после «Сохранить конфигурацию»."))
        if rollback is not None:
            on, minutes, waiting = rollback
            self.rollback_minutes.setValue(minutes)
            self.auto_rollback = QCheckBox("Автооткат, если не подтвердить изменение в течение")
            self.auto_rollback.setChecked(on and waiting is None)
            row = QHBoxLayout()
            row.addWidget(self.auto_rollback)
            row.addWidget(self.rollback_minutes)
            row.addStretch(1)
            lay.addLayout(row)
            if waiting is not None:
                self.auto_rollback.setEnabled(False)
                self.rollback_minutes.setEnabled(False)
                hint = QLabel(f"Ещё не подтверждено изменение «{waiting}». Если его откатить, отменится и это.")
                hint.setStyleSheet("color: #b00020")
            else:
                hint = QLabel("Перед изменением на коммутаторе создаётся checkpoint. Если после изменения "
                              "связь пропадёт и подтвердить будет нельзя, коммутатор сам вернёт конфигурацию.")
                hint.setStyleSheet("color: gray")
            hint.setWordWrap(True)
            lay.addWidget(hint)
        lay.addWidget(_buttons(self, "Применить"))


# --------------------------------------------------------------------------- порты


def _vlan_combo(vlans: list[Vlan], current: int | None = None) -> QComboBox:
    combo = QComboBox()
    combo.setEditable(True)
    for v in vlans:
        combo.addItem(f"{v.id} — {v.name}", v.id)
    if current is not None:
        idx = combo.findData(current)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        else:
            combo.setEditText(str(current))
    return combo


def _combo_vlan(combo: QComboBox) -> str:
    """Номер VLAN из редактируемого комбобокса: «10 — users» → «10»."""
    return combo.currentText().split("—")[0].strip()


def _ports_label(ports: list[Port]) -> QLabel:
    names = ", ".join(p.name for p in ports[:8]) + (f" и ещё {len(ports) - 8}" if len(ports) > 8 else "")
    lbl = QLabel(f"Порты: {names}")
    lbl.setWordWrap(True)
    return lbl


class DescriptionDialog(ValidatingDialog):
    def __init__(self, ports: list[Port], parent=None, build_fn=None, title: str = "Описание порта"):
        super().__init__(parent)
        self.ports = ports
        self.build_fn = build_fn or C.port_description
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        self.edit = QLineEdit(ports[0].description if len(ports) == 1 else "")
        self.edit.setPlaceholderText("пусто = удалить описание")
        self.edit.setMaxLength(254)
        lay = QVBoxLayout(self)
        lay.addWidget(_ports_label(ports))
        lay.addWidget(self.edit)
        lay.addWidget(_buttons(self, "Далее"))

    def build(self):
        return self.build_fn([p.name for p in self.ports], self.edit.text())


class AccessVlanDialog(ValidatingDialog):
    def __init__(self, ports: list[Port], vlans: list[Vlan], parent=None):
        super().__init__(parent)
        self.ports = ports
        self.setWindowTitle("Access VLAN")
        self.setMinimumWidth(380)
        self.combo = _vlan_combo(vlans, ports[0].access_vlan if len(ports) == 1 else None)
        lay = QVBoxLayout(self)
        lay.addWidget(_ports_label(ports))
        form = QFormLayout()
        form.addRow("VLAN:", self.combo)
        lay.addLayout(form)
        lay.addWidget(_buttons(self, "Далее"))

    @property
    def vlan(self) -> str:
        return _combo_vlan(self.combo)

    def build(self):
        return C.port_access([p.name for p in self.ports], self.vlan)


class TrunkDialog(ValidatingDialog):
    ACTIONS = [
        (C.TRUNK_ADD, "Добавить VLAN к списку разрешённых"),
        (C.TRUNK_REMOVE, "Убрать VLAN из списка разрешённых"),
        (C.TRUNK_REPLACE, "Заменить список целиком"),
    ]

    def __init__(self, ports: list[Port], vlans: list[Vlan], parent=None):
        super().__init__(parent)
        self.ports = ports
        self.setWindowTitle("Trunk")
        self.setMinimumWidth(460)
        single = ports[0] if len(ports) == 1 else None
        all_trunk = all(p.mode == "trunk" for p in ports)

        self.native = _vlan_combo(vlans, single.native_vlan if single and single.mode == "trunk" else None)
        if not single or single.mode != "trunk":
            self.native.setEditText("")
        self.native.lineEdit().setPlaceholderText("не менять")
        self.action = QComboBox()
        for key, label in self.ACTIONS:
            self.action.addItem(label, key)
        if not all_trunk:
            # Порт ещё не trunk — логично задать список целиком.
            self.action.setCurrentIndex(2)
        self.allowed = QLineEdit()
        self.allowed.setPlaceholderText("например 10,20,30-35 или all")

        cur = QLabel(f"Сейчас разрешены: {single.trunk_vlans}" if single and single.mode == "trunk" else "")
        cur.setWordWrap(True)

        lay = QVBoxLayout(self)
        lay.addWidget(_ports_label(ports))
        lay.addWidget(cur)
        form = QFormLayout()
        form.addRow("Native VLAN:", self.native)
        form.addRow("Действие:", self.action)
        form.addRow("VLAN:", self.allowed)
        lay.addLayout(form)
        lay.addWidget(_buttons(self, "Далее"))

    @property
    def action_key(self) -> str:
        return self.action.currentData()

    def build(self):
        return C.port_trunk([p.name for p in self.ports], _combo_vlan(self.native) or None,
                            self.allowed.text(), self.action_key)


class MtuDialog(ValidatingDialog):
    """Выбор MTU: стандартный, jumbo (system jumbomtu) или произвольный — только для routed-портов."""

    def __init__(self, ports: list[Port], jumbo_mtu: int, parent=None):
        super().__init__(parent)
        self.ports = ports
        self.jumbo_mtu = jumbo_mtu
        self.setWindowTitle("MTU / Jumbo frame")
        self.setMinimumWidth(420)
        any_l2 = any(p.is_l2 for p in ports)
        current = ports[0].mtu if len({p.mtu for p in ports}) == 1 else None

        self.rb_std = QRadioButton(f"Стандартный — {C.MTU_DEFAULT}")
        self.rb_jumbo = QRadioButton(f"Jumbo — {jumbo_mtu} (system jumbomtu)")
        self.rb_custom = QRadioButton("Другое значение (только для routed-портов)")
        self.custom = QSpinBox()
        self.custom.setRange(C.MTU_MIN, C.MTU_MAX)
        self.custom.setValue(current or 9000)
        self.rb_custom.setEnabled(not any_l2)
        self.rb_custom.toggled.connect(self.custom.setEnabled)
        self.custom.setEnabled(False)
        if current == C.MTU_DEFAULT:
            self.rb_std.setChecked(True)
        elif current == jumbo_mtu or current is None:
            self.rb_jumbo.setChecked(True)
        elif not any_l2:
            self.rb_custom.setChecked(True)
        else:
            self.rb_jumbo.setChecked(True)

        lay = QVBoxLayout(self)
        lay.addWidget(_ports_label(ports))
        if current:
            lay.addWidget(QLabel(f"Сейчас: {current}"))
        for w in (self.rb_std, self.rb_jumbo, self.rb_custom, self.custom):
            lay.addWidget(w)
        note = QLabel("MTU должен совпадать на обоих концах линка и на всём пути: соседние "
                      "коммутаторы, сетевые карты серверов/СХД (на хостах обычно 9000). "
                      "Иначе крупные кадры будут молча теряться.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #8a6d00")
        lay.addWidget(note)
        lay.addWidget(_buttons(self, "Далее"))

    @property
    def value(self) -> int:
        if self.rb_std.isChecked():
            return C.MTU_DEFAULT
        if self.rb_jumbo.isChecked():
            return self.jumbo_mtu
        return self.custom.value()

    def build(self):
        return C.port_mtu(self.ports, self.value, self.jumbo_mtu)


# --------------------------------------------------------------------------- port-channel


def _port_list(ports: list[Port], neighbors: dict, checked: set[str] | None = None) -> QListWidget:
    lst = QListWidget()
    for p in ports:
        nbr = "; ".join(n.short for n in neighbors.get(p.name, []))
        text = f"{p.name}  {p.description}  [{p.mode}"
        text += f", VLAN {p.vlan_summary}" if p.vlan_summary else ""
        text += f", {p.state}]" + (f"  ↔ {nbr}" if nbr else "")
        item = QListWidgetItem(text)
        item.setData(Qt.UserRole, p.name)
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Checked if checked and p.name in checked else Qt.Unchecked)
        lst.addItem(item)
    return lst


def _checked(lst: QListWidget, ports: list[Port]) -> list[Port]:
    by_name = {p.name: p for p in ports}
    return [by_name[lst.item(i).data(Qt.UserRole)] for i in range(lst.count())
            if lst.item(i).checkState() == Qt.Checked]


class PortChannelCreateDialog(ValidatingDialog):
    def __init__(self, free_ports: list[Port], preselected: set[str], existing: list[int],
                 neighbors: dict, lacp_enabled: bool | None, parent=None):
        super().__init__(parent)
        self.free_ports = free_ports
        self.existing = existing
        self.lacp_enabled = lacp_enabled
        self.setWindowTitle("Создать port-channel")
        self.resize(640, 520)
        self.group = QSpinBox()
        self.group.setRange(C.PC_MIN, C.PC_MAX)
        self.group.setValue(next(n for n in range(1, C.PC_MAX + 1) if n not in existing))
        self.mode = QComboBox()
        for key, label in C.PC_MODES.items():
            self.mode.addItem(label, key)
        self.desc = QLineEdit()
        self.desc.setPlaceholderText("например esx-01 или uplink-core")
        self.ports = _port_list(free_ports, neighbors, preselected)

        form = QFormLayout()
        form.addRow("Номер:", self.group)
        form.addRow("Режим:", self.mode)
        form.addRow("Описание:", self.desc)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(QLabel("Участники (порты должны быть настроены одинаково: режим, VLAN, MTU):"))
        lay.addWidget(self.ports)
        hint = QLabel("Port-channel наследует настройки портов. На соседнем устройстве должен быть "
                      "настроен такой же LAG с теми же портами.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #8a6d00")
        lay.addWidget(hint)
        lay.addWidget(_buttons(self, "Далее"))

    @property
    def members(self) -> list[Port]:
        return _checked(self.ports, self.free_ports)

    @property
    def mode_key(self) -> str:
        return self.mode.currentData()

    def build(self):
        return C.pc_create(self.group.value(), self.members, self.mode_key, self.desc.text(),
                           self.existing, self.lacp_enabled)


class PortPickDialog(ValidatingDialog):
    """Выбор портов для добавления в port-channel или удаления из него."""

    def __init__(self, title: str, label: str, ports: list[Port], neighbors: dict, build_fn, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(620, 460)
        self.all_ports = ports
        self.build_fn = build_fn
        self.list = _port_list(ports, neighbors)
        lay = QVBoxLayout(self)
        lbl = QLabel(label)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        lay.addWidget(self.list)
        lay.addWidget(_buttons(self, "Далее"))

    @property
    def selected(self) -> list[Port]:
        return _checked(self.list, self.all_ports)

    def build(self):
        if not self.selected:
            raise C.ValidationError("Отметьте хотя бы один порт.")
        return self.build_fn(self.selected)


# --------------------------------------------------------------------------- diff конфигурации


class DiffDialog(QDialog):
    """Показывает unified diff с подсветкой. ok_text=None — только просмотр."""

    def __init__(self, title: str, diff: list[str], header: str = "", ok_text: str | None = None,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 600)
        lay = QVBoxLayout(self)
        from ..configtools import diff_stats

        added, removed = diff_stats(diff)
        summary = header + ("\n" if header else "")
        summary += f"Добавлено строк: {added}, удалено: {removed}" if diff else "Отличий нет."
        lbl = QLabel(summary)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        view = QTextEdit(readOnly=True)
        view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        view.setLineWrapMode(QTextEdit.NoWrap)
        colors = {"+": "#43a047", "-": "#e53935", "@": "#42a5f5"}
        lines = []
        for ln in diff:
            color = colors.get(ln[:1]) if not ln.startswith(("+++", "---")) else "#8a8a8a"
            text = html.escape(ln) or "&nbsp;"
            lines.append(f'<span style="color:{color}">{text}</span>' if color else text)
        view.setHtml("<pre style='margin:0'>" + "\n".join(lines) + "</pre>")
        lay.addWidget(view)
        if ok_text:
            lay.addWidget(_buttons(self, ok_text))
        else:
            box = QDialogButtonBox(QDialogButtonBox.Close)
            box.button(QDialogButtonBox.Close).setText("Закрыть")
            box.rejected.connect(self.reject)
            lay.addWidget(box)


# --------------------------------------------------------------------------- VLAN


class VlanDialog(ValidatingDialog):
    """Создание (vlan=None) или переименование VLAN."""

    def __init__(self, vlan: Vlan | None = None, parent=None):
        super().__init__(parent)
        self.vlan = vlan
        self.setWindowTitle("Переименовать VLAN" if vlan else "Создать VLAN")
        self.vid = QSpinBox()
        self.vid.setRange(C.VLAN_MIN, C.VLAN_MAX)
        self.name = QLineEdit()
        self.name.setMaxLength(32)
        self.name.setPlaceholderText("латиница, цифры, _ . -")
        if vlan:
            self.vid.setValue(vlan.id)
            self.vid.setEnabled(False)
            self.name.setText(vlan.name)
        else:
            self.vid.setValue(2)
        form = QFormLayout(self)
        form.addRow("ID:", self.vid)
        form.addRow("Имя:", self.name)
        form.addRow(_buttons(self, "Далее"))
        self.name.setFocus(Qt.OtherFocusReason)

    def build(self):
        if self.vlan:
            return C.vlan_rename(self.vlan.id, self.name.text())
        return C.vlan_create(self.vid.value(), self.name.text())


class L3CreateDialog(ValidatingDialog):
    """Новый SVI или loopback с адресом."""

    def __init__(self, vlans: list[Vlan], vrfs: list[str], existing: set[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Новый L3-интерфейс")
        self.setMinimumWidth(440)
        self.rb_svi = QRadioButton("SVI (interface Vlan)")
        self.rb_lo = QRadioButton("Loopback")
        self.rb_svi.setChecked(True)
        self.vlan = _vlan_combo([v for v in vlans if f"Vlan{v.id}" not in existing])
        self.lo = QSpinBox()
        self.lo.setRange(0, 1023)
        self.lo.setValue(next(n for n in range(1024) if f"loopback{n}" not in existing))
        self.ip = QLineEdit()
        self.ip.setPlaceholderText("10.0.10.1/24 или 10.0.10.1 255.255.255.0; пусто — без адреса")
        self.desc = QLineEdit()
        self.desc.setMaxLength(254)
        self.vrf = QComboBox()
        self.vrf.setEditable(True)
        self.vrf.addItems([v for v in vrfs if v != "management"] or ["default"])
        self.up = QCheckBox("Включить (no shutdown)")
        self.up.setChecked(True)
        form = QFormLayout(self)
        form.addRow("Тип:", self.rb_svi)
        form.addRow("", self.rb_lo)
        form.addRow("VLAN:", self.vlan)
        form.addRow("Номер loopback:", self.lo)
        form.addRow("IP-адрес / маска:", self.ip)
        form.addRow("Описание:", self.desc)
        form.addRow("VRF:", self.vrf)
        form.addRow("", self.up)
        form.addRow(_buttons(self, "Далее"))
        self.form = form
        self.rb_svi.toggled.connect(self._kind_changed)
        self._kind_changed()

    @property
    def kind(self) -> str:
        return "svi" if self.rb_svi.isChecked() else "loopback"

    @property
    def number(self) -> str:
        return _combo_vlan(self.vlan) if self.kind == "svi" else str(self.lo.value())

    def _kind_changed(self):
        svi = self.kind == "svi"
        self.form.setRowVisible(self.vlan, svi)
        self.form.setRowVisible(self.lo, not svi)

    @property
    def name(self) -> str:
        return C.l3_name(self.kind, self.number)

    @property
    def cidr(self) -> str:
        return C.check_ip(self.ip.text()) if self.ip.text().strip() else ""

    def build(self):
        return C.l3_create(self.kind, self.number, self.ip.text(), self.desc.text(),
                           self.vrf.currentText(), self.up.isChecked())


class StaticRouteDialog(ValidatingDialog):
    """Новый статический маршрут или правка существующего (static — строка из конфигурации)."""

    def __init__(self, vrfs: list[str], interfaces: list[str], static=None, vrf: str = "default", parent=None):
        super().__init__(parent)
        self.static = static
        self.setWindowTitle("Статический маршрут" if static else "Новый статический маршрут")
        self.setMinimumWidth(460)
        self.vrf = QComboBox()
        self.vrf.setEditable(True)
        self.vrf.addItems(vrfs or ["default"])
        self.vrf.setCurrentText(static.vrf if static else vrf)
        self.prefix = QLineEdit(static.prefix if static else "")
        self.prefix.setPlaceholderText("10.1.0.0/16, 10.1.0.0 255.255.0.0 или default")
        self.nexthop = QLineEdit(static.nexthop if static else "")
        self.nexthop.setPlaceholderText("IP шлюза, например 172.16.0.2")
        self.iface = QComboBox()
        self.iface.setEditable(True)
        self.iface.addItems(["", "Null0"] + interfaces)
        self.iface.setCurrentText(static.iface if static else "")
        self.pref = QSpinBox()
        self.pref.setRange(1, 255)
        self.pref.setValue((static.pref or 1) if static else 1)
        self.name = QLineEdit(static.name if static else "")
        self.name.setMaxLength(50)
        self.tag = QLineEdit(static.tag if static else "")
        hint = QLabel("Достаточно шлюза. Интерфейс указывают, если шлюз нужно привязать к нему, "
                      "или Null0 — чтобы отбрасывать трафик. Дистанция 1 — обычный маршрут, "
                      "больше 110 — резервный (плавающий).")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        form = QFormLayout(self)
        form.addRow("VRF:", self.vrf)
        form.addRow("Назначение:", self.prefix)
        form.addRow("Шлюз (next-hop):", self.nexthop)
        form.addRow("Интерфейс:", self.iface)
        form.addRow("Дистанция:", self.pref)
        form.addRow("Имя:", self.name)
        form.addRow("Tag:", self.tag)
        form.addRow(hint)
        form.addRow(_buttons(self, "Далее"))

    @property
    def vrf_name(self) -> str:
        return C.check_vrf(self.vrf.currentText())

    @property
    def prefix_value(self) -> str:
        return C.check_prefix(self.prefix.text())

    def build(self):
        add = C.static_add(self.vrf.currentText(), self.prefix.text(), self.nexthop.text(),
                           self.iface.currentText(), self.pref.value(), self.name.text(), self.tag.text())
        if not self.static:
            return add
        new_line = add[-2 if self.vrf_name != "default" else -1].strip()[len("ip route "):]
        if self.vrf_name == self.static.vrf and new_line == self.static.line:
            raise C.ValidationError("Ничего не изменено.")
        if self.same_route:
            # Тот же маршрут с другими именем/дистанцией: старую строку нужно убрать первой.
            return C.static_delete([self.static]) + add
        # Новый маршрут сначала добавляем, потом убираем старый — без разрыва (make-before-break).
        return add + C.static_delete([self.static])

    @property
    def same_route(self) -> bool:
        s = self.static
        try:
            return bool(s) and s.vrf == self.vrf_name and C.check_prefix(s.prefix) == self.prefix_value                 and s.nexthop == self.nexthop.text().strip() and s.iface == self.iface.currentText().strip()
        except C.ValidationError:
            return False
