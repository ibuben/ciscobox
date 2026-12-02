"""Построение и проверка команд конфигурации NX-OS.

Все функции возвращают список CLI-команд или бросают ValidationError
с понятным сообщением. GUI показывает эти команды пользователю перед отправкой.
"""

from __future__ import annotations

import ipaddress
import re

from .model import EDITABLE_PORT_RE

VLAN_MIN = 1
VLAN_MAX = 4094
# На Nexus 3000 по умолчанию VLAN 3968–4095 зарезервированы под внутренние нужды
# (меняется командой `system vlan <start> reserve`).
RESERVED_VLANS = range(3968, 4095)

VLAN_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")


class ValidationError(ValueError):
    pass


# --------------------------------------------------------------------------- проверки


def check_vlan_id(vid: int | str) -> int:
    try:
        v = int(str(vid).strip())
    except ValueError:
        raise ValidationError(f"«{vid}» — не номер VLAN.") from None
    if not VLAN_MIN <= v <= VLAN_MAX:
        raise ValidationError(f"VLAN {v} вне диапазона {VLAN_MIN}–{VLAN_MAX}.")
    if v in RESERVED_VLANS:
        raise ValidationError(
            f"VLAN {v} входит в зарезервированный диапазон Nexus "
            f"{RESERVED_VLANS.start}–{RESERVED_VLANS.stop}."
        )
    return v


def check_vlan_name(name: str) -> str:
    name = name.strip()
    if not VLAN_NAME_RE.match(name):
        raise ValidationError(
            "Имя VLAN: 1–32 символа, только латиница, цифры и «_ . -» без пробелов."
        )
    return name


def check_description(text: str) -> str:
    text = " ".join(text.split())  # без переводов строк и двойных пробелов
    if len(text) > 254:
        raise ValidationError("Описание длиннее 254 символов.")
    if any(ord(c) > 126 for c in text):
        raise ValidationError("В описании допустимы только латинские символы (ASCII).")
    return text


def check_ports(ports: list[str]) -> list[str]:
    if not ports:
        raise ValidationError("Не выбрано ни одного порта.")
    bad = [p for p in ports if not EDITABLE_PORT_RE.match(p)]
    if bad:
        raise ValidationError(
            "Эти интерфейсы нельзя менять из программы: " + ", ".join(bad)
            + ". Доступны только EthernetX/Y и port-channelN."
        )
    return ports


def parse_vlan_list(text: str) -> list[int]:
    """'10,20-22, 30' -> [10, 20, 21, 22, 30]."""
    text = text.replace(" ", "")
    if not text:
        raise ValidationError("Пустой список VLAN.")
    result: set[int] = set()
    for part in text.split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ValidationError(f"Не понимаю «{part}» в списке VLAN.")
        a = check_vlan_id(m.group(1))
        b = check_vlan_id(m.group(2)) if m.group(2) else a
        if b < a:
            raise ValidationError(f"Диапазон «{part}» задан наоборот.")
        result.update(range(a, b + 1))
    return sorted(result)


def compress_vlans(vlans: list[int]) -> str:
    """[10, 20, 21, 22, 30] -> '10,20-22,30'."""
    out: list[str] = []
    vs = sorted(set(vlans))
    i = 0
    while i < len(vs):
        j = i
        while j + 1 < len(vs) and vs[j + 1] == vs[j] + 1:
            j += 1
        out.append(str(vs[i]) if i == j else f"{vs[i]}-{vs[j]}")
        i = j + 1
    return ",".join(out)


# --------------------------------------------------------------------------- порты


def _per_port(ports: list[str], body: list[str]) -> list[str]:
    cmds: list[str] = []
    for p in check_ports(ports):
        cmds.append(f"interface {p}")
        cmds.extend(f"  {c}" for c in body)
    return cmds


def port_admin(ports: list[str], up: bool) -> list[str]:
    return _per_port(ports, ["no shutdown" if up else "shutdown"])


