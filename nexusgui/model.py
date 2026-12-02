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
        status, switchport, vlans = self.transport.show(
            ["show interface status", "show interface switchport", "show vlan brief"]
        )
        snap = Snapshot(ports=parse_ports(status, switchport), vlans=parse_vlans(vlans))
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

    def apply(self, commands: list[str]) -> None:
        self.transport.configure(commands)

    def save(self) -> str:
        return self.transport.save_config()

    def close(self) -> None:
        self.transport.close()
