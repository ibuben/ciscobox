"""Предупреждения перед изменениями (без Qt — используются окнами и тестами)."""

from __future__ import annotations

import ipaddress

from . import commands as C
from .model import L3Interface, Port, PortChannel, Routing, Snapshot, StaticRoute, Vlan


def neighbor_lines(ports: list[Port], snap: Snapshot) -> list[str]:
    nbrs = snap.neighbors_by_port()
    return [f"{p.name} ↔ {n.short}" for p in ports for n in nbrs.get(p.name, [])]


def neighbors(ports: list[Port], snap: Snapshot) -> list[str]:
    linked = neighbor_lines(ports, snap)
    return [f"Соседи по LLDP: {'; '.join(linked)}"] if linked else []


def admin(ports: list[Port], up: bool) -> list[str]:
    if up:
        return []
    out = []
    live = [p.name for p in ports if p.state == "connected"]
    trunks = [p.name for p in ports if p.mode == "trunk" or p.name.startswith("port-channel")]
    if live:
        out.append(f"Порты с активным линком будут отключены: {', '.join(live)}")
    if trunks:
        out.append(f"Среди них trunk/port-channel ({', '.join(trunks)}) — "
                   "возможна потеря связи с сегментом или с самим коммутатором.")
    return out


def access(ports: list[Port], vlan: int | str, vlans: list[Vlan]) -> list[str]:
    out = []
    trunks = [p.name for p in ports if p.mode == "trunk"]
    if trunks:
        out.append(f"Порты {', '.join(trunks)} сейчас trunk и станут access — "
                   "все VLAN, кроме выбранного, на них пропадут.")
    try:
        exists = int(vlan) in {v.id for v in vlans}
    except ValueError:
        exists = True
    if not exists:
        out.append(f"VLAN {vlan} не существует на коммутаторе — порт не будет передавать "
                   "трафик, пока VLAN не создан.")
    return out


def trunk(ports: list[Port], action: str) -> list[str]:
    out = []
    if action == C.TRUNK_REPLACE and any(p.mode == "trunk" for p in ports):
        out.append("Список разрешённых VLAN будет ЗАМЕНЁН. VLAN, которых нет в новом списке, "
                   "перестанут проходить через порт. Если нужно просто добавить VLAN — "
                   "выберите действие «Добавить».")
    if action == C.TRUNK_REMOVE:
        out.append("Указанные VLAN перестанут проходить через порт.")
    to_trunk = [p.name for p in ports if p.mode == "access"]
    if to_trunk:
        out.append(f"Порты {', '.join(to_trunk)} сейчас access и станут trunk.")
    return out


def mtu(ports: list[Port], new: int, snap: Snapshot) -> list[str]:
    out = []
    lowering = [p.name for p in ports if p.mtu and p.mtu > new]
    if lowering:
        out.append(f"MTU уменьшается на {', '.join(lowering)}: jumbo-кадры (iSCSI, NFS, vMotion "
                   "и т.п.) через эти порты перестанут проходить.")
    linked = neighbor_lines(ports, snap)
    if linked:
        out.append("Проверьте такой же MTU на соседях: " + "; ".join(linked))
    pcs = [p.name for p in ports if p.name.startswith("port-channel")]
    if pcs:
        out.append(f"MTU {', '.join(pcs)} применится ко всем его участникам.")
    if not snap.jumbo_mtu_known:
        out.append(f"Не удалось прочитать system jumbomtu, использовано значение по умолчанию {snap.jumbo_mtu}.")
    return out


def vlan_delete(vlans: list[Vlan]) -> list[str]:
    return [f"VLAN {v.id} ({v.name}) используется на портах: {v.ports}. "
            "Access-порты этого VLAN перестанут передавать трафик."
            for v in vlans if v.ports.strip()]


def pc_create(members: list[Port], mode: str, commands: list[str], snap: Snapshot) -> list[str]:
    out = []
    if "feature lacp" in commands:
        out.append("Будет включена функция LACP (feature lacp).")
    live = [p.name for p in members if p.state == "connected"]
    if live:
        out.append(f"Активные порты ({', '.join(live)}) кратковременно потеряют связь при сборке.")
    if mode == "on":
        out.append("Статический режим без LACP: если сосед не настроен так же, возможна петля "
                   "или потеря трафика. По возможности используйте LACP active.")
    else:
        out.append("Сосед должен быть настроен на LACP для тех же портов, иначе порты уйдут "
                   "в suspended/individual.")
    return out + neighbors(members, snap)


def pc_members(pc: PortChannel, snap: Snapshot) -> list[Port]:
    by_name = {p.name: p for p in snap.ports}
    return [by_name[m] for m, _ in pc.members if m in by_name]