def port_description(ports: list[str], text: str) -> list[str]:
    text = check_description(text)
    return _per_port(ports, [f"description {text}" if text else "no description"])


def port_access(ports: list[str], vlan: int | str) -> list[str]:
    v = check_vlan_id(vlan)
    return _per_port(ports, ["switchport", "switchport mode access", f"switchport access vlan {v}"])


TRUNK_REPLACE, TRUNK_ADD, TRUNK_REMOVE = "replace", "add", "remove"


def port_trunk(
    ports: list[str],
    native: int | str | None,
    allowed: str,
    action: str = TRUNK_REPLACE,
) -> list[str]:
    body = ["switchport", "switchport mode trunk"]
    if native not in (None, ""):
        body.append(f"switchport trunk native vlan {check_vlan_id(native)}")
    allowed = allowed.strip().lower()
    if action == TRUNK_REPLACE:
        if allowed in ("all", "none"):
            body.append(f"switchport trunk allowed vlan {allowed}")
        elif allowed:
            body.append(f"switchport trunk allowed vlan {compress_vlans(parse_vlan_list(allowed))}")
    elif action in (TRUNK_ADD, TRUNK_REMOVE):
        if not allowed:
            raise ValidationError("Укажите VLAN, которые нужно добавить или убрать.")
        body.append(f"switchport trunk allowed vlan {action} {compress_vlans(parse_vlan_list(allowed))}")
    else:
        raise ValidationError(f"Неизвестное действие {action}.")
    return _per_port(ports, body)


MTU_MIN, MTU_MAX, MTU_DEFAULT = 576, 9216, 1500


def port_mtu(ports: list, mtu: int | str, jumbo_mtu: int = 9216) -> list[str]:
    """MTU для портов (объекты model.Port).

    Ограничения NX-OS на Nexus 3000/9000:
    * на L2-портах (access/trunk) MTU может быть только 1500 или system jumbomtu;
    * участникам port-channel MTU задаётся на самом port-channel.
    """
    try:
        value = int(str(mtu).strip())
    except ValueError:
        raise ValidationError(f"«{mtu}» — не число.") from None
    if not MTU_MIN <= value <= MTU_MAX:
        raise ValidationError(f"MTU должен быть от {MTU_MIN} до {MTU_MAX}.")
    members = [f"{p.name} (в {p.channel})" for p in ports if p.channel]
    if members:
        raise ValidationError(
            "Порты входят в port-channel, MTU для них задаётся на самом port-channel: "
            + ", ".join(members)
        )
    if value not in (MTU_DEFAULT, jumbo_mtu):
        l2 = [p.name for p in ports if p.is_l2]
        if l2:
            raise ValidationError(
                f"На L2-портах MTU может быть только {MTU_DEFAULT} или {jumbo_mtu} "
                f"(system jumbomtu). L2-порты: {', '.join(l2)}"
            )
    return _per_port([p.name for p in ports], [f"mtu {value}"])


# --------------------------------------------------------------------------- счётчики


def clear_counters(ports: list[str] | None) -> list[str]:
    """None — сбросить на всех интерфейсах."""
    if not ports:
        return ["clear counters"]
    return [f"clear counters interface {p}" for p in check_ports(ports)]


# --------------------------------------------------------------------------- port-channel

PC_MIN, PC_MAX = 1, 4096
PC_MODES = {"active": "LACP active", "passive": "LACP passive", "on": "статический (без LACP)"}
ETHERNET_RE = re.compile(r"^Ethernet\d+/\d+(/\d+)?$")


def _check_members(ports: list) -> None:
    if not ports:
        raise ValidationError("Не выбрано ни одного порта.")
    bad = [p.name for p in ports if not ETHERNET_RE.match(p.name)]
    if bad:
        raise ValidationError("В port-channel можно включать только Ethernet-порты: " + ", ".join(bad))
    busy = [f"{p.name} (в {p.channel})" for p in ports if p.channel]
    if busy:
        raise ValidationError("Порты уже входят в port-channel: " + ", ".join(busy))


