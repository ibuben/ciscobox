"""Список сохранённых подключений (profiles.json)."""

import pytest

from ciscobox import profiles


@pytest.fixture(autouse=True)
def tmp_appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    removed = []
    monkeypatch.setattr(profiles, "set_password", lambda host, user, pw: removed.append((host, user, pw)))
    return removed


def hosts():
    return [p["host"] for p in profiles.load_profiles()]


def test_save_merges_and_orders():
    profiles.save_profile({"host": "10.0.0.1", "username": "admin", "note": "ядро"})
    profiles.save_profile({"host": "10.0.0.2", "username": "admin"})
    assert hosts() == ["10.0.0.2", "10.0.0.1"]

    # подключение поднимает запись наверх и не теряет заметку
    profiles.save_profile({"host": "10.0.0.1", "username": "admin", "last_connected": "2026-12-03 10:00"})
    assert hosts() == ["10.0.0.1", "10.0.0.2"]
    first = profiles.load_profiles()[0]
    assert first["note"] == "ядро" and first["last_connected"] == "2026-12-03 10:00"

    # «Сохранить» без подключения оставляет запись на месте
    profiles.save_profile({"host": "10.0.0.2", "username": "oper"}, to_top=False)
    assert hosts() == ["10.0.0.1", "10.0.0.2"]
    assert profiles.load_profiles()[1]["username"] == "oper"


def test_no_limit_on_saved_count():
    for i in range(30):
        profiles.save_profile({"host": f"10.0.1.{i}", "username": "admin"})
    assert len(hosts()) == 30


def test_delete_removes_entry_and_password(tmp_appdata):
    profiles.save_profile({"host": "10.0.0.1", "username": "admin"})
    profiles.save_profile({"host": "10.0.0.2", "username": "admin"})
    profiles.delete_profile("10.0.0.1")
    assert hosts() == ["10.0.0.2"]
    assert ("10.0.0.1", "admin", None) in tmp_appdata


def test_legacy_folder_is_moved(tmp_path):
    legacy = tmp_path / "NexusGUI"
    legacy.mkdir()
    (legacy / "profiles.json").write_text('[{"host": "sw1", "username": "admin"}]', encoding="utf-8")
    assert hosts() == ["sw1"]
    assert (tmp_path / "CiscoBox" / "profiles.json").exists() and not legacy.exists()


def test_linux_data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert profiles.app_dir() == tmp_path / "xdg" / "CiscoBox"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setattr(profiles.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert profiles.app_dir() == tmp_path / "home" / ".config" / "CiscoBox"


def test_password_store_name(monkeypatch):
    monkeypatch.setattr(profiles.sys, "platform", "linux")
    assert "Secret Service" in profiles.password_store_name()
    monkeypatch.setattr(profiles.sys, "platform", "win32")
    assert profiles.password_store_name() == "Windows Credential Manager"
