"""L2-безопасность: STP-защита портов, storm control, port-security, DHCP snooping,
Dynamic ARP Inspection, статические MAC, errdisable recovery.

Настройки читаются из running-config: там только отличия от умолчаний, а текстовый
формат стабилен между версиями NX-OS. Состояние STP и DHCP binding — из текстовых
таблиц `show spanning-tree root` и `show ip dhcp snooping binding`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

STP_TYPES = {"": "обычный", "edge": "edge", "edge trunk": "edge trunk", "network": "network"}
STORM_KINDS = ("broadcast", "multicast", "unicast")
PSEC_VIOLATIONS = ("shutdown", "restrict", "protect")
ERRDISABLE_CAUSES = {
    "bpduguard": "BPDU Guard",
    "psecure-violation": "нарушение port-security",
    "storm-control": "storm control",
    "link-flap": "частые флапы линка",
    "udld": "UDLD",
    "loopback": "обнаружена петля (loopback)",
    "failed-port-state": "ошибка состояния STP",
    "arp-inspection": "Dynamic ARP Inspection",
    "dhcp-rate-limit": "лимит DHCP-пакетов",
}
ERRDISABLE_INTERVAL_DEFAULT = 300
STP_PRIORITY_DEFAULT = 32768


def _expand(spec: str) -> list[int]:
    out: set[int] = set()
    for part in spec.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            out.update(range(a, b + 1))
    return sorted(out)


@dataclass
class SecureMac:
    mac: str
    vlan: int | None
    sticky: bool = False


@dataclass
class PortSec:
    name: str
    stp_type: str = ""          # "", edge, edge trunk, network
    bpduguard: str = ""         # "" — по глобальной настройке, enable, disable
    bpdufilter: str = ""
    guard: str = ""             # "", root, loop, none
    storm: dict[str, str] = field(default_factory=dict)   # broadcast → "1.00"
    psec: bool = False
    psec_max: int | None = None  # None — по умолчанию (1)
    psec_violation: str = ""     # "" — по умолчанию (shutdown)
    psec_sticky: bool = False
    psec_macs: list[SecureMac] = field(default_factory=list)
    dhcp_trust: bool = False
    arp_trust: bool = False

    @property
    def max_macs(self) -> int:
        return self.psec_max or 1

    @property
    def violation(self) -> str:
        return self.psec_violation or "shutdown"

    @property
    def psec_summary(self) -> str:
        if not self.psec:
            return ""
        out = f"max {self.max_macs}, {self.violation}"
        if self.psec_sticky:
            out += ", sticky"
        if self.psec_macs:
            out += f", MAC: {len(self.psec_macs)}"
        return out

    @property
    def storm_summary(self) -> str:
        short = {"broadcast": "bc", "multicast": "mc", "unicast": "uc"}
        return ", ".join(f"{short[k]} {v}%" for k, v in self.storm.items())


@dataclass
class StaticMac:
    mac: str
    vlan: int
    iface: str
    line: str = ""


@dataclass
class SecurityConfig:
    ports: dict[str, PortSec] = field(default_factory=dict)
    features: set[str] = field(default_factory=set)
    stp_mode: str = "rapid-pvst"
    stp_priorities: dict[int, int] = field(default_factory=dict)
    bpduguard_default: bool = False
    bpdufilter_default: bool = False
    loopguard_default: bool = False
    errdisable_causes: set[str] = field(default_factory=set)
    errdisable_interval: int = ERRDISABLE_INTERVAL_DEFAULT
    dhcp_snooping: bool = False
    dhcp_vlans: list[int] = field(default_factory=list)
    arp_vlans: list[int] = field(default_factory=list)
    static_macs: list[StaticMac] = field(default_factory=list)

    def port(self, name: str) -> PortSec:
        return self.ports.get(name) or PortSec(name)

    def priority(self, vlan: int) -> int:
        return self.stp_priorities.get(vlan, STP_PRIORITY_DEFAULT)


@dataclass
class StpVlan:
    vlan: int
    root_priority: int
    root_mac: str
    cost: int
    root_port: str      # "" — этот коммутатор корень
    is_root: bool


@dataclass
class DhcpBinding:
    mac: str
    ip: str
    lease: str
    type: str
    vlan: int
    iface: str


@dataclass
class SecurityInfo:
    config: SecurityConfig = field(default_factory=SecurityConfig)
    stp: list[StpVlan] = field(default_factory=list)
    stp_error: str = ""
    bindings: list[DhcpBinding] = field(default_factory=list)
    bindings_error: str = ""


# --------------------------------------------------------------------------- разбор


def _parse_iface_line(ps: PortSec, line: str) -> None:
    t = line.strip()
    if m := re.fullmatch(r"spanning-tree port type (edge trunk|edge|network)", t):
        ps.stp_type = m.group(1)
    elif m := re.fullmatch(r"spanning-tree bpduguard (enable|disable)", t):
        ps.bpduguard = m.group(1)
    elif m := re.fullmatch(r"spanning-tree bpdufilter (enable|disable)", t):
        ps.bpdufilter = m.group(1)
    elif m := re.fullmatch(r"spanning-tree guard (root|loop|none)", t):
        ps.guard = m.group(1)
    elif m := re.fullmatch(r"storm-control (broadcast|multicast|unicast) level ([\d.]+)", t):
        ps.storm[m.group(1)] = m.group(2)
    elif t == "switchport port-security":
        ps.psec = True
    elif m := re.fullmatch(r"switchport port-security maximum (\d+)", t):
        ps.psec_max = int(m.group(1))
    elif m := re.fullmatch(r"switchport port-security violation (\w+)", t):
        ps.psec_violation = m.group(1)
    elif t == "switchport port-security mac-address sticky":
        ps.psec_sticky = True
    elif m := re.fullmatch(r"switchport port-security mac-address (sticky )?([0-9a-fA-F.:]+)(?: vlan (\d+))?", t):
        ps.psec_macs.append(SecureMac(m.group(2).lower(), int(m.group(3)) if m.group(3) else None,
                                      bool(m.group(1))))
    elif t == "ip dhcp snooping trust":
        ps.dhcp_trust = True
    elif t == "ip arp inspection trust":
        ps.arp_trust = True


def parse_security_config(text: str) -> SecurityConfig:
    cfg = SecurityConfig()
    iface: PortSec | None = None
    for line in (text or "").splitlines():
        if not line.strip() or line.startswith("!"):
            continue
        if line.startswith(" "):
            if iface is not None:
                _parse_iface_line(iface, line)
            continue
        iface = None
        t = line.strip()
        if m := re.fullmatch(r"interface (\S+)", t):
            iface = cfg.ports.setdefault(m.group(1), PortSec(m.group(1)))
        elif m := re.fullmatch(r"feature (\S+)", t):
            cfg.features.add(m.group(1))
        elif m := re.fullmatch(r"spanning-tree mode (\S+)", t):
            cfg.stp_mode = m.group(1)
        elif m := re.fullmatch(r"spanning-tree vlan ([\d,\-]+) priority (\d+)", t):
            for v in _expand(m.group(1)):
                cfg.stp_priorities[v] = int(m.group(2))
        elif t == "spanning-tree port type edge bpduguard default":
            cfg.bpduguard_default = True
        elif t == "spanning-tree port type edge bpdufilter default":
            cfg.bpdufilter_default = True
        elif t == "spanning-tree loopguard default":
            cfg.loopguard_default = True
        elif m := re.fullmatch(r"errdisable recovery cause (\S+)", t):
            cfg.errdisable_causes.add(m.group(1))
        elif m := re.fullmatch(r"errdisable recovery interval (\d+)", t):
            cfg.errdisable_interval = int(m.group(1))
        elif t == "ip dhcp snooping":
            cfg.dhcp_snooping = True
        elif m := re.fullmatch(r"ip dhcp snooping vlan ([\d,\-]+)", t):
            cfg.dhcp_vlans = sorted(set(cfg.dhcp_vlans) | set(_expand(m.group(1))))
        elif m := re.fullmatch(r"ip arp inspection vlan ([\d,\-]+)", t):
            cfg.arp_vlans = sorted(set(cfg.arp_vlans) | set(_expand(m.group(1))))
        elif m := re.fullmatch(r"mac address-table static ([0-9a-fA-F.]+) vlan (\d+) interface (\S+)", t):
            cfg.static_macs.append(StaticMac(m.group(1).lower(), int(m.group(2)), m.group(3), t))
    return cfg


_STP_ROOT_RE = re.compile(
    r"^VLAN(\d+)\s+(\d+)\s+([0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})\s+(\d+)\s+\d+\s+\d+\s+\d+\s+(.+?)\s*$")


def parse_stp_root(text: str) -> list[StpVlan]:
    """Таблица `show spanning-tree root`."""
    out = []
    for line in (text or "").splitlines():
        m = _STP_ROOT_RE.match(line.strip())
        if not m:
            continue
        port = m.group(5)
        is_root = "root" in port.lower() and "bridge" in port.lower()
        out.append(StpVlan(int(m.group(1)), int(m.group(2)), m.group(3).lower(), int(m.group(4)),
                           "" if is_root else _full_ifname(port), is_root))
    return out


def _full_ifname(name: str) -> str:
    from .model import normalize_ifname
    return normalize_ifname(name)


_BINDING_RE = re.compile(
    r"^([0-9a-fA-F:.]{14,17})\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(\S+)\s*$")


def parse_dhcp_bindings(text: str) -> list[DhcpBinding]:
    """Таблица `show ip dhcp snooping binding`."""
    out = []
    for line in (text or "").splitlines():
        m = _BINDING_RE.match(line.strip())
        if m:
            out.append(DhcpBinding(m.group(1).lower(), m.group(2), m.group(3), m.group(4),
                                   int(m.group(5)), _full_ifname(m.group(6))))
    return out


# --------------------------------------------------------------------------- MAC-адреса


def normalize_mac(text: str) -> str:
    """Любой формат → 0050.56aa.bbcc. ValueError, если это не MAC."""
    h = re.sub(r"[\s:.\-]", "", str(text or "")).lower()
    if not re.fullmatch(r"[0-9a-f]{12}", h):
        raise ValueError(text)
    return f"{h[0:4]}.{h[4:8]}.{h[8:12]}"