def member_differences(ports: list) -> list[str]:
    """Расхождения настроек, из-за которых NX-OS не соберёт порты в один port-channel."""
    fields = [("режим", lambda p: p.mode), ("MTU", lambda p: p.mtu)]
    modes = {p.mode for p in ports}
    if modes == {"access"}:
        fields.append(("access VLAN", lambda p: p.access_vlan))
    if modes == {"trunk"}:
        fields += [("native VLAN", lambda p: p.native_vlan), ("allowed VLAN", lambda p: p.trunk_vlans)]
    out = []
    for label, get in fields:
        values = {get(p) for p in ports}
        if len(values) > 1:
            out.append(f"{label}: " + ", ".join(f"{p.name}={get(p)}" for p in ports))
    return out


def pc_create(group: int | str, members: list, mode: str, description: str = "",
              existing: list[int] | None = None, lacp_enabled: bool | None = True) -> list[str]:
    try:
        g = int(str(group).strip())
    except ValueError:
        raise ValidationError(f"«{group}» — не номер port-channel.") from None
    if not PC_MIN <= g <= PC_MAX:
        raise ValidationError(f"Номер port-channel должен быть от {PC_MIN} до {PC_MAX}.")
    if g in (existing or []):
        raise ValidationError(f"port-channel{g} уже существует — используйте «Добавить порты».")
    if mode not in PC_MODES:
        raise ValidationError(f"Неизвестный режим {mode}.")
    _check_members(members)
    diff = member_differences(members)
    if diff:
        raise ValidationError(
            "Настройки портов различаются, NX-OS не объединит их:\n• " + "\n• ".join(diff)
            + "\nСначала приведите порты к одинаковой конфигурации."
        )
    desc = check_description(description)
    cmds: list[str] = []
    if mode != "on" and lacp_enabled is False:
        cmds.append("feature lacp")
    # Port-channel создаётся при добавлении первого участника и наследует его настройки.
    cmds += _per_port([p.name for p in members], [f"channel-group {g} mode {mode}"])
    if desc:
        cmds += [f"interface port-channel{g}", f"  description {desc}"]
    return cmds


def pc_add(pc, ports: list) -> list[str]:
    """Добавить порты в существующий port-channel. force — порт примет настройки port-channel."""
    _check_members(ports)
    mode = "active" if pc.is_lacp else "on"
    return _per_port([p.name for p in ports], [f"channel-group {pc.group} force mode {mode}"])


def pc_remove(ports: list) -> list[str]:
    not_members = [p.name for p in ports if not p.channel]
    if not_members:
        raise ValidationError("Порты не входят в port-channel: " + ", ".join(not_members))
    return _per_port([p.name for p in ports], ["no channel-group"])


def pc_delete(pc) -> list[str]:
    return [f"no interface port-channel{pc.group}"]


# --------------------------------------------------------------------------- VLAN


def vlan_create(vid: int | str, name: str = "") -> list[str]:
    v = check_vlan_id(vid)
    cmds = [f"vlan {v}"]
    if name.strip():
        cmds.append(f"  name {check_vlan_name(name)}")
    cmds.append("exit")
    return cmds


def vlan_rename(vid: int | str, name: str) -> list[str]:
    v = check_vlan_id(vid)
    body = f"  name {check_vlan_name(name)}" if name.strip() else "  no name"
    return [f"vlan {v}", body, "exit"]


def vlan_delete(vids: list[int]) -> list[str]:
    if not vids:
        raise ValidationError("Не выбрано ни одного VLAN.")
    checked = [check_vlan_id(v) for v in vids]
    if 1 in checked:
        raise ValidationError("VLAN 1 удалить нельзя.")
    return [f"no vlan {compress_vlans(checked)}"]


# --------------------------------------------------------------------------- L3: SVI, loopback, IP


