"""Разбор JSON-вывода NX-OS в модели портов и VLAN."""

from __future__ import annotations

import ipaddress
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
    l3: list["L3Interface"] = field(default_factory=list)
    l3_error: str = ""
    vrfs: list[str] = field(default_factory=list)
    svi_enabled: bool | None = None  # feature interface-vlan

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


# --------------------------------------------------------------------------- L3-интерфейсы


L3_KINDS = {"svi": "SVI (VLAN)", "loopback": "Loopback", "mgmt": "Management",
            "routed": "Routed-порт", "other": "Другой"}
_L3_ORDER = ["mgmt", "loopback", "svi", "routed", "other"]


def l3_kind(name: str) -> str:
    n = name.lower()
    if n.startswith("vlan"):
        return "svi"
    if n.startswith("loopback"):
        return "loopback"
    if n.startswith("mgmt"):
        return "mgmt"
    if n.startswith(("ethernet", "port-channel")):
        return "routed"
    return "other"


@dataclass
class IpAddress:
    address: str
    masklen: int
    secondary: bool = False

    @property
    def cidr(self) -> str:
        return f"{self.address}/{self.masklen}"


@dataclass
class L3Interface:
    name: str
    vrf: str = "default"
    addresses: list[IpAddress] = field(default_factory=list)
    admin_up: bool = True
    oper: str = ""          # up / down / причина
    description: str = ""
    mtu: int | None = None

    @property
    def kind(self) -> str:
        return l3_kind(self.name)

    @property
    def is_up(self) -> bool:
        return self.oper.lower() == "up"

    @property
    def editable(self) -> bool:
        # mgmt0 только просмотр: через него обычно идёт само подключение.
        return self.kind in ("svi", "loopback", "routed")

    @property
    def deletable(self) -> bool:
        return self.kind in ("svi", "loopback")

    @property
    def primary(self) -> IpAddress | None:
        return next((a for a in self.addresses if not a.secondary), None)

    @property
    def secondaries(self) -> list[IpAddress]:
        return [a for a in self.addresses if a.secondary]

    @property
    def addr_summary(self) -> str:
        return ", ".join(a.cidr for a in self.addresses)


def _addr(r: dict, secondary: bool) -> IpAddress | None:
    """Адрес из строки NX-OS: prefix/masklen, у вторичных — prefix1/masklen1 и т.п."""
    ip = next((str(v) for k, v in r.items() if k.startswith("prefix") and v), "")
    ln = next((_int(v) for k, v in r.items() if k.startswith("masklen") and _int(v) is not None), None)
    if not ip or ln is None or ip in ("0.0.0.0", "--"):
        return None
    return IpAddress(ip, ln, secondary)


def parse_ip_interfaces(body: dict) -> dict[str, L3Interface]:
    """`show ip interface vrf all`. VRF бывает в самой строке (vrf-name-out) или в
    параллельной таблице TABLE_vrf — поддерживаем оба варианта."""
    intfs = rows(body, "TABLE_intf", "ROW_intf")
    vrf_rows = rows(body, "TABLE_vrf", "ROW_vrf")
    out: dict[str, L3Interface] = {}
    for i, r in enumerate(intfs):
        name = normalize_ifname(str(r.get("intf-name", "") or ""))
        if not name:
            continue
        vrf = str(r.get("vrf-name-out") or "")
        if not vrf and vrf_rows:
            src = vrf_rows[i] if len(vrf_rows) == len(intfs) else vrf_rows[0] if len(vrf_rows) == 1 else {}
            vrf = str(src.get("vrf-name-out", "") or "")
        if not vrf:
            vrf = "management" if name.startswith("mgmt") else "default"
        it = L3Interface(name=name, vrf=vrf)
        a = _addr(r, False)
        if a:
            it.addresses.append(a)
        for sr in rows(r, "TABLE_secondary_address", "ROW_secondary_address"):
            a = _addr(sr, True)
            if a:
                it.addresses.append(a)
        it.admin_up = str(r.get("admin-state", "") or "").lower() != "down"
        proto = str(r.get("proto-state", "") or "").lower()
        link = str(r.get("link-state", "") or "").lower()
        it.oper = "up" if proto == "up" else (link if link and link != "up" else proto or "down")
        it.mtu = _int(r.get("mtu"))
        out[name] = it
    return out


