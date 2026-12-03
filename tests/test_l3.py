import pytest

from ciscobox import checks
from ciscobox import commands as C
from ciscobox.demo import DemoTransport
from ciscobox.model import NexusClient, Port, parse_ip_interfaces, parse_l3, parse_vrfs

# Формат `show ip interface vrf all | json` NX-OS 7.0(3)I7: VRF в параллельной таблице.
IP_BODY = {
    "TABLE_intf": [
        {"ROW_intf": {"intf-name": "Vlan10", "proto-state": "up", "link-state": "up", "admin-state": "up",
                      "prefix": "10.10.0.1", "subnet": "10.10.0.0", "masklen": "24",
                      "TABLE_secondary_address": {"ROW_secondary_address": {
                          "prefix1": "10.10.1.1", "subnet1": "10.10.1.0", "masklen1": "24"}}}},
        {"ROW_intf": {"intf-name": "mgmt0", "proto-state": "up", "link-state": "up", "admin-state": "up",
                      "prefix": "192.0.2.10", "masklen": 24}},
        {"ROW_intf": {"intf-name": "Eth1/48", "proto-state": "down", "link-state": "down",
                      "admin-state": "down", "prefix": "172.16.0.1", "masklen": "30"}},
    ],
    "TABLE_vrf": [
        {"ROW_vrf": {"vrf-name-out": "default"}},
        {"ROW_vrf": {"vrf-name-out": "management"}},
        {"ROW_vrf": {"vrf-name-out": "default"}},
    ],
}


def test_parse_ip_interfaces_parallel_vrf_table():
    found = parse_ip_interfaces(IP_BODY)
    v10, mgmt, e48 = found["Vlan10"], found["mgmt0"], found["Ethernet1/48"]
    assert [a.cidr for a in v10.addresses] == ["10.10.0.1/24", "10.10.1.1/24"]
    assert v10.secondaries[0].secondary and v10.primary.cidr == "10.10.0.1/24"
    assert mgmt.vrf == "management" and not mgmt.editable
    assert e48.kind == "routed" and not e48.admin_up and e48.oper == "down"


def test_parse_ip_interfaces_vrf_in_row():
    body = {"TABLE_intf": {"ROW_intf": {"vrf-name-out": "blue", "intf-name": "loopback5",
                                        "proto-state": "up", "admin-state": "up",
                                        "prefix": "10.5.5.5", "masklen": "32"}}}
    lo = parse_ip_interfaces(body)["loopback5"]
    assert lo.vrf == "blue" and lo.addresses[0].cidr == "10.5.5.5/32" and lo.deletable


def test_parse_l3_adds_svi_without_address_and_routed_ports():
    iface = {"TABLE_interface": {"ROW_interface": [
        {"interface": "Vlan10", "svi_desc": "gw", "svi_mtu": 9216},
        {"interface": "Vlan77", "svi_admin_state": "down", "svi_line_proto": "down"},
        {"interface": "Ethernet1/1", "eth_mtu": "1500"},
    ]}}
    ports = [Port("Ethernet1/48", mode="routed", state="connected", description="p2p"),
             Port("Ethernet1/2", mode="routed", state="notconnect"),
             Port("Ethernet1/1", mode="access")]
    l3 = {i.name: i for i in parse_l3(IP_BODY, iface, ports)}
    assert l3["Vlan10"].description == "gw" and l3["Vlan10"].mtu == 9216
    assert l3["Vlan77"].addresses == [] and not l3["Vlan77"].admin_up
    assert l3["Ethernet1/2"].addresses == []          # routed без адреса тоже виден
    assert l3["Ethernet1/48"].admin_up                # состояние порта главнее
    assert "Ethernet1/1" not in l3                    # L2-порт — не L3
    assert list(l3)[0] == "mgmt0"


def test_parse_vrfs():
    body = {"TABLE_vrf": {"ROW_vrf": [{"vrf_name": "management"}, {"vrf_name": "blue"},
                                      {"vrf_name": "default"}]}}
    assert parse_vrfs(body) == ["default", "management", "blue"]


def test_check_ip():
    assert C.check_ip(" 10.0.10.1/24 ") == "10.0.10.1/24"
    assert C.check_ip("10.0.10.1 255.255.255.0") == "10.0.10.1/24"
    assert C.check_ip("10.0.0.1/32") == "10.0.0.1/32"
    assert C.check_ip("10.0.0.0/31") == "10.0.0.0/31"
    for bad in ["10.0.10.1", "10.0.10.0/24", "10.0.10.255/24", "300.1.1.1/24", "224.0.0.1/24",
                "127.0.0.1/8", "abc", "10.0.0.1/33"]:
        with pytest.raises(C.ValidationError):
            C.check_ip(bad)
    assert C.check_ip_list("10.0.1.1/24, 10.0.2.1/24\n") == ["10.0.1.1/24", "10.0.2.1/24"]
    with pytest.raises(C.ValidationError):
        C.check_ip_list("10.0.1.1/24, 10.0.1.1/24")