L3_IF_RE = re.compile(r"^(Vlan\d+|loopback\d+|Ethernet\d+/\d+(/\d+)?|port-channel\d+)$")
VRF_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
SVI_MTU_RANGE = (576, 9216)


def check_ip(text: str) -> str:
    """'10.0.10.1/24' или '10.0.10.1 255.255.255.0' → '10.0.10.1/24'."""
    t = " ".join(str(text).split())
    if not t:
        raise ValidationError("Не указан IP-адрес.")
    parts = t.split(" ")
    if len(parts) == 2:
        t = f"{parts[0]}/{parts[1]}"
    if "/" not in t:
        raise ValidationError(f"«{text}»: укажите маску — 10.0.10.1/24 или 10.0.10.1 255.255.255.0.")
    try:
        iface = ipaddress.IPv4Interface(t)
    except ValueError:
        raise ValidationError(f"«{text}» — не IPv4-адрес с маской (пример: 10.0.10.1/24).") from None
    ip, net = iface.ip, iface.network
    if net.prefixlen == 0 or ip.is_unspecified or ip.is_multicast or ip.is_loopback:
        raise ValidationError(f"«{text}» нельзя назначить интерфейсу.")
    if net.prefixlen < 31 and ip in (net.network_address, net.broadcast_address):
        raise ValidationError(f"{ip} — адрес сети или broadcast для /{net.prefixlen}.")
    return f"{ip}/{net.prefixlen}"


def check_ip_list(text: str) -> list[str]:
    """Список адресов через запятую, точку с запятой или с новой строки."""
    items = [x for x in re.split(r"[,;\n]+", text or "") if x.strip()]
    out = [check_ip(x) for x in items]
    if len(set(out)) != len(out):
        raise ValidationError("Адрес указан дважды.")
    return out


def check_vrf(name: str) -> str:
    name = (name or "").strip() or "default"
    if not VRF_NAME_RE.match(name):
        raise ValidationError("Имя VRF: 1–32 символа, латиница, цифры и «_ . -».")
    return name


def check_l3_names(names: list[str]) -> list[str]:
    if not names:
        raise ValidationError("Не выбрано ни одного интерфейса.")
    bad = [n for n in names if not L3_IF_RE.match(n)]
    if bad:
        raise ValidationError("Эти интерфейсы нельзя менять из программы: " + ", ".join(bad)
                              + ". mgmt0 доступен только для просмотра.")
    return names


def l3_name(kind: str, number: int | str) -> str:
    if kind == "svi":
        return f"Vlan{check_vlan_id(number)}"
    if kind == "loopback":
        try:
            n = int(str(number).strip())
        except ValueError:
            raise ValidationError(f"«{number}» — не номер loopback.") from None
        if not 0 <= n <= 1023:
            raise ValidationError("Номер loopback: 0–1023.")
        return f"loopback{n}"
    raise ValidationError(f"Неизвестный тип интерфейса: {kind}")


def _per_l3(names: list[str], body: list[str]) -> list[str]:
    cmds: list[str] = []
    for n in check_l3_names(names):
        cmds.append(f"interface {n}")
        cmds.extend(f"  {c}" for c in body)
    return cmds


def l3_create(kind: str, number: int | str, ip: str = "", description: str = "",
              vrf: str = "default", up: bool = True) -> list[str]:
    name = l3_name(kind, number)
    body: list[str] = []
    vrf = check_vrf(vrf)
    if vrf != "default":
        body.append(f"vrf member {vrf}")  # до адреса: смена VRF стирает IP-настройки
    text = check_description(description)
    if text:
        body.append(f"description {text}")
    if ip.strip():
        body.append(f"ip address {check_ip(ip)}")
    body.append("no shutdown" if up else "shutdown")
    return _per_l3([name], body)


def l3_admin(names: list[str], up: bool) -> list[str]:
    return _per_l3(names, ["no shutdown" if up else "shutdown"])


def l3_description(names: list[str], text: str) -> list[str]:
    text = check_description(text)
    return _per_l3(names, [f"description {text}" if text else "no description"])