def pc_delete(pc: PortChannel, snap: Snapshot) -> list[str]:
    members = pc_members(pc, snap)
    out = [f"{pc.name} будет удалён вместе с настройками (VLAN, описание, MTU)."]
    if members:
        out.append("Участники выйдут из бандла: " + ", ".join(p.name for p in members))
    if pc.is_up:
        out.append(f"{pc.name} сейчас активен — трафик через него прервётся.")
    return out + neighbors(members, snap)


# --------------------------------------------------------------------------- L3 / IP


def session_loss(items: list[L3Interface], host: str) -> list[str]:
    hit = [i.name for i in items if any(a.address == host for a in i.addresses)]
    if hit:
        return [f"Программа подключена к {host} — это адрес {', '.join(hit)}. "
                "После изменения связь с коммутатором пропадёт."]
    return []


def overlaps(name: str, cidrs: list[str], vrf: str, snap: Snapshot) -> list[str]:
    out = []
    for c in cidrs:
        net = ipaddress.IPv4Interface(c).network
        for other in snap.l3:
            if other.name == name or (other.vrf or "default") != (vrf or "default"):
                continue
            for a in other.addresses:
                if net.overlaps(ipaddress.IPv4Interface(a.cidr).network):
                    out.append(f"{c} пересекается с {a.cidr} на {other.name} (VRF {other.vrf}) — "
                               "NX-OS такой адрес не примет.")
    return out


def l3_admin(items: list[L3Interface], up: bool, host: str) -> list[str]:
    if up:
        return []
    out = []
    live = [i.name for i in items if i.is_up and i.addresses]
    if live:
        out.append(f"Перестанут работать адреса на: {', '.join(live)} — "
                   "хосты, для которых это шлюз, потеряют маршрутизацию.")
    return out + session_loss(items, host)


def l3_delete(items: list[L3Interface], host: str) -> list[str]:
    out = []
    with_ip = [f"{i.name} ({i.addr_summary})" for i in items if i.addresses]
    if with_ip:
        out.append("Будут удалены интерфейсы с адресами: " + "; ".join(with_ip))
    return out + session_loss(items, host)


def l3_change(it: L3Interface, vrf: str, cidrs: list[str], snap: Snapshot, host: str) -> list[str]:
    out = []
    if (vrf or "default") != (it.vrf or "default"):
        out.append(f"Смена VRF ({it.vrf} → {vrf}): NX-OS сбрасывает все IP-настройки интерфейса, "
                   "адреса будут назначены заново.")
    removed = [a for a in it.addresses if a.cidr not in cidrs]
    if removed:
        out.append("Будут сняты адреса: " + ", ".join(a.cidr for a in removed))
    if any(a.address == host for a in removed) or ((vrf or "default") != (it.vrf or "default")
                                                   and any(a.address == host for a in it.addresses)):
        out += session_loss([it], host)
    return out + overlaps(it.name, [c for c in cidrs if c not in {a.cidr for a in it.addresses}], vrf, snap)


def l3_create(name: str, cidr: str, vrf: str, snap: Snapshot) -> list[str]:
    out = []
    if name in {i.name for i in snap.l3}:
        out.append(f"{name} уже существует — будут изменены его настройки.")
    if name.startswith("Vlan"):
        vid = int(name[4:])
        if vid not in {v.id for v in snap.vlans}:
            out.append(f"VLAN {vid} не создан — SVI будет в состоянии down, пока VLAN нет "
                       "или в нём нет активных портов.")
        if snap.svi_enabled is False:
            out.append("Будет включена функция feature interface-vlan.")
    if cidr:
        out += overlaps(name, [cidr], vrf, snap)
    return out


# --------------------------------------------------------------------------- маршруты


def connection_vrf(snap: Snapshot, host: str) -> str:
    """VRF интерфейса, через адрес которого подключена программа."""
    for i in snap.l3:
        if any(a.address == host for a in i.addresses):
            return i.vrf
    return "default"


