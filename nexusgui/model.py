"""Разбор JSON-вывода NX-OS в модели портов и VLAN."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .transport import CommandError, Transport

EDITABLE_PORT_RE = re.compile(r"^(Ethernet\d+/\d+(/\d+)?|port-channel\d+)$", re.IGNORECASE)


def rows(body: dict | None, table: str, row: str) -> list[dict]:
    """NX-OS отдаёт одну строку как dict, несколько — как list. Нормализуем."""
    if not body:
        return []
    t = body.get(table)
    if t is None:
        return []
    tables = t if isinstance(t, list) else [t]
    out: list[dict] = []
    for tb in tables:
        r = tb.get(row) if isinstance(tb, dict) else None
        if r is None:
            continue
        out.extend(r if isinstance(r, list) else [r])
    return out


def natural_key(name: str) -> str:
    """Ключ сортировки: Ethernet1/2 < Ethernet1/10."""
    return re.sub(r"\d+", lambda m: m.group(0).zfill(6), name.lower())


def _int(v) -> int | None:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class Port:
    name: str
    description: str = ""
    state: str = ""        # connected / notconnect / disabled / sfpAbsent / err-disabled ...
    vlan: str = ""         # колонка VLAN из show interface status: "10", "trunk", "routed"
    speed: str = ""
    duplex: str = ""
    type: str = ""
    mode: str = ""         # access / trunk / routed
    access_vlan: int | None = None
    native_vlan: int | None = None
    trunk_vlans: str = ""
    mtu: int | None = None
    channel: str = ""      # port-channel, в который входит порт (пусто — не входит)

    @property
    def is_l2(self) -> bool:
        return self.mode in ("access", "trunk")

    @property
    def editable(self) -> bool:
        return bool(EDITABLE_PORT_RE.match(self.name))

    @property
    def admin_up(self) -> bool:
        return self.state.lower() != "disabled"

    @property
    def vlan_summary(self) -> str:
        if self.mode == "access":
            return str(self.access_vlan or "")
        if self.mode == "trunk":
            return f"native {self.native_vlan or 1}; allowed {self.trunk_vlans or 'all'}"
        return self.vlan


@dataclass
class Vlan:
    id: int
    name: str = ""
    state: str = ""
    shutdown: bool = False
    ports: str = ""


@dataclass
class SwitchInfo:
    hostname: str = ""
    model: str = ""
    version: str = ""


@dataclass
class MacEntry:
    mac: str          # в формате Cisco: 0050.56aa.bbcc
    vlan: str         # "10" или "-" для служебных записей
    port: str         # полное имя: Ethernet1/1, port-channel1, sup-eth1(R)
    type: str         # dynamic / static
    age: str = ""

    @property
    def mac_hex(self) -> str:
        return re.sub(r"[^0-9a-f]", "", self.mac.lower())

    @property
    def mac_colon(self) -> str:
        h = self.mac_hex
        return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


@dataclass
class LldpNeighbor:
    local_port: str
    system_name: str = ""
    port_id: str = ""
    port_desc: str = ""
    mgmt_addr: str = ""
    capabilities: str = ""
    chassis_id: str = ""
    system_desc: str = ""

    @property
    def short(self) -> str:
        name = self.system_name or self.chassis_id
        return f"{name} / {self.port_id}" if self.port_id else name


@dataclass
class Snapshot:
    ports: list[Port] = field(default_factory=list)
    vlans: list[Vlan] = field(default_factory=list)
    lldp: list[LldpNeighbor] = field(default_factory=list)
    lldp_error: str = ""  # например, если на коммутаторе выключен feature lldp
    jumbo_mtu: int = 9216  # system jumbomtu: единственный jumbo-MTU, допустимый на L2-портах
    jumbo_mtu_known: bool = False
    stats: dict[str, "PortStats"] = field(default_factory=dict)
    port_channels: list["PortChannel"] = field(default_factory=list)
    lacp_enabled: bool | None = None  # None — не удалось определить

    def neighbors_by_port(self) -> dict[str, list[LldpNeighbor]]:
        out: dict[str, list[LldpNeighbor]] = {}
        for n in self.lldp:
            out.setdefault(n.local_port, []).append(n)
        return out


_IF_PREFIXES = [
    ("ethernet", "Ethernet"), ("eth", "Ethernet"), ("et", "Ethernet"),
    ("port-channel", "port-channel"), ("po", "port-channel"),
    ("mgmt", "mgmt"), ("vlan", "Vlan"),
]


def normalize_ifname(name: str) -> str:
    """Eth1/49 → Ethernet1/49, Po10 → port-channel10. Остальное — как есть."""
    name = str(name or "").strip()
    m = re.fullmatch(r"([A-Za-z\-]+)\s*(\d.*)", name)
    if not m:
        return name
    prefix = m.group(1).lower()
    for short, full in _IF_PREFIXES:
        if prefix == short:
            return full + m.group(2)
    return name


def parse_mtu(body: dict) -> dict[str, int]:
    """MTU интерфейсов из `show interface`."""
    out = {}
    for r in rows(body, "TABLE_interface", "ROW_interface"):
        name = str(r.get("interface", "")).strip()
        mtu = _int(r.get("eth_mtu", r.get("svi_mtu")))
        if name and mtu:
            out[name] = mtu
    return out


def parse_port_channels(body: dict) -> dict[str, str]:
    """Участник → port-channel из `show port-channel summary`."""
    out = {}
    for ch in rows(body, "TABLE_channel", "ROW_channel"):
        pc = normalize_ifname(str(ch.get("port-channel") or f"port-channel{ch.get('group', '')}"))
        for m in rows(ch, "TABLE_member", "ROW_member"):
            port = normalize_ifname(str(m.get("port", "")))
            if port:
                out[port] = pc
    return out


def parse_jumbomtu(text: str) -> int | None:
    m = re.search(r"^\s*system jumbomtu (\d+)", text or "", re.MULTILINE)
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------- счётчики


def _first(r: dict, *keys):
    for k in keys:
        if k in r and r[k] not in (None, ""):
            return r[k]
    return None


@dataclass
class PortStats:
    name: str
    in_bps: int = 0
    out_bps: int = 0
    bw_kbit: int = 0
    crc: int = 0
    in_errors: int = 0
    out_errors: int = 0
    in_discards: int = 0
    out_discards: int = 0
    last_flap: str = ""
    cleared: str = ""

    def _pct(self, bps: int) -> float | None:
        return bps / (self.bw_kbit * 10) if self.bw_kbit else None  # bps / (kbit*1000) * 100

    @property
    def in_pct(self) -> float | None:
        return self._pct(self.in_bps)

    @property
    def out_pct(self) -> float | None:
        return self._pct(self.out_bps)

    @property
    def error_total(self) -> int:
        return self.crc + self.in_errors + self.out_errors

    @property
    def discard_total(self) -> int:
        return self.in_discards + self.out_discards


def parse_stats(body: dict) -> dict[str, PortStats]:
    """Скорости и счётчики ошибок из `show interface`."""
    out = {}
    for r in rows(body, "TABLE_interface", "ROW_interface"):
        name = str(r.get("interface", "")).strip()
        if not name or "eth_mtu" not in r and "eth_bw" not in r:
            continue
        n = lambda *keys: _int(_first(r, *keys)) or 0  # noqa: E731
        out[name] = PortStats(
            name=name,
            in_bps=n("eth_inrate1_bits", "eth_inrate_bits"),
            out_bps=n("eth_outrate1_bits", "eth_outrate_bits"),
            bw_kbit=n("eth_bw"),
            crc=n("eth_crc"),
            in_errors=n("eth_inerr"),
            out_errors=n("eth_outerr"),
            in_discards=n("eth_indiscard"),
            out_discards=n("eth_outdiscard"),
            last_flap=str(_first(r, "eth_link_flapped") or ""),
            cleared=str(_first(r, "eth_clear_counters") or ""),
        )
    return out


# --------------------------------------------------------------------------- трансиверы

DOM_METRICS = [
    # (поле значения, префикс порогов, подпись)
    ("temperature", "temp", "Температура"),
    ("voltage", "volt", "Напряжение"),
    ("current", "current", "Ток"),
    ("tx_pwr", "tx_pwr", "Tx"),
    ("rx_pwr", "rx_pwr", "Rx"),
]
LEVEL_OK, LEVEL_WARN, LEVEL_ALARM = 0, 1, 2


def _float(v) -> float | None:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class DomLane:
    number: int = 1
    values: dict[str, float | None] = field(default_factory=dict)  # temperature, voltage, ...
    issues: list[tuple[int, str]] = field(default_factory=list)    # (уровень, текст)

    @property
    def level(self) -> int:
        return max((lvl for lvl, _ in self.issues), default=LEVEL_OK)


@dataclass
class Transceiver:
    port: str
    present: bool = False
    type: str = ""
    vendor: str = ""
    part: str = ""
    serial: str = ""
    lanes: list[DomLane] = field(default_factory=list)

    @property
    def level(self) -> int:
        return max((lane.level for lane in self.lanes), default=LEVEL_OK)

    @property
    def has_dom(self) -> bool:
        return any(v is not None for lane in self.lanes for v in lane.values.values())

    def worst(self, metric: str, low: bool = True) -> float | None:
        vals = [lane.values.get(metric) for lane in self.lanes if lane.values.get(metric) is not None]
        if not vals:
            return None
        return min(vals) if low else max(vals)

    def level_for(self, port_up: bool) -> int:
        """На порту без линка низкий Rx — ожидаемое «нет сигнала», а не неисправность модуля."""
        if port_up:
            return self.level
        return max((lvl for lane in self.lanes for lvl, text in lane.issues if not text.startswith("Rx")),
                   default=LEVEL_OK)

    @property
    def no_light(self) -> bool:
        return any(text.startswith("Rx") and "ниже" in text for lane in self.lanes for _, text in lane.issues)

    @property
    def issues(self) -> list[str]:
        out = []
        for lane in self.lanes:
            prefix = f"lane {lane.number}: " if len(self.lanes) > 1 else ""
            out.extend(prefix + text for _, text in lane.issues)
        return out


def _dom_level(r: dict, value: float, prefix: str) -> tuple[int, str]:
    """Уровень по флагу NX-OS (++/--/+/-) или, если флага нет, по порогам."""
    flag = str(r.get(f"{prefix}_flag", "") or "").strip()
    if flag in ("++", "--"):
        return LEVEL_ALARM, "выше аварийного порога" if flag == "++" else "ниже аварийного порога"
    if flag in ("+", "-"):
        return LEVEL_WARN, "выше порога предупреждения" if flag == "+" else "ниже порога предупреждения"
    ah, al = _float(r.get(f"{prefix}_alrm_hi")), _float(r.get(f"{prefix}_alrm_lo"))
    wh, wl = _float(r.get(f"{prefix}_warn_hi")), _float(r.get(f"{prefix}_warn_lo"))
    if ah is not None and value >= ah:
        return LEVEL_ALARM, "выше аварийного порога"
    if al is not None and value <= al:
        return LEVEL_ALARM, "ниже аварийного порога"
    if wh is not None and value >= wh:
        return LEVEL_WARN, "выше порога предупреждения"
    if wl is not None and value <= wl:
        return LEVEL_WARN, "ниже порога предупреждения"
    return LEVEL_OK, ""


def parse_transceivers(body: dict) -> list[Transceiver]:
    out = []
    for r in rows(body, "TABLE_interface", "ROW_interface"):
        port = normalize_ifname(str(r.get("interface", "")))
        if not port:
            continue
        present = str(r.get("sfp", "")).lower() == "present"
        t = Transceiver(
            port=port, present=present,
            type=str(r.get("type", "") or ""), vendor=str(r.get("name", "") or "").strip(),
            part=str(r.get("partnum", "") or "").strip(), serial=str(r.get("serialnum", "") or "").strip(),
        )
        lane_rows = rows(r, "TABLE_lane", "ROW_lane") or ([r] if "rx_pwr" in r else [])
        for i, lr in enumerate(lane_rows, 1):
            lane = DomLane(number=_int(lr.get("lane_number")) or i)
            for key, prefix, label in DOM_METRICS:
                v = _float(lr.get(key))
                lane.values[key] = v
                if v is None:
                    continue
                lvl, text = _dom_level(lr, v, prefix)
                if lvl:
                    lane.issues.append((lvl, f"{label} {v:g} — {text}"))
            t.lanes.append(lane)
        out.append(t)
    return sorted(out, key=lambda t: natural_key(t.port))


# --------------------------------------------------------------------------- port-channel


@dataclass
class PortChannel:
    name: str
    group: int
    status: str = ""     # U — up, D — down (флаги NX-OS, например "SU")
    layer: str = ""      # S — switched, R — routed
    protocol: str = ""   # LACP / NONE
    members: list[tuple[str, str]] = field(default_factory=list)  # (порт, флаг P/D/s/I/H)

    @property
    def is_up(self) -> bool:
        return "U" in self.status

    @property
    def is_lacp(self) -> bool:
        return self.protocol.upper() == "LACP"


MEMBER_FLAGS = {
    "P": "в бандле", "D": "down", "s": "suspended", "I": "individual",
    "H": "hot-standby", "r": "module-removed", "U": "up",
}


def parse_port_channel_list(body: dict) -> list[PortChannel]:
    out = []
    for ch in rows(body, "TABLE_channel", "ROW_channel"):
        group = _int(ch.get("group"))
        name = normalize_ifname(str(ch.get("port-channel") or f"port-channel{group}"))
        if group is None:
            group = _int(re.sub(r"\D", "", name)) or 0
        pc = PortChannel(
            name=name, group=group, status=str(ch.get("status", "") or ""),
            layer=str(ch.get("layer", "") or ""), protocol=str(ch.get("prtcl", "") or ""),
        )
        for m in rows(ch, "TABLE_member", "ROW_member"):
            port = normalize_ifname(str(m.get("port", "")))
            if port:
                pc.members.append((port, str(m.get("port-status", "") or "")))
        out.append(pc)
    return sorted(out, key=lambda c: c.group)


def parse_feature(body: dict, feature: str) -> bool | None:
    """Ищет строку фичи в `show feature`, не завися от точных имён полей."""
    for tname, tval in (body or {}).items():
        if not tname.startswith("TABLE"):
            continue
        row_key = "ROW" + tname[len("TABLE"):]
        for r in rows(body, tname, row_key):
            vals = [str(v).strip().lower() for v in r.values()]
            if feature.lower() in vals:
                if "enabled" in vals:
                    return True
                if "disabled" in vals:
                    return False
    return None


def parse_mac_table(body: dict) -> list[MacEntry]:
    out = []
    for r in rows(body, "TABLE_mac_address", "ROW_mac_address"):
        def g(key):
            v = r.get(f"disp_{key}", r.get(key, ""))
            return str(v if v is not None else "").strip()

        mac = g("mac_addr")
        if not mac:
            continue
        static = g("is_static").lower() in ("enabled", "true", "yes")
        out.append(MacEntry(
            mac=mac.lower(),
            vlan=g("vlan") or "-",
            port=normalize_ifname(g("port")),
            type="static" if static else "dynamic",
            age=g("age"),
        ))
    return sorted(out, key=lambda e: (natural_key(e.port), e.vlan.zfill(5), e.mac))


def parse_lldp(body: dict) -> list[LldpNeighbor]:
    out = []
    for r in rows(body, "TABLE_nbor_detail", "ROW_nbor_detail"):
        def g(key):
            v = r.get(key, "")
            return str(v if v is not None else "").strip()

        mgmt = g("mgmt_addr")
        if mgmt.lower() in ("not advertised", "null"):
            mgmt = ""
        out.append(LldpNeighbor(
            local_port=normalize_ifname(g("l_port_id")),
            system_name=g("sys_name"),
            port_id=g("port_id"),
            port_desc=g("port_desc"),
            mgmt_addr=mgmt,
            capabilities=g("enabled_capability") or g("system_capability"),
            chassis_id=g("chassis_id"),
            system_desc=" ".join(g("sys_desc").split()),
        ))
    return sorted(out, key=lambda n: natural_key(n.local_port))


def parse_ports(status_body: dict, switchport_body: dict) -> list[Port]:
    ports: dict[str, Port] = {}
    for r in rows(status_body, "TABLE_interface", "ROW_interface"):
        name = str(r.get("interface", "")).strip()
        if not name:
            continue
        ports[name] = Port(
            name=name,
            description=str(r.get("name", "") or "").strip(),
            state=str(r.get("state", "") or ""),
            vlan=str(r.get("vlan", "") or ""),
            speed=str(r.get("speed", "") or ""),
            duplex=str(r.get("duplex", "") or ""),
            type=str(r.get("type", "") or ""),
        )
    for r in rows(switchport_body, "TABLE_interface", "ROW_interface"):
        name = str(r.get("interface", "")).strip()
        p = ports.get(name)
        if p is None:
            continue
        if str(r.get("switchport", "Enabled")).lower().startswith("dis"):
            p.mode = "routed"
            continue
        mode = str(r.get("oper_mode", "") or r.get("mode", "")).lower()
        p.mode = "trunk" if "trunk" in mode else "access" if "access" in mode else mode
        p.access_vlan = _int(r.get("access_vlan"))
        p.native_vlan = _int(r.get("native_vlan"))
        p.trunk_vlans = str(r.get("trunk_vlans", "") or "")
    for p in ports.values():
        if not p.mode and p.vlan.lower() == "routed":
            p.mode = "routed"
    return sorted(ports.values(), key=lambda p: natural_key(p.name))


def parse_vlans(body: dict) -> list[Vlan]:
    out = []
    for r in rows(body, "TABLE_vlanbriefxbrief", "ROW_vlanbriefxbrief"):
        vid = _int(r.get("vlanshowbr-vlanid") or r.get("vlanshowbr-vlanid-utf"))
        if vid is None:
            continue
        ports = r.get("vlanshowplist-ifidx", "") or ""
        if isinstance(ports, list):
            ports = ",".join(str(x) for x in ports)
        out.append(
            Vlan(
                id=vid,
                name=str(r.get("vlanshowbr-vlanname", "") or ""),
                state=str(r.get("vlanshowbr-vlanstate", "") or ""),
                shutdown=str(r.get("vlanshowbr-shutstate", "")).lower() == "shutdown",
                ports=str(ports).replace(",", ", "),
            )
        )
    return sorted(out, key=lambda v: v.id)


def parse_version(body: dict) -> SwitchInfo:
    return SwitchInfo(
        hostname=str(body.get("host_name", "") or ""),
        model=str(body.get("chassis_id", "") or ""),
        version=str(body.get("nxos_ver_str") or body.get("kickstart_ver_str") or body.get("sys_ver_str") or ""),
    )


class NexusClient:
    """Высокоуровневые операции поверх транспорта."""

    def __init__(self, transport: Transport):
        self.transport = transport

    def info(self) -> SwitchInfo:
        return parse_version(self.transport.show(["show version"])[0])

    def snapshot(self) -> Snapshot:
        status, switchport, vlans, iface = self.transport.show(
            ["show interface status", "show interface switchport", "show vlan brief", "show interface"]
        )
        snap = Snapshot(ports=parse_ports(status, switchport), vlans=parse_vlans(vlans))
        mtus = parse_mtu(iface)
        for p in snap.ports:
            p.mtu = mtus.get(p.name)
        snap.stats = parse_stats(iface)
        # Port-channel, фичи и jumbomtu — необязательные данные, ошибки не мешают остальному.
        try:
            pc_body = self.transport.show(["show port-channel summary"])[0]
            channels = parse_port_channels(pc_body)
            snap.port_channels = parse_port_channel_list(pc_body)
            for p in snap.ports:
                p.channel = channels.get(p.name, "")
        except CommandError:
            pass
        try:
            snap.lacp_enabled = parse_feature(self.transport.show(["show feature"])[0], "lacp")
        except CommandError:
            pass
        try:
            jumbo = parse_jumbomtu(self.transport.show_text("show running-config all | include jumbomtu"))
            if jumbo:
                snap.jumbo_mtu, snap.jumbo_mtu_known = jumbo, True
        except CommandError:
            pass
        # LLDP отдельным запросом: если feature lldp выключен, порты и VLAN всё равно покажем.
        try:
            snap.lldp = self.lldp_neighbors()
        except CommandError as e:
            snap.lldp_error = (
                "LLDP недоступен — вероятно, выключен. Включить: conf t → feature lldp. "
                f"({e.message.splitlines()[0] if e.message else ''})"
            )
        return snap

    def mac_table(self) -> list[MacEntry]:
        return parse_mac_table(self.transport.show(["show mac address-table"])[0])

    def lldp_neighbors(self) -> list[LldpNeighbor]:
        return parse_lldp(self.transport.show(["show lldp neighbors detail"])[0])

    def transceivers(self) -> list[Transceiver]:
        return parse_transceivers(self.transport.show(["show interface transceiver details"])[0])

    def running_config(self) -> str:
        return self.transport.show_text("show running-config")

    def startup_config(self) -> str:
        return self.transport.show_text("show startup-config")

    def run(self, commands: list[str]) -> None:
        """Команды exec-режима (не конфигурация), например clear counters."""
        self.transport.run(commands)

    def apply(self, commands: list[str]) -> None:
        self.transport.configure(commands)

    def save(self) -> str:
        return self.transport.save_config()

    def close(self) -> None:
        self.transport.close()