def l3_mtu(name: str, mtu: int | str) -> list[str]:
    try:
        v = int(str(mtu).strip())
    except ValueError:
        raise ValidationError(f"MTU «{mtu}» — не число.") from None
    lo, hi = SVI_MTU_RANGE
    if not lo <= v <= hi:
        raise ValidationError(f"MTU SVI: {lo}–{hi}.")
    return _per_l3([name], [f"mtu {v}"])


def l3_addresses(name: str, cur_vrf: str, cur_primary: str | None, cur_secondaries: list[str],
                 vrf: str, primary: str, secondaries: list[str]) -> list[str]:
    """Разница между текущими и новыми VRF/адресами. primary и secondaries — уже
    проверенные check_ip строки ('' — без адреса)."""
    body: list[str] = []
    vrf = check_vrf(vrf)
    cur_vrf = cur_vrf or "default"
    if secondaries and not primary:
        raise ValidationError("Вторичные адреса возможны только при основном.")
    if primary and primary in secondaries:
        raise ValidationError(f"{primary} указан и основным, и вторичным.")
    if vrf != cur_vrf:
        body.append(f"vrf member {vrf}" if vrf != "default" else f"no vrf member {cur_vrf}")
        cur_primary, cur_secondaries = None, []  # NX-OS стирает L3-настройки при смене VRF
    # Сначала убираем лишние вторичные: основной нельзя снять, пока они есть.
    body += [f"no ip address {s} secondary" for s in cur_secondaries if s not in secondaries]
    if primary != (cur_primary or ""):
        if primary:
            body.append(f"ip address {primary}")
        elif cur_primary:
            body.append(f"no ip address {cur_primary}")
    body += [f"ip address {s} secondary" for s in secondaries if s not in cur_secondaries]
    return _per_l3([name], body) if body else []


def l3_delete(names: list[str]) -> list[str]:
    check_l3_names(names)
    bad = [n for n in names if not n.startswith(("Vlan", "loopback"))]
    if bad:
        raise ValidationError("Удалить можно только SVI и loopback. У портов снимите адрес в свойствах: "
                              + ", ".join(bad))
    return [f"no interface {n}" for n in names]


# --------------------------------------------------------------------------- статические маршруты


ROUTE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,50}$")
NEXTHOP_IF_RE = re.compile(r"^(Null0|Vlan\d+|loopback\d+|Ethernet\d+/\d+(/\d+)?|port-channel\d+|mgmt0)$")


def check_prefix(text: str) -> str:
    """'10.1.0.0/16', '10.1.0.0 255.255.0.0', 'default' → '10.1.0.0/16'."""
    t = " ".join(str(text).split())
    if t.lower() in ("default", "0/0"):
        return "0.0.0.0/0"
    parts = t.split(" ")
    if len(parts) == 2:
        t = f"{parts[0]}/{parts[1]}"
    if "/" not in t:
        raise ValidationError(f"«{text}»: укажите маску — 10.1.0.0/16, для одного хоста /32.")
    try:
        net = ipaddress.IPv4Network(t, strict=False)
    except ValueError:
        raise ValidationError(f"«{text}» — не IPv4-подсеть (пример: 10.1.0.0/16).") from None
    if str(net) != t and ipaddress.IPv4Interface(t).ip != net.network_address:
        raise ValidationError(f"«{text}» — не адрес сети. Имелось в виду {net}?")
    return str(net)


