"""Счётчики, трансиверы, port-channel, бэкап и diff."""

import pytest

from ciscobox import commands as C
from ciscobox import configtools
from ciscobox.demo import DemoTransport
from ciscobox.model import (
    LEVEL_ALARM,
    LEVEL_OK,
    LEVEL_WARN,
    NexusClient,
    Port,
    parse_feature,
    parse_port_channel_list,
    parse_stats,
    parse_transceivers,
)
from ciscobox.transport import CommandError


def ports_of(client):
    return {p.name: p for p in client.snapshot().ports}


# --------------------------------------------------------------------------- счётчики


def test_parse_stats():
    body = {"TABLE_interface": {"ROW_interface": [
        {"interface": "Ethernet1/1", "eth_mtu": "1500", "eth_bw": 10000000,
         "eth_inrate1_bits": "2500000000", "eth_outrate1_bits": "100", "eth_crc": "3",
         "eth_inerr": "3", "eth_outerr": "0", "eth_indiscard": "0", "eth_outdiscard": "7",
         "eth_link_flapped": "2week(s)", "eth_clear_counters": "never"},
        {"interface": "mgmt0"},
    ]}}
    s = parse_stats(body)["Ethernet1/1"]
    assert s.in_pct == pytest.approx(25.0)
    assert (s.error_total, s.discard_total) == (6, 7)
    assert s.last_flap == "2week(s)"


def test_clear_counters_demo():
    client = NexusClient(DemoTransport())
    assert client.snapshot().stats["Ethernet1/10"].crc == 152
    assert C.clear_counters(["Ethernet1/10"]) == ["clear counters interface Ethernet1/10"]
    assert C.clear_counters(None) == ["clear counters"]
    client.run(C.clear_counters(["Ethernet1/10"]))
    stats = client.snapshot().stats
    assert stats["Ethernet1/10"].crc == 0
    assert stats["Ethernet1/49"].out_discards > 0  # остальные порты не тронуты


# --------------------------------------------------------------------------- трансиверы


def test_parse_transceiver_flags_and_thresholds():
    body = {"TABLE_interface": {"ROW_interface": [
        {"interface": "Ethernet1/1", "sfp": "present", "type": "10Gbase-SR", "name": "CISCO-FINISAR ",
         "partnum": "FTLX", "serialnum": "S1",
         "TABLE_lane": {"ROW_lane": {"temperature": "30", "rx_pwr": "-12.5", "rx_pwr_flag": "-",
                                     "tx_pwr": "-2.0", "tx_pwr_flag": ""}}},
        {"interface": "Ethernet1/2", "sfp": "present", "rx_pwr": "-20.0",
         "rx_pwr_alrm_lo": "-14.0", "rx_pwr_warn_lo": "-10.0"},
        {"interface": "Ethernet1/3", "sfp": "not present"},
    ]}}
    t1, t2, t3 = parse_transceivers(body)
    assert t1.vendor == "CISCO-FINISAR" and t1.level == LEVEL_WARN
    assert t1.worst("rx_pwr") == -12.5 and "Rx -12.5" in t1.issues[0]
    assert t2.level == LEVEL_ALARM  # флага нет — по порогам
    assert not t3.present and t3.level == LEVEL_OK and not t3.has_dom


def test_demo_transceivers():
    tr = {t.port: t for t in NexusClient(DemoTransport()).transceivers()}
    assert tr["Ethernet1/1"].level == LEVEL_OK
    assert tr["Ethernet1/20"].level == LEVEL_WARN
    assert tr["Ethernet1/32"].level == LEVEL_ALARM  # -14.2: ниже аварийного порога -13.97
    assert tr["Ethernet1/3"].level == LEVEL_ALARM  # нет линка: Rx -40
    assert tr["Ethernet1/3"].level_for(port_up=False) == LEVEL_OK and tr["Ethernet1/3"].no_light
    assert tr["Ethernet1/32"].level_for(port_up=True) == LEVEL_ALARM
    assert not tr["Ethernet1/6"].present
    assert len(tr["Ethernet1/49"].lanes) == 4


# --------------------------------------------------------------------------- port-channel


def test_parse_port_channel_and_feature():
    body = {"TABLE_channel": {"ROW_channel": {"group": 5, "port-channel": "port-channel5", "status": "SU",
                                              "layer": "S", "prtcl": "LACP",
                                              "TABLE_member": {"ROW_member": {"port": "Eth1/9",
                                                                              "port-status": "P"}}}}}
    [pc] = parse_port_channel_list(body)
    assert (pc.name, pc.group, pc.is_up, pc.is_lacp, pc.members) == \
        ("port-channel5", 5, True, True, [("Ethernet1/9", "P")])
    feat = {"TABLE_cfcFeatureCtrl2Table": {"ROW_cfcFeatureCtrl2Table": [
        {"cfcFeatureCtrlName2": "lacp", "cfcFeatureCtrlOpStatus2": "disabled"}]}}
    assert parse_feature(feat, "lacp") is False
    assert parse_feature(feat, "lldp") is None


