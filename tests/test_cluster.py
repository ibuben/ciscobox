from datetime import datetime, timedelta

import pytest

from nexusgui import cluster as K
from nexusgui import commands as C
from nexusgui import locate as L
from nexusgui import rollback as R
from nexusgui.demo import DemoTransport
from nexusgui.model import MacEntry, NexusClient, Port, Snapshot
from nexusgui.rollback import RollbackError
from nexusgui.transport import CommandError

HOSTS = ["Ethernet1/41", "Ethernet1/42", "Ethernet1/43", "Ethernet1/44", "port-channel2"]


def _demo():
    t = DemoTransport()
    c = NexusClient(t)
    return t, c, c.snapshot(), c.security().config


# =========================================================================== хосты


def test_auto_group_skips_switch_uplinks():
    _, _, snap, _ = _demo()
    auto = K.auto_host_ports(snap)
    assert "Ethernet1/49" not in auto and "Ethernet1/51" not in auto   # core по LLDP, участник PC
    assert set(HOSTS) <= set(auto)
    hosts = K.host_ports(HOSTS, snap)
    assert [h.host for h in hosts] == ["esx01", "esx02", "esx03", "esx04", "esx05"]
    assert [m.name for m in hosts[-1].members] == ["Ethernet1/45", "Ethernet1/46"]


def test_majority_deviations_and_conform():
    _, client, snap, sec = _demo()
    hosts = K.host_ports(HOSTS, snap)
    existing = {v.id for v in snap.vlans}
    exp = K.expected_from_majority(hosts, sec, existing)
    assert exp.vlans == {10, 20, 30, 100, 101} and exp.mtu == 9216 and exp.stp_type == "edge"
    devs = {h.name: K.deviation(h, exp, sec, existing) for h in hosts}
    assert devs["Ethernet1/44"].missing == {101}
    assert devs["port-channel2"].extra == {40}
    assert devs["Ethernet1/43"].other == ["MTU 1500 вместо 9216"]
    assert not devs["Ethernet1/41"].any
    cmds = K.conform(hosts, exp, sec, existing_vlans=existing)
    # Один блок на интерфейс, edge на trunk превращается в edge trunk
    assert cmds == ["interface Ethernet1/43", "  mtu 9216",
                    "interface Ethernet1/44", "  switchport trunk allowed vlan add 101",
                    "  spanning-tree port type edge trunk", "  spanning-tree bpduguard enable",
                    "interface port-channel2", "  switchport trunk allowed vlan remove 40"]
    w = K.conform_warnings(hosts, exp, cmds, snap)
    assert any("esx05" in x and "40" in x for x in w)
    client.apply(C.strip_indent(cmds))
    snap = client.snapshot()
    sec = client.security().config
    hosts = K.host_ports(HOSTS, snap)
    assert not any(K.deviation(h, exp, sec, existing).any for h in hosts)


def test_majority_tie_gives_no_expectation():
    a = K.HostPort(Port("Ethernet1/1", mode="trunk", mtu=1500), vlans={10})
    b = K.HostPort(Port("Ethernet1/2", mode="trunk", mtu=9216), vlans={10, 20})
    exp = K.expected_from_majority([a, b])
    assert exp.mtu is None and exp.vlans == {10}   # VLAN 20 только у половины — не обязателен


def test_profile_check_and_conform():
    pr = K.check_profile(K.PortProfile("гипервизор", vlans="10, 20-21", native=1, mtu=9216, strict=True))
    assert pr.vlans == "10,20-21"
    with pytest.raises(C.ValidationError):
        K.check_profile(K.PortProfile("x", mtu=4000))
    with pytest.raises(C.ValidationError):
        K.check_profile(K.PortProfile("x", mode="access", vlans="10,20"))
    exp = K.expected_from_profile(pr)
    # trunk «all» + строгий профиль → явная замена списка
    h = K.HostPort(Port("Ethernet1/9", mode="trunk", trunk_vlans="1-4094", mtu=1500, native_vlan=1),
                   vlans=set(range(1, 4095)))
    cmds = K.conform([h], exp, existing_vlans={1, 10, 20})
    assert cmds == ["vlan 21", "interface Ethernet1/9", "  switchport trunk allowed vlan 10,20-21", "  mtu 9216"]
    w = K.conform_warnings([h], exp, cmds, Snapshot())
    assert any("21" in x and "созданы" in x for x in w) and any("убраны" in x for x in w)