def static_route_line(prefix: str, nexthop: str = "", iface: str = "", pref: int | str | None = None,
                      name: str = "", tag: str | int = "") -> str:
    parts = [check_prefix(prefix)]
    iface = (iface or "").strip()
    nexthop = (nexthop or "").strip()
    if not iface and not nexthop:
        raise ValidationError("Укажите шлюз (next-hop), интерфейс или Null0.")
    if iface:
        if not NEXTHOP_IF_RE.match(iface):
            raise ValidationError(f"«{iface}» — не интерфейс (Vlan10, Ethernet1/48, Null0…).")
        parts.append(iface)
    if nexthop:
        if iface == "Null0":
            raise ValidationError("С Null0 шлюз не указывается.")
        try:
            nh = ipaddress.IPv4Address(nexthop)
        except ValueError:
            raise ValidationError(f"«{nexthop}» — не IPv4-адрес шлюза.") from None
        if nh.is_unspecified or nh.is_multicast or nh.is_loopback:
            raise ValidationError(f"{nh} не может быть шлюзом.")
        parts.append(str(nh))
    name = (name or "").strip()
    if name:
        if not ROUTE_NAME_RE.match(name):
            raise ValidationError("Имя маршрута: до 50 символов, латиница, цифры и «_ . -».")
        parts += ["name", name]
    tag = str(tag or "").strip()
    if tag:
        if not tag.isdigit() or int(tag) > 4294967295:
            raise ValidationError("Tag — число 0–4294967295.")
        parts += ["tag", tag]
    if pref not in (None, ""):
        try:
            p = int(str(pref).strip())
        except ValueError:
            raise ValidationError(f"Дистанция «{pref}» — не число.") from None
        if not 1 <= p <= 255:
            raise ValidationError("Административная дистанция: 1–255.")
        if p != 1:
            parts.append(str(p))
    return " ".join(parts)


def _in_vrf(vrf: str, lines: list[str]) -> list[str]:
    vrf = check_vrf(vrf)
    if vrf == "default":
        return lines
    return [f"vrf context {vrf}"] + [f"  {ln}" for ln in lines] + ["exit"]


def static_add(vrf: str, prefix: str, nexthop: str = "", iface: str = "", pref=None,
               name: str = "", tag="") -> list[str]:
    return _in_vrf(vrf, [f"ip route {static_route_line(prefix, nexthop, iface, pref, name, tag)}"])


def static_delete(routes: list) -> list[str]:
    """routes — StaticRoute из конфигурации: удаляем ровно ту строку, что в running-config."""
    if not routes:
        raise ValidationError("Не выбрано ни одного статического маршрута.")
    cmds: list[str] = []
    for vrf in dict.fromkeys(r.vrf for r in routes):
        cmds += _in_vrf(vrf, [f"no ip route {r.line}" for r in routes if r.vrf == vrf])
    return cmds


# --------------------------------------------------------------------------- L2-безопасность


PSEC_MAX_RANGE = (1, 1025)


def _storm_level(text: str) -> str:
    try:
        v = float(str(text).replace(",", ".").strip())
    except ValueError:
        raise ValidationError(f"Storm control: «{text}» — не число (процент полосы, например 1 или 0.5).") from None
    if not 0 <= v <= 100:
        raise ValidationError("Storm control: уровень 0–100 % полосы.")
    return f"{v:.2f}"


