"""Где находится адрес: ARP → MAC → порт → хост, а также перескоки MAC между портами."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .model import MacEntry, Snapshot, natural_key, normalize_ifname, rows

# =========================================================================== ARP


@dataclass
class ArpEntry:
    ip: str
    mac: str
    iface: str
    age: str = ""
    vrf: str = "default"

    @property
    def vlan(self) -> str:
        m = re.fullmatch(r"Vlan(\d+)", self.iface)
        return m.group(1) if m else ""


def _mac_cisco(text: str) -> str:
    h = re.sub(r"[^0-9a-f]", "", text.lower())
    return f"{h[0:4]}.{h[4:8]}.{h[8:12]}" if len(h) == 12 else text.lower()


def parse_arp(body: dict) -> list[ArpEntry]:
    """`show ip arp vrf all` (JSON). Неполные записи (INCOMPLETE) пропускаются."""
    out = []
    for vrf_row in rows(body, "TABLE_vrf", "ROW_vrf"):
        vrf = str(vrf_row.get("vrf-name-out") or "default")
        for r in rows(vrf_row, "TABLE_adj", "ROW_adj"):
            ip = str(r.get("ip-addr-out") or "").strip()
            mac = str(r.get("mac") or "").strip()
            if not ip or not re.search(r"[0-9a-f]{4}", mac.lower()):
                continue
            out.append(ArpEntry(ip, _mac_cisco(mac), normalize_ifname(str(r.get("intf-out") or "")),
                                str(r.get("time-stamp") or ""), vrf))
    return out


# =========================================================================== точки подключения


@dataclass
class Endpoint:
    """Одно устройство: IP (если известен из ARP), MAC, VLAN и физическое место."""

    mac: str
    vlan: str = ""
    ip: str = ""
    vrf: str = ""
    l3_iface: str = ""       # SVI или routed-порт, где виден ARP
    port: str = ""           # порт по MAC-таблице
    members: list[str] = field(default_factory=list)
    host: str = ""           # хост за портом: LLDP или описание порта
    arp_age: str = ""
    mac_type: str = ""

    @property
    def path(self) -> str:
        parts = [p for p in (self.ip, self.mac) if p]
        if self.vlan:
            parts.append(f"VLAN {self.vlan}")
        if self.port:
            port = self.port + (f" ({', '.join(self.members)})" if self.members else "")
            parts.append(port)
        elif self.l3_iface:
            parts.append(self.l3_iface)
        if self.host:
            parts.append(self.host)
        return " → ".join(parts)


def port_hosts(snap: Snapshot) -> dict[str, tuple[str, list[str]]]:
    """Порт → (хост, участники PC)."""
    nbrs = snap.neighbors_by_port()
    out = {}
    for p in snap.ports:
        members = [m.name for m in snap.ports if m.channel == p.name]
        host = ""
        for name in [p.name] + members:
            for n in nbrs.get(name, []):
                host = host or n.system_name or n.chassis_id
        out[p.name] = (host or p.description, members)
    return out


def endpoints(arp: list[ArpEntry], macs: list[MacEntry], snap: Snapshot) -> list[Endpoint]:
    """Объединяет ARP и MAC-таблицу. Служебные записи (sup-eth, VLAN «-») не показываются."""
    hosts = port_hosts(snap)
    by_mac: dict[tuple[str, str], MacEntry] = {}
    for e in macs:
        if e.vlan.isdigit() and not e.port.lower().startswith(("sup", "router", "vpc")):
            by_mac[(e.mac, e.vlan)] = e
    used: set[tuple[str, str]] = set()
    out: list[Endpoint] = []
    for a in arp:
        ep = Endpoint(a.mac, a.vlan, a.ip, a.vrf, a.iface, arp_age=a.age)
        if a.vlan:
            m = by_mac.get((a.mac, a.vlan))
            if m:
                used.add((a.mac, a.vlan))
                ep.port, ep.mac_type = m.port, m.type
        elif not a.iface.startswith(("Vlan", "loopback", "mgmt")):
            ep.port = a.iface   # routed-порт: устройство прямо за ним
        if ep.port:
            ep.host, ep.members = hosts.get(ep.port, ("", []))
        out.append(ep)
    for key, m in by_mac.items():
        if key in used:
            continue
        host, members = hosts.get(m.port, ("", []))
        out.append(Endpoint(m.mac, m.vlan, port=m.port, members=members, host=host, mac_type=m.type))
    return sorted(out, key=endpoint_key)


def endpoint_key(e: Endpoint):
    try:
        ip = (0, int(ipaddress.ip_address(e.ip))) if e.ip else (1, 0)
    except ValueError:
        ip = (1, 0)
    return ip, natural_key(e.port), e.vlan.zfill(5), e.mac


def mac_hex(text: str) -> str:
    return re.sub(r"[^0-9a-f]", "", text.lower())


def match(e: Endpoint, query: str) -> bool:
    """Поиск: IP — точно или по началу, MAC — в любом формате, остальное — подстрока."""
    q = query.strip().lower()
    if not q:
        return True
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", q):
        return e.ip == q            # полный IP — только точное совпадение
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){0,2}\.", q) and e.ip.startswith(q):
        return True                 # «10.20.» — вся подсеть
    h = mac_hex(q)
    if len(h) >= 4 and re.fullmatch(r"[0-9a-f:.\-\s]+", q) and h in mac_hex(e.mac):
        return True
    hay = " ".join([e.ip, e.mac, e.vlan, e.port, " ".join(e.members), e.host, e.l3_iface]).lower()
    return q in hay


# =========================================================================== перескоки MAC


@dataclass
class MacMove:
    when: datetime | None
    mac: str
    vlan: str
    src: str
    dst: str
    source: str = "журнал"      # журнал коммутатора или наблюдение программы


MOVE_RE = re.compile(
    r"Mac (?P<mac>[0-9a-fA-F.:\-]+) in vlan (?P<vlan>\d+) has moved (?:from|between) (?P<src>\S+) "
    r"(?:to|and) (?P<dst>\S+)", re.IGNORECASE)
LOG_TIME_RE = re.compile(r"^(?P<y>\d{4}) (?P<mon>[A-Z][a-z]{2}) +(?P<d>\d{1,2}) (?P<t>\d\d:\d\d:\d\d)")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def parse_log_time(line: str) -> datetime | None:
    m = LOG_TIME_RE.match(line.strip())
    if not m or m.group("mon") not in MONTHS:
        return None
    hh, mm, ss = (int(x) for x in m.group("t").split(":"))
    return datetime(int(m.group("y")), MONTHS.index(m.group("mon")) + 1, int(m.group("d")), hh, mm, ss)


def parse_mac_moves(text: str) -> list[MacMove]:
    """Строки %L2FM-…-L2FM_MAC_MOVE из журнала коммутатора."""
    out = []
    for line in text.splitlines():
        m = MOVE_RE.search(line)
        if m:
            out.append(MacMove(parse_log_time(line), _mac_cisco(m.group("mac")), m.group("vlan"),
                               normalize_ifname(m.group("src").rstrip(",")),
                               normalize_ifname(m.group("dst").rstrip(","))))
    return out


class MoveTracker:
    """Сравнивает последовательные чтения MAC-таблицы и запоминает перескоки за сеанс."""

    def __init__(self):
        self.last: dict[tuple[str, str], str] = {}
        self.moves: list[MacMove] = []

    def reset(self):
        self.last.clear()
        self.moves.clear()

    def update(self, macs: list[MacEntry], now: datetime | None = None) -> list[MacMove]:
        now = now or datetime.now()
        current = {(e.mac, e.vlan): e.port for e in macs if e.type == "dynamic" and e.vlan.isdigit()}
        new = [MacMove(now, mac, vlan, self.last[(mac, vlan)], port, "программа")
               for (mac, vlan), port in current.items()
               if (mac, vlan) in self.last and self.last[(mac, vlan)] != port]
        self.last = current
        self.moves += new
        return new


FLAP_COUNT = 3                      # столько перескоков одного MAC…
FLAP_WINDOW = timedelta(minutes=10)  # …за такое время — уже не миграция ВМ, а проблема


@dataclass
class MacMoveSummary:
    mac: str
    vlan: str
    count: int
    last: MacMove
    ports: list[str]
    flapping: bool


def summarize_moves(moves: list[MacMove]) -> dict[tuple[str, str], MacMoveSummary]:
    groups: dict[tuple[str, str], list[MacMove]] = {}
    for m in moves:
        groups.setdefault((m.mac, m.vlan), []).append(m)
    out = {}
    for key, ms in groups.items():
        timed = sorted((m for m in ms if m.when), key=lambda m: m.when)
        flapping = any(
            sum(1 for o in timed if t.when <= o.when <= t.when + FLAP_WINDOW) >= FLAP_COUNT for t in timed)
        ports = sorted({p for m in ms for p in (m.src, m.dst)}, key=natural_key)
        last = timed[-1] if timed else ms[-1]
        out[key] = MacMoveSummary(key[0], key[1], len(ms), last, ports, flapping)
    return out
