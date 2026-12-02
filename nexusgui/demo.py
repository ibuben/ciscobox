"""Демо-коммутатор: имитирует Nexus 3064PQ в памяти.

Отдаёт JSON в том же формате, что NX-OS 7.0(3)I7, понимает команды, которые
генерирует программа, и повторяет основные ограничения NX-OS. Нужен для работы
GUI без железа и для тестов.
"""

from __future__ import annotations

import re
from datetime import datetime

from .commands import compress_vlans
from .transport import CommandError, Transport

ALL_VLANS = set(range(1, 4095))
SPEED_KBIT = {"10G": 10_000_000, "40G": 40_000_000}
SWITCHPORT_CMDS = ("switchport mode", "switchport access", "switchport trunk")


def _expand(spec: str) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out


def _eth(i: int, **kw) -> dict:
    p = dict(desc="", shutdown=False, mode="access", access=1, native=1, allowed=set(ALL_VLANS),
             link=True, type="10Gbase-SR", speed="10G", mtu=1500, channel="", sfp=True,
             crc=0, in_err=0, out_err=0, in_disc=0, out_disc=0, cleared="never", load=(i * 7) % 40)
    p.update(kw)
    return p


class DemoTransport(Transport):
    description = "Демо-режим (без коммутатора)"

    def __init__(self):
        self.hostname = "demo-sw1"
        self.vlans: dict[int, str] = {1: "default", 10: "users", 20: "servers", 30: "voip", 99: "mgmt"}
        self.features = {"nxapi": True, "lldp": True, "lacp": True}
        self.jumbo_mtu = 9216
        self.ports: dict[str, dict] = {}
        for i in range(1, 49):
            self.ports[f"Ethernet1/{i}"] = _eth(i, link=i % 3 != 0, sfp=i % 6 != 0)
        for i in range(49, 53):
            self.ports[f"Ethernet1/{i}"] = _eth(i, mode="trunk", type="QSFP-40G-SR4", speed="40G",
                                                mtu=9216, load=35 + i % 3 * 20)
        p = self.ports
        p["Ethernet1/1"].update(desc="srv-web-01", access=20)
        p["Ethernet1/2"].update(desc="srv-web-02", access=20)
        p["Ethernet1/5"].update(desc="pc-buh", access=10)
        p["Ethernet1/7"].update(shutdown=True, desc="unused")
        p["Ethernet1/10"].update(crc=152, in_err=152)          # плохой патч-корд
        p["Ethernet1/49"].update(desc="uplink-core1", allowed={1, 10, 20, 30, 99}, native=99,
                                 out_disc=1840)               # перегружен аплинк
        p["Ethernet1/50"].update(desc="uplink-core2", allowed={1, 10, 20, 30, 99}, native=99)
        # port-channel1 к СХД из Ethernet1/51-52
        self.ports["port-channel1"] = _eth(0, desc="to-storage", mode="trunk", allowed={1, 20},
                                           type="--", speed="80G", mtu=9216, sfp=False, protocol="LACP")
        for name in ("Ethernet1/51", "Ethernet1/52"):
            p[name].update(channel="port-channel1", allowed={1, 20}, desc="storage", lacp_mode="active")
        # Оптика с проблемами: слабый сигнал и сигнал на грани аварии
        self.dom_override = {"Ethernet1/20": -10.8, "Ethernet1/32": -14.2}
        self.startup = self._running_text()

    # ------------------------------------------------------------------ helpers

    def _is_pc(self, name: str) -> bool:
        return name.startswith("port-channel")

    def _members(self, pc: str) -> list[str]:
        return [n for n, p in self.ports.items() if p["channel"] == pc]

    def _up(self, name: str) -> bool:
        p = self.ports[name]
        if p["shutdown"]:
            return False
        if self._is_pc(name):
            return any(self._up(m) for m in self._members(name))
        return p["link"]

    def _state(self, name: str) -> str:
        p = self.ports[name]
        if p["shutdown"]:
            return "disabled"
        if self._is_pc(name):
            return "connected" if self._up(name) else "noOperMembers"
        return "connected" if p["link"] else "notconnect" if p["sfp"] else "sfpAbsent"

    def _speed_kbit(self, name: str) -> int:
        if self._is_pc(name):
            return sum(SPEED_KBIT[self.ports[m]["speed"]] for m in self._members(name)) or 0
        return SPEED_KBIT.get(self.ports[name]["speed"], 0)

    # ------------------------------------------------------------------ show (JSON)

    def show(self, commands: list[str]) -> list[dict]:
        handlers = {
            "show version": lambda: {"host_name": self.hostname, "chassis_id": "Nexus3000 C3064PQ Chassis",
                                     "nxos_ver_str": "7.0(3)I7(9)"},
            "show interface status": self._status,
            "show interface switchport": self._switchport,
            "show vlan brief": self._vlan_brief,
            "show mac address-table": self._mac_table,
            "show lldp neighbors detail": self._lldp,
            "show interface": self._interface,
            "show port-channel summary": self._pc_summary,
            "show feature": self._feature,
            "show interface transceiver details": self._transceivers,
        }
        out = []
        for c in commands:
            h = handlers.get(c.strip())
            if h is None:
                raise CommandError(c, "% Invalid command (демо)")
            out.append(h())
        return out

    def _status(self) -> dict:
        rows = [{"interface": "mgmt0", "name": "--", "state": "connected", "vlan": "routed",
                 "duplex": "full", "speed": "1000", "type": "--"}]
        for name, p in self.ports.items():
            state = self._state(name)
            up = state == "connected"
            row = {"interface": name, "state": state,
                   "vlan": "trunk" if p["mode"] == "trunk" else str(p["access"]),
                   "duplex": "full" if up else "auto", "speed": p["speed"] if up else "auto",
                   "type": p["type"] if p["sfp"] or self._is_pc(name) else "--"}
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
            members = [n for n, p in self.ports.items() if not p["channel"] and (
                (p["mode"] == "access" and p["access"] == vid) or (p["mode"] == "trunk" and vid in p["allowed"]))]
            rows.append({"vlanshowbr-vlanid": vid, "vlanshowbr-vlanid-utf": vid,
                         "vlanshowbr-vlanname": name, "vlanshowbr-vlanstate": "active",
                         "vlanshowbr-shutstate": "noshutdown",
                         "vlanshowplist-ifidx": ",".join(members)})
        return {"TABLE_vlanbriefxbrief": {"ROW_vlanbriefxbrief": rows}}

    def _interface(self) -> dict:
        rows = [{"interface": "mgmt0", "eth_mtu": "1500", "eth_bw": 1_000_000}]
        for i, (name, p) in enumerate(self.ports.items(), 1):
            bw = self._speed_kbit(name)
            if self._is_pc(name):
                mem = [self.ports[m] for m in self._members(name) if self._up(m)]
                load_in = sum(m["load"] for m in mem) / max(len(mem), 1)
            else:
                load_in = p["load"]
            rate = int(bw * 1000 * load_in / 100) if self._up(name) else 0
            rows.append({
                "interface": name, "eth_mtu": str(p["mtu"]), "eth_bw": bw,
                "eth_inrate1_bits": str(rate), "eth_outrate1_bits": str(rate * 2 // 3),
                "eth_crc": str(p["crc"]), "eth_inerr": str(p["in_err"]), "eth_outerr": str(p["out_err"]),
                "eth_indiscard": str(p["in_disc"]), "eth_outdiscard": str(p["out_disc"]),
                "eth_link_flapped": f"{i % 5 + 1}week(s) {i % 7}day(s)" if self._up(name) else "never",
                "eth_clear_counters": p["cleared"],
            })
        return {"TABLE_interface": {"ROW_interface": rows}}

    def _pc_summary(self) -> dict:
        rows = []
        for name, p in self.ports.items():
            if not self._is_pc(name):
                continue
            members = [{"port": m.replace("Ethernet", "Eth"), "port-status": "P" if self._up(m) else "D"}
                       for m in self._members(name)]
            row = {"group": int(name[len("port-channel"):]), "port-channel": name, "layer": "S",
                   "status": "U" if self._up(name) else "D", "type": "Eth", "prtcl": p["protocol"]}
            if members:
                row["TABLE_member"] = {"ROW_member": members}
            rows.append(row)
        return {"TABLE_channel": {"ROW_channel": rows}} if rows else {}

    def _feature(self) -> dict:
        return {"TABLE_cfcFeatureCtrl2Table": {"ROW_cfcFeatureCtrl2Table": [
            {"cfcFeatureCtrlName2": f, "cfcFeatureCtrlInstanceNum2": 1,
             "cfcFeatureCtrlOpStatus2": "enabled" if on else "disabled"}
            for f, on in self.features.items()]}}

    def _transceivers(self) -> dict:
        rows = []
        for i, (name, p) in enumerate(self.ports.items(), 1):
            if self._is_pc(name):
                continue
            if not p["sfp"]:
                rows.append({"interface": name, "sfp": "not present"})
                continue
            qsfp = p["speed"] == "40G"
            row = {"interface": name, "sfp": "present", "type": p["type"],
                   "name": "CISCO-FINISAR" if not qsfp else "CISCO-AVAGO",
                   "partnum": "FTLX8571D3BCL-C2" if not qsfp else "AFBR-79EQDZ-CS2",
                   "serialnum": f"FNS1{i:04d}ABC", "rev": "A"}
            lanes = []
            for lane in range(1, 5 if qsfp else 2):
                rx = self.dom_override.get(name, -2.1 - (i % 5) * 0.3 - lane * 0.1)
                if not p["link"]:
                    rx = -40.0
                lanes.append({
                    "lane_number": lane, "temperature": f"{31 + i % 9}.12", "temp_alrm_hi": "75.00",
                    "temp_alrm_lo": "-5.00", "temp_warn_hi": "70.00", "temp_warn_lo": "0.00",
                    "voltage": "3.29", "volt_alrm_hi": "3.63", "volt_alrm_lo": "2.97",
                    "volt_warn_hi": "3.46", "volt_warn_lo": "3.13",
                    "current": f"{6 + i % 3}.40", "current_alrm_hi": "11.80", "current_alrm_lo": "4.00",
                    "current_warn_hi": "10.80", "current_warn_lo": "5.00",
                    "tx_pwr": f"{-2.2 - lane * 0.05:.2f}", "tx_pwr_alrm_hi": "1.69", "tx_pwr_alrm_lo": "-11.30",
                    "tx_pwr_warn_hi": "-1.30", "tx_pwr_warn_lo": "-7.30",
                    "rx_pwr": f"{rx:.2f}", "rx_pwr_alrm_hi": "1.99", "rx_pwr_alrm_lo": "-13.97",
                    "rx_pwr_warn_hi": "-1.00", "rx_pwr_warn_lo": "-9.91",
                })
            row["TABLE_lane"] = {"ROW_lane": lanes}
            rows.append(row)
        return {"TABLE_interface": {"ROW_interface": rows}}

    def _mac_table(self) -> dict:
        rows = [{"disp_mac_addr": "0000.0c9f.f00a", "disp_type": "*", "disp_vlan": "-",
                 "disp_is_static": "enabled", "disp_age": "-", "disp_is_secure": "disabled",
                 "disp_is_ntfy": "disabled", "disp_port": "sup-eth1(R)"}]
        for i, (name, p) in enumerate(self.ports.items(), 1):
            if not self._up(name) or p["channel"]:  # адреса участников PC видны на самом PC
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
            ("Ethernet1/51", "storage-a", "eth4", "", "10.0.5.10", "S", "Storage OS 3.1"),
            ("Ethernet1/52", "storage-a", "eth5", "", "10.0.5.10", "S", "Storage OS 3.1"),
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

    # ------------------------------------------------------------------ show (текст)

    def show_text(self, command: str) -> str:
        c = command.strip()
        if c == "show running-config all | include jumbomtu":
            return f"system jumbomtu {self.jumbo_mtu}\n"
        if c == "show running-config":
            return self._running_text()
        if c == "show startup-config":
            return self.startup
        raise CommandError(command, "% Invalid command (демо)")

    def _running_text(self) -> str:
        now = datetime.now().strftime("%a %b %d %H:%M:%S %Y")
        out = ["", "!Command: show running-config", f"!Time: {now}", "",
               "version 7.0(3)I7(9) Bios:version 04.50", f"hostname {self.hostname}", ""]
        out += [f"feature {f}" for f, on in self.features.items() if on]
        out += ["", f"vlan {compress_vlans(sorted(self.vlans))}"]
        for vid, name in sorted(self.vlans.items()):
            if vid != 1:
                out += [f"vlan {vid}", f"  name {name}"]
        out.append("")
        pcs = [n for n in self.ports if self._is_pc(n)]
        eths = [n for n in self.ports if not self._is_pc(n)]
        for name in pcs + eths:
            p = self.ports[name]
            out.append(f"interface {name}")
            if p["desc"]:
                out.append(f"  description {p['desc']}")
            if p["mode"] == "trunk":
                out.append("  switchport mode trunk")
                if p["native"] != 1:
                    out.append(f"  switchport trunk native vlan {p['native']}")
                if p["allowed"] != ALL_VLANS:
                    out.append(f"  switchport trunk allowed vlan {compress_vlans(sorted(p['allowed'])) or 'none'}")
            elif p["access"] != 1:
                out.append(f"  switchport access vlan {p['access']}")
            if p["mtu"] != 1500:
                out.append(f"  mtu {p['mtu']}")
            if p["channel"]:
                out.append(f"  channel-group {p['channel'][len('port-channel'):]} mode {p.get('lacp_mode', 'on')}")
            if p["shutdown"]:
                out.append("  shutdown")
            out.append("")
        out += ["interface mgmt0", "  vrf member management", "  ip address 192.0.2.10/24", ""]
        return "\n".join(out)

    # ------------------------------------------------------------------ exec

    def run(self, commands: list[str]) -> None:
        for c in commands:
            c = c.strip()
            m = re.fullmatch(r"clear counters(?: interface (\S+))?", c)
            if not m:
                raise CommandError(c, "% Invalid command (демо)")
            targets = [m.group(1)] if m.group(1) else list(self.ports)
            for t in targets:
                if t not in self.ports:
                    raise CommandError(c, "% Invalid interface")
                names = [t] + (self._members(t) if self._is_pc(t) else [])
                for n in names:
                    self.ports[n].update(crc=0, in_err=0, out_err=0, in_disc=0, out_disc=0, cleared="00:00:01")

    # ------------------------------------------------------------------ configure

    def configure(self, commands: list[str]) -> None:
        iface_name = ""
        vlan: int | None = None
        for raw in commands:
            c = raw.strip()
            m = re.fullmatch(r"interface (\S+)", c)
            if m:
                name = m.group(1)
                if name not in self.ports:
                    if not re.fullmatch(r"port-channel\d+", name):
                        raise CommandError(c, "% Invalid interface")
                    self.ports[name] = _eth(0, type="--", speed="80G", sfp=False, protocol="NONE")
                iface_name, vlan = name, None
                continue
            m = re.fullmatch(r"feature (\S+)", c)
            if m:
                self.features[m.group(1)] = True
                continue
            m = re.fullmatch(r"no interface (port-channel\d+)", c)
            if m:
                pc = m.group(1)
                if pc not in self.ports:
                    raise CommandError(c, "% Invalid interface")
                for mbr in self._members(pc):
                    self.ports[mbr]["channel"] = ""
                del self.ports[pc]
                iface_name = ""
                continue
            m = re.fullmatch(r"vlan (\d+)", c)
            if m:
                vlan, iface_name = int(m.group(1)), ""
                self.vlans.setdefault(vlan, f"VLAN{vlan:04d}")
                continue
            m = re.fullmatch(r"no vlan ([\d,\-]+)", c)
            if m:
                for v in _expand(m.group(1)):
                    self.vlans.pop(v, None)
                continue
            if c in ("exit", "end"):
                iface_name, vlan = "", None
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
            if not iface_name:
                raise CommandError(c, "% Invalid command")
            self._iface_cmd(iface_name, c)

    def _set_mtu(self, name: str, mtu: int, cmd: str) -> None:
        """Повторяет ограничения NX-OS: L2 — только 1500/jumbomtu, участники PC — через PC."""
        p = self.ports[name]
        if p["channel"]:
            raise CommandError(cmd, f"ERROR: {name}: Cannot configure port MTU on Port-Channel member")
        if not 576 <= mtu <= 9216:
            raise CommandError(cmd, "% Invalid number, range is (576:9216)")
        if mtu not in (1500, self.jumbo_mtu) and p["mode"] in ("access", "trunk"):
            raise CommandError(cmd, "ERROR: MTU on L2 interfaces can only be set to default or "
                                    "system-jumbomtu")
        p["mtu"] = mtu
        for member in self._members(name):
            self.ports[member]["mtu"] = mtu

    def _channel_group(self, name: str, group: int, force: bool, mode: str, cmd: str) -> None:
        p = self.ports[name]
        if self._is_pc(name):
            raise CommandError(cmd, "% Invalid command")
        if mode in ("active", "passive") and not self.features.get("lacp"):
            raise CommandError(cmd, "% Invalid command at '^' marker. (feature lacp не включён)")
        pc_name = f"port-channel{group}"
        protocol = "NONE" if mode == "on" else "LACP"
        l2 = ("mode", "access", "native", "allowed", "mtu")
        pc = self.ports.get(pc_name)
        if pc is None:
            # Port-channel создаётся и наследует настройки первого участника.
            pc = _eth(0, type="--", speed="80G", sfp=False, protocol=protocol)
            pc.update({k: (set(p[k]) if k == "allowed" else p[k]) for k in l2})
            self.ports[pc_name] = pc
        else:
            if not self._members(pc_name):
                pc["protocol"] = protocol
            if pc["protocol"] != protocol:
                raise CommandError(cmd, f"ERROR: Cannot add {name} to {pc_name}: channel mode mismatch")
            if force:
                p.update({k: (set(pc[k]) if k == "allowed" else pc[k]) for k in l2})
            elif any(p[k] != pc[k] for k in l2):
                raise CommandError(cmd, f"ERROR: Cannot add {name} to {pc_name}: incompatible configuration")
        p["channel"] = pc_name
        p["lacp_mode"] = mode

    def _iface_cmd(self, name: str, c: str) -> None:
        p = self.ports[name]
        if m := re.fullmatch(r"mtu (\d+)", c):
            self._set_mtu(name, int(m.group(1)), c)
            return
        if m := re.fullmatch(r"channel-group (\d+)( force)? mode (active|passive|on)", c):
            self._channel_group(name, int(m.group(1)), bool(m.group(2)), m.group(3), c)
            return
        if c == "no channel-group":
            p["channel"] = ""
            return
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
        # Настройки switchport port-channel наследуют все участники.
        if self._is_pc(name) and c.startswith(SWITCHPORT_CMDS):
            for mbr in self._members(name):
                self._iface_cmd(mbr, c)

    def save_config(self) -> str:
        self.startup = self._running_text()
        return "Copy complete."