def port_protection(ports: list, current: dict, changes: dict, features: set[str]) -> list[str]:
    """ports — Port из снимка; current — PortSec по имени порта; changes — только поля,
    которые нужно привести к заданному значению (отсутствующий ключ — не менять).
    Для каждого порта отправляются только реально отличающиеся настройки."""
    from .security import PSEC_VIOLATIONS, PortSec

    if not ports:
        raise ValidationError("Не выбрано ни одного порта.")
    bad = [p.name for p in ports if not EDITABLE_PORT_RE.match(p.name)]
    if bad:
        raise ValidationError("Эти интерфейсы нельзя менять: " + ", ".join(bad))
    members = [p.name for p in ports if p.channel]
    if members:
        raise ValidationError("Участники port-channel настраиваются через сам port-channel: " + ", ".join(members))
    routed = [p.name for p in ports if p.mode == "routed"]
    if routed:
        raise ValidationError("Защита L2 не применяется к routed-портам: " + ", ".join(routed))
    storm = {k: (_storm_level(v) if str(v).strip() else "") for k, v in changes.get("storm", {}).items()}
    if "psec_max" in changes and changes["psec_max"] is not None:
        lo, hi = PSEC_MAX_RANGE
        if not lo <= int(changes["psec_max"]) <= hi:
            raise ValidationError(f"Port-security: максимум MAC {lo}–{hi}.")
    if changes.get("psec_violation", "") not in ("",) + PSEC_VIOLATIONS:
        raise ValidationError("Port-security: неизвестное действие при нарушении.")

    cmds: list[str] = []
    need_psec = need_dhcp = False
    for p in ports:
        ps = current.get(p.name) or PortSec(p.name)
        body: list[str] = []
        if "stp_type" in changes:
            want = changes["stp_type"]
            if want == "edge" and p.mode == "trunk":
                want = "edge trunk"
            if want != ps.stp_type:
                body.append(f"spanning-tree port type {want}" if want else "no spanning-tree port type")
        for key in ("bpduguard", "bpdufilter"):
            if key in changes and changes[key] != getattr(ps, key):
                want = changes[key]
                body.append(f"spanning-tree {key} {want}" if want else f"no spanning-tree {key}")
        if "guard" in changes and changes["guard"] != ps.guard:
            body.append(f"spanning-tree guard {changes['guard']}" if changes["guard"] else "no spanning-tree guard")
        for kind, level in storm.items():
            cur = ps.storm.get(kind, "")
            if level != (f"{float(cur):.2f}" if cur else ""):
                body.append(f"storm-control {kind} level {level}" if level else f"no storm-control {kind} level")
        psec_on = changes.get("psec", ps.psec)
        if psec_on and not ps.psec:
            body.append("switchport port-security")
            need_psec = True
        if psec_on:
            if "psec_max" in changes:
                want = changes["psec_max"] or 1
                if want != ps.max_macs:
                    body.append(f"switchport port-security maximum {want}")
            if "psec_violation" in changes:
                want = changes["psec_violation"] or "shutdown"
                if want != ps.violation:
                    body.append(f"switchport port-security violation {want}")
            if "psec_sticky" in changes and changes["psec_sticky"] != ps.psec_sticky:
                body.append(("" if changes["psec_sticky"] else "no ") + "switchport port-security mac-address sticky")
        elif ps.psec:
            body.append("no switchport port-security")
        for key, line in (("dhcp_trust", "ip dhcp snooping trust"), ("arp_trust", "ip arp inspection trust")):
            if key in changes and changes[key] != getattr(ps, key):
                body.append(line if changes[key] else f"no {line}")
                need_dhcp = need_dhcp or changes[key]
        if body:
            cmds.append(f"interface {p.name}")
            cmds += [f"  {c}" for c in body]
    pre = []
    if need_psec and "port-security" not in features:
        pre.append("feature port-security")
    if need_dhcp and "dhcp" not in features:
        pre.append("feature dhcp")
    return pre + cmds


def err_recover(ports: list[str]) -> list[str]:
    """Вывести порт из err-disabled: shutdown / no shutdown."""
    return _per_port(ports, ["shutdown", "no shutdown"])


STP_MODES = {"rapid-pvst": "Rapid PVST+ (по умолчанию)", "mst": "MST"}


def stp_priority(vlans: list[int], priority: int | None) -> list[str]:
    """priority=None — вернуть значение по умолчанию (32768)."""
    if not vlans:
        raise ValidationError("Не выбрано ни одного VLAN.")
    spec = compress_vlans([check_vlan_id(v) for v in vlans])
    if priority is None:
        return [f"no spanning-tree vlan {spec} priority"]
    if priority % 4096 or not 0 <= priority <= 61440:
        raise ValidationError("Приоритет моста: 0–61440, кратно 4096.")
    return [f"spanning-tree vlan {spec} priority {priority}"]


