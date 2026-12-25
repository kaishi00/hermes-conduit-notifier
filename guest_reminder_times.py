"""When a guest's reminder comes round (guest access, stage 5).

A reminder keeps the wall clock its guest means (``start``, "2026-12-26T17:00")
and the time zone their device is in, never an instant alone: "every day at
seven" stays seven when the clocks change. ``repeat`` is None for one that
happens once, else ``{"unit", "interval"}`` with ``days`` (0 is Monday) for
weeks. A month or year without the day (the 31st, 29 February) uses its last.

Nothing here imports the rest of the plugin.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

UNITS = ("hour", "day", "week", "month", "year")
MAX_INTERVAL = 99
# A reminder further out than this is most likely a slip in the year.
MAX_YEARS = 5
_ZONE = re.compile(r"^[A-Za-z][A-Za-z0-9_+./-]{0,63}\Z")
_START = "%Y-%m-%dT%H:%M"


class TimeError(ValueError):
    """A time or repeat that can't be kept; ``code`` says which."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def zone_name(value: Any) -> Optional[str]:
    """``value`` when it's an IANA time zone this host knows, else None."""
    if not isinstance(value, str) or not _ZONE.match(value) or ".." in value:
        return None
    try:
        ZoneInfo(value)
    except Exception:  # noqa: BLE001 - unknown, or no such file: not a zone
        return None
    return value


def check_start(value: Any) -> str:
    """A local date and time, to the minute. One that names its own offset is
    refused: the guest's zone says what it means."""
    if not isinstance(value, str):
        raise TimeError("bad_time")
    text = value.strip().replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise TimeError("bad_time") from None
    if parsed.tzinfo is not None or "T" not in text:
        raise TimeError("bad_time")
    return parsed.replace(second=0, microsecond=0).strftime(_START)


def check_repeat(value: Any, start: str) -> Optional[dict]:
    """A clean copy of a repeat, None for once."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("unit") not in UNITS:
        raise TimeError("bad_repeat")
    interval = value.get("interval", 1)
    if type(interval) is not int or not 1 <= interval <= MAX_INTERVAL:
        raise TimeError("bad_repeat")
    clean: dict = {"unit": value["unit"], "interval": interval}
    if value["unit"] == "week":
        days = value.get("days")
        if days is None or days == []:
            days = [datetime.strptime(start, _START).weekday()]
        if not isinstance(days, list) or not all(type(day) is int and 0 <= day <= 6 for day in days):
            raise TimeError("bad_repeat")
        clean["days"] = sorted(set(days))
    return clean


def epoch(local: datetime, zone: str) -> int:
    """The instant of a wall clock in ``zone``. One the clocks skip comes an
    hour later; one they repeat is the first."""
    return int(local.replace(tzinfo=ZoneInfo(zone)).astimezone(timezone.utc).timestamp())


def wall(start: str) -> datetime:
    return datetime.strptime(start, _START)


def local(at: float, zone: str) -> datetime:
    return datetime.fromtimestamp(at, ZoneInfo(zone))


def next_after(start: str, zone: str, repeat: Optional[dict], after: float) -> Optional[int]:
    """The first time past ``after`` the reminder comes round, None when it never does again."""
    first = datetime.strptime(start, _START)
    began = epoch(first, zone)
    if began > after:
        if repeat is None or repeat["unit"] != "week" or first.weekday() in repeat["days"]:
            return began
    elif repeat is None:
        return None
    unit, interval = repeat["unit"], repeat["interval"]
    if unit == "hour":
        step = interval * 3600
        return began + (int(after - began) // step + 1) * step
    today = max(first.date(), local(after, zone).date())
    index = max(0, _periods(first.date(), today, unit) // interval - 1)
    for _ in range(8):
        for day in _days(first.date(), unit, index * interval, repeat):
            if day < first.date():
                continue
            at = epoch(datetime.combine(day, first.time()), zone)
            if at > after:
                return at
        index += 1
    return None


def last_until(start: str, zone: str, repeat: Optional[dict], due: int, now: float) -> int:
    """The latest time at or before ``now`` it came round, from ``due`` on: a host that was off
    for days owes one reminder, not one a day."""
    if repeat is None:
        return due
    if repeat["unit"] == "hour":
        step = repeat["interval"] * 3600
        return due + max(0, int(now - due) // step) * step
    # Days or longer apart: at most a few hundred steps, even after a year off.
    latest = due
    while True:
        following = next_after(start, zone, repeat, latest)
        if following is None or following > now:
            return latest
        latest = following


def _periods(first: date, today: date, unit: str) -> int:
    if unit == "day":
        return (today - first).days
    if unit == "week":
        return (_monday(today) - _monday(first)).days // 7
    if unit == "month":
        return (today.year - first.year) * 12 + today.month - first.month
    return today.year - first.year


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _days(first: date, unit: str, count: int, repeat: dict) -> list[date]:
    if unit == "day":
        return [first + timedelta(days=count)]
    if unit == "week":
        monday = _monday(first) + timedelta(weeks=count)
        return [monday + timedelta(days=day) for day in repeat["days"]]
    months = first.month - 1 + (count if unit == "month" else 0)
    year = first.year + months // 12 + (count if unit == "year" else 0)
    month = months % 12 + 1
    return [date(year, month, min(first.day, calendar.monthrange(year, month)[1]))]


def words(at: float, zone: str) -> str:
    """A time as the bot reads it: "Sat 26 Dec 2026, 17:00"."""
    return local(at, zone).strftime("%a %d %b %Y, %H:%M")


def clock(at: float, zone: str) -> str:
    return local(at, zone).strftime("%H:%M")

