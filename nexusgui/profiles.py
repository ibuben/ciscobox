"""Профили подключений и журнал изменений.

Профили (без паролей) лежат в %APPDATA%/NexusGUI/profiles.json.
Пароли — в Windows Credential Manager через keyring.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

KEYRING_SERVICE = "NexusGUI"


def app_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    d = Path(base) / "NexusGUI"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_profiles() -> list[dict]:
    f = app_dir() / "profiles.json"
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_profile(profile: dict) -> None:
    profiles = [p for p in load_profiles() if p.get("host") != profile["host"]]
    profiles.insert(0, profile)
    (app_dir() / "profiles.json").write_text(
        json.dumps(profiles[:20], ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _key(host: str, username: str) -> str:
    return f"{username}@{host}"


def get_password(host: str, username: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(KEYRING_SERVICE, _key(host, username))
    except Exception:  # noqa: BLE001 - нет бэкенда keyring и т.п.
        return None


def set_password(host: str, username: str, password: str | None) -> None:
    try:
        import keyring

        if password:
            keyring.set_password(KEYRING_SERVICE, _key(host, username), password)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, _key(host, username))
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
