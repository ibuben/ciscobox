from ciscobox import commands as C
from ciscobox.demo import DemoTransport
from ciscobox.model import NexusClient, normalize_ifname, parse_lldp, parse_mac_table
from ciscobox.transport import CommandError


def test_normalize_ifname():
    assert normalize_ifname("Eth1/49") == "Ethernet1/49"
    assert normalize_ifname("Ethernet1/1") == "Ethernet1/1"
    assert normalize_ifname("Po10") == "port-channel10"
    assert normalize_ifname("sup-eth1(R)") == "sup-eth1(R)"
    assert normalize_ifname("vPC Peer-Link") == "vPC Peer-Link"


def test_parse_mac_table_single_row_and_router_entry():
    body = {"TABLE_mac_address": {"ROW_mac_address": [
        {"disp_mac_addr": "0050.56AA.BBCC", "disp_type": "*", "disp_vlan": "10",
         "disp_is_static": "disabled", "disp_age": "0", "disp_port": "Ethernet1/10"},
        {"disp_mac_addr": "0000.0c9f.f00a", "disp_type": "G", "disp_vlan": "-",
         "disp_is_static": "enabled", "disp_age": "-", "disp_port": "sup-eth1(R)"},
        {"disp_mac_addr": "0050.56aa.0001", "disp_vlan": "20", "disp_is_static": "disabled",
         "disp_port": "Po1"},
    ]}}
    entries = parse_mac_table(body)
    by_mac = {e.mac: e for e in entries}
    e = by_mac["0050.56aa.bbcc"]
    assert (e.vlan, e.port, e.type) == ("10", "Ethernet1/10", "dynamic")
    assert e.mac_colon == "00:50:56:aa:bb:cc"
    assert by_mac["0000.0c9f.f00a"].type == "static"
    assert by_mac["0050.56aa.0001"].port == "port-channel1"
    # одна строка — dict, не список
    single = {"TABLE_mac_address": {"ROW_mac_address": body["TABLE_mac_address"]["ROW_mac_address"][0]}}
    assert len(parse_mac_table(single)) == 1
    assert parse_mac_table({}) == []


def test_parse_lldp():
    body = {"TABLE_nbor_detail": {"ROW_nbor_detail": {
        "chassis_id": "00aa.bb00.0001", "port_id": "Ethernet1/1", "l_port_id": "Eth1/49",
        "port_desc": "to-sw1", "sys_name": "core1", "sys_desc": "Cisco  NX-OS\n9.3",
        "system_capability": "B, R", "enabled_capability": "B, R",
        "mgmt_addr": "10.0.0.1"}}}
    [n] = parse_lldp(body)
    assert n.local_port == "Ethernet1/49"
    assert n.short == "core1 / Ethernet1/1"
    assert n.system_desc == "Cisco NX-OS 9.3"


def test_demo_mac_and_lldp_follow_port_state():
    client = NexusClient(DemoTransport())
    snap = client.snapshot()
    assert not snap.lldp_error
    assert "Ethernet1/49" in snap.neighbors_by_port()
    assert any(e.port == "Ethernet1/1" and e.vlan == "20" for e in client.mac_table())

    client.apply(C.strip_indent(C.port_admin(["Ethernet1/1", "Ethernet1/49"], False)))
    snap = client.snapshot()
    assert "Ethernet1/49" not in snap.neighbors_by_port()
    assert not any(e.port == "Ethernet1/1" and e.type == "dynamic" for e in client.mac_table())


def test_lldp_disabled_does_not_break_snapshot():
    t = DemoTransport()
    original = t.show

    def show(cmds):
        if cmds == ["show lldp neighbors detail"]:
            raise CommandError(cmds[0], "% Invalid command at '^' marker.")
        return original(cmds)

    t.show = show
    snap = NexusClient(t).snapshot()
    assert snap.ports and snap.vlans
    assert snap.lldp == [] and "feature lldp" in snap.lldp_error
