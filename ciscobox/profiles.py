"""Профили подключений и журнал изменений.

Профили (без паролей) лежат в папке программы (см. app_dir):
Windows — %APPDATA%/CiscoBox, Linux — $XDG_CONFIG_HOME/CiscoBox (обычно ~/.config/CiscoBox).
Данные прежней версии (NexusGUI, keyring «NexusGUI») подхватываются автоматически.
Пароли — в системном хранилище через keyring: Windows Credential Manager,
в Linux — Secret Service (GNOME Keyring, KWallet), в macOS — связка ключей.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

APP_DIR_NAME = "CiscoBox"
KEYRING_SERVICE = "CiscoBox"
# Названия до переименования проекта: данные оттуда переносятся при первом запуске.
LEGACY_DIR_NAME = "NexusGUI"
LEGACY_KEYRING_SERVICE = "NexusGUI"


def config_base() -> Path:
    """Где хранить данные: %APPDATA% в Windows, XDG_CONFIG_HOME (~/.config) в Linux и macOS."""
    if os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"])
    if os.environ.get("XDG_CONFIG_HOME"):
        return Path(os.environ["XDG_CONFIG_HOME"])
    return Path.home() / ".config"


def app_dir() -> Path:
    base = config_base()
    d = Path(base) / APP_DIR_NAME
    legacy = Path(base) / LEGACY_DIR_NAME
    if not d.exists() and legacy.is_dir():
        try:
            legacy.rename(d)
        except OSError:
            pass
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_profiles() -> list[dict]:
    f = app_dir() / "profiles.json"
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_profiles(items: list[dict]) -> None:
    (app_dir() / "profiles.json").write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def save_profile(profile: dict, to_top: bool = True) -> None:
    """Сохраняет подключение (ключ — адрес). Поля, которых нет в profile, берутся из старой записи.

    to_top=True — поднять запись в начало списка (последнее подключение), иначе оставить на месте.
    """
    items = load_profiles()
    idx = next((i for i, p in enumerate(items) if p.get("host") == profile["host"]), None)
    if idx is None:
        merged = dict(profile)
    else:
        merged = {**items.pop(idx), **profile}
    if to_top or idx is None:
        items.insert(0, merged)
    else:
        items.insert(idx, merged)
    _write_profiles(items)


def delete_profile(host: str) -> None:
    """Удаляет подключение из списка вместе с сохранённым паролем."""
    items = load_profiles()
    for p in items:
        if p.get("host") == host:
            set_password(host, p.get("username", ""), None)
    _write_profiles([p for p in items if p.get("host") != host])


def password_store_name() -> str:
    """Как называется системное хранилище паролей — для подписей в интерфейсе."""
    if sys.platform == "win32":
        return "Windows Credential Manager"
    if sys.platform == "darwin":
        return "связка ключей macOS"
    return "Secret Service (GNOME Keyring / KWallet)"


def keyring_available() -> bool:
    """Есть ли рабочее хранилище паролей. В Linux без Secret Service keyring молча не сохранит пароль."""
    try:
        import keyring

        return keyring.get_keyring().priority > 0
    except Exception:  # noqa: BLE001
        return False


def _key(host: str, username: str) -> str:
    return f"{username}@{host}"


def get_password(host: str, username: str) -> str | None:
    try:
        import keyring

        pw = keyring.get_password(KEYRING_SERVICE, _key(host, username))
        if pw is None:
            pw = keyring.get_password(LEGACY_KEYRING_SERVICE, _key(host, username))
            if pw is not None:
                keyring.set_password(KEYRING_SERVICE, _key(host, username), pw)
                try:
                    keyring.delete_password(LEGACY_KEYRING_SERVICE, _key(host, username))
                except Exception:  # noqa: BLE001
                    pass
        return pw
    except Exception:  # noqa: BLE001 - нет бэкенда keyring и т.п.
        return None


def set_password(host: str, username: str, password: str | None) -> None:
    try:
        import keyring

        if password:
            keyring.set_password(KEYRING_SERVICE, _key(host, username), password)
        else:
            for service in (KEYRING_SERVICE, LEGACY_KEYRING_SERVICE):
                try:
                    keyring.delete_password(service, _key(host, username))
                except keyring.errors.PasswordDeleteError:
                    pass
    except Exception:  # noqa: BLE001
        pass


def audit(host: str, user: str, commands: list[str], result: str) -> None:
    """Дописывает запись в audit.log: кто, куда, что отправил и чем закончилось."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"[{stamp}] {user}@{host} -> {result}"] + [f"    {c}" for c in commands]
    try:
        with open(app_dir() / "audit.log", "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass
