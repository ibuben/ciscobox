"""Диалоги: подключение, подтверждение команд, редактирование портов и VLAN."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSpinBox,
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

    def __init__(self, title: str, commands: list[str], warnings: list[str] | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 420)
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
    def __init__(self, ports: list[Port], parent=None):
        super().__init__(parent)
        self.ports = ports
        self.setWindowTitle("Описание порта")
        self.setMinimumWidth(420)
        self.edit = QLineEdit(ports[0].description if len(ports) == 1 else "")
        self.edit.setPlaceholderText("пусто = удалить описание")
        self.edit.setMaxLength(254)
        lay = QVBoxLayout(self)
        lay.addWidget(_ports_label(ports))
        lay.addWidget(self.edit)
        lay.addWidget(_buttons(self, "Далее"))

    def build(self):
        return C.port_description([p.name for p in self.ports], self.edit.text())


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
