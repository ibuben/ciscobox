import pytest

from nexusgui import commands as C
from nexusgui.demo import DemoTransport
from nexusgui.model import NexusClient, parse_ports, parse_vlans, rows


# --------------------------------------------------------------------------- разбор NX-OS JSON


def test_rows_single_dict_and_list():
    assert rows({"T": {"R": {"a": 1}}}, "T", "R") == [{"a": 1}]
    assert rows({"T": {"R": [{"a": 1}, {"a": 2}]}}, "T", "R") == [{"a": 1}, {"a": 2}]
    assert rows({}, "T", "R") == []
    assert rows(None, "T", "R") == []


def test_parse_ports_real_shape():
    status = {"TABLE_interface": {"ROW_interface": [
        {"interface": "mgmt0", "name": "--", "state": "connected", "vlan": "routed",
         "duplex": "full", "speed": "1000", "type": "--"},
        {"interface": "Ethernet1/10", "state": "disabled", "vlan": "1",
         "duplex": "auto", "speed": "auto", "type": "10Gbase-SR"},
        {"interface": "Ethernet1/2", "name": "srv", "state": "connected", "vlan": "trunk",
         "duplex": "full", "speed": "10G", "type": "10Gbase-SR"},
    ]}}
    switchport = {"TABLE_interface": {"ROW_interface": [
        {"interface": "Ethernet1/10", "switchport": "Enabled", "oper_mode": "access",
         "access_vlan": "1", "native_vlan": "1", "trunk_vlans": "1-4094"},
        {"interface": "Ethernet1/2", "switchport": "Enabled", "oper_mode": "trunk",
         "access_vlan": "1", "native_vlan": "99", "trunk_vlans": "10,20,99"},
    ]}}
    ports = parse_ports(status, switchport)
    names = [p.name for p in ports]
    assert names == ["Ethernet1/2", "Ethernet1/10", "mgmt0"]  # естественная сортировка
    e2, e10, mgmt = ports
    assert e2.mode == "trunk" and e2.native_vlan == 99 and e2.trunk_vlans == "10,20,99"
    assert e10.mode == "access" and not e10.admin_up
    assert mgmt.mode == "routed" and not mgmt.editable


def test_parse_vlans():
    body = {"TABLE_vlanbriefxbrief": {"ROW_vlanbriefxbrief": {
        "vlanshowbr-vlanid": 10, "vlanshowbr-vlanid-utf": 10, "vlanshowbr-vlanname": "users",
        "vlanshowbr-vlanstate": "active", "vlanshowbr-shutstate": "noshutdown",
        "vlanshowplist-ifidx": "Ethernet1/1-4,Ethernet1/49"}}}
    [v] = parse_vlans(body)
    assert (v.id, v.name, v.ports) == (10, "users", "Ethernet1/1-4, Ethernet1/49")


# --------------------------------------------------------------------------- построение команд


def test_vlan_list():
    assert C.parse_vlan_list("30, 10,20-22") == [10, 20, 21, 22, 30]
    assert C.compress_vlans([10, 20, 21, 22, 30]) == "10,20-22,30"
    for bad in ["0", "4095", "3970", "10-5", "abc", ""]:
        with pytest.raises(C.ValidationError):
            C.parse_vlan_list(bad)


def test_port_commands():
    assert C.strip_indent(C.port_admin(["Ethernet1/1"], False)) == ["interface Ethernet1/1", "shutdown"]
    assert C.strip_indent(C.port_access(["Ethernet1/1"], 10)) == [
        "interface Ethernet1/1", "switchport", "switchport mode access", "switchport access vlan 10"]
    assert C.strip_indent(C.port_trunk(["Ethernet1/49"], None, "30, 31", C.TRUNK_ADD))[-1] == \
        "switchport trunk allowed vlan add 30-31"
    assert C.strip_indent(C.port_description(["Ethernet1/1"], "  "))[-1] == "no description"


def test_merge_blocks():
    cmds = (C.port_description(["Ethernet1/1"], "x") + C.port_access(["Ethernet1/1"], 10)
            + C.port_admin(["Ethernet1/2"], True))
    merged = C.strip_indent(C.merge_blocks(cmds))
    assert merged.count("interface Ethernet1/1") == 1
    assert merged == ["interface Ethernet1/1", "description x", "switchport", "switchport mode access",
                      "switchport access vlan 10", "interface Ethernet1/2", "no shutdown"]
    # другой интерфейс между блоками — заголовок нужен снова
    cmds = C.port_admin(["Ethernet1/1"], True) + C.port_admin(["Ethernet1/2"], True) + C.port_admin(["Ethernet1/1"], False)
    assert C.strip_indent(C.merge_blocks(cmds)).count("interface Ethernet1/1") == 2


def test_port_validation():
    with pytest.raises(C.ValidationError):
        C.port_admin(["mgmt0"], False)  # mgmt0 трогать нельзя
    with pytest.raises(C.ValidationError):
        C.port_description(["Ethernet1/1"], "сервер")  # не ASCII
    with pytest.raises(C.ValidationError):
        C.port_trunk(["Ethernet1/1"], None, "", C.TRUNK_ADD)


def test_vlan_commands():
    assert C.vlan_create(10, "users") == ["vlan 10", "  name users", "exit"]
    assert C.vlan_delete([12, 10, 11]) == ["no vlan 10-12"]
    with pytest.raises(C.ValidationError):
        C.vlan_delete([1])
    with pytest.raises(C.ValidationError):
        C.vlan_create(10, "bad name")


# --------------------------------------------------------------------------- сквозной сценарий на демо


def test_end_to_end_on_demo():
    client = NexusClient(DemoTransport())
    assert client.info().hostname == "demo-sw1"

    client.apply(C.strip_indent(C.vlan_create(40, "cameras")))
    client.apply(C.strip_indent(C.port_access(["Ethernet1/3", "Ethernet1/4"], 40)))
    client.apply(C.strip_indent(C.port_trunk(["Ethernet1/49"], None, "40", C.TRUNK_ADD)))
    client.apply(C.strip_indent(C.port_admin(["Ethernet1/3"], False)))

    snap = client.snapshot()
    ports = {p.name: p for p in snap.ports}
    vlans = {v.id: v for v in snap.vlans}
    assert vlans[40].name == "cameras"
    assert ports["Ethernet1/4"].access_vlan == 40
    assert not ports["Ethernet1/3"].admin_up
    assert ports["Ethernet1/49"].trunk_vlans == "1,10,20,30,40,99"
    assert "Ethernet1/4" in vlans[40].ports

    client.apply(C.strip_indent(C.vlan_delete([40])))
    assert 40 not in {v.id for v in client.snapshot().vlans}
