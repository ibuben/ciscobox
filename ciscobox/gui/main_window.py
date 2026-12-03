"""Главное окно: меню разделов слева, рабочая область с окнами справа."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QSettings, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMdiArea,
    QMdiSubWindow,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from .. import checks, configtools, profiles
from .. import commands as C
from .. import rollback as R
from ..locate import MoveTracker
from ..model import L3Interface, NexusClient, Port, PortChannel, Snapshot, SwitchInfo, Vlan
from ..transport import CommandError, ConnectionParams, connect, local_ip_for
from . import style
from .dialogs import (
    AccessVlanDialog,
    ConfirmDialog,
    ConnectDialog,
    DescriptionDialog,
    DiffDialog,
    L3CreateDialog,
    MtuDialog,
    PortChannelCreateDialog,
    PortPickDialog,
    TrunkDialog,
    VlanDialog,
)
from .checkpoint_windows import PendingDialog, fmt_left
from .l3_props import L3PropsWindow
from .port_props import PortPropsWindow
from .style import icon
from .windows import WINDOW_CLASSES

APP_NAME = "CiscoBox"
OFFLINE_MENU = ("log",)   # разделы, которые открываются и без подключения
SECURITY_WINDOWS = ("portsec", "stp", "dhcp", "hosts")
MENU_GROUPS = ("config", "security", "cluster")

# (ключ, подпись, иконка); ключи cfg:* — действия, остальные — окна.
MENU = [
    ("ports", "Интерфейсы", "ports"),
    ("vlans", "VLAN", "vlan"),
    ("ip", "IP-адреса", "ip"),
    ("routes", "Маршруты", "route"),
    ("pc", "Port-channel", "pc"),
    ("cluster", "Кластер", "hosts", [
        ("hosts", "Хосты кластера", "hosts"),
        ("where", "Где адрес", "find"),
        ("moves", "Перескоки MAC", "moves"),
    ]),
    ("security", "Безопасность", "shield", [
        ("portsec", "Защита портов", "lock"),
        ("stp", "STP", "stp"),
        ("dhcp", "DHCP snooping / ARP", "shield"),
    ]),
    ("mac", "MAC-таблица", "mac"),
    ("lldp", "LLDP-соседи", "lldp"),
    ("stats", "Счётчики", "stats"),
    ("xcvr", "Трансиверы", "xcvr"),
    ("config", "Конфигурация", "config", [
        ("cfg:diff", "Несохранённые изменения", "comment"),
        ("cfg:save", "Сохранить в startup-config", "save"),
        ("cfg:backup", "Сделать бэкап", "save"),
        ("cfg:compare", "Сравнить с бэкапом…", "filter"),
        ("cfg:dir", "Папка бэкапов", "windows"),
        ("checkpoints", "Checkpoint'ы и откат", "checkpoint"),
    ]),
    ("log", "Журнал", "log"),
]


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


class ArmFailed(Exception):
    """Не удалось включить автооткат; изменение не отправлялось."""


class ApplyFailed(Exception):
    """Изменение не прошло (или пропала связь), но автооткат уже взведён."""

    def __init__(self, err: Exception, pending):
        super().__init__(str(err))
        self.err = err
        self.pending = pending


class SubWindow(QMdiSubWindow):
    """Окно рабочей области; сообщает о закрытии сразу, а не при отложенном удалении."""

    closed = Signal()

    def closeEvent(self, event):
        super().closeEvent(event)
        if event.isAccepted():
            self.closed.emit()


class SideStrip(QWidget):
    """Узкая полоса с вертикальным названием программы у левого края."""

    def __init__(self):
        super().__init__()
        self.setFixedWidth(22)

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#5b6670"))
        p.setPen(QColor("#e8edf2"))
        f = QFont(self.font())
        f.setBold(True)
        f.setPointSize(10)
        p.setFont(f)
        p.translate(16, self.height() - 10)
        p.rotate(-90)
        p.drawText(0, 0, APP_NAME)
        p.end()


class MainWindow(QMainWindow):
    state_changed = Signal()            # подключение / занятость изменились
    snapshot_changed = Signal(object)   # прочитаны свежие данные с коммутатора
    connection_changed = Signal()       # подключились / отключились
    security_changed = Signal(object)   # перечитаны настройки безопасности (SecurityInfo)
    log_added = Signal(str)

    def __init__(self, demo: bool = False):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1360, 820)
        self.settings = QSettings("CiscoBox", "CiscoBox")
        self.client: NexusClient | None = None
        self.params: ConnectionParams | None = None
        self.security = None          # SecurityInfo, читается по требованию
        self.client_ip = ""
        self.info: SwitchInfo | None = None
        self.snapshot = Snapshot()
        self.unsaved = False
        self._busy = False
        self._queue: list[tuple] = []
        self._tasks: set[_Task] = set()
        self._closing = False
        self._backup_done = False  # автобэкап перед первым изменением в сеансе
        self._last_auto_backup = ""
        self._layout_restored = False
        self.windows: dict[str, QMdiSubWindow] = {}
        self.log_lines: list[str] = []
        self.move_tracker = MoveTracker()   # перескоки MAC, замеченные за сеанс
        self.pending: R.PendingRollback | None = None
        self._pending_timer = QTimer(self, interval=1000, timeout=self._pending_tick)

        self._build_toolbar()
        self._build_body()
        self.state_changed.connect(self._update_actions)
        self._update_actions()

        if demo:
            from ..demo import DemoTransport

            self._attach(NexusClient(DemoTransport()), ConnectionParams("demo", "admin", "", "nxapi"))

    @property
    def busy(self) -> bool:
        return self._busy

    # ================================================================== каркас

    def _build_toolbar(self):
        tb = QToolBar("Сеанс")
        tb.setMovable(False)
        tb.setIconSize(QSize(16, 16))
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(tb)
        self.act_connect = QAction(icon("connect"), "Подключиться…", self, triggered=self.on_connect)
        self.act_disconnect = QAction(icon("disconnect"), "Отключиться", self, triggered=self.on_disconnect)
        self.act_refresh = QAction(icon("refresh"), "Обновить", self, triggered=self.refresh,
                                   shortcut=QKeySequence.Refresh)
        self.act_save = QAction(icon("save"), "Сохранить конфигурацию", self, triggered=self.on_save)
        self.act_save.setToolTip("Показать изменения и выполнить copy running-config startup-config")
        for a in (self.act_connect, self.act_disconnect, self.act_refresh, self.act_save):
            tb.addAction(a)
        tb.addSeparator()

        win_menu = QMenu(self)
        win_menu.addAction("Каскадом", lambda: self.mdi.cascadeSubWindows())
        win_menu.addAction("Мозаикой", lambda: self.mdi.tileSubWindows())
        win_menu.addSeparator()
        win_menu.addAction("Закрыть все окна", lambda: self.mdi.closeAllSubWindows())
        btn = QToolButton(text="Окна", icon=icon("windows"), popupMode=QToolButton.InstantPopup,
                          toolButtonStyle=Qt.ToolButtonTextBesideIcon)
        btn.setMenu(win_menu)
        tb.addWidget(btn)

        view_menu = QMenu(self)
        self.act_dark = QAction("Тёмная тема", self, checkable=True)
        self.act_dark.setChecked(self.settings.value("dark", False, type=bool))
        self.act_dark.toggled.connect(self._toggle_theme)
        view_menu.addAction(self.act_dark)
        btn = QToolButton(text="Вид", popupMode=QToolButton.InstantPopup)
        btn.setMenu(view_menu)
        tb.addWidget(btn)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.session_label = QLabel("Не подключено")
        self.session_label.setContentsMargins(0, 0, 8, 0)
        tb.addWidget(self.session_label)

        self.unsaved_label = QLabel()
        self.unsaved_label.setStyleSheet("color: #c62828; font-weight: 600")
        self.statusBar().addPermanentWidget(self.unsaved_label)

        # Ожидание подтверждения изменения с автооткатом
        self.pending_box = QWidget()
        row = QHBoxLayout(self.pending_box)
        row.setContentsMargins(0, 0, 0, 0)
        self.pending_label = QLabel()
        self.pending_label.setStyleSheet("color: #c62828; font-weight: 600")
        b_ok = QToolButton(text="Подтвердить")
        b_ok.clicked.connect(self.confirm_pending)
        b_back = QToolButton(text="Откатить")
        b_back.clicked.connect(self.rollback_pending)
        row.addWidget(self.pending_label)
        row.addWidget(b_ok)
        row.addWidget(b_back)
        self.pending_box.hide()
        self.statusBar().addPermanentWidget(self.pending_box)

    def _build_body(self):
        self.menu = QTreeWidget(objectName="sideMenu")
        self.menu.setHeaderHidden(True)
        self.menu.setIndentation(14)
        self.menu.setIconSize(QSize(16, 16))
        self.menu.setFixedWidth(190)
        self.menu.setRootIsDecorated(False)
        for entry in MENU:
            key, text, ico = entry[:3]
            item = QTreeWidgetItem([text])
            item.setIcon(0, icon(ico))
            item.setData(0, Qt.UserRole, key)
            for ckey, ctext, cico in (entry[3] if len(entry) > 3 else []):
                child = QTreeWidgetItem([ctext])
                child.setIcon(0, icon(cico))
                child.setData(0, Qt.UserRole, ckey)
                item.addChild(child)
            self.menu.addTopLevelItem(item)
        self.menu.itemClicked.connect(self._menu_clicked)

        self.mdi = QMdiArea()
        self.mdi.setBackground(QColor(style.current["mdi"]))
        self.mdi.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.mdi.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        body = QWidget()
        lay = QHBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(SideStrip())
        lay.addWidget(self.menu)
        lay.addWidget(self.mdi, 1)
        self.setCentralWidget(body)

    def _toggle_theme(self, dark: bool):
        self.settings.setValue("dark", dark)
        colors = style.apply_theme(QApplication.instance(), dark)
        self.mdi.setBackground(QColor(colors["mdi"]))

    def _menu_clicked(self, item: QTreeWidgetItem, _col: int):
        key = item.data(0, Qt.UserRole)
        if key in MENU_GROUPS:
            item.setExpanded(not item.isExpanded())
            return
        if key.startswith("cfg:"):
            if not self.client:
                QMessageBox.information(self, APP_NAME, "Сначала подключитесь к коммутатору.")
                return
            {"cfg:diff": self.on_show_diff, "cfg:save": self.on_save, "cfg:backup": self.on_backup,
             "cfg:compare": self.on_compare_backup, "cfg:dir": self.on_open_backups}[key]()
            return
        self.open_window(key)

    def _update_actions(self):
        connected = self.client is not None
        idle = not self._busy
        self.act_connect.setEnabled(idle and not connected)
        self.act_disconnect.setEnabled(idle and connected)
        self.act_refresh.setEnabled(idle and connected)
        self.act_save.setEnabled(idle and connected)
        for i in range(self.menu.topLevelItemCount()):
            item = self.menu.topLevelItem(i)
            item.setDisabled(not connected and item.data(0, Qt.UserRole) not in OFFLINE_MENU)
        self.unsaved_label.setText("● Есть несохранённые изменения" if self.unsaved else "")

    def log(self, text: str):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {text}"
        self.log_lines.append(line)
        self.log_added.emit(line)

    # ================================================================== окна

    def open_window(self, key: str, geometry: list[int] | None = None):
        sub = self.windows.get(key)
        if sub is not None:
            sub.showNormal()
            self.mdi.setActiveSubWindow(sub)
            return sub.widget()
        return self._add_sub(key, WINDOW_CLASSES[key](self), geometry)

    def open_port_props(self, name: str):
        key = f"props:{name}"
        if key in self.windows:
            return self.open_window(key)
        return self._add_sub(key, PortPropsWindow(self, name))

    def open_l3_props(self, name: str):
        key = f"l3:{name}"
        if key in self.windows:
            return self.open_window(key)
        return self._add_sub(key, L3PropsWindow(self, name))

    @property
    def host(self) -> str:
        return self.params.host if self.params else ""

    def _add_sub(self, key: str, widget: QWidget, geometry: list[int] | None = None):
        sub = SubWindow()
        sub.setWidget(widget)
        sub.setAttribute(Qt.WA_DeleteOnClose)
        sub.setWindowTitle(widget.title)
        sub.setWindowIcon(icon(widget.icon_name))
        self.mdi.addSubWindow(sub)
        if geometry:
            sub.setGeometry(*geometry)
        else:
            w, h = widget.default_size
            n = len(self.windows) % 8
            sub.resize(w, h)
            sub.move(12 + n * 26, 8 + n * 26)
        self.windows[key] = sub
        sub.closed.connect(lambda k=key, s=sub: self.windows.get(k) is s and self.windows.pop(k))
        if hasattr(widget, "_on_snapshot"):
            widget._on_snapshot(self.snapshot)
        sub.show()
        self.mdi.setActiveSubWindow(sub)
        return widget

    def show_port_macs(self, port: str):
        self.open_window("mac").set_port(port)

    def _save_layout(self):
        layout = [{"key": k, "geometry": [s.x(), s.y(), s.width(), s.height()]}
                  for k, s in self.windows.items() if k in WINDOW_CLASSES]
        self.settings.setValue("windows", json.dumps(layout))

    def _restore_layout(self):
        try:
            layout = json.loads(self.settings.value("windows", "[]"))
        except (TypeError, ValueError):
            layout = []
        layout = [w for w in layout if w.get("key") in WINDOW_CLASSES]
        for w in layout or [{"key": "ports", "geometry": None}]:
            self.open_window(w["key"], w.get("geometry"))

    # ================================================================== фоновые задачи

    def run_task(self, fn: Callable, on_done: Callable | None = None, status: str = "",
                 on_failed: Callable | None = None):
        """Задачи выполняются по очереди: коммутатору — по одному запросу за раз."""
        self._queue.append((fn, on_done, status, on_failed))
        self._next_task()

    def _next_task(self):
        if self._busy or not self._queue:
            return
        fn, on_done, status, on_failed = self._queue.pop(0)
        self._busy = True
        self.state_changed.emit()
        self.statusBar().showMessage(status)
        QApplication.setOverrideCursor(Qt.BusyCursor)
        task = _Task(fn)
        self._tasks.add(task)

        def finish():
            self._tasks.discard(task)
            self._busy = False
            QApplication.restoreOverrideCursor()
            self.statusBar().clearMessage()
            self.state_changed.emit()
            QTimer.singleShot(0, self._next_task)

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

    # ================================================================== подключение

    def on_connect(self, *_):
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
        # Адрес этого ПК со стороны коммутатора — чтобы предупреждать о потере связи.
        self.client_ip = "" if params.host == "demo" else local_ip_for(params.host)
        self.security = None
        self.unsaved = False
        self._backup_done = False
        self.move_tracker.reset()
        self._set_pending(None)
        self.state_changed.emit()
        self.connection_changed.emit()

        def show_info(info: SwitchInfo):
            self.info = info
            ident = info.hostname or params.host
            self.session_label.setText(f"{params.username}@{params.host} ({ident}) · {info.model} · "
                                       f"NX-OS {info.version} · {client.transport.description}")
            self.setWindowTitle(f"{params.username}@{params.host} ({ident}) — {APP_NAME}")
            self.log(f"Подключено: {self.session_label.text()}")
            self.refresh()
            self.run_task(client.running_config, self._check_leftover_job, "Проверка задач автоотката…",
                          lambda err: self.log(f"Не удалось проверить задачи автоотката: {err}"))

        self.run_task(client.info, show_info, "Чтение show version…")

    def on_disconnect(self, *_):
        if not self._resolve_pending(self.on_disconnect):
            return
        if self.unsaved and not self._ask_discard():
            return
        self._save_layout()
        if self.client:
            self.client.close()
        self.log("Отключено.")
        self.client = None
        self.info = None
        self.unsaved = False
        self._queue.clear()
        self._layout_restored = False
        # Без подключения окна всё равно пусты; раскладка сохранена выше и вернётся при подключении.
        for key in [k for k in self.windows if k not in OFFLINE_MENU]:
            self.windows[key].close()
        self.snapshot = Snapshot()
        self.snapshot_changed.emit(self.snapshot)
        self.security = None
        self.connection_changed.emit()
        self.session_label.setText("Не подключено")
        self.setWindowTitle(APP_NAME)
        self.state_changed.emit()

    def _ask_discard(self) -> bool:
        r = QMessageBox.question(
            self, "Несохранённые изменения",
            "Изменения есть в running-config, но не сохранены в startup-config.\n"
            "После перезагрузки коммутатора они пропадут. Продолжить без сохранения?",
        )
        return r == QMessageBox.Yes

    # ================================================================== чтение

    def refresh(self, *_):
        if self.client:
            self.run_task(self.client.snapshot, self._show_snapshot, "Чтение портов и VLAN…")

    def _show_snapshot(self, snap: Snapshot):
        self.snapshot = snap
        self.snapshot_changed.emit(snap)
        if snap.lldp_error and not getattr(self, "_lldp_warned", False):
            self.log(snap.lldp_error)
            self._lldp_warned = True
        jumbo = f"{snap.jumbo_mtu}" if snap.jumbo_mtu_known else f"{snap.jumbo_mtu}? (не прочитан)"
        self.statusBar().showMessage(
            f"Портов: {len(snap.ports)}, VLAN: {len(snap.vlans)}, LLDP-соседей: {len(snap.lldp)}, "
            f"system jumbomtu: {jumbo}", 8000)
        if not self._layout_restored:
            self._layout_restored = True
            self._restore_layout()
        # Настройки безопасности читаются из running-config — только если их окна открыты.
        if self.security is not None and any(k in self.windows for k in SECURITY_WINDOWS):
            self.load_security()

    def load_security(self):
        """Перечитать настройки безопасности (одна задача на все окна раздела)."""
        client = self.client
        if not client or getattr(self, "_security_loading", False):
            return
        self._security_loading = True

        def done(info):
            self._security_loading = False
            self.security = info
            self.security_changed.emit(info)

        def failed(err):
            self._security_loading = False
            QMessageBox.critical(self, "Безопасность", f"Не удалось прочитать настройки: {err}")

        self.run_task(client.security, done, "Чтение настроек безопасности…", failed)

    # ================================================================== применение

    def apply(self, title: str, cmds: list[str], warnings: list[str] | None = None) -> bool:
        """Показывает команды, после подтверждения отправляет. True — пользователь подтвердил."""
        if not self.client or not cmds:
            return False
        minutes = self.settings.value("rollback_minutes", R.DEFAULT_MINUTES, type=int)
        auto = bool(warnings)   # рискованное изменение — автооткат включён по умолчанию
        dlg = ConfirmDialog(title, cmds, warnings, self,
                            rollback=(auto, minutes, self.pending.title if self.pending else None))
        if dlg.exec() != ConfirmDialog.Accepted:
            return False
        use_rb = dlg.auto_rollback is not None and dlg.auto_rollback.isChecked() and self.pending is None
        if use_rb:
            self.settings.setValue("rollback_minutes", dlg.rollback_minutes.value())
        self._send(title, C.strip_indent(cmds), dlg.rollback_minutes.value() if use_rb else 0)
        return True

    def _send(self, title: str, to_send: list[str], rollback_minutes: int = 0):
        """Отправка команд. rollback_minutes > 0 — с checkpoint'ом и автооткатом."""
        client, params = self.client, self.params
        need_backup = not self._backup_done
        hostname = self.info.hostname if self.info else ""

        def work():
            # Перед первым изменением в сеансе сохраняем running-config — точка отката.
            if need_backup:
                try:
                    path = configtools.save_backup(params.host, hostname, client.running_config(), "auto")
                    self._last_auto_backup = str(path)
                except Exception as e:  # noqa: BLE001 - бэкап не должен блокировать работу
                    self._last_auto_backup = f"не удалось: {e}"
            pending = None
            if rollback_minutes:
                try:
                    pending = client.arm_rollback(rollback_minutes, title)
                except R.RollbackError as e:
                    raise ArmFailed(str(e)) from e
            try:
                client.apply(to_send)
                if pending:
                    client.info()   # связь после изменения осталась?
            except Exception as e:  # noqa: BLE001
                if pending:
                    raise ApplyFailed(e, pending) from e
                raise
            return pending

        def done(pending):
            if need_backup:
                self._backup_done = True
                self.log(f"Автобэкап перед первым изменением: {self._last_auto_backup}")
            self.unsaved = True
            self.log(f"{title}: применено\n    " + "\n    ".join(to_send))
            profiles.audit(params.host, params.username, to_send, "OK")
            self.refresh()
            if pending:
                self.log(f"Автооткат взведён: checkpoint {pending.checkpoint}, откат в "
                         f"{pending.switch_time:%H:%M} по часам коммутатора, если не подтвердить.")
                self._set_pending(pending)
                QTimer.singleShot(0, self._ask_pending)

        def failed(err):
            if isinstance(err, ArmFailed):
                r = QMessageBox.question(
                    self, title, f"Не удалось включить автооткат: {err}\n\nИзменение не отправлялось. "
                    "Отправить без автооткатa?")
                if r == QMessageBox.Yes:
                    self._send(title, to_send, 0)
                return
            pending = err.pending if isinstance(err, ApplyFailed) else None
            real = err.err if isinstance(err, ApplyFailed) else err
            profiles.audit(params.host, params.username, to_send, f"ОШИБКА: {real}")
            self.unsaved = True  # команды до ошибочной могли примениться
            hint = ""
            if isinstance(real, CommandError):
                hint = ("\n\nКоманды до ошибочной могли успеть примениться. "
                        "Данные будут перечитаны с коммутатора.")
            if pending:
                self._set_pending(pending)
                hint += (f"\n\nАвтооткат взведён: если ничего не делать, коммутатор вернёт конфигурацию к "
                         f"checkpoint {pending.checkpoint} в {pending.switch_time:%H:%M}. Можно откатить сразу "
                         "кнопкой «Откатить» внизу окна.")
            QMessageBox.critical(self, title, f"{real}{hint}")
            self.refresh()

        self.run_task(work, done, "Отправка команд…" if not rollback_minutes else
                      "Checkpoint, задача автоотката, отправка команд…", failed)

    # ================================================================== автооткат

    def _set_pending(self, pending):
        self.pending = pending
        self.pending_box.setVisible(pending is not None)
        if pending:
            self._pending_timer.start()
            self._pending_tick()
        else:
            self._pending_timer.stop()

    def _pending_tick(self):
        p = self.pending
        if p is None:
            return
        left = p.seconds_left()
        if left:
            self.pending_label.setText(f"⏱ «{p.title}»: автооткат через {fmt_left(left)}")
            return
        self.log(f"Время подтверждения вышло: коммутатор откатывает конфигурацию к {p.checkpoint}.")
        self._set_pending(None)
        # Откат на коммутаторе занимает несколько секунд — потом перечитываем.
        QTimer.singleShot(15000, lambda: self.client and self.refresh())

    def _ask_pending(self):
        p = self.pending
        if p is None:
            return
        r = PendingDialog(p, self).exec()
        if r == PendingDialog.CONFIRM:
            self.confirm_pending()
        elif r == PendingDialog.ROLLBACK:
            self.rollback_pending()

    def confirm_pending(self, then=None):
        p, client = self.pending, self.client
        if p is None or client is None:
            return

        def done(_):
            self._set_pending(None)
            self.log(f"Изменение «{p.title}» подтверждено, задача автоотката снята.")
            if then:
                then()

        def failed(err):
            QMessageBox.critical(self, "Подтверждение", f"Не удалось снять задачу автоотката: {err}\n\n"
                                 f"Если её не снять, коммутатор откатит конфигурацию в {p.switch_time:%H:%M}.")

        self.run_task(lambda: client.confirm_rollback(p), done, "Снятие задачи автоотката…", failed)

    def rollback_pending(self):
        p, client = self.pending, self.client
        if p is None or client is None:
            return

        def done(_):
            self._set_pending(None)
            self.log(f"Откат к {p.checkpoint} выполнен: «{p.title}» отменено.")
            profiles.audit(self.params.host, self.params.username, [R.rollback_cmd(p.checkpoint)], "OK")
            self.refresh()

        def failed(err):
            QMessageBox.critical(self, "Откат", f"Откат не удался: {err}")
            self.refresh()

        self.run_task(lambda: client.rollback_pending(p), done, f"Откат к {p.checkpoint}…", failed)

    def _resolve_pending(self, then) -> bool:
        """Перед отключением/выходом: что делать с неподтверждённым изменением. False — отмена."""
        p = self.pending
        if p is None:
            return True
        box = QMessageBox(QMessageBox.Warning, "Изменение не подтверждено",
                          f"«{p.title}» ещё не подтверждено. Если отключиться сейчас, коммутатор откатит его "
                          f"через {fmt_left(p.seconds_left())}.", parent=self)
        b_ok = box.addButton("Подтвердить и продолжить", QMessageBox.AcceptRole)
        b_go = box.addButton("Продолжить (откат произойдёт)", QMessageBox.DestructiveRole)
        box.addButton("Отмена", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is b_ok:
            self.confirm_pending(then)
            return False
        if box.clickedButton() is b_go:
            self._set_pending(None)
            return True
        return False

    def _check_leftover_job(self, running: str):
        if self.pending is not None or not R.leftover_job(running):
            return
        import re

        m = re.search(r"time start (\S+)", running.split(f"scheduler schedule name {R.JOB}", 1)[1])
        when = m.group(1) if m else "?"
        r = QMessageBox.question(
            self, "Задача автоотката",
            f"На коммутаторе осталась задача автоотката программы (время срабатывания {when}). Похоже, "
            "программа была закрыта, не дождавшись подтверждения изменения.\n\n"
            "Снять задачу? Если нет — коммутатор откатит конфигурацию в указанное время.")
        if r == QMessageBox.Yes:
            self._send("Снять задачу автоотката", R.cancel_cmds(True), 0)

    def rollback_to(self, name: str):
        """Откат к выбранному checkpoint (окно «Checkpoint'ы»)."""
        client, params = self.client, self.params

        def done(out):
            self.unsaved = True
            self.log(f"Откат к {name}: {out.strip().splitlines()[-1] if out.strip() else 'выполнено'}")
            profiles.audit(params.host, params.username, [R.rollback_cmd(name)], "OK")
            self.refresh()

        def failed(err):
            profiles.audit(params.host, params.username, [R.rollback_cmd(name)], f"ОШИБКА: {err}")
            QMessageBox.critical(self, "Откат", f"Откат не удался: {err}")
            self.refresh()

        self.run_task(lambda: client.rollback_to(name), done, f"Откат к {name}…", failed)

    def run_exec_text(self, title: str, cmds: list[str], then=None, confirm: bool = True):
        """Exec-команды с текстовым выводом (checkpoint): журнал, аудит, затем then()."""
        if not self.client or not cmds:
            return
        if confirm and ConfirmDialog(title, cmds, None, self).exec() != ConfirmDialog.Accepted:
            return
        client, params = self.client, self.params

        def work():
            return [client.transport.show_text(c) for c in cmds]

        def done(_):
            self.log(f"{title}: выполнено\n    " + "\n    ".join(cmds))
            profiles.audit(params.host, params.username, cmds, "OK")
            if then:
                then()

        def failed(err):
            profiles.audit(params.host, params.username, cmds, f"ОШИБКА: {err}")
            QMessageBox.critical(self, title, str(err))
            if then:
                then()

        self.run_task(work, done, "Выполнение команд…", failed)

    def run_exec(self, title: str, cmds: list[str], warnings: list[str] | None = None):
        """Exec-команды (clear counters): подтверждение, журнал, обновление. Конфиг не меняется."""
        if not self.client or not cmds:
            return
        if ConfirmDialog(title, cmds, warnings, self).exec() != ConfirmDialog.Accepted:
            return
        client, params = self.client, self.params

        def done(_):
            self.log(f"{title}: выполнено\n    " + "\n    ".join(cmds))
            profiles.audit(params.host, params.username, cmds, "OK")
            self.refresh()

        self.run_task(lambda: client.run(cmds), done, "Выполнение команд…")

    # ------------------------------------------------------------------ порты

    def port_admin(self, ports: list[Port], up: bool):
        try:
            cmds = C.port_admin([p.name for p in ports], up)
        except C.ValidationError as e:
            QMessageBox.warning(self, "Интерфейсы", str(e))
            return
        self.apply("Включить порты" if up else "Выключить порты", cmds, checks.admin(ports, up))

    def err_recover(self, ports: list[Port]):
        try:
            cmds = C.err_recover([p.name for p in ports if p.state.lower().startswith("err")])
        except C.ValidationError as e:
            QMessageBox.warning(self, "Интерфейсы", str(e))
            return
        self.apply("Восстановить err-disabled", cmds,
                   ["Если причина не устранена (например, за портом по-прежнему чужой коммутатор "
                    "при BPDU Guard), порт снова уйдёт в err-disabled."])

    def port_description(self, ports: list[Port]):
        if not ports or not all(p.editable for p in ports):
            return
        dlg = DescriptionDialog(ports, self)
        if dlg.exec() == DescriptionDialog.Accepted:
            self.apply("Описание порта", dlg.commands)

    def port_access(self, ports: list[Port]):
        if not ports:
            return
        dlg = AccessVlanDialog(ports, self.snapshot.vlans, self)
        if dlg.exec() == AccessVlanDialog.Accepted:
            self.apply("Access VLAN", dlg.commands, checks.access(ports, dlg.vlan, self.snapshot.vlans))

    def port_trunk(self, ports: list[Port]):
        if not ports:
            return
        dlg = TrunkDialog(ports, self.snapshot.vlans, self)
        if dlg.exec() == TrunkDialog.Accepted:
            self.apply("Trunk", dlg.commands, checks.trunk(ports, dlg.action_key))

    def port_mtu(self, ports: list[Port]):
        if not ports:
            return
        members = [p for p in ports if p.channel]
        if members:
            channels = sorted({p.channel for p in members})
            QMessageBox.information(
                self, "MTU",
                "Выбраны участники port-channel: " + ", ".join(p.name for p in members)
                + f".\nMTU для них задаётся на самом {', '.join(channels)}.")
            return
        dlg = MtuDialog(ports, self.snapshot.jumbo_mtu, self)
        if dlg.exec() == MtuDialog.Accepted:
            self.apply("MTU", dlg.commands, checks.mtu(ports, dlg.value, self.snapshot))

    # ------------------------------------------------------------------ port-channel

    def _free_ethernet(self) -> list[Port]:
        return [p for p in self.snapshot.ports if C.ETHERNET_RE.match(p.name) and not p.channel]

    def pc_create(self, preselected: list[Port]):
        snap = self.snapshot
        dlg = PortChannelCreateDialog(self._free_ethernet(), {p.name for p in preselected},
                                      [pc.group for pc in snap.port_channels],
                                      snap.neighbors_by_port(), snap.lacp_enabled, self)
        if dlg.exec() == PortChannelCreateDialog.Accepted:
            self.apply("Создать port-channel", dlg.commands,
                       checks.pc_create(dlg.members, dlg.mode_key, dlg.commands, snap))

    def pc_add(self, pc: PortChannel):
        dlg = PortPickDialog(
            f"Добавить порты в {pc.name}",
            f"Порты получат настройки {pc.name} (режим, VLAN, MTU) — команда channel-group … force.",
            self._free_ethernet(), self.snapshot.neighbors_by_port(),
            lambda ports: C.pc_add(pc, ports), self)
        if dlg.exec() == PortPickDialog.Accepted:
            warnings = [f"Текущие настройки выбранных портов будут заменены настройками {pc.name}."]
            self.apply(f"Добавить порты в {pc.name}", dlg.commands,
                       warnings + checks.neighbors(dlg.selected, self.snapshot))

    def pc_remove(self, pc: PortChannel):
        members = checks.pc_members(pc, self.snapshot)
        if not members:
            return
        dlg = PortPickDialog(f"Убрать порты из {pc.name}", "Отметьте порты, которые нужно вывести из бандла:",
                             members, self.snapshot.neighbors_by_port(), C.pc_remove, self)
        if dlg.exec() != PortPickDialog.Accepted:
            return
        warnings = ["Порт станет самостоятельным. Если сосед держит его в статическом LAG (mode on), "
                    "возможна петля — при необходимости сначала выключите порт."]
        if len(dlg.selected) == len(members):
            warnings.append(f"Будут убраны ВСЕ участники — {pc.name} перестанет передавать трафик.")
        self.apply(f"Убрать порты из {pc.name}", dlg.commands, warnings)

    def pc_delete(self, pc: PortChannel):
        self.apply(f"Удалить {pc.name}", C.pc_delete(pc), checks.pc_delete(pc, self.snapshot))

    # ------------------------------------------------------------------ L3 / IP

    def l3_create(self):
        snap = self.snapshot
        dlg = L3CreateDialog(snap.vlans, snap.vrfs, {i.name for i in snap.l3}, self)
        if dlg.exec() != L3CreateDialog.Accepted:
            return
        cmds = dlg.commands
        if dlg.kind == "svi" and snap.svi_enabled is False:
            cmds = ["feature interface-vlan"] + cmds
        self.apply(f"Создать {dlg.name}", cmds,
                   checks.l3_create(dlg.name, dlg.cidr, C.check_vrf(dlg.vrf.currentText()), snap))

    def l3_admin(self, items: list[L3Interface], up: bool):
        try:
            cmds = C.l3_admin([i.name for i in items], up)
        except C.ValidationError as e:
            QMessageBox.warning(self, "IP-адреса", str(e))
            return
        self.apply("Включить интерфейсы" if up else "Выключить интерфейсы", cmds,
                   checks.l3_admin(items, up, self.host))

    def l3_description(self, items: list[L3Interface]):
        if not items or not all(i.editable for i in items):
            return
        dlg = DescriptionDialog(items, self, C.l3_description, "Описание интерфейса")
        if dlg.exec() == DescriptionDialog.Accepted:
            self.apply("Описание интерфейса", dlg.commands)

    def l3_delete(self, items: list[L3Interface]):
        try:
            cmds = C.l3_delete([i.name for i in items])
        except C.ValidationError as e:
            QMessageBox.warning(self, "IP-адреса", str(e))
            return
        self.apply("Удалить интерфейсы", cmds, checks.l3_delete(items, self.host))

    # ------------------------------------------------------------------ VLAN

    def vlan_create(self):
        dlg = VlanDialog(parent=self)
        if dlg.exec() != VlanDialog.Accepted:
            return
        warnings = []
        if dlg.vid.value() in {v.id for v in self.snapshot.vlans}:
            warnings.append(f"VLAN {dlg.vid.value()} уже существует — будет изменено только имя.")
        self.apply("Создать VLAN", dlg.commands, warnings)

    def vlan_rename(self, vlan: Vlan):
        dlg = VlanDialog(vlan, self)
        if dlg.exec() == VlanDialog.Accepted:
            self.apply("Переименовать VLAN", dlg.commands)

    def vlan_delete(self, vlans: list[Vlan]):
        try:
            cmds = C.vlan_delete([v.id for v in vlans])
        except C.ValidationError as e:
            QMessageBox.warning(self, "VLAN", str(e))
            return
        self.apply("Удалить VLAN", cmds, checks.vlan_delete(vlans))

    # ================================================================== конфигурация

    def _fetch_diff(self, on_diff):
        client = self.client

        def work():
            return configtools.config_diff(client.startup_config(), client.running_config(),
                                           "startup-config", "running-config")

        self.run_task(work, on_diff, "Сравнение running-config и startup-config…")

    def on_show_diff(self, *_):
        if self.client:
            self._fetch_diff(lambda diff: DiffDialog(
                "Несохранённые изменения", diff,
                "Чем running-config (текущий) отличается от startup-config (загрузится после перезагрузки).",
                parent=self).exec())

    def on_save(self, *_):
        """Перед сохранением показывает, что именно попадёт в startup-config."""
        if not self.client:
            return
        if self.pending:
            QMessageBox.information(self, "Сохранить конфигурацию",
                                    "Сначала подтвердите или откатите последнее изменение: пока работает "
                                    "автооткат, в running-config есть его служебная задача.")
            return

        def show(diff):
            header = "Эти изменения будут записаны в startup-config:" if diff else \
                "running-config совпадает со startup-config. Сохранить всё равно?"
            if DiffDialog("Сохранить конфигурацию", diff, header, "Сохранить", self).exec() \
                    == DiffDialog.Accepted:
                self._save()

        self._fetch_diff(show)

    def on_backup(self, *_):
        if not self.client:
            return
        client, host = self.client, self.params.host
        hostname = self.info.hostname if self.info else ""

        def done(path):
            self.log(f"Бэкап running-config: {path}")
            QMessageBox.information(self, "Бэкап", f"running-config сохранён:\n{path}")

        self.run_task(lambda: configtools.save_backup(host, hostname, client.running_config()),
                      done, "Чтение show running-config…")

    def on_compare_backup(self, *_):
        if not self.client:
            return
        start = str(configtools.backup_dir(self.params.host))
        path, _ = QFileDialog.getOpenFileName(self, "Выберите бэкап", start,
                                              "Конфигурации (*.cfg *.txt);;Все файлы (*)")
        if not path:
            return
        try:
            old = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            QMessageBox.critical(self, "Бэкап", str(e))
            return
        client, name = self.client, Path(path).name
        self.run_task(
            lambda: configtools.config_diff(old, client.running_config(), name, "running-config"),
            lambda diff: DiffDialog("Сравнение с бэкапом", diff,
                                    f"Что изменилось в running-config с момента бэкапа {name}.",
                                    parent=self).exec(),
            "Чтение show running-config…")

    def on_open_backups(self, *_):
        if self.params:
            folder = configtools.backup_dir(self.params.host)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                QMessageBox.information(self, APP_NAME, f"Бэкапы лежат в папке:\n{folder}")

    def _save(self, then_close: bool = False):
        if not self.client:
            return
        client, params = self.client, self.params

        def done(out):
            self.unsaved = False
            self.log(f"Конфигурация сохранена в startup-config. {str(out).strip()[:200]}")
            profiles.audit(params.host, params.username, ["copy running-config startup-config"], "OK")
            self.state_changed.emit()
            if then_close:
                self._closing = True
                self.close()

        self.run_task(client.save, done, "copy running-config startup-config…")

    # ================================================================== выход

    def closeEvent(self, event):
        if self._closing or not self.client:
            if self.client:
                self._save_layout()
                self.client.close()
            event.accept()
            return
        if self._busy:
            QMessageBox.information(self, "Подождите", "Идёт обмен с коммутатором, дождитесь окончания.")
            event.ignore()
            return
        if not self._resolve_pending(self.close):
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
                self._save(then_close=True)
                return
        self._save_layout()
        self.client.close()
        event.accept()