_L3_NAME_RE = re.compile(r"^(vlan\d+|loopback\d+|mgmt\d+)$", re.IGNORECASE)


def parse_l3(ip_body: dict, iface_body: dict, ports: list[Port]) -> list[L3Interface]:
    """L3-интерфейсы: всё из show ip interface, плюс SVI/loopback/mgmt без адресов
    из show interface и routed-порты из списка портов."""
    found = parse_ip_interfaces(ip_body)
    for r in rows(iface_body, "TABLE_interface", "ROW_interface"):
        name = normalize_ifname(str(r.get("interface", "")).strip())
        if not name or not (_L3_NAME_RE.match(name) or name in found):
            continue
        it = found.get(name)
        if it is None:
            it = found[name] = L3Interface(name=name, vrf="management" if name.startswith("mgmt") else "default")
            admin = str(_first(r, "svi_admin_state", "admin_state") or "").lower()
            it.admin_up = admin not in ("down", "admin-down", "disabled")
            state = str(_first(r, "svi_line_proto", "state") or "").lower()
            it.oper = "up" if state == "up" else state or "down"
        it.description = str(_first(r, "svi_desc", "desc", "eth_desc") or "").strip()
        it.mtu = it.mtu or _int(_first(r, "svi_mtu", "eth_mtu", "loop_mtu"))
    for p in ports:
        if p.mode == "routed" and EDITABLE_PORT_RE.match(p.name) and p.name not in found:
            found[p.name] = L3Interface(name=p.name)
        it = found.get(p.name)
        if it is not None:
            it.description = it.description or (p.description if p.description != "--" else "")
            it.mtu = it.mtu or p.mtu
            if p.editable:
                it.admin_up = p.admin_up
            if not it.oper:
                it.oper = "up" if p.state == "connected" else p.state or "down"
    return sorted(found.values(), key=lambda x: (_L3_ORDER.index(x.kind), natural_key(x.name)))


def vrf_sort_key(name: str):
    return (name != "default", name != "management", name)


def parse_vrfs(body: dict) -> list[str]:
    names = {str(r.get("vrf_name", "") or "") for r in rows(body, "TABLE_vrf", "ROW_vrf")}
    names.discard("")
    return sorted(names, key=vrf_sort_key)


# --------------------------------------------------------------------------- маршрутизация

# Флаги строки, как в сетевых утилитах: A — активный (лучший), C — connected,
# S — static, D — динамический протокол, L — local (адрес самого интерфейса).
ROUTE_FLAG_HELP = ("A — активный (используется для пересылки)\nC — connected (подсеть интерфейса)\n"
                   "S — статический\nD — динамический (OSPF, BGP, EIGRP…)\nL — local (адрес самого коммутатора)")


@dataclass
class RouteEntry:
    vrf: str
    prefix: str
    nexthop: str = ""
    iface: str = ""
    pref: int | None = None      # административная дистанция
    metric: int | None = None
    protocol: str = ""          # static, direct, local, ospf-1, bgp-65000, hsrp …
    uptime: str = ""
    best: bool = True
    inactive: bool = False      # статика из конфигурации, которой нет в таблице
    name: str = ""              # имя статического маршрута из конфигурации

    @property
    def proto_base(self) -> str:
        return self.protocol.split("-")[0].lower()

    @property
    def is_static(self) -> bool:
        return self.proto_base == "static"

    @property
    def flags(self) -> str:
        base = self.proto_base
        kind = {"static": "S", "direct": "C", "local": "L", "hsrp": "C", "vrrp": "C"}.get(base, "D")
        return ("A" if self.best and not self.inactive else "") + kind

    @property
    def network(self) -> ipaddress.IPv4Network | None:
        try:
            return ipaddress.IPv4Network(self.prefix, strict=False)
        except ValueError:
            return None


@dataclass
class StaticRoute:
    """Строка `ip route …` из running-config (как есть — для точного удаления)."""
    vrf: str
    prefix: str
    nexthop: str = ""
    iface: str = ""
    pref: int | None = None
    name: str = ""
    tag: str = ""
    line: str = ""              # текст после "ip route "

    @property
    def target(self) -> str:
        return " ".join(x for x in (self.iface, self.nexthop) if x)


