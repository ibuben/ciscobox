"""Окно «Хосты кластера»: матрица «порт хоста × VLAN», профили портов, выравнивание настроек."""

from __future__ import annotations

import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from .. import cluster as K
from .. import commands as C
from ..cluster import Expected, HostPort, PortProfile
from ..model import Port, Snapshot, natural_key
from .dialogs import ValidatingDialog, _buttons
from .listwin import ALWAYS, MANY, ONE
from .ops_models import GREEN, GREY, ORANGE, RED
from .security_windows import SecurityWindow
from .tables import FilterProxy, _SimpleModel

# =========================================================================== хранение


def load_cluster(main) -> dict:
    """Настройки группы для текущего коммутатора: состав (None — автоматически), профили, образец."""
    try:
        raw = json.loads(main.settings.value(f"cluster/{main.host}", "{}") or "{}")
    except (TypeError, ValueError):
        raw = {}
    profiles = []
    for d in raw.get("profiles", []):
        try:
            profiles.append(PortProfile.from_dict(d))
        except TypeError:
            pass
    return {"ports": raw.get("ports"), "profiles": profiles, "compare": raw.get("compare", K.MAJORITY)}


def save_cluster(main, data: dict) -> None:
    main.settings.setValue(f"cluster/{main.host}", json.dumps({
        "ports": data["ports"], "compare": data["compare"],
        "profiles": [p.to_dict() for p in data["profiles"]]}, ensure_ascii=False))


# =========================================================================== диалоги


def _opt_combo(options: list[tuple[object, str]], current) -> QComboBox:
    c = QComboBox()
    for data, text in options:
        c.addItem(text, data)
    idx = next((i for i in range(c.count()) if c.itemData(i) == current), 0)
    c.setCurrentIndex(idx)
    return c


