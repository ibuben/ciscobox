import pytest

from ciscobox import checks
from ciscobox import commands as C
from ciscobox.demo import DemoTransport
from ciscobox.model import NexusClient, Port
from ciscobox.security import (
    SecurityConfig,
    normalize_mac,
    parse_dhcp_bindings,
    parse_security_config,
    parse_stp_root,
)
from ciscobox.transport import CommandError

CONFIG = """
feature dhcp
feature port-security
spanning-tree mode mst
spanning-tree vlan 1-3,10 priority 4096
spanning-tree port type edge bpduguard default
errdisable recovery cause bpduguard
errdisable recovery cause psecure-violation
errdisable recovery interval 60
ip dhcp snooping
ip dhcp snooping vlan 10,20-21
ip arp inspection vlan 10
mac address-table static 0050.56aa.0001 vlan 20 interface Ethernet1/1

interface Ethernet1/5
  switchport access vlan 10
  spanning-tree port type edge
  spanning-tree guard root
  storm-control broadcast level 1.00
  storm-control multicast level 2.50
  switchport port-security
  switchport port-security maximum 3
  switchport port-security violation restrict
  switchport port-security mac-address sticky
  switchport port-security mac-address sticky 0005.000a.a000 vlan 10

interface Ethernet1/49
  switchport mode trunk
  spanning-tree port type edge trunk
  ip dhcp snooping trust
  ip arp inspection trust
"""

STP_TEXT = """
                                        Root   Hello Max Fwd
Vlan                   Root ID          Cost    Time Age Dly  Root Port
---------------- -------------------- ------- ----- --- ---  ----------------
VLAN0001         32769 00de.fb00.0001       0    2   20  15  This bridge is root
VLAN0010         8202  0023.04ee.be01       4    2   20  15  Po1
"""


def test_parse_security_config():
    cfg = parse_security_config(CONFIG)
    assert cfg.features == {"dhcp", "port-security"}
    assert cfg.stp_mode == "mst" and cfg.stp_priorities == {1: 4096, 2: 4096, 3: 4096, 10: 4096}
    assert cfg.bpduguard_default and not cfg.loopguard_default
    assert cfg.errdisable_causes == {"bpduguard", "psecure-violation"} and cfg.errdisable_interval == 60
    assert cfg.dhcp_snooping and cfg.dhcp_vlans == [10, 20, 21] and cfg.arp_vlans == [10]
    assert cfg.static_macs[0].iface == "Ethernet1/1"
    e5 = cfg.port("Ethernet1/5")
    assert (e5.stp_type, e5.guard, e5.storm) == ("edge", "root", {"broadcast": "1.00", "multicast": "2.50"})
    assert e5.psec and e5.max_macs == 3 and e5.violation == "restrict" and e5.psec_sticky
    assert e5.psec_macs[0].mac == "0005.000a.a000" and e5.psec_macs[0].sticky
    assert e5.psec_summary == "max 3, restrict, sticky, MAC: 1" and e5.storm_summary == "bc 1.00%, mc 2.50%"
    e49 = cfg.port("Ethernet1/49")
    assert e49.stp_type == "edge trunk" and e49.dhcp_trust and e49.arp_trust
    assert cfg.port("Ethernet1/7").stp_type == ""  # нет в конфигурации — значения по умолчанию


def test_parse_stp_and_bindings():
    stp = parse_stp_root(STP_TEXT)
    assert [(s.vlan, s.is_root, s.root_port, s.cost) for s in stp] == [
        (1, True, "", 0), (10, False, "port-channel1", 4)]
    b = parse_dhcp_bindings("0f:00:60:b3:2c:00  10.10.10.1       710       dhcp-snoop   10    Eth1/46\n")
    assert b[0].ip == "10.10.10.1" and b[0].iface == "Ethernet1/46"
    assert normalize_mac("00-50-56-AA-BB-CC") == "0050.56aa.bbcc"


def _ports():
    return [Port("Ethernet1/5", mode="access", access_vlan=10, state="connected"),
            Port("Ethernet1/49", mode="trunk", trunk_vlans="1-4094", state="connected"),
            Port("Ethernet1/51", mode="trunk", channel="port-channel1")]


def test_port_protection_diff():
    cfg = parse_security_config(CONFIG)
    e5, e49, _ = _ports()
    # edge на транке превращается в edge trunk; у Eth1/49 уже стоит — команд нет
    cmds = C.strip_indent(C.port_protection([e5, e49], cfg.ports, {"stp_type": "edge", "bpduguard": "enable"},
                                            cfg.features))
    assert cmds == ["interface Ethernet1/5", "spanning-tree bpduguard enable",
                    "interface Ethernet1/49", "spanning-tree bpduguard enable"]
    cmds = C.strip_indent(C.port_protection([e5], cfg.ports, {
        "guard": "", "storm": {"broadcast": "1", "multicast": "", "unicast": "0,5"},
        "psec_max": 3, "psec_violation": "shutdown", "psec_sticky": True}, cfg.features))
    assert cmds == ["interface Ethernet1/5", "no spanning-tree guard", "no storm-control multicast level",
                    "storm-control unicast level 0.50", "switchport port-security violation shutdown"]
    assert C.strip_indent(C.port_protection([e5], cfg.ports, {"psec": False}, cfg.features)) == [
        "interface Ethernet1/5", "no switchport port-security"]


