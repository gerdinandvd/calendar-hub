"""Expand recurring series into concrete occurrences for a window."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from dateutil.rrule import rrule, rrulestr

from app.domain.time_values import rrule_safe
from app.domain.types import CalendarEvent, CalendarObject, Mark, Occurrence

# Cap expansions and rule scans so forever/sub-daily/distant RRULEs cannot DoS memory or CPU.
_MAX_OCCURRENCES = 400
_MAX_ITERATIONS = 20_000
_MAX_RRULES = 8
_MAX_RDATES = 64
_MAX_EXPAND_SECONDS = 0.25


def expand_object(
    obj: CalendarObject, window_start: datetime, window_end: datetime
) -> list[Occurrence]:
    if not obj.components:
        return []
    master = obj.components[0]
    exceptions = {
        _mark_key(item.recurrence_id): item
        for item in obj.components[1:]
        if item.recurrence_id is not None
    }
    rules = list(master.rrules)[:_MAX_RRULES]
    # Fast path only for plain singles: no rules, rdates, exdates, or overrides.
    if (
        not rules
        and not master.rdates
        and not master.exdates
        and not exceptions
        and master.recurrence_id is None
    ):
        if _overlaps_window(master, window_start, window_end):
            return [
                Occurrence(
                    event=master,
                    start=_agent_instant(master.start_value, master.all_day),
                    end=(
                        None
                        if master.end_value is None
                        else _agent_instant(master.end_value, master.all_day)
                    ),
                    all_day=master.all_day,
                    timezone=None if master.all_day else master.timezone,
                    is_occurrence=False,
                )
            ]
        return []

    starts = _occurrence_starts(master, rules, window_start, window_end)
    exkeys = {_mark_key(mark) for mark in master.exdates}
    found: list[Occurrence] = []
    duration = _duration(master)
    for start_moment in starts:
        key = _moment_key(start_moment, master.all_day)
        if key in exkeys:
            continue
        override = exceptions.get(key)
        if override is not None:
            if _overlaps_window(override, window_start, window_end):
                found.append(
                    Occurrence(
                        event=override,
                        start=_agent_instant(override.start_value, override.all_day),
                        end=(
                            None
                            if override.end_value is None
                            else _agent_instant(override.end_value, override.all_day)
                        ),
                        all_day=override.all_day,
                        timezone=None if override.all_day else override.timezone,
                        is_occurrence=True,
                    )
                )
            continue
        end_moment = start_moment + duration if duration is not None else None
        start_value = _compact(start_moment, master.all_day)
        end_value = None if end_moment is None else _compact(end_moment, master.all_day)
        event = replace(
            master,
            start_value=start_value,
            end_value=end_value,
            rrules=(),
            exdates=(),
            rdates=(),
            recurrence_id=Mark(
                value=start_value,
                all_day=master.all_day,
                timezone=None if master.all_day else master.timezone,
            ),
        )
        if _overlaps_window(event, window_start, window_end):
            found.append(
                Occurrence(
                    event=event,
                    start=_agent_instant(start_value, master.all_day),
                    end=None
                    if end_value is None
                    else _agent_instant(end_value, master.all_day),
                    all_day=master.all_day,
                    timezone=None if master.all_day else master.timezone,
                    is_occurrence=True,
                )
            )
        if len(found) >= _MAX_OCCURRENCES:
            break
    return found


def _occurrence_starts(
    master: CalendarEvent,
    rules: list[str],
    window_start: datetime,
    window_end: datetime,
) -> list[datetime | date]:
    dtstart = _to_moment(master.start_value, master.all_day, master.timezone)
    if (
        master.all_day
        and isinstance(dtstart, date)
        and not isinstance(dtstart, datetime)
    ):
        # Naive midnight keeps DATE UNTIL compatible with dateutil; window
        # comparisons go through _as_datetime which treats naive as UTC.
        dtstart = datetime(dtstart.year, dtstart.month, dtstart.day)
    moments: list[datetime | date] = []
    bound_start = _as_datetime(window_start)
    bound_end = _as_datetime(window_end)
    lookback = _effective_duration(master)
    scan_start = bound_start - lookback
    deadline = time.monotonic() + _MAX_EXPAND_SECONDS
    steps_left = _MAX_ITERATIONS
    if not rules:
        moments.append(dtstart)
    for rule in rules:
        if steps_left <= 0 or time.monotonic() >= deadline:
            break
        if not rrule_safe(rule):
            continue
        text = rule if rule.upper().startswith("RRULE:") else f"RRULE:{rule}"
        try:
            parsed = rrulestr(text, dtstart=dtstart)
            # Cap infinite rrule objects at the window end so unsatisfiable
            # patterns (e.g. Feb 30) terminate inside dateutil. rruleset has no
            # replace(); COUNT already bounds generation (avoid count+until).
            if isinstance(parsed, rrule) and getattr(parsed, "_count", None) is None:
                parsed = parsed.replace(
                    until=_until_cap(parsed, bound_end, master.all_day)
                )
        except (ValueError, TypeError, OverflowError):
            continue
        try:
            for moment in parsed:
                steps_left -= 1
                if steps_left < 0 or time.monotonic() >= deadline:
                    break
                aware = _as_datetime(moment)
                if aware < scan_start:
                    continue
                if aware > bound_end:
                    break
                moments.append(moment)
                if len(moments) >= _MAX_OCCURRENCES:
                    return moments
        except (TypeError, OverflowError, ValueError):
            continue
    for mark in master.rdates[:_MAX_RDATES]:
        moment = _to_moment(mark.value, mark.all_day, mark.timezone or master.timezone)
        aware = _as_datetime(moment)
        if scan_start <= aware <= bound_end:
            moments.append(moment)
    return moments


def _until_cap(parsed: rrule, bound_end: datetime, all_day: bool) -> datetime:
    """Earlier of existing UNTIL and window end, matching dtstart tz awareness."""
    if all_day:
        cap: datetime = datetime(
            bound_end.year,
            bound_end.month,
            bound_end.day,
            bound_end.hour,
            bound_end.minute,
            bound_end.second,
        )
    else:
        cap = bound_end
    existing = getattr(parsed, "_until", None)
    if existing is None:
        return cap
    if isinstance(existing, datetime):
        if all_day and existing.tzinfo is not None:
            existing = existing.replace(tzinfo=None)
        elif not all_day:
            existing = _as_datetime(existing)
    else:
        existing = datetime(existing.year, existing.month, existing.day)
        if not all_day:
            existing = existing.replace(tzinfo=UTC)
    return existing if existing < cap else cap


def _duration(event: CalendarEvent) -> timedelta | None:
    if event.end_value is None:
        return None
    start = _to_moment(event.start_value, event.all_day, event.timezone)
    end = _to_moment(event.end_value, event.all_day, event.timezone)
    return _as_datetime(end) - _as_datetime(start)


def _effective_duration(event: CalendarEvent) -> timedelta:
    duration = _duration(event)
    if duration is not None:
        return duration
    return timedelta(days=1) if event.all_day else timedelta(hours=1)


def _overlaps_window(
    event: CalendarEvent, window_start: datetime, window_end: datetime
) -> bool:
    bound_start = _as_datetime(window_start)
    bound_end = _as_datetime(window_end)
    start = _as_datetime(_to_moment(event.start_value, event.all_day, event.timezone))
    end = start + _effective_duration(event)
    return start < bound_end and end > bound_start


def _to_moment(value: str, all_day: bool, timezone: str | None) -> datetime | date:
    if all_day:
        return date(int(value[0:4]), int(value[4:6]), int(value[6:8]))
    second = 0
    if len(value) >= 15:
        second = int(value[13:15])
    local = datetime(
        int(value[0:4]),
        int(value[4:6]),
        int(value[6:8]),
        int(value[9:11]),
        int(value[11:13]),
        second,
    )
    zone = ZoneInfo(timezone or "UTC")
    return local.replace(tzinfo=zone)


def _as_datetime(moment: datetime | date) -> datetime:
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            return moment.replace(tzinfo=UTC)
        return moment
    return datetime(moment.year, moment.month, moment.day, tzinfo=UTC)


def _compact(moment: datetime | date, all_day: bool) -> str:
    if all_day:
        if isinstance(moment, datetime):
            moment = moment.date()
        return f"{moment.year:04}{moment.month:02}{moment.day:02}"
    if isinstance(moment, date) and not isinstance(moment, datetime):
        moment = datetime(moment.year, moment.month, moment.day, tzinfo=UTC)
    return (
        f"{moment.year:04}{moment.month:02}{moment.day:02}"
        f"T{moment.hour:02}{moment.minute:02}{moment.second:02}"
    )


def _agent_instant(value: str, all_day: bool) -> str:
    if all_day:
        return f"{value[0:4]}-{value[4:6]}-{value[6:8]}"
    base = f"{value[0:4]}-{value[4:6]}-{value[6:8]}T{value[9:11]}:{value[11:13]}"
    if len(value) >= 15:
        return f"{base}:{value[13:15]}"
    return f"{base}:00"


def _mark_key(mark: Mark | None) -> str:
    if mark is None:
        return ""
    # Normalize compact seconds the same way occurrence moment keys do, so
    # EXDATE:...T0900 matches a T090000 occurrence.
    moment = _to_moment(mark.value, mark.all_day, mark.timezone)
    return _moment_key(moment, mark.all_day)


def _moment_key(moment: datetime | date, all_day: bool) -> str:
    return f"{int(all_day)}:{_compact(moment, all_day)}"
