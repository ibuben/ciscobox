"""Checkpoint'ы NX-OS и автооткат изменения, если его не подтвердили.

Как работает автооткат:
1. `checkpoint nexusgui-…` — снимок running-config до изменения;
2. scheduler-задача `rollback running-config checkpoint …` на время «сейчас + N минут»
   по часам самого коммутатора;
3. отправка изменения;
4. программа проверяет, что связь осталась, и просит подтвердить. Подтверждение снимает
   задачу. Если связь пропала, подтверждать некому: коммутатор сам откатится.

Задача и `feature scheduler` настраиваются после checkpoint'а, поэтому откат
убирает и их.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

CP_PREFIX = "nexusgui-"
JOB = "nexusgui_autorollback"
CP_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DEFAULT_MINUTES = 5


class RollbackError(Exception):
    pass


@dataclass
class Checkpoint:
    name: str
    created_by: str = ""
    created_at: str = ""
    size: str = ""
    description: str = ""
    system: bool = False

    @property
    def ours(self) -> bool:
        return self.name.startswith(CP_PREFIX)


def parse_checkpoints(text: str) -> list[Checkpoint]:
    """Текст `show checkpoint summary`: блоки «N) имя:» с полями Created by / at / Size / Description."""
    out: list[Checkpoint] = []
    system = False
    cur: Checkpoint | None = None
    for raw in text.splitlines():
        line = raw.strip()
        low = line.lower()
        if low.startswith("system checkpoint"):
            system = True
            continue
        if low.startswith("user checkpoint"):
            system = False
            continue
        m = re.match(r"^\d+\)\s*(\S+?):?$", line)
        if m:
            cur = Checkpoint(m.group(1), system=system)
            out.append(cur)
            continue
        if cur is None:
            continue
        for key, attr in (("created by", "created_by"), ("created at", "created_at"),
                          ("size is", "size"), ("description:", "description")):
            if low.startswith(key):
                value = line[len(key):].strip(" :")
                if attr == "description" and value.lower() == "none":
                    value = ""
                setattr(cur, attr, value)
    return out


CLOCK_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?\s+\S+\s+\w{3}\s+([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{4})")


def parse_clock(text: str) -> datetime | None:
    """`show clock`: «10:15:22.123 UTC Thu Dec 03 2026»."""
    m = CLOCK_RE.search(text or "")
    if not m or m.group(4) not in MONTHS:
        return None
    hh, mm, ss, mon, dd, yy = m.groups()
    return datetime(int(yy), MONTHS.index(mon) + 1, int(dd), int(hh), int(mm), int(ss))


def checkpoint_name(now: datetime) -> str:
    return f"{CP_PREFIX}{now:%Y%m%d-%H%M%S}"


def check_name(name: str) -> str:
    name = name.strip()
    if not CP_NAME_RE.match(name):
        raise RollbackError("Имя checkpoint: латиница, цифры, . _ - (до 64 символов), без пробелов.")
    return name


def create_cmd(name: str, description: str = "") -> str:
    name = check_name(name)
    description = " ".join(description.split())
    if len(description) > 80:
        raise RollbackError("Описание checkpoint — до 80 символов.")
    return f"checkpoint {name}" + (f" description {description}" if description else "")


def delete_cmd(name: str) -> str:
    return f"no checkpoint {check_name(name)}"


def rollback_cmd(name: str) -> str:
    return f"rollback running-config checkpoint {check_name(name)}"


def diff_cmd(name: str) -> str:
    return f"show diff rollback-patch checkpoint {check_name(name)} running-config"


def rollback_failed(output: str) -> str:
    """Текст ошибки из вывода rollback (NX-OS сообщает о неудаче текстом, а не кодом).

    В успешном выводе есть строка «Note: Applying config parallelly may fail Rollback
    verification» — это не ошибка, поэтому сначала ищем признак успеха."""
    text = output or ""
    if re.search(r"completed successfully|rollback status\s*:\s*success", text, re.IGNORECASE):
        return ""
    for line in text.splitlines():
        low = line.strip().lower()
        if low.startswith("note"):
            continue
        if "fail" in low or low.startswith(("error", "%")):
            return line.strip()
    return ""


def schedule_time(clock: datetime, minutes: int) -> datetime:
    """Время срабатывания: целая минута не раньше, чем через `minutes` минут."""
    at = clock + timedelta(minutes=minutes)
    if at.second:
        at += timedelta(minutes=1)
    return at.replace(second=0, microsecond=0)


def schedule_cmds(checkpoint: str, at: datetime, scheduler_enabled: bool) -> list[str]:
    stamp = f"{at.year}:{MONTHS[at.month - 1]}:{at.day:02d}:{at.hour:02d}:{at.minute:02d}"
    return ([] if scheduler_enabled else ["feature scheduler"]) + [
        f"scheduler job name {JOB}",
        f"  {rollback_cmd(checkpoint)}",
        "  exit",
        f"scheduler schedule name {JOB}",
        f"  job name {JOB}",
        f"  time start {stamp}",
        "  exit",
    ]


def cancel_cmds(scheduler_was_enabled: bool) -> list[str]:
    return [f"no scheduler schedule name {JOB}", f"no scheduler job name {JOB}"] + (
        [] if scheduler_was_enabled else ["no feature scheduler"])


def leftover_job(running_config: str) -> bool:
    """В конфигурации осталась задача автоотката (программа закрылась, не дождавшись решения)."""
    return f"scheduler schedule name {JOB}" in running_config


@dataclass
class PendingRollback:
    checkpoint: str
    deadline: datetime            # по часам этого ПК
    switch_time: datetime         # по часам коммутатора
    scheduler_was_enabled: bool
    title: str

    def seconds_left(self, now: datetime | None = None) -> int:
        return max(0, int((self.deadline - (now or datetime.now())).total_seconds()))