def route_add(vrf: str, prefix: str, nexthop: str, routing: Routing, snap: Snapshot,
              host: str, client_ip: str) -> list[str]:
    out = []
    net = ipaddress.IPv4Network(prefix)
    same = [s for s in routing.statics if s.vrf == vrf and ipaddress.IPv4Network(s.prefix, strict=False) == net]
    if any(s.nexthop.split("/")[0] == nexthop for s in same if nexthop):
        out.append(f"Маршрут {prefix} через {nexthop} уже есть.")
    elif same:
        out.append(f"Для {prefix} уже есть статический маршрут ({', '.join(s.target for s in same)}). "
                   "Старый не удаляется: при одинаковой дистанции трафик разделится между шлюзами (ECMP).")
    if nexthop and not routing.lookup(nexthop, vrf, allow_default=False):
        out.append(f"Шлюз {nexthop} недостижим в VRF {vrf} (нет подходящей подсети, кроме маршрута "
                   "по умолчанию) — маршрут, скорее всего, будет неактивен.")
    elif nexthop:
        via = routing.lookup(nexthop, vrf, allow_default=False)
        if via and not any(r.proto_base in ("direct", "local") for r in via):
            out.append(f"Шлюз {nexthop} не в подключённой подсети — NX-OS разрешит его рекурсивно "
                       f"через {via[0].prefix}.")
    if client_ip and vrf == connection_vrf(snap, host):
        try:
            if ipaddress.IPv4Address(client_ip) in net:
                cur = routing.lookup(client_ip, vrf)
                if not cur or cur[0].network.prefixlen <= net.prefixlen:
                    out.append(f"Ваш ПК ({client_ip}) попадает в {prefix}: ответы коммутатора пойдут "
                               "по новому маршруту. Если шлюз неверный — связь пропадёт.")
        except ValueError:
            pass
    return out


def route_delete(statics: list[StaticRoute], routing: Routing, snap: Snapshot,
                 host: str, client_ip: str) -> list[str]:
    out = []
    defaults = [s for s in statics if s.prefix in ("0.0.0.0/0", "0.0.0.0/0.0.0.0")]
    if defaults:
        out.append("Удаляется маршрут по умолчанию (VRF " + ", ".join(s.vrf for s in defaults)
                   + ") — пропадёт доступ во все сети, которых нет в таблице.")
    vrf = connection_vrf(snap, host)
    if client_ip:
        used = routing.lookup(client_ip, vrf)
        hit = [s for s in statics if s.vrf == vrf
               and any(r.is_static and routing.static_for(r) is s for r in used)]
        if hit:
            out.append(f"Связь с вашим ПК ({client_ip}) идёт через {hit[0].prefix} → {hit[0].target}. "
                       "После удаления программа потеряет связь с коммутатором.")
    return out


# --------------------------------------------------------------------------- L2-безопасность


def port_vlans(p: Port) -> set[int]:
    """VLAN, которые несёт порт."""
    if p.mode == "access":
        return {p.access_vlan or 1}
    if p.mode == "trunk":
        spec = (p.trunk_vlans or "1-4094").replace(" ", "")
        if spec.lower() in ("none", ""):
            return set()
        if spec.lower() == "all":
            spec = "1-4094"
        return set(C.parse_vlan_list(spec)) if spec else set()
    return set()


def _switch_neighbors(ports: list[Port], snap: Snapshot) -> list[str]:
    """Порты, за которыми по LLDP виден коммутатор (capability B — bridge)."""
    nbrs = snap.neighbors_by_port()
    out = []
    for p in ports:
        for n in nbrs.get(p.name, []):
            if "B" in (n.capabilities or "").upper():
                out.append(f"{p.name} ↔ {n.short}")
    return out


def protection(ports: list[Port], changes: dict, sec, snap: Snapshot) -> list[str]:
    out = []
    switches = _switch_neighbors(ports, snap)
    uplinks = [p.name for p in ports if p.mode == "trunk" or p.name.startswith("port-channel")]
    if changes.get("stp_type") == "edge" and (switches or uplinks):
        out.append("Edge-порт пропускает проверку STP при подъёме линка. На линке к другому коммутатору "
                   f"({'; '.join(switches) or ', '.join(uplinks)}) это может создать петлю.")
    if changes.get("bpduguard") == "enable" and switches:
        out.append("BPDU Guard выключит порт, как только с него придёт BPDU, а за ним коммутатор: "
                   + "; ".join(switches) + ". Порт сразу уйдёт в err-disabled.")
    if changes.get("bpdufilter") == "enable":
        out.append("BPDU Filter отключает STP на порту: петля через этот порт не будет обнаружена.")
    if changes.get("guard") == "root" and any(p.name in {s.split(' ')[0] for s in switches} for p in ports):
        out.append("Root Guard: если сосед объявит себя корнем STP, порт перейдёт в root-inconsistent "
                   "и перестанет передавать трафик.")
    if changes.get("psec"):
        risky = switches or uplinks
        if risky:
            out.append("Port-security на аплинке/транке: за ним много MAC-адресов, порт почти наверняка "
                       f"сработает на нарушение ({'; '.join(switches) or ', '.join(uplinks)}).")
        mx = changes.get("psec_max") or 1
        viol = changes.get("psec_violation") or "shutdown"
        if viol == "shutdown":
            out.append(f"При появлении больше {mx} MAC на порту он будет выключен (err-disabled). "
                       "Включить обратно — действие «Восстановить err-disabled» или errdisable recovery.")
    for kind, level in changes.get("storm", {}).items():
        try:
            if str(level).strip() and float(str(level).replace(",", ".")) < 0.5 and kind != "unicast":
                out.append(f"Storm control {kind} {level}% — очень низкий порог: под него может попасть "
                           "обычный служебный трафик (ARP, DHCP, протоколы маршрутизации).")
        except ValueError:
            pass
    if changes.get("dhcp_trust") is False and sec.dhcp_snooping:
        was = [p.name for p in ports if sec.port(p.name).dhcp_trust]
        if was:
            out.append(f"Порты {', '.join(was)} станут недоверенными: если через них приходят ответы "
                       "DHCP-сервера, клиенты в VLAN со snooping перестанут получать адреса.")
    return out


