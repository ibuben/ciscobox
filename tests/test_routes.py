import pytest

from ciscobox import checks
from ciscobox import commands as C
from ciscobox.demo import DemoTransport
from ciscobox.model import NexusClient, Routing, format_uptime, parse_routes, parse_static_routes
from ciscobox.transport import CommandError

# Формат `show ip route vrf all | json` NX-OS 7.0(3)I7 (один VRF — dict, не list).
ROUTE_BODY = {"TABLE_vrf": {"ROW_vrf": {"vrf-name-out": "default", "TABLE_addrf": {"ROW_addrf": {
    "addrf": "ipv4", "TABLE_prefix": {"ROW_prefix": [
        {"ipprefix": "0.0.0.0/0", "ucast-nhops": "1", "TABLE_path": {"ROW_path": {
            "ipnexthop": "10.4.5.254", "ifname": "Vlan99", "uptime": "P12DT3H", "pref": "1",
            "metric": "0", "clientname": "static", "ubest": "true"}}},
        {"ipprefix": "10.4.5.0/24", "TABLE_path": {"ROW_path": {
            "ipnexthop": "10.4.5.1", "ifname": "Vlan99", "pref": "0", "metric": "0",
            "clientname": "direct", "ubest": "true"}}},
        {"ipprefix": "10.200.0.0/16", "TABLE_path": {"ROW_path": [
            {"ipnexthop": "10.4.5.2", "ifname": "Vlan99", "pref": "110", "metric": "41",
             "clientname": "ospf-1", "ubest": "true"},
            {"ipnexthop": "10.4.5.3", "ifname": "Vlan99", "pref": "110", "metric": "41",
             "clientname": "ospf-1", "ubest": "true"}]}},
    ]}}}}}}

CONFIG = """
ip route 0.0.0.0/0 10.4.5.254
ip route 172.31.0.0/16 10.77.0.1 name old-dc
vrf context management
  ip route 0.0.0.0/0 192.0.2.1
interface Vlan99
  ip address 10.4.5.1/24
"""


def test_parse_routes():
    routes = parse_routes(ROUTE_BODY)
    assert [(r.prefix, r.nexthop, r.flags) for r in routes] == [
        ("0.0.0.0/0", "10.4.5.254", "AS"), ("10.4.5.0/24", "10.4.5.1", "AC"),
        ("10.200.0.0/16", "10.4.5.2", "AD"), ("10.200.0.0/16", "10.4.5.3", "AD")]
    assert routes[0].uptime == "12d 03:00:00" and routes[2].pref == 110 and routes[2].metric == 41
    assert format_uptime("02:11:09") == "02:11:09"


def test_routing_rows_lookup_and_inactive():
    routing = Routing(parse_routes(ROUTE_BODY), parse_static_routes(CONFIG))
    rows = routing.rows()
    inactive = [r for r in rows if r.inactive and r.vrf == "default"]
    assert [(r.prefix, r.name, r.flags) for r in inactive] == [("172.31.0.0/16", "old-dc", "S")]
    # management-статики нет в таблице default — тоже неактивна (в этом тестовом наборе)
    assert len(routing.inactive_statics()) == 2
    assert routing.static_of(rows[0]).line == "0.0.0.0/0 10.4.5.254"
    assert routing.static_of(inactive[0]).name == "old-dc"
    assert [r.nexthop for r in routing.lookup("10.200.1.1", "default")] == ["10.4.5.2", "10.4.5.3"]
    assert routing.lookup("8.8.8.8", "default")[0].prefix == "0.0.0.0/0"
    assert routing.lookup("8.8.8.8", "blue") == []


def test_check_prefix():
    assert C.check_prefix("10.1.0.0/16") == "10.1.0.0/16"
    assert C.check_prefix("10.1.0.0 255.255.0.0") == "10.1.0.0/16"
    assert C.check_prefix("default") == "0.0.0.0/0"
    with pytest.raises(C.ValidationError, match="10.1.0.0/16"):
        C.check_prefix("10.1.2.3/16")
    for bad in ["10.1.0.0", "abc", "10.1.0.0/40"]:
        with pytest.raises(C.ValidationError):
            C.check_prefix(bad)


def test_static_commands():
    assert C.static_add("default", "10.1.0.0/16", "172.16.0.2", name="dc2", pref=200) == [
        "ip route 10.1.0.0/16 172.16.0.2 name dc2 200"]
    assert C.static_add("blue", "0.0.0.0/0", "10.0.0.1") == [
        "vrf context blue", "  ip route 0.0.0.0/0 10.0.0.1", "exit"]
    assert C.static_add("default", "10.9.0.0/16", iface="Null0") == ["ip route 10.9.0.0/16 Null0"]
    for kw in [dict(), dict(nexthop="1.2.3"), dict(iface="Null0", nexthop="10.0.0.1"),
               dict(nexthop="10.0.0.1", pref=0), dict(nexthop="10.0.0.1", name="с пробелом")]:
        with pytest.raises(C.ValidationError):
            C.static_add("default", "10.1.0.0/16", **kw)
    statics = parse_static_routes(CONFIG)
    assert C.static_delete(statics) == [
        "no ip route 0.0.0.0/0 10.4.5.254", "no ip route 172.31.0.0/16 10.77.0.1 name old-dc",
        "vrf context management", "  no ip route 0.0.0.0/0 192.0.2.1", "exit"]


def test_route_checks():
    client = NexusClient(DemoTransport())
    snap, routing = client.snapshot(), client.routing()
    w = checks.route_add("default", "10.60.0.0/16", "10.77.0.9", routing, snap, "10.99.0.2", "")
    assert any("недостижим" in x for x in w)
    w = checks.route_add("default", "0.0.0.0/0", "10.20.0.254", routing, snap, "10.99.0.2", "")
    assert any("ECMP" in x for x in w)
    w = checks.route_add("default", "192.168.7.0/24", "10.20.0.9", routing, snap, "10.99.0.2", "192.168.7.15")
    assert any("Ваш ПК" in x for x in w)
    default = next(s for s in routing.statics if s.vrf == "default" and s.prefix == "0.0.0.0/0")
    w = checks.route_delete([default], routing, snap, "10.99.0.2", "192.168.100.5")
    assert any("по умолчанию" in x for x in w) and any("потеряет связь" in x for x in w)


def test_routes_end_to_end_on_demo():
    client = NexusClient(DemoTransport())
    client.apply(C.strip_indent(C.static_add("default", "10.70.0.0/16", "10.20.0.7", name="lab")))
    client.apply(C.strip_indent(C.static_add("blue", "0.0.0.0/0", "10.0.0.1")))
    routing = client.routing()
    lab = next(r for r in routing.rows() if r.prefix == "10.70.0.0/16")
    assert lab.flags == "AS" and lab.iface == "Vlan20" and lab.name == "lab"
    assert any(s.vrf == "blue" for s in routing.statics)
    assert "vrf context blue\n  ip route 0.0.0.0/0 10.0.0.1" in client.running_config()
    client.apply(C.strip_indent(C.static_delete([routing.static_of(lab)])))
    assert "10.70.0.0/16" not in {r.prefix for r in client.routing().rows()}
    with pytest.raises(CommandError):
        client.apply(["no ip route 10.71.0.0/16 10.20.0.7"])