def test_vlan_on_hosts_only_where_needed():
    _, _, snap, _ = _demo()
    hosts = K.host_ports(HOSTS, snap)
    existing = {v.id for v in snap.vlans}
    assert K.vlan_on_hosts(hosts, [101], True, existing) == [
        "interface Ethernet1/44", "  switchport trunk allowed vlan add 101"]
    assert K.vlan_on_hosts(hosts, [120], True, existing, {120: "vm-new"})[:2] == ["vlan 120", "  name vm-new"]
    assert K.vlan_on_hosts(hosts, [40], False, existing) == [
        "interface port-channel2", "  switchport trunk allowed vlan remove 40"]


# =========================================================================== где адрес


ARP = {"TABLE_vrf": {"ROW_vrf": {"vrf-name-out": "default", "TABLE_adj": {"ROW_adj": [
    {"intf-out": "Vlan20", "ip-addr-out": "10.20.0.15", "time-stamp": "00:01:02", "mac": "0050.56aa.0003"},
    {"intf-out": "Vlan20", "ip-addr-out": "10.20.0.16", "time-stamp": "-", "mac": "INCOMPLETE"},
    {"intf-out": "Eth1/48", "ip-addr-out": "172.16.0.2", "time-stamp": "00:00:10", "mac": "0023.04aa.0002"},
]}}}}


def test_arp_and_endpoints():
    arp = L.parse_arp(ARP)
    assert [(a.ip, a.vlan, a.iface) for a in arp] == [("10.20.0.15", "20", "Vlan20"),
                                                      ("172.16.0.2", "", "Ethernet1/48")]
    snap = Snapshot(ports=[Port("port-channel2", description="esx05"), Port("Ethernet1/45", channel="port-channel2"),
                           Port("Ethernet1/48", mode="routed", description="router1")])
    macs = [MacEntry("0050.56aa.0003", "20", "port-channel2", "dynamic"),
            MacEntry("0050.56aa.0009", "100", "port-channel2", "dynamic"),
            MacEntry("0000.0c9f.f00a", "-", "sup-eth1(R)", "static")]
    eps = L.endpoints(arp, macs, snap)
    assert [e.path for e in eps] == [
        "10.20.0.15 → 0050.56aa.0003 → VLAN 20 → port-channel2 (Ethernet1/45) → esx05",
        "172.16.0.2 → 0023.04aa.0002 → Ethernet1/48 → router1",
        "0050.56aa.0009 → VLAN 100 → port-channel2 (Ethernet1/45) → esx05"]
    vm = eps[0]
    for q in ("10.20.0.15", "10.20.", "00:50:56:AA:00:03", "005056aa0003", "esx05"):
        assert L.match(vm, q), q
    assert not L.match(vm, "10.20.0.1")   # полный IP — только точное совпадение


def test_mac_moves_log_and_tracker():
    text = ("2026 Dec  3 10:00:00 sw1 %L2FM-4-L2FM_MAC_MOVE: Mac 0050.56bb.0bad in vlan 20 has moved from "
            "Eth1/43 to Po2\n"
            "2026 Dec  3 10:01:00 sw1 %L2FM-4-L2FM_MAC_MOVE: Mac 0050.56bb.0bad in vlan 20 has moved from "
            "Po2 to Eth1/43\n"
            "2026 Dec  3 10:02:00 sw1 %L2FM-4-L2FM_MAC_MOVE2: Mac 0050.56bb.0bad in vlan 20 has moved between "
            "Eth1/43 and Po2\n"
            "2026 Dec  3 08:00:00 sw1 %L2FM-4-L2FM_MAC_MOVE: Mac 0050.56aa.0001 in vlan 10 has moved from "
            "Eth1/41 to Eth1/42\n")
    moves = L.parse_mac_moves(text)
    assert moves[0].when == datetime(2026, 12, 3, 10, 0) and moves[0].dst == "port-channel2"
    summary = L.summarize_moves(moves)
    assert summary[("0050.56bb.0bad", "20")].flapping and summary[("0050.56bb.0bad", "20")].count == 3
    assert not summary[("0050.56aa.0001", "10")].flapping
    tr = L.MoveTracker()
    tr.update([MacEntry("0050.56aa.0001", "10", "Ethernet1/41", "dynamic")])
    new = tr.update([MacEntry("0050.56aa.0001", "10", "Ethernet1/42", "dynamic")])
    assert [(m.src, m.dst, m.source) for m in new] == [("Ethernet1/41", "Ethernet1/42", "программа")]


