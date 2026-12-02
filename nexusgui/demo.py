"""Демо-коммутатор: имитирует Nexus 3064PQ в памяти.

Отдаёт JSON в том же формате, что NX-OS 7.0(3)I7, и понимает команды,
которые генерирует программа. Нужен для работы GUI без железа и для тестов.
"""

from __future__ import annotations

import re

from .commands import compress_vlans
from .transport import CommandError, Transport

ALL_VLANS = set(range(1, 4095))


def _expand(spec: str) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out


class DemoTransport(Transport):
    description = "Демо-режим (без коммутатора)"

    def __init__(self):
        self.vlans: dict[int, str] = {1: "default", 10: "users", 20: "servers", 30: "voip", 99: "mgmt"}
        self.ports: dict[str, dict] = {}
        for i in range(1, 49):
            self.ports[f"Ethernet1/{i}"] = dict(
                desc="", shutdown=False, mode="access", access=1, native=1,
                allowed=set(ALL_VLANS), link=i % 3 != 0, type="10Gbase-SR", speed="10G",
            )
        for i in range(49, 53):
            self.ports[f"Ethernet1/{i}"] = dict(
                desc="", shutdown=False, mode="trunk", access=1, native=1,
                allowed=set(ALL_VLANS), link=i < 51, type="QSFP-40G-SR4", speed="40G",
            )
        p = self.ports
        p["Ethernet1/1"].update(desc="srv-web-01", access=20)
        p["Ethernet1/2"].update(desc="srv-web-02", access=20)
        p["Ethernet1/5"].update(desc="pc-buh", access=10)
        p["Ethernet1/7"].update(shutdown=True, desc="unused")
        p["Ethernet1/49"].update(desc="uplink-core1", allowed={1, 10, 20, 30, 99}, native=99)
        p["Ethernet1/50"].update(desc="uplink-core2", allowed={1, 10, 20, 30, 99}, native=99)
        self.saved = True

    # ------------------------------------------------------------------ show

    def show(self, commands: list[str]) -> list[dict]:
        out = []
        for c in commands:
            c = c.strip()
            if c == "show version":
                out.append({"host_name": "demo-sw1", "chassis_id": "Nexus3000 C3064PQ Chassis",
                            "nxos_ver_str": "7.0(3)I7(9)"})
            elif c == "show interface status":
                out.append(self._status())
            elif c == "show interface switchport":
                out.append(self._switchport())
            elif c == "show vlan brief":
                out.append(self._vlan_brief())
            elif c == "show mac address-table":
                out.append(self._mac_table())
            elif c == "show lldp neighbors detail":
                out.append(self._lldp())
            else:
                raise CommandError(c, "% Invalid command (демо)")
        return out

    def _status(self) -> dict:
        rows = [{"interface": "mgmt0", "name": "--", "state": "connected", "vlan": "routed",
                 "duplex": "full", "speed": "1000", "type": "--"}]
        for name, p in self.ports.items():
            state = "disabled" if p["shutdown"] else "connected" if p["link"] else "notconnect"
            row = {"interface": name, "state": state,
                   "vlan": "trunk" if p["mode"] == "trunk" else str(p["access"]),
                   "duplex": "full" if state == "connected" else "auto",
                   "speed": p["speed"] if state == "connected" else "auto", "type": p["type"]}
            if p["desc"]:
                row["name"] = p["desc"]
            rows.append(row)
        return {"TABLE_interface": {"ROW_interface": rows}}

    def _switchport(self) -> dict:
        rows = []
        for name, p in self.ports.items():
            rows.append({
                "interface": name, "switchport": "Enabled", "oper_mode": p["mode"],
                "access_vlan": str(p["access"]), "native_vlan": str(p["native"]),
                "trunk_vlans": compress_vlans(sorted(p["allowed"])) if p["allowed"] else "none",
            })
        return {"TABLE_interface": {"ROW_interface": rows}}

    def _vlan_brief(self) -> dict:
        rows = []
        for vid, name in sorted(self.vlans.items()):
            members = [n for n, p in self.ports.items()
                       if (p["mode"] == "access" and p["access"] == vid)
                       or (p["mode"] == "trunk" and vid in p["allowed"])]
            rows.append({"vlanshowbr-vlanid": vid, "vlanshowbr-vlanid-utf": vid,
                         "vlanshowbr-vlanname": name, "vlanshowbr-vlanstate": "active",
                         "vlanshowbr-shutstate": "noshutdown",
                         "vlanshowplist-ifidx": ",".join(members)})
        return {"TABLE_vlanbriefxbrief": {"ROW_vlanbriefxbrief": rows}}

    def _up(self, name: str) -> bool:
        p = self.ports[name]
        return p["link"] and not p["shutdown"]

    def _mac_table(self) -> dict:
        rows = [{"disp_mac_addr": "0000.0c9f.f00a", "disp_type": "*", "disp_vlan": "-",
                 "disp_is_static": "enabled", "disp_age": "-", "disp_is_secure": "disabled",
                 "disp_is_ntfy": "disabled", "disp_port": "sup-eth1(R)"}]
        for i, (name, p) in enumerate(self.ports.items(), 1):
            if not self._up(name):
                continue
            if p["mode"] == "access":
                vlans_macs = [(p["access"], 1)]
            else:  # за аплинком — много адресов в разных VLAN
                vlans_macs = [(v, 3) for v in sorted(p["allowed"]) if v in self.vlans][:5]
            for vlan, count in vlans_macs:
                for k in range(count):
                    mac = f"00{i:02x}.{vlan:04x}.{0xa000 + k:04x}"
                    rows.append({"disp_mac_addr": mac, "disp_type": "*", "disp_vlan": str(vlan),
                                 "disp_is_static": "disabled", "disp_age": "0",
                                 "disp_is_secure": "disabled", "disp_is_ntfy": "disabled",
                                 "disp_port": name})
        return {"TABLE_mac_address": {"ROW_mac_address": rows}}

    def _lldp(self) -> dict:
        nbrs = [
            ("Ethernet1/49", "core1.example.local", "Ethernet1/1", "to-demo-sw1", "10.0.0.1",
             "B, R", "Cisco Nexus Operating System (NX-OS) Software 9.3(10)"),
            ("Ethernet1/50", "core2.example.local", "Ethernet1/1", "to-demo-sw1", "10.0.0.2",
             "B, R", "Cisco Nexus Operating System (NX-OS) Software 9.3(10)"),
            ("Ethernet1/1", "srv-web-01", "ens1f0", "", "not advertised", "S", "Ubuntu 22.04"),
            ("Ethernet1/2", "srv-web-02", "ens1f0", "", "not advertised", "S", "Ubuntu 22.04"),
        ]
        rows = []
        for local, name, port, desc, mgmt, caps, sysdesc in nbrs:
            if not self._up(local):
                continue
            rows.append({"chassis_type": "Mac Address", "chassis_id": f"00aa.bb{len(rows):02x}.0001",
                         "port_type": "Interface Name", "port_id": port,
                         "l_port_id": local.replace("Ethernet", "Eth"), "port_desc": desc,
                         "sys_name": name, "sys_desc": sysdesc, "ttl": 120,
                         "system_capability": caps, "enabled_capability": caps,
                         "mgmt_addr_type": "IPV4", "mgmt_addr": mgmt, "vlan_id": "not advertised"})
        return {"TABLE_nbor_detail": {"ROW_nbor_detail": rows}}

    # ------------------------------------------------------------------ configure

    def configure(self, commands: list[str]) -> None:
        iface: dict | None = None
        vlan: int | None = None
        for raw in commands:
            c = raw.strip()
            m = re.fullmatch(r"interface (\S+)", c)
            if m:
                if m.group(1) not in self.ports:
                    raise CommandError(c, "% Invalid interface")
                iface, vlan = self.ports[m.group(1)], None
                continue
            m = re.fullmatch(r"vlan (\d+)", c)
            if m:
                vlan, iface = int(m.group(1)), None
                self.vlans.setdefault(vlan, f"VLAN{vlan:04d}")
                continue
            m = re.fullmatch(r"no vlan ([\d,\-]+)", c)
            if m:
                for v in _expand(m.group(1)):
                    self.vlans.pop(v, None)
                continue
            if c in ("exit", "end"):
                iface = vlan = None
                continue
            if vlan is not None:
                m = re.fullmatch(r"name (\S+)", c)
                if m:
                    self.vlans[vlan] = m.group(1)
                elif c == "no name":
                    self.vlans[vlan] = f"VLAN{vlan:04d}"
                else:
                    raise CommandError(c, "% Invalid command")
                continue
            if iface is None:
                raise CommandError(c, "% Invalid command")
            self._iface_cmd(iface, c)
        self.saved = False

    def _iface_cmd(self, p: dict, c: str) -> None:
        if c == "shutdown":
            p["shutdown"] = True
        elif c == "no shutdown":
            p["shutdown"] = False
        elif c == "no description":
            p["desc"] = ""
        elif c.startswith("description "):
            p["desc"] = c[len("description "):]
        elif c == "switchport":
            pass
        elif c in ("switchport mode access", "switchport mode trunk"):
            p["mode"] = c.split()[-1]
        elif m := re.fullmatch(r"switchport access vlan (\d+)", c):
            p["access"] = int(m.group(1))
        elif m := re.fullmatch(r"switchport trunk native vlan (\d+)", c):
            p["native"] = int(m.group(1))
        elif m := re.fullmatch(r"switchport trunk allowed vlan (add |remove )?(\S+)", c):
            op, spec = (m.group(1) or "").strip(), m.group(2)
            vs = ALL_VLANS if spec == "all" else set() if spec == "none" else _expand(spec)
            if op == "add":
                p["allowed"] |= vs
            elif op == "remove":
                p["allowed"] -= vs
            else:
                p["allowed"] = set(vs)
        else:
            raise CommandError(c, "% Invalid command")

    def save_config(self) -> str:
        self.saved = True
        return "Copy complete."
