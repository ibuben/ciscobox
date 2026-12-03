import pytest

from ciscobox import commands as C
from ciscobox.demo import DemoTransport
from ciscobox.model import NexusClient, Port, parse_jumbomtu, parse_mtu, parse_port_channels
from ciscobox.transport import CommandError


def test_parse_mtu_and_jumbomtu():
    body = {"TABLE_interface": {"ROW_interface": [
        {"interface": "Ethernet1/1", "eth_mtu": "9216"},
        {"interface": "Vlan10", "svi_mtu": 1500},
        {"interface": "Ethernet1/2"},
    ]}}
    assert parse_mtu(body) == {"Ethernet1/1": 9216, "Vlan10": 1500}
    assert parse_jumbomtu("system jumbomtu 9216\n") == 9216
    assert parse_jumbomtu("") is None


def test_parse_port_channels():
    body = {"TABLE_channel": {"ROW_channel": {
        "group": 10, "port-channel": "port-channel10",
        "TABLE_member": {"ROW_member": [{"port": "Eth1/1"}, {"port": "Ethernet1/2"}]}}}}
    assert parse_port_channels(body) == {"Ethernet1/1": "port-channel10", "Ethernet1/2": "port-channel10"}


def test_port_mtu_rules():
    l2 = Port("Ethernet1/1", mode="access")
    routed = Port("Ethernet1/2", mode="routed")
    member = Port("Ethernet1/3", mode="trunk", channel="port-channel1")
    assert C.strip_indent(C.port_mtu([l2], 9216)) == ["interface Ethernet1/1", "mtu 9216"]
    assert C.port_mtu([l2], 1500)[-1].strip() == "mtu 1500"
    assert C.port_mtu([routed], 9000)[-1].strip() == "mtu 9000"
    with pytest.raises(C.ValidationError, match="L2"):
        C.port_mtu([l2, routed], 9000)
    with pytest.raises(C.ValidationError, match="port-channel"):
        C.port_mtu([member], 9216)
    with pytest.raises(C.ValidationError):
        C.port_mtu([routed], 10000)
    # нестандартный system jumbomtu
    assert C.port_mtu([l2], 9000, jumbo_mtu=9000)[-1].strip() == "mtu 9000"


def test_demo_mtu_end_to_end():
    client = NexusClient(DemoTransport())
    snap = client.snapshot()
    ports = {p.name: p for p in snap.ports}
    assert snap.jumbo_mtu == 9216 and snap.jumbo_mtu_known
    assert ports["Ethernet1/1"].mtu == 1500
    assert ports["Ethernet1/51"].channel == "port-channel1"

    client.apply(C.strip_indent(C.port_mtu([ports["Ethernet1/1"]], 9216)))
    client.apply(C.strip_indent(C.port_mtu([ports["port-channel1"]], 1500)))
    ports = {p.name: p for p in client.snapshot().ports}
    assert ports["Ethernet1/1"].mtu == 9216
    assert ports["port-channel1"].mtu == 1500
    assert ports["Ethernet1/51"].mtu == 1500  # участники наследуют MTU от port-channel

    # коммутатор отклоняет то, что программа и так не даст отправить
    with pytest.raises(CommandError):
        client.apply(["interface Ethernet1/52", "mtu 9216"])
    with pytest.raises(CommandError):
        client.apply(["interface Ethernet1/2", "mtu 9000"])