def test_l3_create_and_delete_commands():
    assert C.strip_indent(C.l3_create("svi", 40, "10.40.0.1/24", "gw cams", "blue")) == [
        "interface Vlan40", "vrf member blue", "description gw cams", "ip address 10.40.0.1/24", "no shutdown"]
    assert C.strip_indent(C.l3_create("loopback", 1, "", "", "default", up=False)) == [
        "interface loopback1", "shutdown"]
    assert C.l3_delete(["Vlan40", "loopback1"]) == ["no interface Vlan40", "no interface loopback1"]
    with pytest.raises(C.ValidationError):
        C.l3_delete(["Ethernet1/48"])
    with pytest.raises(C.ValidationError):
        C.l3_admin(["mgmt0"], False)
    with pytest.raises(C.ValidationError):
        C.l3_create("svi", 4000, "10.1.1.1/24")


def test_l3_addresses_diff():
    f = lambda *a: C.strip_indent(C.l3_addresses("Vlan10", *a))  # noqa: E731
    # без изменений
    assert f("default", "10.10.0.1/24", ["10.10.1.1/24"], "default", "10.10.0.1/24", ["10.10.1.1/24"]) == []
    # замена основного, удаление и добавление вторичного: сначала снимаем вторичный
    assert f("default", "10.10.0.1/24", ["10.10.1.1/24"], "default", "10.10.0.2/24", ["10.10.2.1/24"]) == [
        "interface Vlan10", "no ip address 10.10.1.1/24 secondary", "ip address 10.10.0.2/24",
        "ip address 10.10.2.1/24 secondary"]
    # снятие всех адресов
    assert f("default", "10.10.0.1/24", ["10.10.1.1/24"], "default", "", []) == [
        "interface Vlan10", "no ip address 10.10.1.1/24 secondary", "no ip address 10.10.0.1/24"]
    # смена VRF: адреса назначаются заново
    assert f("default", "10.10.0.1/24", [], "blue", "10.10.0.1/24", []) == [
        "interface Vlan10", "vrf member blue", "ip address 10.10.0.1/24"]
    with pytest.raises(C.ValidationError):
        f("default", "", [], "default", "", ["10.10.1.1/24"])


def test_l3_checks():
    snap = NexusClient(DemoTransport()).snapshot()
    by = {i.name: i for i in snap.l3}
    assert any("пересекается" in w for w in checks.l3_create("Vlan40", "10.10.0.5/24", "default", snap))
    assert not checks.l3_create("Vlan40", "10.10.0.5/24", "blue", snap)[1:]  # VLAN 40 нет — одно предупр.
    assert any("связь" in w for w in checks.l3_admin([by["Vlan99"]], False, "10.99.0.2"))
    assert any("связь" in w for w in checks.l3_change(by["Vlan99"], "default", [], snap, "10.99.0.2"))
    assert not checks.session_loss([by["Vlan10"]], "10.99.0.2")


def test_l3_end_to_end_on_demo():
    client = NexusClient(DemoTransport())
    client.apply(C.strip_indent(C.l3_create("svi", 30, "", "voip")))
    client.apply(C.strip_indent(C.l3_create("svi", 40, "10.40.0.1/24", "cams")))
    client.apply(C.strip_indent(C.l3_addresses("Vlan10", "default", "10.10.0.1/24", ["10.10.1.1/24"],
                                               "default", "10.10.0.1/24", ["10.10.2.1/24"])))
    l3 = {i.name: i for i in client.snapshot().l3}
    assert l3["Vlan40"].addr_summary == "10.40.0.1/24" and l3["Vlan40"].description == "cams"
    assert l3["Vlan30"].admin_up
    assert [a.cidr for a in l3["Vlan10"].addresses] == ["10.10.0.1/24", "10.10.2.1/24"]
    # пересечение адресов демо отклоняет, как NX-OS
    from ciscobox.transport import CommandError
    with pytest.raises(CommandError):
        client.apply(C.strip_indent(C.l3_create("loopback", 9, "10.40.0.9/32")))
    client.apply(C.l3_delete(["Vlan40"]))
    assert "Vlan40" not in {i.name for i in client.snapshot().l3}
    assert "ip address 10.10.2.1/24 secondary" in client.running_config()