def test_pc_create_validation():
    a = Port("Ethernet1/3", mode="access", access_vlan=10, mtu=1500)
    b = Port("Ethernet1/4", mode="access", access_vlan=20, mtu=1500)
    with pytest.raises(C.ValidationError, match="access VLAN"):
        C.pc_create(10, [a, b], "active")
    b.access_vlan = 10
    assert C.pc_create(10, [a, b], "active", "to-esx", lacp_enabled=False) == [
        "feature lacp",
        "interface Ethernet1/3", "  channel-group 10 mode active",
        "interface Ethernet1/4", "  channel-group 10 mode active",
        "interface port-channel10", "  description to-esx",
    ]
    with pytest.raises(C.ValidationError, match="уже существует"):
        C.pc_create(10, [a, b], "on", existing=[10])
    with pytest.raises(C.ValidationError, match="Ethernet"):
        C.pc_create(11, [Port("port-channel1")], "on")
    with pytest.raises(C.ValidationError, match="уже входят"):
        C.pc_create(11, [Port("Ethernet1/51", channel="port-channel1")], "on")


def test_pc_lifecycle_on_demo():
    t = DemoTransport()
    t.features["lacp"] = False
    client = NexusClient(t)
    snap = client.snapshot()
    assert snap.lacp_enabled is False
    ports = {p.name: p for p in snap.ports}

    # создание с выключенным LACP — команда feature lacp добавляется автоматически
    cmds = C.pc_create(10, [ports["Ethernet1/13"], ports["Ethernet1/14"]], "active", "esx-01",
                       lacp_enabled=snap.lacp_enabled)
    client.apply(C.strip_indent(cmds))
    snap = client.snapshot()
    pcs = {pc.name: pc for pc in snap.port_channels}
    assert pcs["port-channel10"].is_lacp
    assert [m for m, _ in pcs["port-channel10"].members] == ["Ethernet1/13", "Ethernet1/14"]
    ports = {p.name: p for p in snap.ports}
    assert ports["port-channel10"].description == "esx-01"

    # добавление порта с другой конфигурацией: force выравнивает его под port-channel
    client.apply(C.strip_indent(C.port_access(["Ethernet1/16"], 30)))
    ports = ports_of(client)
    client.apply(C.strip_indent(C.pc_add(pcs["port-channel10"], [ports["Ethernet1/16"]])))
    ports = ports_of(client)
    assert ports["Ethernet1/16"].channel == "port-channel10"
    assert ports["Ethernet1/16"].access_vlan == ports["Ethernet1/13"].access_vlan

    # удаление участника и всего port-channel
    client.apply(C.strip_indent(C.pc_remove([ports["Ethernet1/16"]])))
    assert ports_of(client)["Ethernet1/16"].channel == ""
    client.apply(C.pc_delete(pcs["port-channel10"]))
    ports = ports_of(client)
    assert "port-channel10" not in ports and ports["Ethernet1/13"].channel == ""


def test_demo_rejects_incompatible_member_without_force():
    client = NexusClient(DemoTransport())
    client.apply(C.strip_indent(C.port_access(["Ethernet1/16"], 30)))
    with pytest.raises(CommandError, match="incompatible"):
        client.apply(["interface Ethernet1/16", "channel-group 1 mode active"])


# --------------------------------------------------------------------------- бэкап и diff


def test_config_diff_ignores_volatile_lines():
    a = "!Command: show running-config\n!Time: Mon\n\nhostname sw1\ninterface Ethernet1/1\n  shutdown\n"
    b = "!Command: show running-config\n!Time: Tue\n\nhostname sw1\ninterface Ethernet1/1\n"
    assert configtools.config_diff(a, a.replace("Mon", "Tue")) == []
    diff = configtools.config_diff(a, b)
    assert "-  shutdown" in diff
    assert configtools.diff_stats(diff) == (0, 1)


def test_running_vs_startup_on_demo():
    client = NexusClient(DemoTransport())
    assert configtools.config_diff(client.startup_config(), client.running_config()) == []
    client.apply(C.strip_indent(C.port_description(["Ethernet1/3"], "new-server")))
    diff = configtools.config_diff(client.startup_config(), client.running_config())
    assert "+  description new-server" in diff
    client.save()
    assert configtools.config_diff(client.startup_config(), client.running_config()) == []


def test_save_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    path = configtools.save_backup("10.0.0.1", "sw1", "hostname sw1\n")
    assert path.exists() and path.parent.name == "10.0.0.1"
    assert path.name.startswith("sw1_running_")
    assert configtools.list_backups("10.0.0.1") == [path]
