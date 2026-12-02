"""Главное окно: вкладки «Порты», «VLAN», «Журнал»."""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QFontDatabase, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .. import commands as C
from .. import profiles
from ..model import NexusClient, Port, Snapshot, Vlan
from ..transport import CommandError, ConnectionParams, connect
from .dialogs import (
    AccessVlanDialog,
    ConfirmDialog,
    ConnectDialog,
    DescriptionDialog,
    TrunkDialog,
    VlanDialog,
)
from .tables import (
    FilterProxy,
    LldpTableModel,
    MacFilterProxy,
    MacTableModel,
    PortTableModel,
    VlanTableModel,
)


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(object)


class _Task(QRunnable):
    def __init__(self, fn: Callable):
        super().__init__()
        self.fn = fn
        self.signals = _Signals()

    def run(self):
        try:
            result = self.fn()
        except Exception as e:  # noqa: BLE001 - показываем пользователю любую ошибку
            self.signals.failed.emit(e)
        else:
            self.signals.done.emit(result)


def _table(proxy) -> QTableView:
    t = QTableView()
    t.setModel(proxy)
    t.setSortingEnabled(True)
    t.sortByColumn(0, Qt.AscendingOrder)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.ExtendedSelection)
    t.setAlternatingRowColors(True)
    t.verticalHeader().setVisible(False)
    t.verticalHeader().setDefaultSectionSize(22)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
    t.horizontalHeader().setStretchLastSection(True)
    return t