def test_port_protection_features_and_validation():
    empty = SecurityConfig()
    e5 = _ports()[0]
    cmds = C.strip_indent(C.port_protection([e5], {}, {"psec": True, "psec_max": 2, "dhcp_trust": True}, set()))
    assert cmds[:2] == ["feature port-security", "feature dhcp"]
    assert cmds[2:] == ["interface Ethernet1/5", "switchport port-security",
                        "switchport port-security maximum 2", "ip dhcp snooping trust"]
    with pytest.raises(C.ValidationError):
        C.port_protection([_ports()[2]], {}, {"stp_type": "edge"}, set())  # участник port-channel
    with pytest.raises(C.ValidationError):
        C.port_protection([e5], {}, {"storm": {"broadcast": "150"}}, set())
    with pytest.raises(C.ValidationError):
        C.port_protection([e5], {}, {"psec": True, "psec_max": 5000}, set())
    with pytest.raises(C.ValidationError):
        C.port_protection([Port("Ethernet1/48", mode="routed")], {}, {"stp_type": "edge"}, set())
    assert empty.port("x").max_macs == 1


def test_global_commands():
    cfg = parse_security_config(CONFIG)
    assert C.stp_priority([10, 11, 12], 8192) == ["spanning-tree vlan 10-12 priority 8192"]
    assert C.stp_priority([10], None) == ["no spanning-tree vlan 10 priority"]
    with pytest.raises(C.ValidationError):
        C.stp_priority([10], 1000)
    assert C.stp_globals(cfg, "rapid-pvst", True, False, True, {"bpduguard", "link-flap"}, 300) == [
        "spanning-tree mode rapid-pvst", "spanning-tree loopguard default",
        "errdisable recovery cause link-flap", "no errdisable recovery cause psecure-violation",
        "errdisable recovery interval 300"]
    assert C.dhcp_settings(cfg, True, [10, 20, 30], []) == [
        "ip dhcp snooping vlan 30", "no ip dhcp snooping vlan 21", "no ip arp inspection vlan 10"]
    assert C.dhcp_settings(SecurityConfig(), True, [10], [])[:2] == ["feature dhcp", "ip dhcp snooping"]
    assert C.static_mac_add("00:50:56:AA:BB:CC", 10, "Ethernet1/5") == [
        "mac address-table static 0050.56aa.bbcc vlan 10 interface Ethernet1/5"]
    for bad in ["0100.5e00.0001", "zz", "0000.0000.0000"]:
        with pytest.raises(C.ValidationError):
            C.static_mac_add(bad, 10, "Ethernet1/5")
    assert C.err_recover(["Ethernet1/9"]) == ["interface Ethernet1/9", "  shutdown", "  no shutdown"]


def test_security_checks():
    client = NexusClient(DemoTransport())
    snap = client.snapshot()
    cfg = client.security().config
    by = {p.name: p for p in snap.ports}
    w = checks.protection([by["Ethernet1/49"]], {"stp_type": "edge", "bpduguard": "enable"}, cfg, snap)
    assert any("петлю" in x for x in w) and any("err-disabled" in x for x in w)
    assert not checks.protection([by["Ethernet1/3"]], {"stp_type": "edge", "bpduguard": "enable"}, cfg, snap)
    # snooping в VLAN 30: доверенный аплинк Eth1/49 несёт 30 — предупреждения о trust нет
    assert not any("доверенного" in x for x in checks.dhcp_change(cfg, True, [10, 30], [], snap, "10.99.0.2"))
    # VLAN 99 в аплинке есть, а 40 нигде нет
    assert any("40" in x for x in checks.dhcp_change(cfg, True, [10, 40], [], snap, "10.99.0.2"))
    w = checks.dhcp_change(cfg, True, [10, 99], [99], snap, "10.99.0.2")
    assert any("Vlan99" in x for x in w)
    w = checks.stp_change(cfg, client.security().stp, "mst", [10], 4096)
    assert any("режима" in x for x in w) and any("корнем" in x for x in w)


def test_security_end_to_end_on_demo():
    client = NexusClient(DemoTransport())
    snap = client.snapshot()
    sec = client.security().config
    by = {p.name: p for p in snap.ports}
    assert by["Ethernet1/9"].state == "err-disabled"
    client.apply(C.strip_indent(C.err_recover(["Ethernet1/9"])))
    client.apply(C.strip_indent(C.port_protection(
        [by["Ethernet1/3"]], sec.ports,
        {"stp_type": "edge", "bpduguard": "enable", "psec": True, "psec_max": 2,
         "storm": {"broadcast": "", "multicast": "3"}}, sec.features)))
    client.apply(C.strip_indent(C.stp_priority([30], 4096)))
    client.apply(C.strip_indent(C.dhcp_settings(sec, True, [10, 30], [30])))
    client.apply(C.static_mac_add("0050.56aa.0002", 10, "Ethernet1/3"))
    info = client.security()
    e3 = info.config.port("Ethernet1/3")
    assert (e3.stp_type, e3.bpduguard, e3.psec, e3.max_macs, e3.storm) == ("edge", "enable", True, 2,
                                                                            {"multicast": "3.00"})
    assert {p.name: p for p in client.snapshot().ports}["Ethernet1/9"].state == "connected"
    assert next(s for s in info.stp if s.vlan == 30).is_root
    assert info.config.dhcp_vlans == [10, 30] and info.config.arp_vlans == [30]
    assert any(e.mac == "0050.56aa.0002" and e.type == "static" for e in client.mac_table())
    with pytest.raises(CommandError):
        client.apply(["no mac address-table static 0050.56aa.0009 vlan 10 interface Ethernet1/3"])