class ProfileDialog(ValidatingDialog):
    """Профиль порта: что должно быть настроено на порту хоста."""

    def __init__(self, profile: PortProfile, jumbo_mtu: int, taken: set[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Профиль порта")
        self.setMinimumWidth(460)
        self.jumbo = jumbo_mtu
        self.taken = taken
        pr = profile
        self.name = QLineEdit(pr.name)
        self.mode = _opt_combo([("trunk", "trunk — гипервизор, несколько VLAN"),
                                ("access", "access — один VLAN")], pr.mode)
        self.vlans = QLineEdit(pr.vlans, placeholderText="например 10,20,100-101; пусто — не проверять")
        self.strict = QCheckBox("Лишние VLAN считать отличием и убирать")
        self.strict.setChecked(pr.strict)
        self.native = QLineEdit("" if pr.native is None else str(pr.native), placeholderText="пусто — не проверять")
        self.mtu = _opt_combo([(None, "не проверять"), (1500, "1500"), (jumbo_mtu, f"{jumbo_mtu} (jumbo)")], pr.mtu)
        self.stp = _opt_combo([(None, "не проверять"), ("", "обычный"), ("edge", "edge (на trunk — edge trunk)"),
                               ("network", "network")], pr.stp_type)
        self.bpdu = _opt_combo([(None, "не проверять"), ("", "по глобальной настройке"),
                                ("enable", "включён"), ("disable", "выключен")], pr.bpduguard)
        self.storm_check = QCheckBox("проверять")
        self.storm_check.setChecked(pr.storm_bc is not None)
        self.storm = QLineEdit(pr.storm_bc or "", placeholderText="% полосы; пусто — выключен")
        storm_row = QHBoxLayout()
        storm_row.addWidget(self.storm_check)
        storm_row.addWidget(self.storm)
        form = QFormLayout()
        form.addRow("Имя:", self.name)
        form.addRow("Режим:", self.mode)
        form.addRow("VLAN:", self.vlans)
        form.addRow("", self.strict)
        form.addRow("Native VLAN:", self.native)
        form.addRow("MTU:", self.mtu)
        form.addRow("Тип порта STP:", self.stp)
        form.addRow("BPDU Guard:", self.bpdu)
        form.addRow("Storm control bc:", storm_row)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        hint = QLabel("Для гипервизора обычно: trunk, все VLAN ВМ, vMotion и хранения, MTU jumbo, "
                      "edge + BPDU Guard (хост не коммутатор и не шлёт BPDU).")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        lay.addWidget(hint)
        lay.addWidget(_buttons(self, "Сохранить"))
        self.profile: PortProfile | None = None

    def build(self):
        native = self.native.text().strip()
        pr = PortProfile(
            name=self.name.text(), mode=self.mode.currentData(), vlans=self.vlans.text(),
            native=C.check_vlan_id(native) if native else None,
            strict=self.strict.isChecked(), mtu=self.mtu.currentData(), stp_type=self.stp.currentData(),
            bpduguard=self.bpdu.currentData(),
            storm_bc=self.storm.text().strip() if self.storm_check.isChecked() else None)
        K.check_profile(pr, self.jumbo)
        if pr.name in self.taken:
            raise C.ValidationError(f"Профиль «{pr.name}» уже есть.")
        self.profile = pr
        return []


def profile_from_port(h: HostPort, sec, jumbo: int) -> PortProfile:
    ps = sec.port(h.name) if sec is not None else None
    p = h.port
    return PortProfile(
        name=f"как {h.host or h.name}"[:40], mode=p.mode if p.mode in ("trunk", "access") else "trunk",
        vlans=C.compress_vlans(sorted(h.vlans)) if p.mode == "access" or len(h.vlans) < 4094 else "",
        native=(p.native_vlan or 1) if p.mode == "trunk" else None, strict=False,
        mtu=p.mtu if p.mtu in (1500, jumbo) else None,
        stp_type=K._stp_kind(ps.stp_type) if ps else None, bpduguard=ps.bpduguard if ps else None,
        storm_bc=ps.storm.get("broadcast", "") if ps else None)


class ProfilesDialog(QDialog):
    """Список профилей портов этого коммутатора."""

    def __init__(self, profiles: list[PortProfile], jumbo: int, template: PortProfile | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Профили портов")
        self.resize(620, 360)
        self.profiles = [PortProfile.from_dict(p.to_dict()) for p in profiles]
        self.jumbo = jumbo
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda _: self.edit())
        btns = QVBoxLayout()
        for text, slot in (("Добавить…", self.add), ("Изменить…", self.edit), ("Удалить", self.remove)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            btns.addWidget(b)
        btns.addStretch(1)
        row = QHBoxLayout()
        row.addWidget(self.list)
        row.addLayout(btns)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Профиль — образец настройки порта. Окно «Хосты кластера» сравнивает с ним "
                             "порты, а «Привести к образцу» исправляет отличия."))
        lay.addLayout(row)
        lay.addWidget(_buttons(self, "Сохранить"))
        self._fill()
        if template is not None:
            self.add(template)

    def _fill(self):
        self.list.clear()
        for p in self.profiles:
            it = QListWidgetItem(f"{p.name}: {p.summary()}")
            self.list.addItem(it)

    def add(self, template: PortProfile | None = None):
        dlg = ProfileDialog(template or PortProfile("гипервизор", stp_type="edge", bpduguard="enable",
                                                    mtu=self.jumbo),
                            self.jumbo, {p.name for p in self.profiles}, self)
        if dlg.exec() == QDialog.Accepted and dlg.profile:
            self.profiles.append(dlg.profile)
            self._fill()

    def edit(self):
        row = self.list.currentRow()
        if row < 0:
            return
        cur = self.profiles[row]
        dlg = ProfileDialog(cur, self.jumbo, {p.name for p in self.profiles} - {cur.name}, self)
        if dlg.exec() == QDialog.Accepted and dlg.profile:
            self.profiles[row] = dlg.profile
            self._fill()

    def remove(self):
        row = self.list.currentRow()
        if row >= 0:
            del self.profiles[row]
            self._fill()


class GroupDialog(QDialog):
    """Какие порты считать портами хостов."""

    def __init__(self, snap: Snapshot, current: list[str], auto: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Состав группы хостов")
        self.resize(560, 520)
        self.auto = auto
        self.list = QListWidget()
        nbrs = snap.neighbors_by_port()
        for p in snap.ports:
            if not p.editable or p.channel or p.mode not in ("trunk", "access"):
                continue
            members = [m.name for m in snap.ports if m.channel == p.name]
            nb = next((n.short for name in [p.name] + members for n in nbrs.get(name, [])), "")
            text = f"{p.name}  {p.mode}  {p.description}" + (f"  [LLDP: {nb}]" if nb else "")
            it = QListWidgetItem(text)
            it.setData(Qt.UserRole, p.name)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if p.name in current else Qt.Unchecked)
            self.list.addItem(it)
        self.use_auto = QCheckBox("Определять автоматически: транки, за которыми по LLDP не виден коммутатор")
        self.use_auto.toggled.connect(self._auto_toggled)
        lay = QVBoxLayout(self)
        lay.addWidget(self.use_auto)
        lay.addWidget(self.list)
        lay.addWidget(_buttons(self, "Сохранить"))

    def _auto_toggled(self, on: bool):
        if on:
            for i in range(self.list.count()):
                it = self.list.item(i)
                it.setCheckState(Qt.Checked if it.data(Qt.UserRole) in self.auto else Qt.Unchecked)
        self.list.setEnabled(not on)

    def ports(self) -> list[str] | None:
        if self.use_auto.isChecked():
            return None
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())
                if self.list.item(i).checkState() == Qt.Checked]