def format_uptime(text: str) -> str:
    """ISO 8601 (P1DT2H3M4S) → «1d 02:03:04»; остальное — как есть."""
    m = re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", str(text or ""))
    if not m or not any(m.groups()):
        return str(text or "")
    w, d, h, mi, sec = (int(x or 0) for x in m.groups())
    days = w * 7 + d
    return (f"{days}d " if days else "") + f"{h:02d}:{mi:02d}:{sec:02d}"


def parse_routes(body: dict) -> list[RouteEntry]:
    """`show ip route vrf all`: TABLE_vrf → TABLE_addrf → TABLE_prefix → TABLE_path."""
    out = []
    for v in rows(body, "TABLE_vrf", "ROW_vrf"):
        vrf = str(v.get("vrf-name-out", "") or "default")
        for af in rows(v, "TABLE_addrf", "ROW_addrf"):
            if str(af.get("addrf", "ipv4")).lower() not in ("ipv4", ""):
                continue
            for pr in rows(af, "TABLE_prefix", "ROW_prefix"):
                prefix = str(pr.get("ipprefix", "") or "")
                if not prefix:
                    continue
                for path in rows(pr, "TABLE_path", "ROW_path") or [{}]:
                    best = str(path.get("ubest", "true")).lower() == "true"
                    nh = str(path.get("ipnexthop", "") or "")
                    out.append(RouteEntry(
                        vrf=vrf, prefix=prefix,
                        nexthop="" if nh in ("0.0.0.0", "--") else nh,
                        iface=normalize_ifname(str(path.get("ifname", "") or "")),
                        pref=_int(path.get("pref")), metric=_int(path.get("metric")),
                        protocol=str(path.get("clientname", "") or ""),
                        uptime=format_uptime(path.get("uptime", "")), best=best,
                    ))
    return sorted(out, key=route_sort_key)


def route_sort_key(r) -> tuple:
    net = ipaddress.IPv4Network(r.prefix, strict=False) if _is_net(r.prefix) else None
    return (vrf_sort_key(r.vrf), int(net.network_address) if net else 0, net.prefixlen if net else 0, r.nexthop)


def _is_net(text: str) -> bool:
    try:
        ipaddress.IPv4Network(text, strict=False)
        return True
    except ValueError:
        return False


