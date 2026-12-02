"""Порты хостов виртуализации: одинаковая ли у них настройка, и как её выровнять.

Группа хостов — набор портов (Ethernet или port-channel), к которым подключены
гипервизоры. Каждый порт сравнивается с образцом: либо с профилем порта, либо
с «большинством» (как настроено у большинства хостов группы). Расхождение в VLAN
означает, что ВМ при миграции на этот хост потеряет сеть.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass, field

from . import commands as C
from .model import Port, Snapshot, natural_key

PROFILE_NAME_RE = re.compile(r"^[\w .\-]{1,40}$")
MAJORITY = ""   # имя образца «как у большинства»


def port_vlans(p: Port) -> set[int]:
    """VLAN, которые несёт порт."""
    if p.mode == "access":
        return {p.access_vlan or 1}
    if p.mode == "trunk":
        spec = (p.trunk_vlans or "1-4094").replace(" ", "").lower()
        if spec in ("none", ""):
            return set()
        if spec == "all":
            spec = "1-4094"
        try:
            return set(C.parse_vlan_list(spec))
        except C.ValidationError:
            return set()
    return set()


def _stp_kind(stp_type: str) -> str:
    """edge trunk и edge — одно и то же требование «edge»."""
    return "edge" if stp_type.startswith("edge") else stp_type


# =========================================================================== профиль


@dataclass
class PortProfile:
    """Образец настройки порта хоста. None в поле — не проверять это поле."""

    name: str
    mode: str = "trunk"               # trunk / access
    vlans: str = ""                   # trunk: разрешённые VLAN; access: access VLAN
    native: int | None = None
    strict: bool = False              # лишние VLAN тоже убирать
    mtu: int | None = None
    stp_type: str | None = None       # "", "edge", "network"
    bpduguard: str | None = None      # "", "enable", "disable"
    storm_bc: str | None = None       # "" — выключен, иначе процент

    def vlan_set(self) -> set[int]:
        return set(C.parse_vlan_list(self.vlans)) if self.vlans.strip() else set()

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "PortProfile":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)

    def summary(self) -> str:
        parts = [self.mode]
        if self.vlans:
            parts.append(f"VLAN {self.vlans}" + (" (строго)" if self.strict else ""))
        if self.native:
            parts.append(f"native {self.native}")
        if self.mtu:
            parts.append(f"MTU {self.mtu}")
        if self.stp_type is not None:
            parts.append(f"STP {self.stp_type or 'обычный'}")
        if self.bpduguard:
            parts.append(f"BPDU Guard {self.bpduguard}")
        if self.storm_bc is not None:
            parts.append(f"storm bc {self.storm_bc or 'выкл'}")
        return ", ".join(parts)


def check_profile(pr: PortProfile, jumbo_mtu: int = 9216) -> PortProfile:
    if not PROFILE_NAME_RE.match(pr.name.strip()):
        raise C.ValidationError("Имя профиля: 1–40 символов (буквы, цифры, пробел, . _ -).")
    pr.name = pr.name.strip()
    if pr.mode not in ("trunk", "access"):
        raise C.ValidationError("Режим профиля — trunk или access.")
    if pr.vlans.strip():
        vs = C.parse_vlan_list(pr.vlans)
        if pr.mode == "access" and len(vs) != 1:
            raise C.ValidationError("Для access-профиля укажите один VLAN.")
        pr.vlans = C.compress_vlans(vs)
    elif pr.mode == "access":
        raise C.ValidationError("Для access-профиля укажите VLAN.")
    if pr.native is not None:
        pr.native = C.check_vlan_id(pr.native)
    if pr.mtu is not None and pr.mtu not in (C.MTU_DEFAULT, jumbo_mtu):
        raise C.ValidationError(f"MTU портов хостов (L2) может быть только {C.MTU_DEFAULT} или {jumbo_mtu}.")
    if pr.storm_bc:
        pr.storm_bc = C._storm_level(pr.storm_bc)
    return pr


# =========================================================================== группа


@dataclass
class HostPort:
    port: Port
    host: str = ""                    # имя по LLDP или описание порта
    members: list[Port] = field(default_factory=list)
    vlans: set[int] = field(default_factory=set)

    @property
    def name(self) -> str:
        return self.port.name


def _host_name(p: Port, members: list[Port], snap: Snapshot) -> str:
    nbrs = snap.neighbors_by_port()
    for name in [p.name] + [m.name for m in members]:
        for n in nbrs.get(name, []):
            if n.system_name or n.chassis_id:
                return (n.system_name or n.chassis_id).split(".")[0]
    return p.description


def _is_switch_link(p: Port, members: list[Port], snap: Snapshot) -> bool:
    nbrs = snap.neighbors_by_port()
    for name in [p.name] + [m.name for m in members]:
        for n in nbrs.get(name, []):
            caps = (n.capabilities or "").upper().replace(" ", "")
            if any(c in caps.split(",") for c in ("B", "R")):
                return True
    return False


def auto_host_ports(snap: Snapshot) -> list[str]:
    """Предположение по умолчанию: транки (не участники PC), за которыми не виден коммутатор."""
    out = []
    for p in snap.ports:
        if not p.editable or p.channel or p.mode != "trunk":
            continue
        members = [m for m in snap.ports if m.channel == p.name]
        if not _is_switch_link(p, members, snap):
            out.append(p.name)
    return out


def host_ports(names: list[str], snap: Snapshot) -> list[HostPort]:
    by = {p.name: p for p in snap.ports}
    out = []
    for name in names:
        p = by.get(name)
        if p is None or p.channel:
            continue
        members = [m for m in snap.ports if m.channel == p.name]
        out.append(HostPort(p, _host_name(p, members, snap), members, port_vlans(p)))
    return sorted(out, key=lambda h: natural_key(h.name))


# =========================================================================== образец


@dataclass
class Expected:
    """С чем сравнивать порты: None — поле не проверяется."""

    source: str                      # "большинство" или имя профиля
    mode: str | None = None
    vlans: set[int] | None = None
    strict: bool = True              # лишние VLAN считать отличием
    native: int | None = None
    mtu: int | None = None
    stp_type: str | None = None
    bpduguard: str | None = None
    storm_bc: str | None = None


def _most_common(values: list):
    if not values:
        return None
    (value, count), *rest = Counter(values).most_common()
    # Ничья — образца нет, отличие показывать не у кого.
    if rest and rest[0][1] == count:
        return None
    return value


def expected_from_majority(hosts: list[HostPort], sec=None, existing_vlans: set[int] | None = None) -> Expected:
    exp = Expected("большинство")
    if not hosts:
        return exp
    n = len(hosts)
    exp.mode = _most_common([h.port.mode for h in hosts])
    counts = Counter(v for h in hosts for v in h.vlans if existing_vlans is None or v in existing_vlans)
    exp.vlans = {v for v, c in counts.items() if c * 2 > n}
    trunks = [h for h in hosts if h.port.mode == "trunk"]
    exp.native = _most_common([h.port.native_vlan or 1 for h in trunks])
    exp.mtu = _most_common([h.port.mtu for h in hosts if h.port.mtu])
    if sec is not None:
        ps = [sec.port(h.name) for h in hosts]
        exp.stp_type = _most_common([_stp_kind(p.stp_type) for p in ps])
        exp.bpduguard = _most_common([p.bpduguard for p in ps])
        exp.storm_bc = _most_common([p.storm.get("broadcast", "") for p in ps])
    return exp


def expected_from_profile(pr: PortProfile) -> Expected:
    vlans = pr.vlan_set()
    return Expected(pr.name, mode=pr.mode, vlans=vlans if pr.vlans else None, strict=pr.strict,
                    native=pr.native if pr.mode == "trunk" else None, mtu=pr.mtu,
                    stp_type=pr.stp_type, bpduguard=pr.bpduguard, storm_bc=pr.storm_bc)


# =========================================================================== отличия


@dataclass
class Deviation:
    missing: set[int] = field(default_factory=set)   # VLAN, которых не хватает
    extra: set[int] = field(default_factory=set)     # лишние VLAN
    other: list[str] = field(default_factory=list)   # прочие отличия текстом

    @property
    def any(self) -> bool:
        return bool(self.missing or self.extra or self.other)

    def text(self) -> str:
        parts = []
        if self.missing:
            parts.append(f"нет VLAN {C.compress_vlans(sorted(self.missing))}")
        if self.extra:
            parts.append(f"лишние VLAN {C.compress_vlans(sorted(self.extra))}")
        return "; ".join(parts + self.other)


def _storm_eq(a: str, b: str) -> bool:
    try:
        return (float(a) if a else None) == (float(b) if b else None)
    except ValueError:
        return a == b


def deviation(h: HostPort, exp: Expected, sec=None, visible_vlans: set[int] | None = None) -> Deviation:
    d = Deviation()
    p = h.port
    if exp.mode and p.mode != exp.mode:
        d.other.append(f"режим {p.mode or '?'} вместо {exp.mode}")
    if exp.vlans is not None:
        d.missing = exp.vlans - h.vlans
        if exp.strict:
            extra = h.vlans - exp.vlans
            d.extra = extra & visible_vlans if visible_vlans is not None else extra
    if exp.native is not None and p.mode == "trunk" and (p.native_vlan or 1) != exp.native:
        d.other.append(f"native {p.native_vlan or 1} вместо {exp.native}")
    if exp.mtu is not None and p.mtu and p.mtu != exp.mtu:
        d.other.append(f"MTU {p.mtu} вместо {exp.mtu}")
    if sec is not None:
        ps = sec.port(p.name)
        if exp.stp_type is not None and _stp_kind(ps.stp_type) != exp.stp_type:
            d.other.append(f"STP {ps.stp_type or 'обычный'} вместо {exp.stp_type or 'обычный'}")
        if exp.bpduguard is not None and ps.bpduguard != exp.bpduguard:
            d.other.append(f"BPDU Guard {ps.bpduguard or 'по умолч.'} вместо {exp.bpduguard or 'по умолч.'}")
        if exp.storm_bc is not None and not _storm_eq(ps.storm.get("broadcast", ""), exp.storm_bc):
            d.other.append(f"storm bc {ps.storm.get('broadcast') or 'выкл'} вместо {exp.storm_bc or 'выкл'}")
    return d


# =========================================================================== команды


def conform(hosts: list[HostPort], exp: Expected, sec=None, features: set[str] | None = None,
            jumbo_mtu: int = 9216, existing_vlans: set[int] | None = None) -> list[str]:
    """Команды, приводящие порты к образцу. Лишние VLAN убираются, только если образец строгий."""
    if not hosts:
        raise C.ValidationError("Не выбрано ни одного порта.")
    C.check_ports([h.name for h in hosts])
    if exp.mtu is not None and exp.mtu not in (C.MTU_DEFAULT, jumbo_mtu):
        raise C.ValidationError(f"MTU {exp.mtu} нельзя задать на L2-порту.")
    cmds: list[str] = []
    if exp.vlans and existing_vlans is not None:
        for v in sorted(exp.vlans - existing_vlans):
            cmds.append(f"vlan {v}")
    for h in hosts:
        p = h.port
        body: list[str] = []
        mode = exp.mode or p.mode
        if mode not in ("trunk", "access"):
            raise C.ValidationError(f"{p.name}: режим {p.mode or '?'} — не L2-порт.")
        if mode != p.mode:
            body += ["switchport", f"switchport mode {mode}"]
        if mode == "trunk":
            if exp.vlans is not None:
                have = h.vlans if p.mode == "trunk" else set()
                missing, extra = exp.vlans - have, have - exp.vlans
                if exp.strict and extra and (p.trunk_vlans or "").lower() in ("", "all", "1-4094"):
                    body.append(f"switchport trunk allowed vlan {C.compress_vlans(sorted(exp.vlans)) or 'none'}")
                else:
                    if missing:
                        body.append(f"switchport trunk allowed vlan add {C.compress_vlans(sorted(missing))}")
                    if exp.strict and extra:
                        body.append(f"switchport trunk allowed vlan remove {C.compress_vlans(sorted(extra))}")
            if exp.native is not None and (p.native_vlan or 1) != exp.native:
                body.append(f"switchport trunk native vlan {exp.native}")
        elif exp.vlans:
            want = min(exp.vlans)
            if p.access_vlan != want or mode != p.mode:
                body.append(f"switchport access vlan {want}")
        if exp.mtu is not None and p.mtu != exp.mtu:
            body.append(f"mtu {exp.mtu}")
        if body:
            cmds.append(f"interface {p.name}")
            cmds += [f"  {c}" for c in body]
    if sec is not None:
        changes: dict = {}
        if exp.stp_type is not None:
            changes["stp_type"] = exp.stp_type
        if exp.bpduguard is not None:
            changes["bpduguard"] = exp.bpduguard
        if exp.storm_bc is not None:
            changes["storm"] = {"broadcast": exp.storm_bc}
        if changes:
            ports = []
            for h in hosts:
                p = h.port
                if exp.mode and exp.mode != p.mode:  # тип edge trunk зависит от режима — считаем новый
                    p = Port(p.name, mode=exp.mode)
                ports.append(p)
            cmds += C.port_protection(ports, sec.ports, changes, features or sec.features)
    return group_by_interface(cmds)


def group_by_interface(cmds: list[str]) -> list[str]:
    """Глобальные команды (vlan, feature) — первыми, затем по одному блоку на интерфейс."""
    head: list[str] = []
    blocks: dict[str, list[str]] = {}
    current: list[str] | None = None
    for c in cmds:
        if c.startswith("interface "):
            current = blocks.setdefault(c, [])
        elif c.startswith(" ") and current is not None:
            current.append(c)
        else:
            current = None
            head.append(c)
    out = list(head)
    for iface, body in blocks.items():
        if body:
            out += [iface, *body]
    return out


def vlan_on_hosts(hosts: list[HostPort], vlans: list[int], add: bool, existing_vlans: set[int],
                  names: dict[int, str] | None = None) -> list[str]:
    """Добавить VLAN на все порты хостов (только где их нет) или убрать (только где есть)."""
    if not hosts:
        raise C.ValidationError("В группе нет портов.")
    if not vlans:
        raise C.ValidationError("Укажите VLAN.")
    trunks = [h for h in hosts if h.port.mode == "trunk"]
    if not trunks:
        raise C.ValidationError("В группе нет trunk-портов.")
    cmds: list[str] = []
    if add:
        for v in vlans:
            if v not in existing_vlans:
                cmds.append(f"vlan {v}")
                if names and names.get(v):
                    cmds.append(f"  name {C.check_vlan_name(names[v])}")
    for h in trunks:
        todo = [v for v in vlans if (v not in h.vlans) == add]
        if todo:
            cmds += [f"interface {h.name}",
                     f"  switchport trunk allowed vlan {'add' if add else 'remove'} {C.compress_vlans(todo)}"]
    return cmds


def conform_warnings(hosts: list[HostPort], exp: Expected, cmds: list[str], snap: Snapshot) -> list[str]:
    out = []
    removed = [h for h in hosts if exp.strict and exp.vlans is not None and h.vlans - exp.vlans]
    if removed and any("remove" in c or ("allowed vlan" in c and "add" not in c) for c in cmds):
        out.append("С портов будут убраны VLAN: "
                   + "; ".join(f"{h.name} ({h.host or '—'}): {C.compress_vlans(sorted(h.vlans - exp.vlans))}"
                               for h in removed)
                   + ". ВМ в этих VLAN на этих хостах потеряют сеть.")
    if any("switchport mode" in c for c in cmds):
        out.append("Меняется режим порта (access/trunk): связь с хостом прервётся, пока на хосте не "
                   "настроят тот же режим.")
    if any("native vlan" in c for c in cmds):
        out.append("Меняется native VLAN: нетегированный трафик хоста (часто это управление гипервизором) "
                   "попадёт в другой VLAN.")
    lower = [h for h in hosts if exp.mtu and h.port.mtu and h.port.mtu > exp.mtu]
    if lower:
        out.append(f"MTU уменьшается до {exp.mtu} на {', '.join(h.name for h in lower)}: jumbo-трафик "
                   "(vMotion, iSCSI, NFS) через эти порты перестанет проходить.")
    new_vlans = [c.split()[1] for c in cmds if re.fullmatch(r"vlan \d+", c)]
    if new_vlans:
        out.append(f"VLAN {', '.join(new_vlans)} не существуют на коммутаторе и будут созданы.")
    return out
