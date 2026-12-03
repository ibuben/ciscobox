"""NX-API: разбор ответов JSON-RPC без настоящего коммутатора."""

import json

import pytest

from ciscobox.transport import CommandError, ConnectionParams, NxapiTransport, TransportError


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def make(monkeypatch, status, payload):
    t = NxapiTransport(ConnectionParams("10.0.0.1", "admin", "x"))
    sent = {}

    def post(url, data, timeout):
        sent["url"] = url
        sent["body"] = json.loads(data)
        return FakeResponse(status, payload)

    monkeypatch.setattr(t.session, "post", post)
    return t, sent


def test_show_single_and_batch(monkeypatch):
    t, sent = make(monkeypatch, 200, [
        {"jsonrpc": "2.0", "result": {"body": {"b": 2}}, "id": 2},
        {"jsonrpc": "2.0", "result": {"body": {"a": 1}}, "id": 1},
    ])
    assert t.show(["show a", "show b"]) == [{"a": 1}, {"b": 2}]
    assert sent["url"] == "https://10.0.0.1:443/ins"
    assert [c["params"]["cmd"] for c in sent["body"]] == ["show a", "show b"]


def test_config_success_null_result(monkeypatch):
    t, _ = make(monkeypatch, 200, [
        {"jsonrpc": "2.0", "result": None, "id": 1},
        {"jsonrpc": "2.0", "result": None, "id": 2},
    ])
    t.configure(["interface Ethernet1/1", "shutdown"])


def test_command_error(monkeypatch):
    t, _ = make(monkeypatch, 500, [
        {"jsonrpc": "2.0", "result": None, "id": 1},
        {"jsonrpc": "2.0", "error": {"code": -32602, "message": "Invalid params",
                                     "data": {"msg": "% Invalid command at '^' marker.\n"}}, "id": 2},
    ])
    with pytest.raises(CommandError) as e:
        t.configure(["interface Ethernet1/1", "shutdwn"])
    assert e.value.command == "shutdwn"
    assert "Invalid command" in e.value.message


def test_show_text_uses_cli_ascii(monkeypatch):
    t, sent = make(monkeypatch, 200, {"jsonrpc": "2.0", "result": {"msg": "system jumbomtu 9216\n"}, "id": 1})
    assert t.show_text("show running-config all | include jumbomtu") == "system jumbomtu 9216\n"
    assert sent["body"][0]["method"] == "cli_ascii"


def test_auth_error(monkeypatch):
    t, _ = make(monkeypatch, 401, {})
    with pytest.raises(TransportError, match="логин"):
        t.show(["show version"])