class HostVlanDialog(ValidatingDialog):
    """Добавить VLAN на все порты хостов или убрать отовсюду."""

    def __init__(self, hosts: list[HostPort], existing: set[int], parent=None):
        super().__init__(parent)
        self.hosts = hosts
        self.existing = existing
        self.setWindowTitle("VLAN на всех хостах")
        self.setMinimumWidth(440)
        self.add = QRadioButton("Добавить на все порты хостов")
        self.remove = QRadioButton("Убрать со всех портов хостов")
        self.add.setChecked(True)
        self.vlans = QLineEdit(placeholderText="например 120 или 120-125")
        self.name = QLineEdit(placeholderText="если VLAN ещё нет — будет создан с этим именем")
        form = QFormLayout()
        form.addRow("VLAN:", self.vlans)
        form.addRow("Имя нового VLAN:", self.name)
        lay = QVBoxLayout(self)
        names = ", ".join(f"{h.name} ({h.host})" if h.host else h.name for h in hosts)
        lbl = QLabel(f"Порты группы: {names}")
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        lay.addWidget(self.add)
        lay.addWidget(self.remove)
        lay.addLayout(form)
        lay.addWidget(_buttons(self, "Далее"))

    def build(self):
        vlans = C.parse_vlan_list(self.vlans.text())
        name = self.name.text().strip()
        names = {v: name for v in vlans} if name else None
        return K.vlan_on_hosts(self.hosts, vlans, self.add.isChecked(), self.existing, names)


class ChooseProfileDialog(QDialog):
    def __init__(self, profiles: list[PortProfile], ports: list[Port], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Применить профиль")
        self.combo = QComboBox()
        for p in profiles:
            self.combo.addItem(f"{p.name}: {p.summary()}", p.name)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Порты: " + ", ".join(p.name for p in ports[:10])
                             + (f" и ещё {len(ports) - 10}" if len(ports) > 10 else "")))
        lay.addWidget(self.combo)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Ok).setText("Далее")
        box.button(QDialogButtonBox.Cancel).setText("Отмена")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)


# =========================================================================== модель


