"""Демо-коммутатор: имитирует Nexus 3064PQ в памяти.

Отдаёт JSON в том же формате, что NX-OS 7.0(3)I7, понимает команды, которые
генерирует программа, и повторяет основные ограничения NX-OS. Нужен для работы
GUI без железа и для тестов.
"""

from __future__ import annotations

import copy
import difflib
import ipaddress
import re
from datetime import datetime, timedelta

from .commands import compress_vlans
from .model import parse_static_line
from .transport import CommandError, Transport

ALL_VLANS = set(range(1, 4095))
SPEED_KBIT = {"10G": 10_000_000, "40G": 40_000_000}
SWITCHPORT_CMDS = ("switchport mode", "switchport access", "switchport trunk")
# Настройки защиты порта хранятся строками конфигурации по «слотам»: новая команда
# заменяет строку своего слота, no-форма — убирает её.
SEC_SLOTS = [
    ("spanning-tree port type", "stp_type"),
    ("spanning-tree bpduguard", "bpduguard"),
    ("spanning-tree bpdufilter", "bpdufilter"),
    ("spanning-tree guard", "guard"),
    ("storm-control broadcast level", "storm-bc"),
    ("storm-control multicast level", "storm-mc"),
    ("storm-control unicast level", "storm-uc"),
    ("switchport port-security maximum", "psec_max"),
    ("switchport port-security violation", "psec_viol"),
    ("switchport port-security mac-address sticky", "psec_sticky"),
    ("switchport port-security", "psec"),
    ("ip dhcp snooping trust", "dhcp_trust"),
    ("ip arp inspection trust", "arp_trust"),
]
LOCAL_BRIDGE_MAC = "00de.fb00.0001"
CORE_BRIDGE_MAC = "0023.04ee.be01"
L3_ONLY_RE = re.compile(r"^(Vlan\d+|loopback\d+|mgmt0)$")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
FLAPPING_MAC = "0050.56bb.0bad"
# Что не попадает в checkpoint: сами checkpoint'ы, startup-config и часы.
NOT_IN_CHECKPOINT = ("checkpoints", "startup", "now")


