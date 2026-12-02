"""Бэкапы конфигурации и сравнение конфигов (без зависимости от Qt)."""

from __future__ import annotations

import difflib
import re
from datetime import datetime
from pathlib import Path

from .profiles import app_dir

# Служебные строки, которые меняются при каждом выводе и только засоряют diff.
VOLATILE_RE = re.compile(
    r"^!(Command:|Time:|Running configuration last done at:|Startup config saved at:)"
)


def clean_config(text: str) -> list[str]:
    lines = [ln.rstrip() for ln in (text or "").replace("\r\n", "\n").split("\n")]
    lines = [ln for ln in lines if not VOLATILE_RE.match(ln)]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def config_diff(old: str, new: str, old_name: str = "старая", new_name: str = "новая") -> list[str]:
    """Unified diff без служебных строк. Пустой список — конфиги совпадают."""
    return list(difflib.unified_diff(
        clean_config(old), clean_config(new), fromfile=old_name, tofile=new_name, lineterm="", n=3,
    ))


def diff_stats(diff: list[str]) -> tuple[int, int]:
    added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
    return added, removed


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", name) or "switch"


def backup_dir(host: str) -> Path:
    d = app_dir() / "backups" / _safe(host)
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_backup(host: str, hostname: str, text: str, kind: str = "running",
                when: datetime | None = None) -> Path:
    stamp = (when or datetime.now()).strftime("%Y%m%d-%H%M%S")
    path = backup_dir(host) / f"{_safe(hostname or host)}_{kind}_{stamp}.cfg"
    path.write_text(text, encoding="utf-8")
    return path


def list_backups(host: str) -> list[Path]:
    return sorted(backup_dir(host).glob("*.cfg"), reverse=True)
