"""Построение и проверка команд конфигурации NX-OS.

Все функции возвращают список CLI-команд или бросают ValidationError
с понятным сообщением. GUI показывает эти команды пользователю перед отправкой.
"""

from __future__ import annotations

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


def strip_indent(cmds: list[str]) -> list[str]:
    """Отступы только для читаемости в окне подтверждения; на коммутатор — без них."""
    return [c.strip() for c in cmds]