def test_demo_locate():
    _, client, snap, _ = _demo()
    eps = L.endpoints(client.arp_table(), client.mac_table(), snap)
    flap = next(e for e in eps if e.mac == "0050.56bb.0bad")
    assert flap.port == "port-channel2" and flap.ip.startswith("10.20.0.") and flap.host == "esx05.lab.local"
    summary = L.summarize_moves(client.mac_move_log())
    assert summary[("0050.56bb.0bad", "20")].flapping


# =========================================================================== checkpoint и автооткат

SUMMARY = """
User Checkpoint Summary
--------------------------------------------------------------------------------
1) before-vlan120:
Created by admin
Created at Thu, 10:15:22 03 Dec 2026
Size is 23,456 bytes
Description: None

2) nexusgui-20261203-101800:
Created by admin
Created at Thu, 10:18:00 03 Dec 2026
Size is 23,500 bytes
Description: nexusgui auto-rollback point

System Checkpoint Summary
--------------------------------------------------------------------------------
3) system-fm-vrrp:
Created by admin
Created at Mon, 09:00:00 01 Jan 2024
Size is 21,000 bytes
Description: Created by Feature Manager.
"""


def test_parse_checkpoints_and_clock():
    cps = R.parse_checkpoints(SUMMARY)
    assert [(c.name, c.system, c.ours) for c in cps] == [
        ("before-vlan120", False, False), ("nexusgui-20261203-101800", False, True), ("system-fm-vrrp", True, False)]
    assert cps[0].description == "" and cps[0].size == "23,456 bytes"
    assert R.parse_clock("Time source is NTP\n10:15:22.123 UTC Thu Dec 03 2026\n") == datetime(2026, 12, 3, 10, 15, 22)
    assert R.parse_clock("garbage") is None


def test_schedule_commands_and_rollback_output():
    at = R.schedule_time(datetime(2026, 12, 3, 23, 57, 10), 5)
    assert at == datetime(2026, 12, 4, 0, 3)
    cmds = R.schedule_cmds("cp1", at, scheduler_enabled=False)
    assert cmds[0] == "feature scheduler" and "  rollback running-config checkpoint cp1" in cmds
    assert "  time start 2026:Dec:04:00:03" in cmds
    assert R.cancel_cmds(False)[-1] == "no feature scheduler" and len(R.cancel_cmds(True)) == 2
    ok = ("Note: Applying config parallelly may fail Rollback verification\nCollecting Running-Config\n"
          "Rollback completed successfully.\n")
    assert R.rollback_failed(ok) == ""
    assert R.rollback_failed("Collecting Running-Config\nRollback failed.\n") == "Rollback failed."
    with pytest.raises(RollbackError):
        R.create_cmd("bad name")


def test_auto_rollback_confirm_and_timeout_on_demo():
    t, client, _, _ = _demo()
    # подтверждение: задача снята, scheduler выключен обратно, checkpoint удалён
    p = client.arm_rollback(5, "test")
    assert p.checkpoint in t.checkpoints and R.JOB in t.sched and t.features["scheduler"]
    client.apply(["interface Ethernet1/41", "shutdown"])
    client.confirm_rollback(p)
    assert not t.sched and not t.features["scheduler"] and p.checkpoint not in t.checkpoints
    assert t.ports["Ethernet1/41"]["shutdown"]
    # не подтвердили: в назначенное время коммутатор сам откатывается (и убирает scheduler)
    p = client.arm_rollback(5, "test2")
    client.apply(["interface Ethernet1/41", "no shutdown", "interface Ethernet1/42", "shutdown"])
    t.now = lambda: p.switch_time + timedelta(seconds=1)
    st = {x.name: x.state for x in client.snapshot().ports}
    assert st["Ethernet1/42"] == "connected" and st["Ethernet1/41"] == "disabled"
    assert not t.sched and not t.features["scheduler"]


def test_rollback_now_and_arm_failure_cleanup():
    t, client, _, _ = _demo()
    p = client.arm_rollback(3, "x")
    client.apply(["interface Ethernet1/5", "description oops"])
    client.rollback_pending(p)
    assert t.ports["Ethernet1/5"]["desc"] == "pc-buh" and not t.sched and p.checkpoint not in t.checkpoints
    assert not R.leftover_job(client.running_config())
    # scheduler недоступен → изменение не отправляется, служебный checkpoint убран
    real_configure = t.configure

    def configure(cmds):
        if any(c.startswith("scheduler") for c in cmds):
            raise CommandError("scheduler job name x", "% Permission denied")
        return real_configure(cmds)

    t.configure = configure
    with pytest.raises(RollbackError):
        client.arm_rollback(5, "y")
    assert not [n for n in t.checkpoints if n.startswith(R.CP_PREFIX)]
