"""Диалоги раздела «Безопасность»: защита портов, STP, DHCP snooping / ARP, статический MAC."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
)

from .. import commands as C
from ..model import Port, Vlan
from ..security import ERRDISABLE_CAUSES, PSEC_VIOLATIONS, PortSec, SecurityConfig
from .dialogs import ValidatingDialog, _buttons, _ports_label

KEEP = "__keep__"


def _combo(options: list[tuple[object, str]], current=KEEP, keep: bool = True) -> QComboBox:
    c = QComboBox()
    if keep:
        c.addItem("— не менять —", KEEP)
    for data, text in options:
        c.addItem(text, data)
    idx = c.findData(current)
    c.setCurrentIndex(max(idx, 0))
    return c


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet("color: gray")
    return lbl


class ProtectionDialog(ValidatingDialog):
    """Защита выбранных портов. Для одного порта поля заполнены текущими значениями,
    для нескольких — «не менять». Отправляются только отличия от текущих настроек."""

    def __init__(self, ports: list[Port], sec: SecurityConfig, preset: dict | None = None, parent=None):
        super().__init__(parent)
        self.ports = ports
        self.sec = sec
        self.setWindowTitle("Защита портов")
        self.setMinimumWidth(520)
        cur = sec.port(ports[0].name) if len(ports) == 1 else None

        def val(attr):
            return getattr(cur, attr) if cur is not None else KEEP

        guard_def = "вкл" if sec.bpduguard_default else "выкл"
        self.stp_type = _combo([("", "обычный"), ("edge", "edge — ПК, сервер, принтер"),
                                ("network", "network — линк между коммутаторами")],
                               ("edge" if cur and cur.stp_type.startswith("edge") else val("stp_type")))
        self.bpduguard = _combo([("", f"по глобальной настройке (для edge: {guard_def})"),
                                 ("enable", "включён"), ("disable", "выключен")], val("bpduguard"))
        self.bpdufilter = _combo([("", "по глобальной настройке"), ("enable", "включён"),
                                  ("disable", "выключен")], val("bpdufilter"))
        self.guard = _combo([("", "нет"), ("root", "Root Guard — не пускать чужой корень"),
                             ("loop", "Loop Guard — защита от одностороннего линка")], val("guard"))
        stp_box = QGroupBox("Защита от петель (STP)")
        f = QFormLayout(stp_box)
        f.addRow("Тип порта:", self.stp_type)
        f.addRow("BPDU Guard:", self.bpduguard)
        f.addRow("BPDU Filter:", self.bpdufilter)
        f.addRow("Guard:", self.guard)

        self.storm = {}
        storm_box = QGroupBox("Storm control, % полосы")
        g = QGridLayout(storm_box)
        for i, (kind, label) in enumerate((("broadcast", "Broadcast"), ("multicast", "Multicast"),
                                           ("unicast", "Unknown unicast"))):
            e = QLineEdit(cur.storm.get(kind, "нет") if cur else "")
            e.setPlaceholderText("не менять" if cur is None else "")
            e.setToolTip("Число — порог в % полосы (например 1 или 0.5), «нет» — выключить")
            self.storm[kind] = e
            g.addWidget(QLabel(label + ":"), 0, i * 2)
            g.addWidget(e, 0, i * 2 + 1)

        self.psec = _combo([(False, "выключен"), (True, "включён")], val("psec"))
        self.psec_max = QSpinBox()
        self.psec_max.setRange(0, C.PSEC_MAX_RANGE[1])
        self.psec_max.setSpecialValueText("— не менять —")
        self.psec_max.setValue(cur.max_macs if cur else 0)
        self.psec_viol = _combo([(v, v) for v in PSEC_VIOLATIONS],
                                cur.violation if cur else KEEP)
        self.psec_sticky = _combo([(False, "нет"), (True, "да — запоминать адреса в конфигурацию")],
                                  val("psec_sticky"))
        psec_box = QGroupBox("Port security — ограничение MAC-адресов на порту")
        f = QFormLayout(psec_box)
        f.addRow("Port security:", self.psec)
        f.addRow("Максимум MAC:", self.psec_max)
        f.addRow("При нарушении:", self.psec_viol)
        f.addRow("Sticky:", self.psec_sticky)
        if cur and cur.psec_macs:
            f.addRow("Закреплены:", QLabel(", ".join(f"{m.mac} (VLAN {m.vlan})" for m in cur.psec_macs)))
        f.addRow(_hint("shutdown — выключить порт (err-disabled); restrict — отбрасывать и считать; "
                       "protect — молча отбрасывать кадры от лишних адресов."))

        self.dhcp_trust = _combo([(False, "недоверенный"), (True, "доверенный (trust)")], val("dhcp_trust"))
        self.arp_trust = _combo([(False, "недоверенный"), (True, "доверенный (trust)")], val("arp_trust"))
        trust_box = QGroupBox("DHCP snooping / ARP Inspection")
        f = QFormLayout(trust_box)
        f.addRow("DHCP:", self.dhcp_trust)
        f.addRow("ARP:", self.arp_trust)
        f.addRow(_hint("Доверенными делают порты к DHCP-серверу и аплинки к другим коммутаторам."))

        for key, value in (preset or {}).items():
            combo = getattr(self, key, None)
            if isinstance(combo, QComboBox):
                combo.setCurrentIndex(max(combo.findData(value), 0))

        lay = QVBoxLayout(self)
        lay.addWidget(_ports_label(ports))
        top = QHBoxLayout()
        top.addWidget(stp_box)
        top.addWidget(trust_box)
        lay.addLayout(top)
        lay.addWidget(storm_box)
        lay.addWidget(psec_box)
        lay.addWidget(_buttons(self, "Далее"))
        self.changes: dict = {}

    def _changes(self) -> dict:
        ch: dict = {}
        for key in ("stp_type", "bpduguard", "bpdufilter", "guard", "psec", "psec_sticky",
                    "dhcp_trust", "arp_trust"):
            v = getattr(self, key).currentData()
            if v != KEEP:
                ch[key] = v
        if self.psec_viol.currentData() != KEEP:
            ch["psec_violation"] = self.psec_viol.currentData()
        if self.psec_max.value():
            ch["psec_max"] = self.psec_max.value()
        storm = {}
        for kind, e in self.storm.items():
            t = e.text().strip().lower()
            if not t:
                if len(self.ports) == 1:
                    storm[kind] = ""      # у одного порта пустое поле — выключить
                continue
            storm[kind] = "" if t in ("нет", "off", "-") else t
        if storm:
            ch["storm"] = storm
        return ch

    def build(self):
        self.changes = self._changes()
        cmds = C.port_protection(self.ports, self.sec.ports, self.changes, self.sec.features)
        if not cmds:
            raise C.ValidationError("Ничего не изменено.")
        return cmds


class StpPriorityDialog(ValidatingDialog):
    def __init__(self, vlans: list[int], sec: SecurityConfig, parent=None):
        super().__init__(parent)
        self.vlans = vlans
        self.setWindowTitle("Приоритет моста STP")
        cur = {sec.priority(v) for v in vlans}
        self.prio = QComboBox()
        self.prio.addItem("по умолчанию (32768)", None)
        for p in range(0, 61441, 4096):
            note = {4096: " — основной корень", 8192: " — резервный корень"}.get(p, "")
            self.prio.addItem(f"{p}{note}", p)
        if len(cur) == 1:
            value = cur.pop()
            self.prio.setCurrentIndex(max(self.prio.findData(None if value == 32768 else value), 0))
        form = QFormLayout(self)
        form.addRow("VLAN:", QLabel(C.compress_vlans(vlans)))
        form.addRow("Приоритет:", self.prio)
        form.addRow(_hint("Меньше — выше шанс стать корнем. Корнем делают коммутатор ядра/агрегации; "
                          "у коммутаторов доступа оставляют значение по умолчанию."))
        form.addRow(_buttons(self, "Далее"))

    @property
    def priority(self):
        return self.prio.currentData()

    def build(self):
        return C.stp_priority(self.vlans, self.priority)


class StpGlobalsDialog(ValidatingDialog):
    def __init__(self, sec: SecurityConfig, parent=None):
        super().__init__(parent)
        self.sec = sec
        self.setWindowTitle("STP и errdisable — глобальные настройки")
        self.mode = QComboBox()
        for k, v in C.STP_MODES.items():
            self.mode.addItem(v, k)
        self.mode.setCurrentIndex(max(self.mode.findData(sec.stp_mode), 0))
        self.bpduguard = QCheckBox("BPDU Guard на всех edge-портах", checked=sec.bpduguard_default)
        self.bpdufilter = QCheckBox("BPDU Filter на всех edge-портах", checked=sec.bpdufilter_default)
        self.loopguard = QCheckBox("Loop Guard на всех портах (кроме edge)", checked=sec.loopguard_default)
        self.causes = {}
        causes_box = QGroupBox("Автовосстановление err-disabled (errdisable recovery)")
        g = QGridLayout(causes_box)
        for i, (k, label) in enumerate(ERRDISABLE_CAUSES.items()):
            cb = QCheckBox(label, checked=k in sec.errdisable_causes)
            cb.setToolTip(k)
            self.causes[k] = cb
            g.addWidget(cb, i // 2, i % 2)
        self.interval = QSpinBox()
        self.interval.setRange(30, 65535)
        self.interval.setSuffix(" с")
        self.interval.setValue(sec.errdisable_interval)
        g.addWidget(QLabel("Через:"), (len(ERRDISABLE_CAUSES) + 1) // 2, 0)
        g.addWidget(self.interval, (len(ERRDISABLE_CAUSES) + 1) // 2, 1)
        form = QFormLayout(self)
        form.addRow("Режим STP:", self.mode)
        form.addRow("", self.bpduguard)
        form.addRow("", self.bpdufilter)
        form.addRow("", self.loopguard)
        form.addRow(causes_box)
        form.addRow(_buttons(self, "Далее"))

    @property
    def mode_key(self) -> str:
        return self.mode.currentData()

    def build(self):
        cmds = C.stp_globals(self.sec, self.mode_key, self.bpduguard.isChecked(), self.bpdufilter.isChecked(),
                             self.loopguard.isChecked(), {k for k, cb in self.causes.items() if cb.isChecked()},
                             self.interval.value())
        if not cmds:
            raise C.ValidationError("Ничего не изменено.")
        return cmds


class DhcpDialog(ValidatingDialog):
    def __init__(self, sec: SecurityConfig, parent=None):
        super().__init__(parent)
        self.sec = sec
        self.setWindowTitle("DHCP snooping и ARP Inspection")
        self.setMinimumWidth(460)
        self.snooping = QCheckBox("DHCP snooping включён (ip dhcp snooping)", checked=sec.dhcp_snooping)
        self.vlans = QLineEdit(C.compress_vlans(sec.dhcp_vlans))
        self.vlans.setPlaceholderText("например 10,20-30; пусто — ни в одном")
        self.arp = QLineEdit(C.compress_vlans(sec.arp_vlans))
        self.arp.setPlaceholderText("пусто — выключено")
        form = QFormLayout(self)
        form.addRow(self.snooping)
        form.addRow("VLAN со snooping:", self.vlans)
        form.addRow("VLAN с ARP Inspection:", self.arp)
        form.addRow(_hint("Snooping отбрасывает ответы DHCP-серверов с недоверенных портов (защита от "
                          "чужих DHCP-серверов) и строит таблицу «MAC — IP — порт». ARP Inspection по этой "
                          "таблице отбрасывает поддельные ARP. Доверенные порты задаются в окне "
                          "«Защита портов»."))
        if "dhcp" not in sec.features:
            form.addRow(_hint("Будет включена функция feature dhcp."))
        form.addRow(_buttons(self, "Далее"))

    def _list(self, e: QLineEdit) -> list[int]:
        return C.parse_vlan_list(e.text()) if e.text().strip() else []

    @property
    def values(self) -> tuple[bool, list[int], list[int]]:
        return self.snooping.isChecked(), self._list(self.vlans), self._list(self.arp)

    def build(self):
        cmds = C.dhcp_settings(self.sec, *self.values)
        if not cmds:
            raise C.ValidationError("Ничего не изменено.")
        return cmds


class StaticMacDialog(ValidatingDialog):
    def __init__(self, ports: list[Port], vlans: list[Vlan], mac: str = "", vlan: str = "", port: str = "",
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("Статический MAC-адрес")
        self.mac = QLineEdit(mac)
        self.mac.setPlaceholderText("0050.56aa.bbcc, 00:50:56:aa:bb:cc …")
        self.vlan = QComboBox()
        self.vlan.setEditable(True)
        for v in vlans:
            self.vlan.addItem(f"{v.id} — {v.name}", v.id)
        self.vlan.setEditText(vlan)
        self.port = QComboBox()
        self.port.addItems([p.name for p in ports if p.editable and not p.channel and p.mode != "routed"])
        if port:
            self.port.setCurrentText(port)
        form = QFormLayout(self)
        form.addRow("MAC:", self.mac)
        form.addRow("VLAN:", self.vlan)
        form.addRow("Порт:", self.port)
        form.addRow(_hint("Адрес будет доступен только через этот порт: кадры к нему не рассылаются "
                          "по другим портам, а если устройство подключат в другой порт — оно не будет "
                          "работать, пока запись не удалят."))
        form.addRow(_buttons(self, "Далее"))

    @property
    def vlan_id(self) -> str:
        return self.vlan.currentText().split("—")[0].strip()

    def build(self):
        return C.static_mac_add(self.mac.text(), self.vlan_id, self.port.currentText())


__all__ = ["KEEP", "ProtectionDialog", "StpPriorityDialog", "StpGlobalsDialog", "DhcpDialog",
           "StaticMacDialog", "PortSec"]
