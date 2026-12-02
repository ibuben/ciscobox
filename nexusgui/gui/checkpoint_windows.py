"""Checkpoint'ы NX-OS: список, создание, сравнение с текущей конфигурацией, откат.
Здесь же диалог ожидания подтверждения изменения с автооткатом."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from .. import rollback as R
from ..rollback import Checkpoint, PendingRollback
from .dialogs import DiffDialog, ValidatingDialog, _buttons
from .listwin import MANY, ONE, ListWindow
from .ops_models import GREY
from .tables import FilterProxy, _SimpleModel


def fmt_left(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


# =========================================================================== ожидание подтверждения


class PendingDialog(QDialog):
    """Изменение применено с автооткатом: подтвердить или откатить. Закрытие окна — решить позже."""

    CONFIRM, ROLLBACK = 10, 11

    def __init__(self, pending: PendingRollback, parent=None):
        super().__init__(parent)
        self.pending = pending
        self.setWindowTitle("Подтвердите изменение")
        self.setMinimumWidth(500)
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.timer_label = QLabel()
        self.timer_label.setStyleSheet("font-size: 15pt; font-weight: 600; color: #c62828")
        self.timer_label.setAlignment(Qt.AlignCenter)
        ok = QPushButton("Всё работает — подтвердить")
        ok.setDefault(True)
        ok.clicked.connect(lambda: self.done(self.CONFIRM))
        back = QPushButton("Откатить сейчас")
        back.clicked.connect(lambda: self.done(self.ROLLBACK))
        later = QPushButton("Решить позже")
        later.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(ok)
        row.addWidget(back)
        row.addStretch(1)
        row.addWidget(later)
        lay = QVBoxLayout(self)
        lay.addWidget(self.text)
        lay.addWidget(self.timer_label)
        lay.addLayout(row)
        self.text.setText(
            f"«{pending.title}» применено, связь с коммутатором есть.\n\n"
            "Проверьте, что нужное работает (хосты на связи, ВМ доступны). Если не подтвердить, "
            f"коммутатор сам вернёт конфигурацию к checkpoint {pending.checkpoint} в "
            f"{pending.switch_time:%H:%M} по своим часам.")
        self._timer = QTimer(self, interval=1000, timeout=self._tick)
        self._timer.start()
        self._tick()

    def _tick(self):
        left = self.pending.seconds_left()
        self.timer_label.setText(f"Автооткат через {fmt_left(left)}" if left else "Время вышло — идёт откат")
        if not left:
            self._timer.stop()
            self.reject()


# =========================================================================== checkpoint'ы


class CheckpointModel(_SimpleModel):
    HEADERS = ["Имя", "Создан", "Кем", "Размер", "Описание", "Тип"]

    def values(self, c: Checkpoint) -> list[str]:
        kind = "системный" if c.system else "автооткат программы" if c.ours else "пользовательский"
        return [c.name, c.created_at, c.created_by, c.size, c.description, kind]

    def foreground(self, c: Checkpoint, col: int):
        return GREY if c.system else None


class CheckpointDialog(ValidatingDialog):
    def __init__(self, default_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Создать checkpoint")
        self.setMinimumWidth(420)
        self.name = QLineEdit(default_name)
        self.desc = QLineEdit(placeholderText="например: перед добавлением VLAN 120")
        form = QFormLayout()
        form.addRow("Имя:", self.name)
        form.addRow("Описание:", self.desc)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(QLabel("Checkpoint хранится на коммутаторе (не в startup-config) до перезагрузки "
                             "или удаления."))
        lay.addWidget(_buttons(self, "Создать"))

    def build(self):
        try:
            return [R.create_cmd(self.name.text(), self.desc.text())]
        except R.RollbackError as e:
            from .. import commands as C

            raise C.ValidationError(str(e)) from None


class CheckpointsWindow(ListWindow):
    key, title, icon_name = "checkpoints", "Checkpoint'ы и откат", "checkpoint"
    default_size = (900, 360)

    def __init__(self, main):
        model = CheckpointModel()
        super().__init__(main, model, FilterProxy(model))
        self.act("refresh", "Обновить", self.load)
        self.act("add", "Создать checkpoint…", self.create)
        self.act("remove", "Удалить", self.delete, MANY, lambda s: all(not c.system for c in s))
        self.act("filter", "Отличия от текущей конфигурации", self.show_diff, ONE, with_text=True)
        self.act("undo", "Откатить к этому checkpoint…", self.rollback, ONE, with_text=True)
        self.finish_toolbar()
        info = QLabel("Checkpoint — снимок running-config на коммутаторе. Откат возвращает конфигурацию "
                      "к снимку, не перезагружая коммутатор. Автооткат при изменениях включается галочкой "
                      "в окне подтверждения команд.")
        info.setWordWrap(True)
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        row.addWidget(info, 1)
        self.extra.show()
        if main.client:
            QTimer.singleShot(0, self.load)
        main.connection_changed.connect(lambda: self.model.set_items([]) or (main.client and self.load()))

    def on_snapshot(self, snap):
        pass

    def load(self):
        client = self.main.client
        if not client:
            return

        def failed(err):
            QMessageBox.warning(self, self.title, f"Не удалось прочитать checkpoint'ы: {err}")

        self.main.run_task(client.checkpoints, self._loaded, "show checkpoint summary…", failed)

    def _loaded(self, items):
        self.model.set_items(items)
        self.table.resizeColumnsToContents()
        self.update_status()

    def create(self):
        from datetime import datetime

        dlg = CheckpointDialog(f"manual-{datetime.now():%Y%m%d-%H%M}", self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.main.run_exec_text("Создать checkpoint", dlg.commands, self.load)

    def delete(self):
        names = [c.name for c in self.selected()]
        if QMessageBox.question(self, self.title, "Удалить checkpoint'ы: " + ", ".join(names) + "?\n"
                                "Откатиться к ним будет нельзя.") != QMessageBox.Yes:
            return
        self.main.run_exec_text("Удалить checkpoint", [R.delete_cmd(n) for n in names], self.load, confirm=False)

    def _with_diff(self, name: str, then):
        client = self.main.client

        def failed(err):
            QMessageBox.warning(self, self.title, f"Не удалось получить отличия: {err}")

        self.main.run_task(lambda: client.checkpoint_diff(name), then, "show diff rollback-patch…", failed)

    def show_diff(self):
        name = self.selected()[0].name
        self._with_diff(name, lambda text: DiffDialog(
            f"Отличия от {name}", text.splitlines(),
            f"Что изменится в running-config при откате к {name} (строки «+» появятся, «-» исчезнут).",
            parent=self).exec())

    def rollback(self):
        cp = self.selected()[0]

        def ask(text):
            lines = text.splitlines()
            header = (f"Running-config будет приведён к checkpoint {cp.name} ({cp.created_at}). "
                      "Всё, что настроено после него, пропадёт, включая изменения других администраторов. "
                      "Если изменения касаются адреса или маршрута, через которые подключена программа, "
                      "связь может пропасть.")
            if DiffDialog(f"Откат к {cp.name}", lines, header, "Откатить", self).exec() == QDialog.Accepted:
                self.main.rollback_to(cp.name)

        self._with_diff(cp.name, ask)


CHECKPOINT_WINDOW_CLASSES = (CheckpointsWindow,)
