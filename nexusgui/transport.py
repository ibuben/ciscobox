"""Транспорты до коммутатора Nexus.

Единый интерфейс:
  show(commands)      -> список JSON-тел (dict) по одному на команду
  configure(commands) -> применяет команды конфигурации одной пачкой
  save_config()       -> copy running-config startup-config

NX-API (HTTPS, JSON-RPC) — основной канал. SSH/Telnet через netmiko
используют `<команда> | json`, поэтому разбор вывода общий.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

DEFAULT_PORTS = {"nxapi": 443, "ssh": 22, "telnet": 23}
METHOD_LABELS = {
    "nxapi": "NX-API (HTTPS)",
    "ssh": "SSH",
    "telnet": "Telnet (небезопасно)",
}

# Строки, по которым CLI сообщает об ошибке команды.
CLI_ERROR_RE = re.compile(
    r"^\s*(% ?Invalid|% ?Incomplete|% ?Ambiguous|% ?Permission denied|"
    r"ERROR:|Syntax error|Invalid command|Invalid range|Invalid interface)",
    re.IGNORECASE | re.MULTILINE,
)


class TransportError(Exception):
    """Ошибка подключения или протокола."""


class CommandError(TransportError):
    """Коммутатор отклонил команду."""

    def __init__(self, command: str, message: str):
        self.command = command
        self.message = message.strip()
        super().__init__(f"Команда «{command}» отклонена: {self.message}")


@dataclass
class ConnectionParams:
    host: str
    username: str
    password: str
    method: str = "nxapi"  # nxapi | ssh | telnet
    port: int | None = None
    verify_tls: bool = False
    timeout: float = 30.0

    @property
    def effective_port(self) -> int:
        return self.port or DEFAULT_PORTS[self.method]


class Transport(ABC):
    description: str = ""

    @abstractmethod
    def show(self, commands: list[str]) -> list[dict]: ...

    @abstractmethod
    def show_text(self, command: str) -> str:
        """Текстовый вывод команды (для того, что не отдаётся в JSON)."""

    @abstractmethod
    def run(self, commands: list[str]) -> None:
        """Команды exec-режима без JSON-вывода (clear counters и т.п.)."""

    @abstractmethod
    def configure(self, commands: list[str]) -> None: ...

    @abstractmethod
    def save_config(self) -> str: ...

    def close(self) -> None:  # pragma: no cover - тривиально
        pass


# --------------------------------------------------------------------------- NX-API


class NxapiTransport(Transport):
    def __init__(self, params: ConnectionParams):
        import requests
        import urllib3

        self._requests = requests
        self.params = params
        self.url = f"https://{params.host}:{params.effective_port}/ins"
        self.description = f"NX-API {params.host}:{params.effective_port}"
        self.session = requests.Session()
        self.session.auth = (params.username, params.password)
        self.session.verify = params.verify_tls
        self.session.headers["Content-Type"] = "application/json-rpc"
        if not params.verify_tls:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def _call(self, commands: list[str], method: str = "cli") -> list:
        """Возвращает поле result каждой команды (dict или None)."""
        if not commands:
            return []
        payload = [
            {"jsonrpc": "2.0", "method": method, "params": {"cmd": c, "version": 1}, "id": i}
            for i, c in enumerate(commands, 1)
        ]
        exc = self._requests.exceptions
        try:
            resp = self.session.post(self.url, data=json.dumps(payload), timeout=self.params.timeout)
        except exc.SSLError as e:
            raise TransportError(
                f"Ошибка TLS: {e}. Если на коммутаторе самоподписанный сертификат, "
                "снимите галочку «Проверять сертификат»."
            ) from e
        except (exc.ConnectionError, exc.Timeout) as e:
            raise TransportError(
                f"Нет ответа от {self.url}. Проверьте, что на коммутаторе включено "
                "`feature nxapi` и порт доступен с этого ПК."
            ) from e

        if resp.status_code == 401:
            raise TransportError("Неверный логин или пароль (HTTP 401).")
        try:
            data = resp.json()
        except ValueError as e:
            raise TransportError(f"HTTP {resp.status_code}: {resp.text[:300]}") from e

        items = data if isinstance(data, list) else [data]
        items.sort(key=lambda x: x.get("id") or 0)
        results = []
        for item in items:
            if "error" in item:
                err = item["error"] or {}
                msg = (err.get("data") or {}).get("msg") or err.get("message") or str(err)
                idx = (item.get("id") or 1) - 1
                cmd = commands[idx] if 0 <= idx < len(commands) else "?"
                raise CommandError(cmd, msg)
            res = item.get("result")
            results.append(res if isinstance(res, dict) else None)
        if resp.status_code >= 400:
            raise TransportError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        return results

    def show(self, commands: list[str]) -> list[dict]:
        bodies = [r.get("body") if r else None for r in self._call(commands)]
        out = []
        for cmd, body in zip(commands, bodies):
            if body is None or body == "":
                out.append({})
            elif isinstance(body, dict):
                out.append(body)
            else:
                raise TransportError(f"Команда «{cmd}» вернула не JSON: {str(body)[:200]}")
        return out

    def show_text(self, command: str) -> str:
        res = self._call([command], method="cli_ascii")[0] or {}
        return str(res.get("msg") or res.get("body") or "")

    def run(self, commands: list[str]) -> None:
        self._call(commands)

    def configure(self, commands: list[str]) -> None:
        self._call(commands)

    def save_config(self) -> str:
        res = self._call(["copy running-config startup-config"])[0] or {}
        body = res.get("body") or res.get("msg") or ""
        return body if isinstance(body, str) else json.dumps(body)

    def close(self) -> None:
        self.session.close()


# --------------------------------------------------------------------------- SSH / Telnet


class CliTransport(Transport):
    """SSH или Telnet через netmiko; show-команды выполняются с `| json`."""

    def __init__(self, params: ConnectionParams):
        from netmiko import ConnectHandler
        from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException

        self.params = params
        device_type = "cisco_nxos" if params.method == "ssh" else "cisco_nxos_telnet"
        self.description = f"{params.method.upper()} {params.host}:{params.effective_port}"
        try:
            self.conn = ConnectHandler(
                device_type=device_type,
                host=params.host,
                port=params.effective_port,
                username=params.username,
                password=params.password,
                timeout=params.timeout,
                conn_timeout=params.timeout,
                fast_cli=False,
            )
        except NetmikoAuthenticationException as e:
            raise TransportError("Неверный логин или пароль.") from e
        except NetmikoTimeoutException as e:
            raise TransportError(f"Нет ответа от {params.host}:{params.effective_port}.") from e
        except Exception as e:  # noqa: BLE001 - netmiko бросает разное
            raise TransportError(f"Не удалось подключиться: {e}") from e

    def show(self, commands: list[str]) -> list[dict]:
        out = []
        for cmd in commands:
            raw = self.conn.send_command(f"{cmd} | json", read_timeout=self.params.timeout * 2)
            if CLI_ERROR_RE.search(raw):
                raise CommandError(cmd, raw)
            text = raw.strip()
            if not text:
                out.append({})
                continue
            # Иногда перед JSON бывает эхо/мусор — берём с первой «{».
            start = text.find("{")
            try:
                out.append(json.loads(text[start:] if start >= 0 else text))
            except json.JSONDecodeError as e:
                raise TransportError(f"Команда «{cmd}» вернула не JSON: {text[:200]}") from e
        return out

    def show_text(self, command: str) -> str:
        raw = self.conn.send_command(command, read_timeout=self.params.timeout * 2)
        if CLI_ERROR_RE.search(raw):
            raise CommandError(command, raw)
        return raw

    def run(self, commands: list[str]) -> None:
        for cmd in commands:
            self.show_text(cmd)

    def configure(self, commands: list[str]) -> None:
        if not commands:
            return
        output = self.conn.send_config_set(commands, read_timeout=self.params.timeout * 2)
        m = CLI_ERROR_RE.search(output)
        if m:
            # Найдём команду, после которой появилась ошибка.
            before = output[: m.start()]
            failed = next((c for c in reversed(commands) if c in before), "?")
            line = output[m.start():].splitlines()[0]
            raise CommandError(failed, line)

    def save_config(self) -> str:
        return self.conn.send_command(
            "copy running-config startup-config", read_timeout=180, expect_string=r"#\s*$"
        )

    def close(self) -> None:
        try:
            self.conn.disconnect()
        except Exception:  # noqa: BLE001
            pass


def connect(params: ConnectionParams) -> Transport:
    if params.method == "nxapi":
        return NxapiTransport(params)
    if params.method in ("ssh", "telnet"):
        return CliTransport(params)
    raise ValueError(f"Неизвестный способ подключения: {params.method}")


def local_ip_for(host: str) -> str:
    """Адрес этого ПК, с которого он ходит на host (UDP-сокет без отправки пакетов)."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 443))
            return s.getsockname()[0]
    except OSError:
        return ""