class MainWindow(QMainWindow):
    def __init__(self, demo: bool = False):
        super().__init__()
        self.setWindowTitle("Nexus Manager")
        self.resize(1200, 720)
        self.client: NexusClient | None = None
        self.params: ConnectionParams | None = None
        self.snapshot = Snapshot()
        self.unsaved = False
        self._busy = False
        self._tasks: set[_Task] = set()
        self._closing = False

        self._build_toolbar()
        self._build_tabs()
        self._update_actions()

        if demo:
            from ..demo import DemoTransport

            self._attach(NexusClient(DemoTransport()), ConnectionParams("demo", "demo", "", "nxapi"))

    # ------------------------------------------------------------------ UI

    def _build_toolbar(self):
        tb = QToolBar("Основное")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.addToolBar(tb)
        self.act_connect = QAction("Подключиться…", self, triggered=self.on_connect)
        self.act_refresh = QAction("Обновить", self, triggered=self.refresh, shortcut=QKeySequence.Refresh)
        self.act_save = QAction("Сохранить конфигурацию", self, triggered=self.on_save)
        self.act_save.setToolTip("copy running-config startup-config")
        self.act_disconnect = QAction("Отключиться", self, triggered=self.on_disconnect)
        for a in (self.act_connect, self.act_refresh, self.act_save, self.act_disconnect):
            tb.addAction(a)
        self.info_label = QLabel("Не подключено")
        self.statusBar().addPermanentWidget(self.info_label)
        self.unsaved_label = QLabel()
        self.unsaved_label.setStyleSheet("color: #b00020; font-weight: 600")
        self.statusBar().addPermanentWidget(self.unsaved_label)

    def _build_tabs(self):
        tabs = QTabWidget()
        self.setCentralWidget(tabs)

        # --- Порты
        self.port_model = PortTableModel()
        self.port_proxy = FilterProxy(self.port_model)
        self.port_table = _table(self.port_proxy)
        self.port_table.doubleClicked.connect(lambda _: self.on_description())
        self.port_table.selectionModel().selectionChanged.connect(lambda *_: self._update_actions())
        port_filter = QLineEdit(placeholderText="Фильтр: порт, описание, VLAN, состояние…")
        port_filter.textChanged.connect(self.port_proxy.setFilterFixedString)

        self.btn_up = QPushButton("Включить", clicked=lambda: self.on_admin(True))
        self.btn_down = QPushButton("Выключить", clicked=lambda: self.on_admin(False))
        self.btn_desc = QPushButton("Описание…", clicked=self.on_description)
        self.btn_access = QPushButton("Access VLAN…", clicked=self.on_access)
        self.btn_trunk = QPushButton("Trunk…", clicked=self.on_trunk)
        self.port_buttons = [self.btn_up, self.btn_down, self.btn_desc, self.btn_access, self.btn_trunk]
        self.btn_port_macs = QPushButton("MAC на порту", clicked=self.on_port_macs)

        w = QWidget()
        lay = QVBoxLayout(w)
        top = QHBoxLayout()
        top.addWidget(port_filter, 1)
        for b in self.port_buttons:
            top.addWidget(b)
        top.addWidget(self.btn_port_macs)
        lay.addLayout(top)
        lay.addWidget(self.port_table)
        tabs.addTab(w, "Порты")

        # --- VLAN
        self.vlan_model = VlanTableModel()
        self.vlan_proxy = FilterProxy(self.vlan_model)
        self.vlan_table = _table(self.vlan_proxy)
        self.vlan_table.doubleClicked.connect(lambda _: self.on_vlan_rename())
        self.vlan_table.selectionModel().selectionChanged.connect(lambda *_: self._update_actions())
        vlan_filter = QLineEdit(placeholderText="Фильтр VLAN…")
        vlan_filter.textChanged.connect(self.vlan_proxy.setFilterFixedString)
        self.btn_vcreate = QPushButton("Создать…", clicked=self.on_vlan_create)
        self.btn_vrename = QPushButton("Переименовать…", clicked=self.on_vlan_rename)
        self.btn_vdelete = QPushButton("Удалить", clicked=self.on_vlan_delete)
        self.vlan_buttons = [self.btn_vcreate, self.btn_vrename, self.btn_vdelete]

        w = QWidget()
        lay = QVBoxLayout(w)
        top = QHBoxLayout()
        top.addWidget(vlan_filter, 1)
        for b in self.vlan_buttons:
            top.addWidget(b)
        lay.addLayout(top)
        lay.addWidget(self.vlan_table)
        tabs.addTab(w, "VLAN")

        # --- MAC-таблица
        self.mac_model = MacTableModel()
        self.mac_proxy = MacFilterProxy(self.mac_model)
        self.mac_table = _table(self.mac_proxy)
        self.mac_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        mac_filter = QLineEdit(placeholderText="MAC в любом формате (0050.56aa, 00:50:56, 005056…), порт…")
        mac_filter.textChanged.connect(lambda t: (self.mac_proxy.set_text(t), self._update_mac_count()))
        self.mac_port = QComboBox()
        self.mac_port.setMinimumContentsLength(14)
        self.mac_port.currentIndexChanged.connect(
            lambda _: (self.mac_proxy.set_port(self.mac_port.currentData() or ""), self._update_mac_count()))
        self.mac_vlan = QComboBox()
        self.mac_vlan.setMinimumContentsLength(10)
        self.mac_vlan.currentIndexChanged.connect(
            lambda _: (self.mac_proxy.set_vlan(self.mac_vlan.currentData() or ""), self._update_mac_count()))
        self.btn_mac_refresh = QPushButton("Обновить MAC", clicked=self.load_mac)
        self.mac_count = QLabel()

        w = QWidget()
        lay = QVBoxLayout(w)
        top = QHBoxLayout()
        top.addWidget(mac_filter, 1)
        top.addWidget(QLabel("Порт:"))
        top.addWidget(self.mac_port)
        top.addWidget(QLabel("VLAN:"))
        top.addWidget(self.mac_vlan)
        top.addWidget(self.btn_mac_refresh)
        lay.addLayout(top)
        lay.addWidget(self.mac_table)
        lay.addWidget(self.mac_count)
        self.mac_tab = w
        tabs.addTab(w, "MAC-адреса")
        self._mac_loaded = False
        self._fill_mac_combos()

        # --- LLDP
        self.lldp_model = LldpTableModel()
        self.lldp_proxy = FilterProxy(self.lldp_model)
        self.lldp_table = _table(self.lldp_proxy)
        lldp_filter = QLineEdit(placeholderText="Фильтр: порт, имя устройства, адрес…")
        lldp_filter.textChanged.connect(self.lldp_proxy.setFilterFixedString)
        self.lldp_status = QLabel()
        self.lldp_status.setWordWrap(True)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(lldp_filter)
        lay.addWidget(self.lldp_status)
        lay.addWidget(self.lldp_table)
        tabs.addTab(w, "LLDP-соседи")

        # --- Журнал
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        tabs.addTab(self.log_view, "Журнал")

        self.tabs = tabs
        tabs.currentChanged.connect(self._tab_changed)

    def _update_actions(self):
        connected = self.client is not None
        idle = not self._busy
        self.act_connect.setEnabled(idle and not connected)
        self.act_disconnect.setEnabled(idle and connected)
        self.act_refresh.setEnabled(idle and connected)
        self.act_save.setEnabled(idle and connected)
        ports = self.selected_ports()
        has_ports = idle and connected and bool(ports) and all(p.editable for p in ports)
        for b in self.port_buttons:
            b.setEnabled(has_ports)
        self.btn_port_macs.setEnabled(idle and connected and len(ports) == 1)
        self.btn_mac_refresh.setEnabled(idle and connected)
        vlans = self.selected_vlans()
        self.btn_vcreate.setEnabled(idle and connected)
        self.btn_vrename.setEnabled(idle and connected and len(vlans) == 1)
        self.btn_vdelete.setEnabled(idle and connected and bool(vlans))
        self.unsaved_label.setText("Есть несохранённые изменения" if self.unsaved else "")

    def log(self, text: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{stamp}] {text}")

    # ------------------------------------------------------------------ фоновые задачи

    def run_task(self, fn: Callable, on_done: Callable | None = None, status: str = "",
                 on_failed: Callable | None = None):
        if self._busy:
            return
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage(status)
        self.setCursor(Qt.BusyCursor)
        task = _Task(fn)
        self._tasks.add(task)

        def finish():
            self._tasks.discard(task)
            self._busy = False
            self.unsetCursor()
            self.statusBar().clearMessage()
            self._update_actions()

        def done(result):
            finish()
            if on_done:
                on_done(result)

        def failed(err):
            finish()
            self.log(f"ОШИБКА: {err}")
            if on_failed:
                on_failed(err)
            else:
                QMessageBox.critical(self, "Ошибка", str(err))

        task.signals.done.connect(done)
        task.signals.failed.connect(failed)
        QThreadPool.globalInstance().start(task)

    # ------------------------------------------------------------------ подключение

    def on_connect(self):
        dlg = ConnectDialog(self)
        if dlg.exec() != ConnectDialog.Accepted or not dlg.params:
            return
        params = dlg.params

        def work():
            client = NexusClient(connect(params))
            client.info()  # проверка, что логин и транспорт работают
            return client

        self.log(f"Подключение к {params.host} ({params.method})…")
        self.run_task(work, lambda client: self._attach(client, params), f"Подключение к {params.host}…")

    def _attach(self, client: NexusClient, params: ConnectionParams):
        self.client = client
        self.params = params
        self.unsaved = False
        self._mac_loaded = False

        def show_info(info):
            text = f"{info.hostname} · {info.model} · NX-OS {info.version} · {client.transport.description}"
            self.info_label.setText(text)
            self.setWindowTitle(f"Nexus Manager — {info.hostname or params.host}")
            self.log(f"Подключено: {text}")
            self.refresh()

        self.run_task(client.info, show_info, "Чтение show version…")

    def on_disconnect(self):
        if self.unsaved and not self._ask_discard():
            return
        if self.client:
            self.client.close()
        self.log("Отключено.")
        self.client = None
        self.unsaved = False
        self.snapshot = Snapshot()
        self.port_model.set_ports([])
        self.vlan_model.set_vlans([])
        self.mac_model.set_items([])
        self.lldp_model.set_items([])
        self.lldp_status.clear()
        self._mac_loaded = False
        self._fill_mac_combos()
        self._update_mac_count()
        self.info_label.setText("Не подключено")
        self.setWindowTitle("Nexus Manager")
        self._update_actions()

    def _ask_discard(self) -> bool:
        r = QMessageBox.question(
            self, "Несохранённые изменения",
            "Изменения есть в running-config, но не сохранены в startup-config.\n"
            "После перезагрузки коммутатора они пропадут. Продолжить без сохранения?",
        )
        return r == QMessageBox.Yes

    # ------------------------------------------------------------------ чтение

    def refresh(self):
        if not self.client:
            return
        self.run_task(self.client.snapshot, self._show_snapshot, "Чтение портов и VLAN…")

    def _show_snapshot(self, snap: Snapshot):
        self.snapshot = snap
        self.port_model.set_ports(snap.ports, snap.neighbors_by_port())
        self.vlan_model.set_vlans(snap.vlans)
        self.lldp_model.set_items(snap.lldp)
        if snap.lldp_error:
            self.lldp_status.setText("⚠ " + snap.lldp_error)
            self.lldp_status.setStyleSheet("color: #b00020")
            self.log(snap.lldp_error)
        else:
            self.lldp_status.setText(f"Соседей: {len(snap.lldp)}")
            self.lldp_status.setStyleSheet("")
        for t in (self.port_table, self.vlan_table, self.lldp_table):
            t.resizeColumnsToContents()
        self._fill_mac_combos()
        self.statusBar().showMessage(
            f"Портов: {len(snap.ports)}, VLAN: {len(snap.vlans)}, LLDP-соседей: {len(snap.lldp)}", 5000)
        self._update_actions()
        if self.tabs.currentWidget() is self.mac_tab:
            # Открыта вкладка MAC — после изменений перечитаем и её.
            self._mac_loaded = False
            QTimer.singleShot(0, self._tab_changed)

    # ------------------------------------------------------------------ MAC-таблица

    def _fill_mac_combos(self):
        """Списки портов и VLAN для фильтров MAC, с сохранением текущего выбора."""
        for combo, items in (
            (self.mac_port, [(p.name, p.name) for p in self.snapshot.ports]),
            (self.mac_vlan, [(f"{v.id} — {v.name}", str(v.id)) for v in self.snapshot.vlans]),
        ):
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("все", "")
            for label, data in items:
                combo.addItem(label, data)
            idx = combo.findData(current)
            combo.setCurrentIndex(max(idx, 0))
            combo.blockSignals(False)
        self.mac_proxy.set_port(self.mac_port.currentData() or "")
        self.mac_proxy.set_vlan(self.mac_vlan.currentData() or "")

    def _tab_changed(self, *_):
        if self.tabs.currentWidget() is self.mac_tab and self.client and not self._mac_loaded:
            self.load_mac()

    def load_mac(self):
        if not self.client:
            return
        client = self.client

        def done(entries):
            self._mac_loaded = True
            self.mac_model.set_items(entries)
            self.mac_table.resizeColumnsToContents()
            self._update_mac_count()

        self.run_task(client.mac_table, done, "Чтение show mac address-table…")

    def _update_mac_count(self):
        total = self.mac_model.rowCount()
        shown = self.mac_proxy.rowCount()
        self.mac_count.setText(f"Записей: {shown}" + (f" из {total}" if shown != total else ""))

    def on_port_macs(self):
        ports = self.selected_ports()
        if len(ports) != 1:
            return
        idx = self.mac_port.findData(ports[0].name)
        self.mac_port.setCurrentIndex(max(idx, 0))
        self.tabs.setCurrentWidget(self.mac_tab)  # загрузит таблицу, если ещё не загружена

    def selected_ports(self) -> list[Port]:
        if not hasattr(self, "port_table"):
            return []
        rows = {self.port_proxy.mapToSource(i).row() for i in self.port_table.selectionModel().selectedRows()}
        return [self.port_model.ports[r] for r in sorted(rows)]

    def selected_vlans(self) -> list[Vlan]:
        if not hasattr(self, "vlan_table"):
            return []
        rows = {self.vlan_proxy.mapToSource(i).row() for i in self.vlan_table.selectionModel().selectedRows()}
        return [self.vlan_model.vlans[r] for r in sorted(rows)]

    # ------------------------------------------------------------------ применение

    def apply(self, title: str, cmds: list[str], warnings: list[str] | None = None):
        if not self.client or not cmds:
            return
        if ConfirmDialog(title, cmds, warnings, self).exec() != ConfirmDialog.Accepted:
            return
        to_send = C.strip_indent(cmds)
        client, params = self.client, self.params

        def done(_):
            self.unsaved = True
            self.log(f"{title}: применено\n    " + "\n    ".join(to_send))
            profiles.audit(params.host, params.username, to_send, "OK")
            self.refresh()

        def failed(err):
            result = f"ОШИБКА: {err}"
            profiles.audit(params.host, params.username, to_send, result)
            # Команды до ошибочной уже применены — считаем, что изменения есть.
            self.unsaved = True
            hint = ""
            if isinstance(err, CommandError):
                hint = ("\n\nКоманды до ошибочной могли успеть примениться. "
                        "Таблицы будут перечитаны с коммутатора.")
            QMessageBox.critical(self, title, f"{err}{hint}")
            self.refresh()

        self.run_task(lambda: client.apply(to_send), done, "Отправка команд…", failed)

    def _ports_or_warn(self) -> list[Port]:
        ports = self.selected_ports()
        if not ports:
            QMessageBox.information(self, "Порты", "Выберите один или несколько портов.")
        return ports

    def on_admin(self, up: bool):
        ports = self._ports_or_warn()
        if not ports:
            return
        try:
            cmds = C.port_admin([p.name for p in ports], up)
        except C.ValidationError as e:
            QMessageBox.warning(self, "Порты", str(e))
            return
        warnings = []
        if not up:
            live = [p.name for p in ports if p.state == "connected"]
            trunks = [p.name for p in ports if p.mode == "trunk" or p.name.startswith("port-channel")]
            if live:
                warnings.append(f"Порты с активным линком будут отключены: {', '.join(live)}")
            if trunks:
                warnings.append(f"Среди них trunk/port-channel ({', '.join(trunks)}) — "
                                "возможна потеря связи с сегментом или с самим коммутатором.")
        self.apply("Включить порты" if up else "Выключить порты", cmds, warnings)

    def on_description(self):
        ports = self._ports_or_warn()
        if not ports or not all(p.editable for p in ports):
            return
        dlg = DescriptionDialog(ports, self)
        if dlg.exec() == DescriptionDialog.Accepted:
            self.apply("Описание порта", dlg.commands)

    def on_access(self):
        ports = self._ports_or_warn()
        if not ports:
            return
        dlg = AccessVlanDialog(ports, self.snapshot.vlans, self)
        if dlg.exec() != AccessVlanDialog.Accepted:
            return
        warnings = []
        trunks = [p.name for p in ports if p.mode == "trunk"]
        if trunks:
            warnings.append(f"Порты {', '.join(trunks)} сейчас trunk и станут access — "
                            "все VLAN, кроме выбранного, на них пропадут.")
        if int(dlg.vlan) not in {v.id for v in self.snapshot.vlans}:
            warnings.append(f"VLAN {dlg.vlan} не существует на коммутаторе — порт не будет передавать "
                            "трафик, пока VLAN не создан.")
        self.apply("Access VLAN", dlg.commands, warnings)

    def on_trunk(self):
        ports = self._ports_or_warn()
        if not ports:
            return
        dlg = TrunkDialog(ports, self.snapshot.vlans, self)
        if dlg.exec() != TrunkDialog.Accepted:
            return
        warnings = []
        if dlg.action_key == C.TRUNK_REPLACE and any(p.mode == "trunk" for p in ports):
            warnings.append("Список разрешённых VLAN будет ЗАМЕНЁН. VLAN, которых нет в новом списке, "
                            "перестанут проходить через порт. Если нужно просто добавить VLAN — "
                            "выберите действие «Добавить».")
        if dlg.action_key == C.TRUNK_REMOVE:
            warnings.append("Указанные VLAN перестанут проходить через порт.")
        access = [p.name for p in ports if p.mode == "access"]
        if access:
            warnings.append(f"Порты {', '.join(access)} сейчас access и станут trunk.")
        self.apply("Trunk", dlg.commands, warnings)

    def on_vlan_create(self):
        dlg = VlanDialog(parent=self)
        if dlg.exec() != VlanDialog.Accepted:
            return
        warnings = []
        if dlg.vid.value() in {v.id for v in self.snapshot.vlans}:
            warnings.append(f"VLAN {dlg.vid.value()} уже существует — будет изменено только имя.")
        self.apply("Создать VLAN", dlg.commands, warnings)

    def on_vlan_rename(self):
        vlans = self.selected_vlans()
        if len(vlans) != 1:
            return
        dlg = VlanDialog(vlans[0], self)
        if dlg.exec() == VlanDialog.Accepted:
            self.apply("Переименовать VLAN", dlg.commands)

    def on_vlan_delete(self):
        vlans = self.selected_vlans()
        try:
            cmds = C.vlan_delete([v.id for v in vlans])
        except C.ValidationError as e:
            QMessageBox.warning(self, "VLAN", str(e))
            return
        warnings = [f"VLAN {v.id} ({v.name}) используется на портах: {v.ports}. "
                    "Access-порты этого VLAN перестанут передавать трафик."
                    for v in vlans if v.ports.strip()]
        self.apply("Удалить VLAN", cmds, warnings)

    # ------------------------------------------------------------------ сохранение

    def on_save(self, then_close: bool = False):
        if not self.client:
            return
        client, params = self.client, self.params

        def done(out):
            self.unsaved = False
            self.log(f"Конфигурация сохранена в startup-config. {str(out).strip()[:200]}")
            profiles.audit(params.host, params.username, ["copy running-config startup-config"], "OK")
            self._update_actions()
            if then_close:
                self._closing = True
                self.close()

        self.run_task(client.save, done, "copy running-config startup-config…")

    def closeEvent(self, event):
        if self._closing or not self.client:
            if self.client:
                self.client.close()
            event.accept()
            return
        if self._busy:
            QMessageBox.information(self, "Подождите", "Идёт обмен с коммутатором, дождитесь окончания.")
            event.ignore()
            return
        if self.unsaved:
            r = QMessageBox.question(
                self, "Несохранённые изменения",
                "Сохранить running-config в startup-config перед выходом?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            )
            if r == QMessageBox.Cancel:
                event.ignore()
                return
            if r == QMessageBox.Save:
                event.ignore()
                self.on_save(then_close=True)
                return
        self.client.close()
        event.accept()