def _l3(desc="", shutdown=False, mtu=1500) -> dict:
    return dict(desc=desc, shutdown=shutdown, mtu=mtu)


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
        self.features = {"nxapi": True, "lldp": True, "lacp": True, "interface-vlan": True,
                         "dhcp": True, "port-security": True, "scheduler": False}
        self.now = datetime.now          # тесты подменяют часы
        self.checkpoints: dict[str, dict] = {}
        self.sched_jobs: dict[str, list[str]] = {}
        self.sched: dict[str, dict] = {}   # имя расписания → {"job": …, "time": datetime | None}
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
        # Ethernet1/48 — routed-порт к маршрутизатору
        p["Ethernet1/48"].update(mode="routed", desc="p2p-router1", link=True, sfp=True)
        # Собственные L3-интерфейсы: SVI, loopback, mgmt0. Адреса — отдельно, для всех типов.
        self.l3 = {
            "mgmt0": _l3(),
            "loopback0": _l3("router-id"),
            "Vlan10": _l3("gw-users"),
            "Vlan20": _l3("gw-servers", mtu=9216),
            "Vlan99": _l3("mgmt-inband"),
            "Vlan30": _l3("gw-voip", shutdown=True),
        }
        self.vrfs = {"default", "management"}
        self.ipcfg: dict[str, dict] = {
            "mgmt0": dict(vrf="management", primary="192.0.2.10/24", secondaries=[]),
            "loopback0": dict(vrf="default", primary="10.255.0.1/32", secondaries=[]),
            "Vlan10": dict(vrf="default", primary="10.10.0.1/24", secondaries=["10.10.1.1/24"]),
            "Vlan20": dict(vrf="default", primary="10.20.0.1/24", secondaries=[]),
            "Vlan99": dict(vrf="default", primary="10.99.0.2/24", secondaries=[]),
            "Vlan30": dict(vrf="default", primary="10.30.0.1/24", secondaries=[]),
            "Ethernet1/48": dict(vrf="default", primary="172.16.0.1/30", secondaries=[]),
        }
        # Хосты виртуализации: esx01–esx04 одиночными транками, esx05 — LACP port-channel2.
        # Расхождения: у esx03 MTU 1500, у esx04 нет VLAN 101 и нет edge/BPDU Guard,
        # у esx05 лишний VLAN 40.
        self.vlans.update({40: "vm-dev", 100: "vmotion", 101: "iscsi"})
        host_vlans = {10, 20, 30, 100, 101}
        for i, host in zip(range(41, 45), ("esx01", "esx02", "esx03", "esx04")):
            p[f"Ethernet1/{i}"].update(desc=f"{host} vmnic2", mode="trunk", allowed=set(host_vlans),
                                       mtu=1500 if host == "esx03" else 9216, link=True, sfp=True)
        p["Ethernet1/44"]["allowed"].discard(101)
        self.ports["port-channel2"] = _eth(0, desc="esx05", mode="trunk", allowed=host_vlans | {40},
                                           type="--", speed="20G", mtu=9216, sfp=False, protocol="LACP")
        for name in ("Ethernet1/45", "Ethernet1/46"):
            p[name].update(channel="port-channel2", mode="trunk", allowed=host_vlans | {40}, mtu=9216,
                           desc="esx05", lacp_mode="active", link=True, sfp=True)
        # L2-безопасность
        for i in range(1, 49):
            if p[f"Ethernet1/{i}"]["mode"] == "access":
                p[f"Ethernet1/{i}"]["sec"] = {"storm-bc": "storm-control broadcast level 5.00"}
        for name in ("Ethernet1/1", "Ethernet1/2"):
            p[name]["sec"].update(stp_type="spanning-tree port type edge",
                                  bpduguard="spanning-tree bpduguard enable")
        p["Ethernet1/5"]["sec"].update(
            stp_type="spanning-tree port type edge", psec="switchport port-security",
            psec_max="switchport port-security maximum 2", psec_sticky="switchport port-security mac-address sticky",
            **{"psec_mac:0005.000a.a000": "switchport port-security mac-address sticky 0005.000a.a000 vlan 10"})
        for name in ("Ethernet1/49", "Ethernet1/50", "port-channel1"):
            p[name]["sec"] = {"dhcp_trust": "ip dhcp snooping trust"}
        for name in ("Ethernet1/41", "Ethernet1/42", "Ethernet1/43", "port-channel2"):
            p[name]["sec"] = {"stp_type": "spanning-tree port type edge trunk",
                              "bpduguard": "spanning-tree bpduguard enable"}
        p["Ethernet1/9"].update(errdis="bpduguard", desc="pc-hall", link=True, sfp=True)   # кто-то подключил свой свитч
        self.stp_mode = "rapid-pvst"
        self.stp_prio = {10: 24576, 20: 24576}
        self.stp_flags: set[str] = set()
        self.errdis_causes = {"bpduguard"}
        self.errdis_interval = 300
        self.dhcp_snoop = True
        self.dhcp_vlans = {10}
        self.arp_vlans: set[int] = set()
        self.static_macs = [("0050.56aa.0001", 20, "Ethernet1/1")]
        # Статические маршруты: (vrf, строка после "ip route "), как в running-config.
        self.statics: list[tuple[str, str]] = [
            ("default", "0.0.0.0/0 172.16.0.2 name to-router1"),
            ("default", "192.168.50.0/24 10.20.0.10 name storage-mgmt"),
            ("default", "10.250.0.0/16 Null0 name blackhole 254"),
            ("default", "172.31.0.0/16 10.77.0.1 name old-dc"),   # шлюз недостижим — неактивен
            ("management", "0.0.0.0/0 192.0.2.1"),
        ]
        # Маршруты от OSPF-соседа за Ethernet1/48
        self.ospf = [("10.200.0.0/16", "172.16.0.2", "Ethernet1/48", 41),
                     ("10.201.0.0/24", "172.16.0.2", "Ethernet1/48", 44)]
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
        if p["shutdown"] or p.get("errdis"):
            return False
        if self._is_pc(name):
            return any(self._up(m) for m in self._members(name))
        return p["link"]

    def _state(self, name: str) -> str:
        p = self.ports[name]
        if p["shutdown"]:
            return "disabled"
        if p.get("errdis"):
            return "err-disabled"
        if self._is_pc(name):
            return "connected" if self._up(name) else "noOperMembers"
        return "connected" if p["link"] else "notconnect" if p["sfp"] else "sfpAbsent"

    def _speed_kbit(self, name: str) -> int:
        if self._is_pc(name):
            return sum(SPEED_KBIT[self.ports[m]["speed"]] for m in self._members(name)) or 0
        return SPEED_KBIT.get(self.ports[name]["speed"], 0)

    # ------------------------------------------------------------------ show (JSON)

    # ------------------------------------------------------------------ scheduler / checkpoint

    def _tick(self) -> None:
        """Срабатывание задач scheduler, время которых наступило."""
        now = self.now()
        for name, sch in list(self.sched.items()):
            if sch.get("time") and now >= sch["time"] and not sch.get("done"):
                sch["done"] = True
                for line in self.sched_jobs.get(sch.get("job", ""), []):
                    try:
                        self._exec(line)
                    except CommandError:
                        pass

    def _capture(self) -> dict:
        return copy.deepcopy({k: v for k, v in self.__dict__.items() if k not in NOT_IN_CHECKPOINT})

    def _exec(self, c: str) -> str | None:
        """Exec-команды checkpoint/rollback. None — команда не из этой группы."""
        if m := re.fullmatch(r"checkpoint (\S+)(?: description (.+))?", c):
            name = m.group(1)
            if name in self.checkpoints:
                raise CommandError(c, f"Checkpoint name {name} is already in use")
            if len(self.checkpoints) >= 10:
                raise CommandError(c, "Maximum number of checkpoints reached")
            self.checkpoints[name] = dict(state=self._capture(), text=self._running_text(), by="admin",
                                          at=self.now(), desc=m.group(2) or "")
            return "Done"
        if m := re.fullmatch(r"no checkpoint (\S+)", c):
            if self.checkpoints.pop(m.group(1), None) is None:
                raise CommandError(c, f"No checkpoint with name {m.group(1)}")
            return "Done"
        if c == "clear checkpoint database":
            self.checkpoints.clear()
            return "Done"
        if m := re.fullmatch(r"rollback running-config checkpoint (\S+)(?: atomic| best-effort)?", c):
            cp = self.checkpoints.get(m.group(1))
            if cp is None:
                raise CommandError(c, f"Checkpoint {m.group(1)} does not exist")
            self.__dict__.update(copy.deepcopy(cp["state"]))
            return ("Note: Applying config parallelly may fail Rollback verification\n"
                    "Collecting Running-Config\nGenerating Rollback patch\nExecuting Rollback patch\n"
                    "Rollback completed successfully.\n")
        return None

    def _checkpoint_summary(self) -> str:
        out = ["User Checkpoint Summary", "-" * 80]
        for i, (name, cp) in enumerate(self.checkpoints.items(), 1):
            out += [f"{i}) {name}:", "Created by " + cp["by"],
                    "Created at " + cp["at"].strftime("%a, %H:%M:%S %d %b %Y"),
                    f"Size is {len(cp['text']):,} bytes", "Description: " + (cp["desc"] or "None"), ""]
        out += ["", "System Checkpoint Summary", "-" * 80,
                f"{len(self.checkpoints) + 1}) system-fm-__inst_1__lldp:", "Created by admin",
                "Created at Mon, 09:00:00 01 Jan 2024", "Size is 21,345 bytes",
                "Description: Created by Feature Manager.", ""]
        return "\n".join(out)

    def _rollback_patch(self, name: str) -> str:
        cp = self.checkpoints.get(name)
        if cp is None:
            raise CommandError(f"show diff rollback-patch checkpoint {name}", "Checkpoint does not exist")
        diff = difflib.unified_diff(self._running_text().splitlines()[4:], cp["text"].splitlines()[4:],
                                    "running-config", f"checkpoint {name}", lineterm="", n=1)
        return "#Generating Rollback Patch\n" + "\n".join(diff) + "\n"

    def _mac_moves_log(self) -> str:
        now = self.now()

        def stamp(t: datetime) -> str:
            return f"{t.year} {MONTHS[t.month - 1]} {t.day:2d} {t:%H:%M:%S}"

        vm = "002a.0014.a001"   # ВМ, переехавшая vMotion'ом с esx01 на esx02
        lines = [f"{stamp(now - timedelta(minutes=47))} {self.hostname} %L2FM-4-L2FM_MAC_MOVE: Mac {vm} "
                 "in vlan 20 has moved from Eth1/41 to Eth1/42"]
        # MAC прыгает между esx03 и esx05 — дубль MAC или петля через хост
        for k in range(5):
            src, dst = ("Eth1/43", "Po2") if k % 2 == 0 else ("Po2", "Eth1/43")
            lines.append(f"{stamp(now - timedelta(seconds=240 - k * 45))} {self.hostname} "
                         f"%L2FM-4-L2FM_MAC_MOVE: Mac {FLAPPING_MAC} in vlan 20 has moved from {src} to {dst}")
        return "\n".join(lines) + "\n"

    def _arp(self) -> dict:
        nets = {}
        for name, cfg in self.ipcfg.items():
            m = re.fullmatch(r"Vlan(\d+)", name)
            if m and cfg["primary"] and not self.l3.get(name, {}).get("shutdown"):
                nets[m.group(1)] = (name, ipaddress.ip_interface(cfg["primary"]).network)
        default, seen = [], {}
        for r in self._mac_table()["TABLE_mac_address"]["ROW_mac_address"]:
            vlan = r["disp_vlan"]
            if vlan not in nets or r["disp_port"].startswith("sup"):
                continue
            name, net = nets[vlan]
            k = seen[vlan] = seen.get(vlan, 9) + 1
            default.append({"intf-out": name, "ip-addr-out": str(net.network_address + k),
                            "time-stamp": f"00:{k % 18:02d}:{(k * 7) % 60:02d}", "mac": r["disp_mac_addr"]})
        if self._up("Ethernet1/48"):
            default.append({"intf-out": "Ethernet1/48", "ip-addr-out": "172.16.0.2",
                            "time-stamp": "00:03:12", "mac": "0023.04aa.0002"})
        mgmt = [{"intf-out": "mgmt0", "ip-addr-out": "192.0.2.1", "time-stamp": "00:00:41",
                 "mac": "0000.5e00.0101"}]
        return {"TABLE_vrf": {"ROW_vrf": [
            {"vrf-name-out": "default", "cnt-total": len(default), "TABLE_adj": {"ROW_adj": default}},
            {"vrf-name-out": "management", "cnt-total": 1, "TABLE_adj": {"ROW_adj": mgmt}}]}}

    def show(self, commands: list[str]) -> list[dict]:
        self._tick()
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
            "show ip interface vrf all": self._ip_interface,
            "show ip route vrf all": self._ip_route,
            "show ip arp vrf all": self._arp,
            "show vrf": lambda: {"TABLE_vrf": {"ROW_vrf": [{"vrf_name": v, "vrf_state": "Up"}
                                                           for v in sorted(self.vrfs)]}},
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
                   "vlan": p["mode"] if p["mode"] in ("trunk", "routed") else str(p["access"]),
                   "duplex": "full" if up else "auto", "speed": p["speed"] if up else "auto",
                   "type": p["type"] if p["sfp"] or self._is_pc(name) else "--"}
            if p["desc"]:
                row["name"] = p["desc"]
            rows.append(row)
        return {"TABLE_interface": {"ROW_interface": rows}}

    def _switchport(self) -> dict:
        rows = []
        for name, p in self.ports.items():
            if p["mode"] == "routed":
                rows.append({"interface": name, "switchport": "Disabled"})
                continue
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
        for name, d in self.l3.items():
            if name == "mgmt0":
                continue
            if name.startswith("Vlan"):
                rows.append({"interface": name, "svi_admin_state": "down" if d["shutdown"] else "up",
                             "svi_line_proto": "up" if self._l3_up(name) else "down",
                             "svi_desc": d["desc"], "svi_mtu": d["mtu"]})
            else:
                rows.append({"interface": name, "admin_state": "down" if d["shutdown"] else "up",
                             "state": "up" if self._l3_up(name) else "down", "desc": d["desc"],
                             "eth_mtu": str(d["mtu"])})
        return {"TABLE_interface": {"ROW_interface": rows}}

    # ------------------------------------------------------------------ L3

    def _l3_up(self, name: str) -> bool:
        if name in self.ports:
            return self._up(name)
        d = self.l3[name]
        if d["shutdown"]:
            return False
        if name.startswith("Vlan"):
            vid = int(name[4:])
            return vid in self.vlans and any(
                self._up(n) for n, p in self.ports.items()
                if (p["mode"] == "access" and p["access"] == vid) or (p["mode"] == "trunk" and vid in p["allowed"]))
        return True

    def _l3_admin(self, name: str) -> bool:
        return not (self.ports.get(name) or self.l3[name])["shutdown"]

    def _ip_interface(self) -> dict:
        intfs, vrfs = [], []
        for name, cfg in self.ipcfg.items():
            if not cfg["primary"]:
                continue
            ip, ln = cfg["primary"].split("/")
            up = self._l3_up(name)
            admin = self._l3_admin(name)
            row = {"intf-name": name, "proto-state": "up" if up else "down",
                   "link-state": "up" if up else "down", "admin-state": "up" if admin else "down",
                   "prefix": ip, "subnet": str(ipaddress.IPv4Interface(cfg["primary"]).network.network_address),
                   "masklen": ln, "ip-disabled": "FALSE"}
            if cfg["secondaries"]:
                row["TABLE_secondary_address"] = {"ROW_secondary_address": [
                    {"prefix1": c.split("/")[0], "masklen1": c.split("/")[1]} for c in cfg["secondaries"]]}
            intfs.append({"ROW_intf": row})
            vrfs.append({"ROW_vrf": {"vrf-name-out": cfg["vrf"]}})
        return {"TABLE_intf": intfs, "TABLE_vrf": vrfs}

    def _route_table(self) -> list[dict]:
        """Маршруты в виде словарей: connected/local из адресов, OSPF, активная статика."""
        cands = []
        for name, cfg in self.ipcfg.items():
            if not self._l3_up(name):
                continue
            for a in ([cfg["primary"]] if cfg["primary"] else []) + cfg["secondaries"]:
                itf = ipaddress.IPv4Interface(a)
                cands.append(dict(vrf=cfg["vrf"], prefix=str(itf.network), nh=str(itf.ip), ifname=name,
                                  pref=0, metric=0, proto="direct"))
                cands.append(dict(vrf=cfg["vrf"], prefix=f"{itf.ip}/32", nh=str(itf.ip), ifname=name,
                                  pref=0, metric=0, proto="local"))

        def resolve(vrf, ip, pool):
            addr = ipaddress.IPv4Address(ip)
            hits = [r for r in pool if r["vrf"] == vrf and addr in ipaddress.IPv4Network(r["prefix"])
                    and r["proto"] != "local" and not r["prefix"].endswith("/0")]  # не через default
            return max(hits, key=lambda r: ipaddress.IPv4Network(r["prefix"]).prefixlen) if hits else None

        connected = list(cands)
        for prefix, nh, ifname, metric in self.ospf:
            if resolve("default", nh, connected):
                cands.append(dict(vrf="default", prefix=prefix, nh=nh, ifname=ifname, pref=110,
                                  metric=metric, proto="ospf-1"))
        for vrf, line in self.statics:
            r = parse_static_line(vrf, line)
            if r.iface == "Null0":
                cands.append(dict(vrf=vrf, prefix=r.prefix, nh="0.0.0.0", ifname="Null0",
                                  pref=r.pref or 1, metric=0, proto="static"))
                continue
            via = resolve(vrf, r.nexthop, cands) if r.nexthop else None
            if r.nexthop and via:
                cands.append(dict(vrf=vrf, prefix=r.prefix, nh=r.nexthop, ifname=r.iface or via["ifname"],
                                  pref=r.pref or 1, metric=0, proto="static"))
        # лучший — с наименьшей дистанцией
        best = {}
        for r in cands:
            k = (r["vrf"], r["prefix"])
            best[k] = min(best.get(k, 999), r["pref"])
        for r in cands:
            r["best"] = r["pref"] == best[(r["vrf"], r["prefix"])]
        return cands

    def _ip_route(self) -> dict:
        table = self._route_table()
        vrfs = []
        for vrf in sorted({r["vrf"] for r in table} | {"default"}):
            prefixes = {}
            for r in table:
                if r["vrf"] == vrf:
                    prefixes.setdefault(r["prefix"], []).append(r)
            rows = []
            for prefix, paths in prefixes.items():
                rows.append({"ipprefix": prefix, "ucast-nhops": str(len(paths)), "attached": "false",
                             "TABLE_path": {"ROW_path": [
                                 {"ipnexthop": r["nh"], "ifname": r["ifname"], "uptime": "P3DT4H12M5S",
                                  "pref": str(r["pref"]), "metric": str(r["metric"]), "clientname": r["proto"],
                                  "ubest": "true" if r["best"] else "false"} for r in paths]}})
            vrfs.append({"vrf-name-out": vrf, "TABLE_addrf": {"ROW_addrf": {
                "addrf": "ipv4", "TABLE_prefix": {"ROW_prefix": rows}}}})
        return {"TABLE_vrf": {"ROW_vrf": vrfs}}

    def _route_cmd(self, vrf: str, c: str) -> None:
        m = re.fullmatch(r"(no )?ip route (.+)", c)
        new = parse_static_line(vrf, m.group(2))
        key = lambda r: (r.prefix, r.nexthop, r.iface)  # noqa: E731
        if str(ipaddress.IPv4Network(new.prefix, strict=False)) != new.prefix:
            raise CommandError(c, "% Invalid ip prefix")
        existing = [(v, ln) for v, ln in self.statics if v == vrf and key(parse_static_line(v, ln)) == key(new)]
        if m.group(1):
            if not existing:
                raise CommandError(c, "% Route not found")
            for e in existing:
                self.statics.remove(e)
        else:
            for e in existing:  # тот же маршрут — заменяем параметры (имя, дистанцию)
                self.statics.remove(e)
            self.statics.append((vrf, m.group(2)))

    def _ip_cmd(self, name: str, c: str) -> bool:
        """vrf member / ip address. True — команда обработана."""
        cfg = self.ipcfg.setdefault(name, dict(vrf="default", primary="", secondaries=[]))
        if m := re.fullmatch(r"(no )?vrf member (\S+)", c):
            if m.group(1):
                cfg["vrf"] = "default"
            else:
                cfg["vrf"] = m.group(2)
                self.vrfs.add(m.group(2))
            cfg["primary"], cfg["secondaries"] = "", []  # как в NX-OS: L3-настройки стираются
            return True
        if m := re.fullmatch(r"(no )?ip address(?: (\S+))?( secondary)?", c):
            no, addr, sec = bool(m.group(1)), m.group(2), bool(m.group(3))
            p = self.ports.get(name)
            if p is not None and p["mode"] != "routed":
                raise CommandError(c, "ERROR: Cannot configure IP address on L2 interface (нужен no switchport)")
            if no:
                if addr is None:
                    cfg["primary"], cfg["secondaries"] = "", []
                elif sec:
                    if addr not in cfg["secondaries"]:
                        raise CommandError(c, "% Address not found")
                    cfg["secondaries"].remove(addr)
                else:
                    if cfg["secondaries"]:
                        raise CommandError(c, "% Remove secondary addresses first")
                    cfg["primary"] = ""
                return True
            net = ipaddress.IPv4Interface(addr).network
            for other, oc in self.ipcfg.items():
                if other == name or oc["vrf"] != cfg["vrf"]:
                    continue
                for a in [oc["primary"]] + oc["secondaries"]:
                    if a and ipaddress.IPv4Interface(a).network.overlaps(net):
                        raise CommandError(c, f"% {addr} overlaps with address configured on {other}")
            if sec:
                if not cfg["primary"]:
                    raise CommandError(c, "% Configure primary address first")
                cfg["secondaries"].append(addr)
            else:
                cfg["primary"] = addr
            return True
        return False

    def _l3_cmd(self, name: str, c: str) -> None:
        d = self.l3[name]
        if self._ip_cmd(name, c):
            return
        if c == "shutdown":
            d["shutdown"] = True
        elif c == "no shutdown":
            d["shutdown"] = False
        elif c == "no description":
            d["desc"] = ""
        elif c.startswith("description "):
            d["desc"] = c[len("description "):]
        elif m := re.fullmatch(r"mtu (\d+)", c):
            if not name.startswith("Vlan") or not 576 <= int(m.group(1)) <= 9216:
                raise CommandError(c, "% Invalid command")
            d["mtu"] = int(m.group(1))
        else:
            raise CommandError(c, "% Invalid command")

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
        for mac, vlan, iface in self.static_macs:
            rows.append({"disp_mac_addr": mac, "disp_type": "*", "disp_vlan": str(vlan),
                         "disp_is_static": "enabled", "disp_age": "-", "disp_is_secure": "disabled",
                         "disp_is_ntfy": "disabled", "disp_port": iface})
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
        if self._up("port-channel2"):
            rows.append({"disp_mac_addr": FLAPPING_MAC, "disp_type": "*", "disp_vlan": "20",
                         "disp_is_static": "disabled", "disp_age": "0", "disp_is_secure": "disabled",
                         "disp_is_ntfy": "disabled", "disp_port": "port-channel2"})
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
            *[(f"Ethernet1/{i}", f"esx0{i - 40}.lab.local", "vmnic2", "", f"10.99.0.{i - 30}", "S",
               "VMware ESXi 8.0.3") for i in range(41, 45)],
            ("Ethernet1/45", "esx05.lab.local", "vmnic2", "", "10.99.0.15", "S", "VMware ESXi 8.0.3"),
            ("Ethernet1/46", "esx05.lab.local", "vmnic3", "", "10.99.0.15", "S", "VMware ESXi 8.0.3"),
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
        self._tick()
        c = command.strip()
        out = self._exec(c)
        if out is not None:
            return out
        if c == "show clock":
            now = self.now()
            return f"Time source is NTP\n{now:%H:%M:%S}.{now.microsecond // 1000:03d} UTC {now:%a %b %d %Y}\n"
        if c == "show checkpoint summary":
            return self._checkpoint_summary()
        if m := re.fullmatch(r"show diff rollback-patch checkpoint (\S+) running-config", c):
            return self._rollback_patch(m.group(1))
        if c == "show logging logfile | include MAC_MOVE":
            return self._mac_moves_log()
        if c == "show running-config all | include jumbomtu":
            return f"system jumbomtu {self.jumbo_mtu}\n"
        if c == "show running-config":
            return self._running_text()
        if c == "show startup-config":
            return self.startup
        if c == "show spanning-tree root":
            return self._stp_root_text()
        if c == "show ip dhcp snooping binding":
            if not self.features.get("dhcp"):
                raise CommandError(c, "% Invalid command at '^' marker. (feature dhcp не включён)")
            return self._bindings_text()
        raise CommandError(command, "% Invalid command (демо)")

    def _stp_root_text(self) -> str:
        if self.stp_mode == "mst":
            return "MST0000          8192  0023.04ee.be01       2    2   20  15  Ethernet1/49\n"
        out = ["                                        Root   Hello Max Fwd",
               "Vlan                   Root ID          Cost    Time Age Dly  Root Port",
               "---------------- -------------------- ------- ----- --- ---  ----------------"]
        uplink_up = self._up("Ethernet1/49")
        for vid in sorted(self.vlans):
            local = (self.stp_prio.get(vid, 32768), LOCAL_BRIDGE_MAC)
            core = (8192, CORE_BRIDGE_MAC)
            root = min(local, core) if uplink_up else local
            if root == local:
                port, cost = "This bridge is root", 0
            else:
                port, cost = "Eth1/49", 2
            out.append(f"VLAN{vid:04d}         {root[0] + vid:<5d} {root[1]}  {cost:>6d}    2   20  15  {port}")
        return "\n".join(out) + "\n"

    def _bindings_text(self) -> str:
        out = ["MacAddress         IpAddress        LeaseSec  Type         VLAN  Interface",
               "-----------------  ---------------  --------  -----------  ----  -------------"]
        if self.dhcp_snoop:
            for i, (name, p) in enumerate(self.ports.items(), 1):
                if p["mode"] != "access" or p["access"] not in self.dhcp_vlans or not self._up(name):
                    continue
                h = f"00{i:02x}{p['access']:04x}a000"
                mac = ":".join(h[k:k + 2] for k in range(0, 12, 2))
                ip = f"10.{p['access']}.0.{100 + i}"
                out.append(f"{mac}  {ip:<15}  {86400 - i * 97:<8}  dhcp-snoop   {p['access']:<4}  {name}")
        return "\n".join(out) + "\n"

    def _global_sec_cmd(self, c: str) -> bool:
        """Глобальные команды безопасности. True — обработана."""
        no = c.startswith("no ")
        body = c[3:] if no else c
        if m := re.fullmatch(r"spanning-tree mode (\S+)", body):
            if m.group(1) not in ("rapid-pvst", "mst"):
                raise CommandError(c, "% Invalid command")
            self.stp_mode = "rapid-pvst" if no else m.group(1)
            return True
        if m := re.fullmatch(r"spanning-tree vlan ([\d,\-]+) priority(?: (\d+))?", body):
            for v in _expand(m.group(1)):
                if no:
                    self.stp_prio.pop(v, None)
                else:
                    if m.group(2) is None or int(m.group(2)) % 4096:
                        raise CommandError(c, "% Invalid priority, must be in steps of 4096")
                    self.stp_prio[v] = int(m.group(2))
            return True
        if body in ("spanning-tree port type edge bpduguard default", "spanning-tree port type edge bpdufilter default",
                    "spanning-tree loopguard default"):
            (self.stp_flags.discard if no else self.stp_flags.add)(body)
            return True
        if m := re.fullmatch(r"errdisable recovery cause (\S+)", body):
            (self.errdis_causes.discard if no else self.errdis_causes.add)(m.group(1))
            return True
        if m := re.fullmatch(r"errdisable recovery interval(?: (\d+))?", body):
            self.errdis_interval = 300 if no else int(m.group(1))
            return True
        if body in ("ip dhcp snooping",) or re.fullmatch(r"ip (dhcp snooping|arp inspection) vlan [\d,\-]+", body):
            if not self.features.get("dhcp"):
                raise CommandError(c, "% Invalid command at '^' marker. (feature dhcp не включён)")
            if body == "ip dhcp snooping":
                self.dhcp_snoop = not no
                return True
            target = self.dhcp_vlans if "snooping" in body else self.arp_vlans
            vs = set(_expand(body.split()[-1]))
            if no:
                target -= vs
            else:
                target |= vs
            return True
        if m := re.fullmatch(r"mac address-table static ([0-9a-f.]+) vlan (\d+) interface (\S+)", body):
            entry = (m.group(1), int(m.group(2)), m.group(3))
            if no:
                if entry not in self.static_macs:
                    raise CommandError(c, "% Entry not found")
                self.static_macs.remove(entry)
            else:
                if entry[2] not in self.ports:
                    raise CommandError(c, "% Invalid interface")
                self.static_macs = [e for e in self.static_macs if e[:2] != entry[:2]] + [entry]
            return True
        return False

    def _sec_cmd(self, name: str, c: str) -> bool:
        """Команды защиты порта. True — обработана."""
        no = c.startswith("no ")
        body = c[3:] if no else c
        sec = self.ports[name].setdefault("sec", {})
        if m := re.fullmatch(r"switchport port-security mac-address sticky ([0-9a-f.]+) vlan (\d+)", body):
            key = f"psec_mac:{m.group(1)}"
            if no:
                sec.pop(key, None)
            else:
                sec[key] = body
            return True
        slot = next((sl for prefix, sl in SEC_SLOTS if body == prefix or body.startswith(prefix + " ")), None)
        if slot is None:
            return False
        if slot.startswith("psec") and not self.features.get("port-security"):
            raise CommandError(c, "% Invalid command at '^' marker. (feature port-security не включён)")
        if slot in ("dhcp_trust", "arp_trust") and not self.features.get("dhcp"):
            raise CommandError(c, "% Invalid command at '^' marker. (feature dhcp не включён)")
        if slot.startswith("storm") and not no:
            lvl = float(body.split()[-1])
            if not 0 <= lvl <= 100:
                raise CommandError(c, "% Invalid level")
        if no:
            if slot == "psec":  # выключение port-security убирает все его настройки
                for k in [k for k in sec if k.startswith("psec")]:
                    del sec[k]
            else:
                sec.pop(slot, None)
        else:
            if slot != "psec" and slot.startswith("psec") and "psec" not in sec and slot != "psec_max":
                pass
            sec[slot] = body
        return True

    def _running_text(self) -> str:
        now = datetime.now().strftime("%a %b %d %H:%M:%S %Y")
        out = ["", "!Command: show running-config", f"!Time: {now}", "",
               "version 7.0(3)I7(9) Bios:version 04.50", f"hostname {self.hostname}", ""]
        out += [f"feature {f}" for f, on in self.features.items() if on]
        for name, lines in self.sched_jobs.items():
            out += ["", f"scheduler job name {name}", *lines, "end-job"]
        for name, sch in self.sched.items():
            out += ["", f"scheduler schedule name {name}"]
            if sch["job"]:
                out.append(f"  job name {sch['job']}")
            if sch["time"]:
                t = sch["time"]
                out.append(f"  time start {t.year}:{MONTHS[t.month - 1]}:{t.day:02d}:{t:%H:%M}")
        out += ["", f"vlan {compress_vlans(sorted(self.vlans))}"]
        for vid, name in sorted(self.vlans.items()):
            if vid != 1:
                out += [f"vlan {vid}", f"  name {name}"]
        out.append("")
        if self.stp_mode != "rapid-pvst":
            out.append(f"spanning-tree mode {self.stp_mode}")
        for prio in sorted(set(self.stp_prio.values())):
            out.append(f"spanning-tree vlan {compress_vlans(sorted(v for v, pr in self.stp_prio.items() if pr == prio))}"
                       f" priority {prio}")
        out += sorted(self.stp_flags)
        out += [f"errdisable recovery cause {c}" for c in sorted(self.errdis_causes)]
        if self.errdis_interval != 300:
            out.append(f"errdisable recovery interval {self.errdis_interval}")
        if self.dhcp_snoop:
            out.append("ip dhcp snooping")
        if self.dhcp_vlans:
            out.append(f"ip dhcp snooping vlan {compress_vlans(sorted(self.dhcp_vlans))}")
        if self.arp_vlans:
            out.append(f"ip arp inspection vlan {compress_vlans(sorted(self.arp_vlans))}")
        out += [f"mac address-table static {m} vlan {v} interface {i}" for m, v, i in self.static_macs]
        out.append("")
        out += [f"ip route {ln}" for v, ln in self.statics if v == "default"]
        for vrf in sorted(self.vrfs - {"default"}):
            out.append(f"vrf context {vrf}")
            out += [f"  ip route {ln}" for v, ln in self.statics if v == vrf]
        out.append("")
        pcs = [n for n in self.ports if self._is_pc(n)]
        eths = [n for n in self.ports if not self._is_pc(n)]
        for name in pcs + eths:
            p = self.ports[name]
            out.append(f"interface {name}")
            if p["desc"]:
                out.append(f"  description {p['desc']}")
            if p["mode"] == "routed":
                out.append("  no switchport")
                out += self._ip_lines(name)
            elif p["mode"] == "trunk":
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
            out += [f"  {ln}" for ln in p.get("sec", {}).values()]
            if p["shutdown"]:
                out.append("  shutdown")
            out.append("")
        for name, d in sorted(self.l3.items(), key=lambda kv: kv[0] == "mgmt0"):
            out.append(f"interface {name}")
            if d["desc"]:
                out.append(f"  description {d['desc']}")
            if d["mtu"] != 1500:
                out.append(f"  mtu {d['mtu']}")
            if name != "mgmt0" and not d["shutdown"]:
                out.append("  no shutdown")
            out += self._ip_lines(name)
            out.append("")
        return "\n".join(out)

    def _ip_lines(self, name: str) -> list[str]:
        cfg = self.ipcfg.get(name)
        if not cfg:
            return []
        out = [f"  vrf member {cfg['vrf']}"] if cfg["vrf"] != "default" else []
        if cfg["primary"]:
            out.append(f"  ip address {cfg['primary']}")
        out += [f"  ip address {a} secondary" for a in cfg["secondaries"]]
        return out

    # ------------------------------------------------------------------ exec

    def run(self, commands: list[str]) -> None:
        self._tick()
        for c in commands:
            c = c.strip()
            if self._exec(c) is not None:
                continue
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

    def _sched_cmd(self, ctx: tuple[str, str], c: str) -> None:
        kind, name = ctx
        if kind == "job":
            self.sched_jobs[name].append(c)
            return
        if m := re.fullmatch(r"job name (\S+)", c):
            if m.group(1) not in self.sched_jobs:
                raise CommandError(c, f"Job {m.group(1)} does not exist")
            self.sched[name]["job"] = m.group(1)
            return
        if m := re.fullmatch(r"time start (\d{4}):([A-Za-z]{3}):(\d{1,2}):(\d{1,2}):(\d{2})", c):
            y, mon, d, hh, mm = m.groups()
            if mon.capitalize() not in MONTHS:
                raise CommandError(c, "% Invalid time")
            at = datetime(int(y), MONTHS.index(mon.capitalize()) + 1, int(d), int(hh), int(mm))
            if at <= self.now():
                raise CommandError(c, "ERROR: Start time is in the past")
            self.sched[name]["time"] = at
            return
        raise CommandError(c, "% Invalid command")

    def configure(self, commands: list[str]) -> None:
        self._tick()
        iface_name = ""
        vlan: int | None = None
        vrf_ctx = ""
        sched_ctx: tuple[str, str] | None = None
        for raw in commands:
            c = raw.strip()
            if sched_ctx:
                if c in ("exit", "end"):
                    sched_ctx = None
                else:
                    self._sched_cmd(sched_ctx, c)
                continue
            if m := re.fullmatch(r"(no )?scheduler (job|schedule) name (\S+)", c):
                if not self.features.get("scheduler"):
                    raise CommandError(c, "% Invalid command at '^' marker. (feature scheduler не включён)")
                store = self.sched_jobs if m.group(2) == "job" else self.sched
                if m.group(1):
                    if store.pop(m.group(3), None) is None:
                        raise CommandError(c, f"{m.group(2)} {m.group(3)} does not exist")
                else:
                    if m.group(2) == "job":
                        store[m.group(3)] = []
                    else:
                        store[m.group(3)] = {"job": "", "time": None}
                    sched_ctx = (m.group(2), m.group(3))
                iface_name, vlan = "", None
                continue
            if m := re.fullmatch(r"no feature (\S+)", c):
                if m.group(1) == "scheduler":
                    self.sched.clear()
                    self.sched_jobs.clear()
                self.features[m.group(1)] = False
                continue
            if m := re.fullmatch(r"vrf context (\S+)", c):
                vrf_ctx, iface_name, vlan = m.group(1), "", None
                self.vrfs.add(vrf_ctx)
                continue
            if re.fullmatch(r"(no )?ip route .+", c) and not iface_name and vlan is None:
                self._route_cmd(vrf_ctx or "default", c)
                continue
            if c in ("exit", "end"):
                vrf_ctx = ""
            m = re.fullmatch(r"interface (\S+)", c)
            if m:
                name = m.group(1)
                if L3_ONLY_RE.match(name):
                    if name not in self.l3:
                        if name.startswith("Vlan") and not self.features.get("interface-vlan"):
                            raise CommandError(c, "% Invalid command at '^' marker. "
                                                  "(feature interface-vlan не включён)")
                        if name == "mgmt0":
                            raise CommandError(c, "% Invalid interface")
                        self.l3[name] = _l3(shutdown=True)
                    iface_name, vlan = name, None
                    continue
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
            m = re.fullmatch(r"no interface ((?:Vlan|loopback)\d+)", c)
            if m:
                if m.group(1) not in self.l3:
                    raise CommandError(c, "% Invalid interface")
                del self.l3[m.group(1)]
                self.ipcfg.pop(m.group(1), None)
                iface_name = ""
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
            if not iface_name and self._global_sec_cmd(c):
                continue
            if not iface_name:
                raise CommandError(c, "% Invalid command")
            if iface_name in self.l3:
                self._l3_cmd(iface_name, c)
            else:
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
        if self._ip_cmd(name, c):
            return
        if self._sec_cmd(name, c):
            return
        if c == "no switchport":
            if p["channel"]:
                raise CommandError(c, "ERROR: port-channel member")
            p["mode"] = "routed"
            return
        if c == "shutdown":
            p["shutdown"] = True
            p.pop("errdis", None)   # shutdown / no shutdown выводит порт из err-disabled
        elif c == "no shutdown":
            p["shutdown"] = False
        elif c == "no description":
            p["desc"] = ""
        elif c.startswith("description "):
            p["desc"] = c[len("description "):]
        elif c == "switchport":
            if p["mode"] == "routed":
                p["mode"] = "access"
                self.ipcfg.pop(name, None)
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