class HostsModel(_SimpleModel):
    FIXED = ["", "Порт", "Хост", "MTU", "Native", "STP"]
    FLAG_HELP = ("R — линк поднят\nX — выключен\n! — настройка отличается от образца")

    def __init__(self):
        super().__init__()
        self.vlan_cols: list[int] = []
        self.vlan_names: dict[int, str] = {}
        self.exp = Expected("")
        self.devs: dict[str, K.Deviation] = {}
        self.sec = None

    def set_data(self, hosts, exp, devs, vlan_cols, vlan_names, sec):
        self.beginResetModel()
        self.items, self.exp, self.devs = hosts, exp, devs
        self.vlan_cols, self.vlan_names, self.sec = vlan_cols, vlan_names, sec
        self.endResetModel()

    @property
    def HEADERS(self):  # noqa: N802 - так называется в базовом классе
        return self.FIXED + [str(v) for v in self.vlan_cols] + ["Отличия"]

    @property
    def dev_col(self) -> int:
        return len(self.FIXED) + len(self.vlan_cols)

    def vlan_state(self, h: HostPort, v: int) -> str:
        exp = self.exp.vlans
        if v in h.vlans:
            return "extra" if exp is not None and self.exp.strict and v not in exp else "ok"
        return "missing" if exp is not None and v in exp else ""

    def _stp(self, h: HostPort) -> str:
        if self.sec is None:
            return "…"
        ps = self.sec.port(h.name)
        parts = [ps.stp_type or "обычный"]
        if ps.bpduguard == "enable":
            parts.append("BPDU Guard")
        return ", ".join(parts)

    def values(self, h: HostPort) -> list[str]:
        p = h.port
        dev = self.devs.get(h.name)
        flags = ("X" if not p.admin_up else "R" if p.state == "connected" else "") + ("!" if dev and dev.any else "")
        name = p.name + (f" ({', '.join(m.name.replace('Ethernet', 'Eth') for m in h.members)})" if h.members else "")
        marks = {"ok": "●", "extra": "+", "missing": "✗", "": ""}
        return ([flags, name, h.host, str(p.mtu or ""), str(p.native_vlan or 1) if p.mode == "trunk" else "—",
                 self._stp(h)]
                + [marks[self.vlan_state(h, v)] for v in self.vlan_cols]
                + [dev.text() if dev else ""])

    def sort_value(self, h: HostPort, col: int) -> str:
        if col == 1:
            return natural_key(h.name)
        if col == 3:
            return f"{h.port.mtu or 0:06d}"
        return super().sort_value(h, col)

    def foreground(self, h: HostPort, col: int):
        p = h.port
        if not p.admin_up:
            return GREY
        nf = len(self.FIXED)
        if nf <= col < self.dev_col:
            return {"ok": GREEN, "extra": ORANGE, "missing": RED}.get(self.vlan_state(h, self.vlan_cols[col - nf]))
        dev = self.devs.get(h.name)
        if col == self.dev_col and dev and dev.any:
            return RED if dev.missing or dev.other else ORANGE
        if col == 0 and "!" in self.values(h)[0]:
            return RED
        if col == 3 and self.exp.mtu and p.mtu and p.mtu != self.exp.mtu:
            return RED
        if col == 4 and self.exp.native and p.mode == "trunk" and (p.native_vlan or 1) != self.exp.native:
            return RED
        if col == 5 and dev and any(o.startswith(("STP", "BPDU", "storm")) for o in dev.other):
            return RED
        return None

    def tooltip(self, h: HostPort, col: int):
        nf = len(self.FIXED)
        if nf <= col < self.dev_col:
            v = self.vlan_cols[col - nf]
            st = self.vlan_state(h, v)
            text = {"ok": "есть", "extra": "есть, но в образце его нет (лишний)",
                    "missing": "НЕТ — ВМ этого VLAN на этом хосте останутся без сети", "": "нет"}[st]
            return f"VLAN {v} {self.vlan_names.get(v, '')} на {h.name}: {text}"
        return super().tooltip(h, col)

    def data(self, index, role=Qt.DisplayRole):
        if role == Qt.TextAlignmentRole and len(self.FIXED) <= index.column() < self.dev_col:
            return int(Qt.AlignCenter)
        return super().data(index, role)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.ToolTipRole:
            if section == 0:
                return self.FLAG_HELP
            nf = len(self.FIXED)
            if nf <= section < self.dev_col:
                v = self.vlan_cols[section - nf]
                exp = self.exp.vlans
                return f"VLAN {v} {self.vlan_names.get(v, '')}" + (
                    "" if exp is None else " — есть в образце" if v in exp else " — нет в образце")
        return super().headerData(section, orientation, role)


class HostsProxy(FilterProxy):
    def __init__(self, source: HostsModel):
        super().__init__(source)
        self.only_bad = False

    def set_only_bad(self, on: bool):
        self.only_bad = on
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        if self.only_bad:
            m: HostsModel = self.sourceModel()
            dev = m.devs.get(m.items[row].name)
            if not (dev and dev.any):
                return False
        return super().filterAcceptsRow(row, parent)


# =========================================================================== окно