def stp_globals(cur, mode: str, bpduguard_default: bool, bpdufilter_default: bool,
                loopguard_default: bool, causes: set[str], interval: int) -> list[str]:
    from .security import ERRDISABLE_CAUSES

    cmds: list[str] = []
    if mode not in STP_MODES:
        raise ValidationError(f"Неизвестный режим STP: {mode}")
    if mode != cur.stp_mode:
        cmds.append(f"spanning-tree mode {mode}")
    for flag, old, line in (
        (bpduguard_default, cur.bpduguard_default, "spanning-tree port type edge bpduguard default"),
        (bpdufilter_default, cur.bpdufilter_default, "spanning-tree port type edge bpdufilter default"),
        (loopguard_default, cur.loopguard_default, "spanning-tree loopguard default"),
    ):
        if flag != old:
            cmds.append(line if flag else f"no {line}")
    unknown = set(causes) - set(ERRDISABLE_CAUSES)
    if unknown:
        raise ValidationError("Неизвестные причины errdisable: " + ", ".join(sorted(unknown)))
    for c in sorted(set(causes) - cur.errdisable_causes):
        cmds.append(f"errdisable recovery cause {c}")
    for c in sorted(cur.errdisable_causes - set(causes)):
        cmds.append(f"no errdisable recovery cause {c}")
    if not 30 <= int(interval) <= 65535:
        raise ValidationError("Интервал восстановления: 30–65535 секунд.")
    if int(interval) != cur.errdisable_interval:
        cmds.append(f"errdisable recovery interval {int(interval)}")
    return cmds


def dhcp_settings(cur, snooping: bool, vlans: list[int], arp_vlans: list[int]) -> list[str]:
    """DHCP snooping и Dynamic ARP Inspection: только разница с текущей конфигурацией."""
    vlans = [check_vlan_id(v) for v in vlans]
    arp_vlans = [check_vlan_id(v) for v in arp_vlans]
    cmds: list[str] = []
    if snooping != cur.dhcp_snooping:
        cmds.append("ip dhcp snooping" if snooping else "no ip dhcp snooping")
    for new, old, line in ((vlans, cur.dhcp_vlans, "ip dhcp snooping vlan"),
                           (arp_vlans, cur.arp_vlans, "ip arp inspection vlan")):
        add = sorted(set(new) - set(old))
        rem = sorted(set(old) - set(new))
        if add:
            cmds.append(f"{line} {compress_vlans(add)}")
        if rem:
            cmds.append(f"no {line} {compress_vlans(rem)}")
    if cmds and "dhcp" not in cur.features:
        cmds.insert(0, "feature dhcp")
    return cmds


def static_mac_add(mac: str, vlan: int | str, iface: str) -> list[str]:
    from .security import normalize_mac

    try:
        m = normalize_mac(mac)
    except ValueError:
        raise ValidationError(f"«{mac}» — не MAC-адрес.") from None
    if int(m[:2], 16) & 1:
        raise ValidationError(f"{m} — групповой (multicast) адрес, его нельзя закрепить за портом.")
    if m == "0000.0000.0000":
        raise ValidationError("Нулевой MAC-адрес.")
    check_ports([iface])
    return [f"mac address-table static {m} vlan {check_vlan_id(vlan)} interface {iface}"]


def static_mac_delete(entries: list[tuple[str, int | str, str]]) -> list[str]:
    if not entries:
        raise ValidationError("Не выбрано ни одного статического адреса.")
    return ["no " + static_mac_add(mac, vlan, iface)[0] for mac, vlan, iface in entries]


def merge_blocks(cmds: list[str]) -> list[str]:
    """Убирает повторный `interface X`, если предыдущий блок был о том же интерфейсе."""
    out: list[str] = []
    current = None
    for c in cmds:
        if not c.startswith(" "):
            if c.startswith("interface ") and c == current:
                continue
            current = c if c.startswith("interface ") else None
        out.append(c)
    return out


def strip_indent(cmds: list[str]) -> list[str]:
    """Отступы только для читаемости в окне подтверждения; на коммутатор — без них."""
    return [c.strip() for c in cmds]