def dhcp_untrusted_vlans(vlans: list[int], ports: list[Port], sec) -> list[int]:
    """VLAN со snooping, в которых нет ни одного доверенного порта."""
    trusted = [p for p in ports if not p.channel and sec.port(p.name).dhcp_trust]
    carried = set().union(*(port_vlans(p) for p in trusted)) if trusted else set()
    return [v for v in vlans if v not in carried]


def dhcp_change(sec, snooping: bool, vlans: list[int], arp_vlans: list[int], snap: Snapshot,
                host: str) -> list[str]:
    out = []
    new_vlans = sorted(set(vlans) - (set(sec.dhcp_vlans) if sec.dhcp_snooping else set()))
    if snooping and vlans:
        bad = dhcp_untrusted_vlans(vlans, snap.ports, sec)
        if bad:
            out.append(f"В VLAN {C.compress_vlans(bad)} нет доверенного (trust) порта: ответы DHCP-сервера "
                       "будут отбрасываться, клиенты перестанут получать адреса. Отметьте порт к серверу "
                       "или аплинк как доверенный в окне «Защита портов» (если сервер или relay не на "
                       "этом коммутаторе).")
    if new_vlans and snooping:
        out.append("Таблица DHCP binding заполнится только по мере продления аренды клиентами.")
    new_arp = sorted(set(arp_vlans) - set(sec.arp_vlans))
    if new_arp:
        out.append(f"ARP Inspection в VLAN {C.compress_vlans(new_arp)}: ARP от хостов без записи в DHCP binding "
                   "(статические IP, принтеры, серверы, шлюзы за недоверенными портами) будет отбрасываться — "
                   "они потеряют связь. ARP ACL программа не настраивает.")
        for i in snap.l3:
            if i.name.startswith("Vlan") and int(i.name[4:]) in new_arp and any(a.address == host for a in i.addresses):
                out.append(f"Программа подключена через {i.name} ({host}) — если ваш ПК со статическим "
                           "адресом, связь с коммутатором пропадёт.")
        if not snooping or not set(new_arp) <= set(vlans):
            out.append("ARP Inspection без DHCP snooping в этих VLAN отбросит почти весь ARP.")
    if not snooping and sec.dhcp_snooping and sec.arp_vlans and arp_vlans:
        out.append("DHCP snooping выключается, а ARP Inspection остаётся — binding-таблица перестанет "
                   "обновляться.")
    return out


def stp_change(sec, stp: list, mode: str, vlans: list[int], priority: int | None) -> list[str]:
    out = []
    if mode != sec.stp_mode:
        out.append(f"Смена режима STP ({sec.stp_mode} → {mode}) перестраивает топологию во всех VLAN: "
                   "перерыв связи на несколько секунд, а при несовпадении режима с соседями — дольше.")
    if vlans:
        by = {s.vlan: s for s in stp}
        new_root = [v for v in vlans if v in by and not by[v].is_root and priority is not None
                    and priority + v < by[v].root_priority]
        lose_root = [v for v in vlans if v in by and by[v].is_root and (priority or 32768) > sec.priority(v)]
        if new_root:
            out.append(f"Коммутатор станет корнем STP во VLAN {C.compress_vlans(new_root)} — топология "
                       "перестроится, трафик может пойти другими путями.")
        if lose_root:
            out.append(f"Коммутатор может перестать быть корнем во VLAN {C.compress_vlans(lose_root)}.")
    return out


def static_mac(mac: str, vlan: int, iface: str, entries: list) -> list[str]:
    """entries — текущая MAC-таблица: где этот адрес виден сейчас."""
    out = []
    seen = [e for e in entries if e.mac == mac and e.vlan == str(vlan) and e.port != iface]
    if seen:
        out.append(f"Сейчас {mac} виден на {', '.join(e.port for e in seen)}. После закрепления кадры к нему "
                   f"пойдут только в {iface} — если устройство не там, оно станет недоступно.")
    return out
