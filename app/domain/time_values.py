"""Shared ISO date/clock, RRULE, status, and timezone helpers."""

from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.domain.errors import TimeValueError

_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_CLOCK = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$")
_RRULE = re.compile(r"^FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(;[A-Z0-9-]+=[A-Z0-9,+-]+)*$")
_ALLOWED_FREQS = frozenset({"DAILY", "WEEKLY", "MONTHLY", "YEARLY"})
_DENIED_BY = frozenset({"BYHOUR", "BYMINUTE", "BYSECOND"})
_MAX_INTERVAL = 366
_MAX_BYSETPOS = 366
STATUSES = {
    "confirmed": "CONFIRMED",
    "tentative": "TENTATIVE",
    "cancelled": "CANCELLED",
}


def compact_date(value: str, message: str = "Enter a start.") -> str:
    match = _DATE.fullmatch(value)
    if match is None:
        raise TimeValueError(message)
    year, month, day = (int(part) for part in match.groups())
    try:
        date(year, month, day)
    except ValueError as exc:
        raise TimeValueError(message) from exc
    return f"{year:04}{month:02}{day:02}"


def compact_clock(
    value: str, message: str = "Enter a start.", *, pad_seconds: bool = True
) -> str:
    match = _CLOCK.fullmatch(value)
    if match is None:
        raise TimeValueError(message)
    year, month, day, hour, minute, second = match.groups()
    try:
        datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second) if second is not None else 0,
        )
    except ValueError as exc:
        raise TimeValueError(message) from exc
    compact = f"{year}{month}{day}T{hour}{minute}"
    if second is not None:
        compact += second
    elif pad_seconds:
        compact += "00"
    return compact


def map_status(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in STATUSES:
        raise TimeValueError("The input is invalid.")
    return STATUSES[value]


def map_rrule(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _RRULE.fullmatch(value) is None:
        raise TimeValueError("Enter a valid recurrence rule.")
    if not rrule_safe(value):
        raise TimeValueError("Enter a valid recurrence rule.")
    return value


def rrule_safe(rule: str) -> bool:
    """True when FREQ is daily+ and sub-daily BY*/extreme INTERVAL/BYSETPOS are absent."""

    body = rule.strip()
    if body.upper().startswith("RRULE:"):
        body = body[6:]
    if not body:
        return False
    freq: str | None = None
    for part in body.split(";"):
        if not part or "=" not in part:
            return False
        key, raw = part.split("=", 1)
        name = key.strip().upper()
        value = raw.strip()
        if not name or not value:
            return False
        if name == "FREQ":
            freq = value.upper()
            if freq not in _ALLOWED_FREQS:
                return False
            continue
        if name in _DENIED_BY:
            return False
        if name == "INTERVAL":
            try:
                interval = int(value)
            except ValueError:
                return False
            if interval < 1 or interval > _MAX_INTERVAL:
                return False
            continue
        if name == "BYSETPOS":
            for token in value.split(","):
                token = token.strip()
                if not token:
                    return False
                try:
                    position = int(token)
                except ValueError:
                    return False
                if position == 0 or abs(position) > _MAX_BYSETPOS:
                    return False
    return freq is not None


def timezone_ok(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, TypeError, KeyError):
        return False
    return True