def _is_ip(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        return False


def parse_static_line(vrf: str, rest: str) -> StaticRoute | None:
    """rest — всё после "ip route ": prefix [iface] [nexthop] [name X] [tag N] [pref]."""
    tokens = rest.split()
    if not tokens:
        return None
    prefix = tokens[0]
    if len(tokens) > 1 and _is_ip(tokens[1]) and "/" not in prefix:
        prefix, tokens = f"{prefix}/{ipaddress.IPv4Network(f'0.0.0.0/{tokens[1]}').prefixlen}", tokens[1:]
    r = StaticRoute(vrf=vrf, prefix=prefix, line=rest.strip())
    i = 1
    if i < len(tokens) and not _is_ip(tokens[i]) and tokens[i] not in ("name", "tag", "track"):
        r.iface = normalize_ifname(tokens[i])
        i += 1
    if i < len(tokens) and _is_ip(tokens[i].split("/")[0]):
        r.nexthop = tokens[i]
        i += 1
    while i < len(tokens):
        t = tokens[i]
        if t in ("name", "tag", "track", "vrf") and i + 1 < len(tokens):
            if t == "name":
                r.name = tokens[i + 1]
            elif t == "tag":
                r.tag = tokens[i + 1]
            i += 2
            continue
        if t.isdigit():
            r.pref = int(t)
        i += 1
    return r


def parse_static_routes(config: str) -> list[StaticRoute]:
    """Статические маршруты из running-config: глобальные и внутри `vrf context X`."""
    out = []
    vrf = "default"
    for line in (config or "").splitlines():
        if not line.strip() or line.startswith("!"):
            continue
        if not line.startswith(" "):
            m = re.match(r"vrf context (\S+)", line)
            vrf = m.group(1) if m else "default"
            if line.startswith("ip route "):
                r = parse_static_line("default", line[len("ip route "):])
                if r:
                    out.append(r)
            continue
        m = re.match(r"\s+ip route (.+)", line)
        if m and vrf != "default":
            r = parse_static_line(vrf, m.group(1))
            if r:
                out.append(r)
    return sorted(out, key=route_sort_key)


@dataclass
class Routing:
    routes: list[RouteEntry] = field(default_factory=list)
    statics: list[StaticRoute] = field(default_factory=list)

    def static_for(self, r: RouteEntry) -> StaticRoute | None:
        """Строка конфигурации, которой соответствует статический маршрут в таблице."""
        if not r.is_static:
            return None
        cands = [s for s in self.statics if s.vrf == r.vrf and _same_net(s.prefix, r.prefix)]
        exact = [s for s in cands if (s.nexthop.split("/")[0] == r.nexthop if s.nexthop else
                                      s.iface == r.iface)]
        return (exact or cands or [None])[0]

    def inactive_statics(self) -> list[StaticRoute]:
        """Статика из конфигурации, которой нет в таблице (next-hop недостижим)."""
        active = {(r.vrf, str(r.network), r.nexthop) for r in self.routes if r.is_static}
        out = []
        for s in self.statics:
            net = ipaddress.IPv4Network(s.prefix, strict=False) if _is_net(s.prefix) else None
            if (s.vrf, str(net), s.nexthop.split("/")[0]) not in active:
                out.append(s)
        return out

    def rows(self) -> list[RouteEntry]:
        """Таблица маршрутов плюс неактивная статика — для окна «Маршруты»."""
        out = []
        for r in self.routes:
            st = self.static_for(r)
            out.append(r if st is None else RouteEntry(**{**r.__dict__, "name": st.name}))
        for s in self.inactive_statics():
            out.append(RouteEntry(vrf=s.vrf, prefix=str(ipaddress.IPv4Network(s.prefix, strict=False)),
                                  nexthop=s.nexthop, iface=s.iface, pref=s.pref or 1, protocol="static",
                                  best=False, inactive=True, name=s.name))
        return sorted(out, key=route_sort_key)

    def static_of(self, r: RouteEntry) -> StaticRoute | None:
        """Строка конфигурации для строки окна (активной или неактивной)."""
        if r.inactive:
            return next((s for s in self.inactive_statics() if s.vrf == r.vrf and _same_net(s.prefix, r.prefix)
                         and s.nexthop == r.nexthop and s.iface == r.iface), None)
        return self.static_for(r)

    def lookup(self, ip: str, vrf: str, allow_default: bool = True) -> list[RouteEntry]:
        """Longest prefix match: маршруты, по которым уйдёт пакет на ip."""
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return []
        hits = [r for r in self.routes if r.vrf == vrf and r.best and r.network and addr in r.network
                and (allow_default or r.network.prefixlen > 0)]
        if not hits:
            return []
        longest = max(r.network.prefixlen for r in hits)
        return [r for r in hits if r.network.prefixlen == longest]


def _same_net(a: str, b: str) -> bool:
    try:
        return ipaddress.IPv4Network(a, strict=False) == ipaddress.IPv4Network(b, strict=False)
    except ValueError:
        return a == b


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
            features = self.transport.show(["show feature"])[0]
            snap.lacp_enabled = parse_feature(features, "lacp")
            snap.svi_enabled = parse_feature(features, "interface-vlan")
        except CommandError:
            pass
        # IP-адреса собственных интерфейсов (SVI, loopback, mgmt0, routed-порты).
        try:
            ip_body = self.transport.show(["show ip interface vrf all"])[0]
        except CommandError as e:
            ip_body = {}
            snap.l3_error = f"show ip interface: {e.message.splitlines()[0] if e.message else e}"
        snap.l3 = parse_l3(ip_body, iface, snap.ports)
        try:
            snap.vrfs = parse_vrfs(self.transport.show(["show vrf"])[0])
        except CommandError:
            pass
        snap.vrfs = sorted(set(snap.vrfs) | {i.vrf for i in snap.l3} | {"default"}, key=vrf_sort_key)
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

    def routing(self) -> Routing:
        routes = parse_routes(self.transport.show(["show ip route vrf all"])[0])
        statics = parse_static_routes(self.running_config())
        return Routing(routes, statics)

    def security(self):
        """Настройки L2-безопасности (running-config), корни STP и DHCP binding."""
        from .security import SecurityInfo, parse_dhcp_bindings, parse_security_config, parse_stp_root

        info = SecurityInfo(parse_security_config(self.running_config()))
        try:
            info.stp = parse_stp_root(self.transport.show_text("show spanning-tree root"))
        except CommandError as e:
            info.stp_error = e.message.splitlines()[0] if e.message else str(e)
        if "dhcp" in info.config.features:
            try:
                info.bindings = parse_dhcp_bindings(self.transport.show_text("show ip dhcp snooping binding"))
            except CommandError as e:
                info.bindings_error = e.message.splitlines()[0] if e.message else str(e)
        return info

    # ------------------------------------------------------------------ где адрес

    def arp_table(self):
        from .locate import parse_arp

        return parse_arp(self.transport.show(["show ip arp vrf all"])[0])

    def mac_move_log(self):
        """Перескоки MAC из журнала (%L2FM-…-L2FM_MAC_MOVE)."""
        from .locate import parse_mac_moves

        return parse_mac_moves(self.transport.show_text("show logging logfile | include MAC_MOVE"))

    # ------------------------------------------------------------------ checkpoint / откат

    def feature_enabled(self, name: str) -> bool | None:
        return parse_feature(self.transport.show(["show feature"])[0], name)

    def checkpoints(self):
        from .rollback import parse_checkpoints

        return parse_checkpoints(self.transport.show_text("show checkpoint summary"))

    def checkpoint_create(self, name: str, description: str = "") -> None:
        from .rollback import create_cmd

        self.transport.show_text(create_cmd(name, description))

    def checkpoint_delete(self, name: str) -> None:
        from .rollback import delete_cmd

        self.transport.show_text(delete_cmd(name))

    def checkpoint_diff(self, name: str) -> str:
        from .rollback import diff_cmd

        return self.transport.show_text(diff_cmd(name))

    def rollback_to(self, name: str) -> str:
        from .rollback import rollback_cmd, rollback_failed

        cmd = rollback_cmd(name)
        out = self.transport.show_text(cmd)
        err = rollback_failed(out)
        if err:
            raise CommandError(cmd, out.strip() or err)
        return out

    def arm_rollback(self, minutes: int, title: str = ""):
        """Checkpoint + задача отката через `minutes` минут. Ничего не меняет, если не получилось."""
        from datetime import datetime

        from .commands import strip_indent
        from .rollback import (
            PendingRollback, RollbackError, cancel_cmds, checkpoint_name, parse_clock, schedule_cmds,
            schedule_time,
        )

        try:
            clock = parse_clock(self.transport.show_text("show clock"))
        except CommandError as e:
            raise RollbackError(f"не удалось прочитать часы коммутатора: {e.message}") from e
        if clock is None:
            raise RollbackError("не удалось разобрать вывод show clock.")
        try:
            sched = bool(self.feature_enabled("scheduler"))
        except CommandError:
            sched = False
        try:
            existing = {c.name for c in self.checkpoints()}
        except CommandError:
            existing = set()
        base = cp = checkpoint_name(datetime.now())
        n = 1
        while cp in existing:
            n += 1
            cp = f"{base}-{n}"
        try:
            self.checkpoint_create(cp, "nexusgui auto-rollback point")
        except CommandError as e:
            raise RollbackError(f"не удалось создать checkpoint: {e.message}") from e
        at = schedule_time(clock, minutes)
        try:
            self.apply(strip_indent(schedule_cmds(cp, at, sched)))
        except CommandError as e:
            for cleanup in (lambda: self.apply(cancel_cmds(sched)), lambda: self.checkpoint_delete(cp)):
                try:
                    cleanup()
                except Exception:  # noqa: BLE001 - уборка по возможности
                    pass
            raise RollbackError(f"не удалось настроить задачу scheduler: {e.command}: {e.message}") from e
        return PendingRollback(cp, datetime.now() + (at - clock), at, sched, title)

    def confirm_rollback(self, pending) -> None:
        """Изменение подтверждено: снять задачу отката, удалить служебный checkpoint."""
        from .rollback import cancel_cmds

        self.apply(cancel_cmds(pending.scheduler_was_enabled))
        try:
            self.checkpoint_delete(pending.checkpoint)
        except CommandError:
            pass

    def rollback_pending(self, pending) -> str:
        """Откатить сейчас. Задача и feature scheduler появились после checkpoint — откат уберёт и их."""
        from .rollback import cancel_cmds, leftover_job

        out = self.rollback_to(pending.checkpoint)
        if leftover_job(self.running_config()):
            self.apply(cancel_cmds(pending.scheduler_was_enabled))
        try:
            self.checkpoint_delete(pending.checkpoint)
        except CommandError:
            pass
        return out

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