class HostsWindow(SecurityWindow):
    key, title, icon_name = "hosts", "Хосты кластера", "hosts"
    default_size = (1120, 420)
    sort_col = 1
    find_placeholder = "Найти: порт, хост…"

    def __init__(self, main):
        model = HostsModel()
        super().__init__(main, model, HostsProxy(model))
        self.cfg = load_cluster(main) if main.client else {"ports": None, "profiles": [], "compare": K.MAJORITY}
        self.hosts: list[HostPort] = []
        m = self.main
        self.act("refresh", "Перечитать", self.reload)
        self.act("ports", "Состав группы…", self.edit_group, ALWAYS, with_text=True)
        self.act("config", "Профили…", lambda: self.edit_profiles(), ALWAYS, with_text=True)
        self.separator()
        self.act("vlan", "VLAN на всех хостах…", self.host_vlans, ALWAYS, lambda _: bool(self.hosts), with_text=True)
        self.act("enable", "Привести к образцу", self.conform, MANY,
                 lambda s: any(self.model.devs.get(h.name) and self.model.devs[h.name].any for h in s), with_text=True)
        self.act("add", "Профиль из этого порта…", self.profile_from_selected, ONE)
        self.act("edit", "Свойства порта…", self.on_double_click, ONE)
        self.finish_toolbar()

        self.compare = QComboBox(minimumContentsLength=18)
        self.compare.currentIndexChanged.connect(lambda _: self._compare_changed())
        self.only_bad = QCheckBox("Только с отличиями")
        self.only_bad.toggled.connect(self.proxy.set_only_bad)
        self.info = QLabel()
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row = QHBoxLayout(self.extra)
        row.setContentsMargins(2, 0, 2, 0)
        row.addWidget(QLabel("Сравнивать с:"))
        row.addWidget(self.compare)
        row.addWidget(self.only_bad)
        row.addSpacing(12)
        row.addWidget(self.info, 1)
        self.extra.show()
        self._fill_compare()
        m.connection_changed.connect(self._reload_cfg)
        self.start()
        self._rebuild()

    # ------------------------------------------------------------------ данные

    def connected(self) -> bool:  # окно работает и без настроек безопасности (без колонки STP)
        return self.main.client is not None and not self.main.busy

    def _reload_cfg(self):
        self.cfg = load_cluster(self.main) if self.main.client else {"ports": None, "profiles": [],
                                                                     "compare": K.MAJORITY}
        self._fill_compare()
        self._rebuild()

    def _save(self):
        if self.main.client:
            save_cluster(self.main, self.cfg)

    def _fill_compare(self):
        self.compare.blockSignals(True)
        self.compare.clear()
        self.compare.addItem("большинством хостов", K.MAJORITY)
        for p in self.cfg["profiles"]:
            self.compare.addItem(f"профилем «{p.name}»", p.name)
        idx = self.compare.findData(self.cfg["compare"])
        self.compare.setCurrentIndex(max(idx, 0))
        self.compare.blockSignals(False)

    def _compare_changed(self):
        self.cfg["compare"] = self.compare.currentData() or K.MAJORITY
        self._save()
        self._rebuild()

    def profile(self, name: str) -> PortProfile | None:
        return next((p for p in self.cfg["profiles"] if p.name == name), None)

    def group_names(self) -> list[str]:
        snap = self.main.snapshot
        return self.cfg["ports"] if self.cfg["ports"] is not None else K.auto_host_ports(snap)

    def expected(self) -> Expected:
        snap = self.main.snapshot
        existing = {v.id for v in snap.vlans}
        pr = self.profile(self.cfg["compare"])
        if pr is not None:
            return K.expected_from_profile(pr)
        return K.expected_from_majority(self.hosts, self._sec_or_none(), existing)

    def _sec_or_none(self):
        return self.main.security.config if self.main.security else None

    def _rebuild(self):
        snap = self.main.snapshot
        self.hosts = K.host_ports(self.group_names(), snap) if snap.ports else []
        existing = {v.id for v in snap.vlans}
        exp = self.expected()
        sec = self._sec_or_none()
        devs = {h.name: K.deviation(h, exp, sec, existing) for h in self.hosts}
        cols = set()
        for h in self.hosts:
            cols |= h.vlans & existing
        cols |= exp.vlans or set()
        names = {v.id: v.name for v in snap.vlans}
        self.model.set_data(self.hosts, exp, devs, sorted(cols), names, sec)
        hdr = self.table.horizontalHeader()
        nf = len(HostsModel.FIXED)
        self.table.resizeColumnsToContents()
        for c in range(nf, self.model.dev_col):
            hdr.setSectionResizeMode(c, QHeaderView.Fixed)
            self.table.setColumnWidth(c, 34)
        bad = sum(1 for d in devs.values() if d.any)
        auto = " (определён автоматически)" if self.cfg["ports"] is None else ""
        self.info.setText(f"Портов хостов: {len(self.hosts)}{auto}, с отличиями: {bad}. "
                          "● есть  ✗ не хватает  + лишний")
        self.info.setStyleSheet("color: #d32f2f" if bad else "")
        self.update_status()
        self.update_actions()

    def on_snapshot(self, snap):
        self._rebuild()

    def on_security(self, info):
        self._rebuild()

    def _connection_changed(self):
        if self.main.client:
            self.main.load_security()

    def reload(self):
        self.main.refresh()
        self.main.load_security()

    # ------------------------------------------------------------------ действия

    def on_double_click(self):
        sel = self.selected()
        if len(sel) == 1:
            self.main.open_port_props(sel[0].name)

    def edit_group(self):
        snap = self.main.snapshot
        auto = K.auto_host_ports(snap)
        dlg = GroupDialog(snap, self.group_names(), auto, self)
        dlg.use_auto.setChecked(self.cfg["ports"] is None)
        if dlg.exec() != QDialog.Accepted:
            return
        self.cfg["ports"] = dlg.ports()
        self._save()
        self._rebuild()

    def edit_profiles(self, template: PortProfile | None = None):
        dlg = ProfilesDialog(self.cfg["profiles"], self.main.snapshot.jumbo_mtu, template, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.cfg["profiles"] = dlg.profiles
        if self.profile(self.cfg["compare"]) is None:
            self.cfg["compare"] = K.MAJORITY
        self._save()
        self._fill_compare()
        self._rebuild()

    def profile_from_selected(self):
        h = self.selected()[0]
        self.edit_profiles(profile_from_port(h, self._sec_or_none(), self.main.snapshot.jumbo_mtu))

    def host_vlans(self):
        snap = self.main.snapshot
        dlg = HostVlanDialog(self.hosts, {v.id for v in snap.vlans}, self)
        if dlg.exec() != QDialog.Accepted:
            return
        warnings = []
        if dlg.remove.isChecked():
            vlans = C.compress_vlans(C.parse_vlan_list(dlg.vlans.text()))
            warnings.append(f"VLAN {vlans} будет убран со всех портов хостов: ВМ в нём потеряют сеть, "
                            "а миграция ВМ этого VLAN между хостами станет невозможна.")
        self.main.apply("VLAN на всех хостах", dlg.commands, warnings)

    def conform(self):
        apply_expected(self.main, self, self.selected(), self.expected(), self._sec_or_none())


def apply_expected(main, parent, hosts: list[HostPort], exp: Expected, sec) -> None:
    snap = main.snapshot
    existing = {v.id for v in snap.vlans}
    try:
        cmds = K.conform(hosts, exp, sec, None, snap.jumbo_mtu, existing)
    except C.ValidationError as e:
        QMessageBox.warning(parent, "Привести к образцу", str(e))
        return
    if not cmds:
        QMessageBox.information(parent, "Привести к образцу", "Порты уже соответствуют образцу.")
        return
    warnings = K.conform_warnings(hosts, exp, cmds, snap)
    if sec is None and (exp.stp_type is not None or exp.bpduguard is not None or exp.storm_bc is not None):
        warnings.append("Настройки STP и storm control ещё не прочитаны с коммутатора и не проверялись.")
    main.apply(f"Привести к образцу ({exp.source})", cmds, warnings)


def apply_profile_to_ports(main, parent, ports: list[Port]) -> None:
    """Из окна «Интерфейсы»: применить профиль к выбранным портам."""
    cfg = load_cluster(main)
    if not cfg["profiles"]:
        QMessageBox.information(parent, "Применить профиль",
                                "Профилей пока нет. Создайте их в окне «Хосты кластера» → «Профили…».")
        return
    dlg = ChooseProfileDialog(cfg["profiles"], ports, parent)
    if dlg.exec() != QDialog.Accepted:
        return
    pr = next(p for p in cfg["profiles"] if p.name == dlg.combo.currentData())
    hosts = K.host_ports([p.name for p in ports], main.snapshot)
    sec = main.security.config if main.security else None
    apply_expected(main, parent, hosts, K.expected_from_profile(pr), sec)


CLUSTER_WINDOW_CLASSES = (HostsWindow,)
