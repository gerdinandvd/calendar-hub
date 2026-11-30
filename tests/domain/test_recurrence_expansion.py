"""Layer-1 pure domain tests for recurring event expansion."""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest

import app.domain.expand as expand_mod
from app.domain.expand import expand_object
from app.domain.types import CalendarEvent, CalendarObject, Mark


def _event(**overrides) -> CalendarEvent:
    values = {
        "uid": "series-1",
        "summary": "Standup",
        "description": "",
        "location": "",
        "status": None,
        "start_value": "20320601T090000",
        "end_value": "20320601T093000",
        "all_day": False,
        "timezone": "UTC",
        "dtstamp": "20320601T000000Z",
    }
    values.update(overrides)
    return CalendarEvent(**values)


def test_empty_components_returns_empty() -> None:
    obj = CalendarObject(uid="empty", version="1", components=())
    assert (
        expand_object(
            obj,
            datetime(2032, 6, 1, tzinfo=UTC),
            datetime(2032, 6, 10, tzinfo=UTC),
        )
        == []
    )


def test_single_event_overlap_miss_and_missing_end() -> None:
    master = _event(end_value=None, start_value="20320602T0900")
    obj = CalendarObject(uid="single", version="1", components=(master,))

    inside = expand_object(
        obj,
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 3, tzinfo=UTC),
    )
    assert len(inside) == 1
    assert inside[0].is_occurrence is False
    assert inside[0].start == "2032-06-02T09:00:00"
    assert inside[0].end is None

    outside = expand_object(
        obj,
        datetime(2032, 6, 5, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert outside == []


def test_expand_daily_and_all_day_rrule() -> None:
    timed = _event(rrules=("FREQ=DAILY;COUNT=3",))
    found = expand_object(
        CalendarObject(uid="series-1", version="1", components=(timed,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [item.start for item in found] == [
        "2032-06-01T09:00:00",
        "2032-06-02T09:00:00",
        "2032-06-03T09:00:00",
    ]
    assert all(item.is_occurrence for item in found)

    all_day = _event(
        uid="holiday-1",
        summary="Holiday",
        start_value="20320601",
        end_value="20320602",
        all_day=True,
        timezone=None,
        rrules=("FREQ=DAILY;COUNT=3",),
    )
    days = expand_object(
        CalendarObject(uid="holiday-1", version="1", components=(all_day,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [item.start for item in days] == ["2032-06-01", "2032-06-02", "2032-06-03"]
    assert all(item.all_day and item.timezone is None for item in days)


def test_expand_rdate_only_series_includes_dtstart_and_rdates() -> None:
    master = _event(
        rdates=(
            Mark(value="20320608T150000", all_day=False, timezone="UTC"),
            Mark(value="20320609T150000", all_day=False, timezone="UTC"),
        ),
    )
    found = expand_object(
        CalendarObject(uid="rdate-only", version="1", components=(master,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [item.start for item in found] == [
        "2032-06-01T09:00:00",
        "2032-06-08T15:00:00",
        "2032-06-09T15:00:00",
    ]
    assert all(item.is_occurrence for item in found)


def test_expand_includes_overnight_occurrence_overlapping_window() -> None:
    overnight = _event(
        start_value="20320530T230000",
        end_value="20320531T010000",
        rrules=("FREQ=DAILY;COUNT=5",),
    )
    found = expand_object(
        CalendarObject(uid="overnight", version="1", components=(overnight,)),
        datetime(2032, 6, 1, 0, 0, tzinfo=UTC),
        datetime(2032, 6, 2, 0, 0, tzinfo=UTC),
    )
    assert [item.start for item in found] == [
        "2032-05-31T23:00:00",
        "2032-06-01T23:00:00",
    ]


def test_expand_exdate_without_seconds_matches_occurrence() -> None:
    master = _event(
        rrules=("FREQ=DAILY;COUNT=3",),
        exdates=(Mark(value="20320602T0900", all_day=False, timezone="UTC"),),
    )
    found = expand_object(
        CalendarObject(uid="exdate-short", version="1", components=(master,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [item.start for item in found] == [
        "2032-06-01T09:00:00",
        "2032-06-03T09:00:00",
    ]


def test_expand_all_day_until_date_produces_occurrences() -> None:
    all_day = _event(
        uid="holiday-until",
        summary="Holiday",
        start_value="20320601",
        end_value="20320602",
        all_day=True,
        timezone=None,
        rrules=("FREQ=DAILY;UNTIL=20320605",),
    )
    found = expand_object(
        CalendarObject(uid="holiday-until", version="1", components=(all_day,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [item.start for item in found] == [
        "2032-06-01",
        "2032-06-02",
        "2032-06-03",
        "2032-06-04",
        "2032-06-05",
    ]


def test_expand_timed_until_is_not_extended_past_rule() -> None:
    master = _event(rrules=("FREQ=DAILY;UNTIL=20320603T090000Z",))
    found = expand_object(
        CalendarObject(uid="until-cap", version="1", components=(master,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [item.start for item in found] == [
        "2032-06-01T09:00:00",
        "2032-06-02T09:00:00",
        "2032-06-03T09:00:00",
    ]


def test_expand_applies_exdate_overrides_and_rdates() -> None:
    master = _event(
        rrules=("FREQ=DAILY;COUNT=4",),
        exdates=(Mark(value="20320602T090000", all_day=False, timezone="UTC"),),
        rdates=(
            Mark(value="20320608T150000", all_day=False, timezone="UTC"),
            Mark(value="20320620T150000", all_day=False, timezone="UTC"),
        ),
    )
    moved_in = _event(
        summary="Moved In",
        start_value="20320603T110000",
        end_value="20320603T120000",
        recurrence_id=Mark(value="20320603T090000", all_day=False, timezone="UTC"),
    )
    moved_out = _event(
        summary="Moved Out",
        start_value="20320625T110000",
        end_value="20320625T120000",
        recurrence_id=Mark(value="20320604T090000", all_day=False, timezone="UTC"),
    )
    obj = CalendarObject(
        uid="series-1",
        version="1",
        components=(master, moved_in, moved_out),
    )
    found = expand_object(
        obj,
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert [(item.event.summary, item.start) for item in found] == [
        ("Standup", "2032-06-01T09:00:00"),
        ("Moved In", "2032-06-03T11:00:00"),
        ("Standup", "2032-06-08T15:00:00"),
    ]


def test_expand_preserves_wall_clock_across_dst_transitions() -> None:
    spring = _event(
        start_value="20260328T090000",
        end_value="20260328T100000",
        timezone="Europe/Amsterdam",
        rrules=("FREQ=DAILY;COUNT=3",),
    )
    spring_found = expand_object(
        CalendarObject(uid="dst-spring", version="1", components=(spring,)),
        datetime(2026, 3, 28, 0, 0, tzinfo=UTC),
        datetime(2026, 3, 31, 0, 0, tzinfo=UTC),
    )
    assert [item.start for item in spring_found] == [
        "2026-03-28T09:00:00",
        "2026-03-29T09:00:00",
        "2026-03-30T09:00:00",
    ]
    assert all(item.timezone == "Europe/Amsterdam" for item in spring_found)

    autumn = _event(
        start_value="20261024T090000",
        end_value="20261024T100000",
        timezone="Europe/Amsterdam",
        rrules=("FREQ=DAILY;COUNT=3",),
    )
    autumn_found = expand_object(
        CalendarObject(uid="dst-autumn", version="1", components=(autumn,)),
        datetime(2026, 10, 24, 0, 0, tzinfo=UTC),
        datetime(2026, 10, 27, 0, 0, tzinfo=UTC),
    )
    assert [item.start for item in autumn_found] == [
        "2026-10-24T09:00:00",
        "2026-10-25T09:00:00",
        "2026-10-26T09:00:00",
    ]


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=SECONDLY",
        "FREQ=MINUTELY",
        "FREQ=HOURLY",
        "RRULE:FREQ=SECONDLY;INTERVAL=1",
        "INTERVAL=2",
        "FREQ=UNKNOWN",
        "FREQ=DAILY;BYSECOND=0,1,2,3,4,5",
        "FREQ=DAILY;BYHOUR=0,1,2,3,4,5,6,7,8,9,10,11",
        "FREQ=DAILY;BYMINUTE=0,15,30,45",
        "FREQ=MONTHLY;BYSETPOS=0",
        "FREQ=DAILY;INTERVAL=1000",
        "FREQ=YEARLY;BYSETPOS=999",
    ],
)
def test_expand_rejects_disallowed_rrule_frequencies(rule: str) -> None:
    master = _event(start_value="20000101T000000", rrules=(rule,))
    obj = CalendarObject(uid="dos", version="1", components=(master,))
    found = expand_object(
        obj,
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 2, tzinfo=UTC),
    )
    assert found == []


def test_expand_bounds_distant_dtstart_iterations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(expand_mod, "_MAX_ITERATIONS", 500)
    master = _event(
        start_value="19000101T090000",
        end_value="19000101T100000",
        rrules=("FREQ=DAILY",),
    )
    obj = CalendarObject(uid="ancient", version="1", components=(master,))
    started = time.monotonic()
    found = expand_object(
        obj,
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert found == []
    assert time.monotonic() - started < 1.0


def test_expand_caps_occurrences_and_skips_invalid_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(expand_mod, "_MAX_OCCURRENCES", 5)
    master = _event(rrules=("FREQ=DAILY;BYDAY=BOGUS", "RRULE:FREQ=DAILY"))
    obj = CalendarObject(uid="capped", version="1", components=(master,))
    found = expand_object(
        obj,
        datetime(2032, 6, 1),
        datetime(2032, 8, 1),
    )
    assert len(found) == 5


def test_expand_bysecond_and_unsatisfiable_rules_finish_under_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.domain.time_values import rrule_safe

    # Sub-daily BY* is denied before dateutil runs (no iteration budget spent).
    bysecond_rule = (
        "FREQ=DAILY;BYHOUR=0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23;"
        "BYMINUTE=0,1,2,3,4,5;BYSECOND=0,1,2,3,4,5"
    )
    assert rrule_safe(bysecond_rule) is False
    bysecond = _event(start_value="20320601T000000", rrules=(bysecond_rule,))
    assert (
        expand_object(
            CalendarObject(uid="bysecond", version="1", components=(bysecond,)),
            datetime(2032, 6, 1, tzinfo=UTC),
            datetime(2032, 6, 3, tzinfo=UTC),
        )
        == []
    )

    # Feb-30 yearly never matches. Expansion caps the rule with until=window_end so
    # dateutil terminates; prove the iteration budget is respected without a flaky
    # wall-clock ceiling under CI load.
    calls = {"next": 0}

    class _CountingRule:
        def __iter__(self):
            return self

        def __next__(self):
            calls["next"] += 1
            if calls["next"] > 50:
                raise StopIteration
            # Never produce a usable occurrence; expand must still stop via budget.
            return datetime(1900, 1, 1, tzinfo=UTC)

        def replace(self, **_kwargs):
            return self

    monkeypatch.setattr(expand_mod, "_MAX_ITERATIONS", 10)
    monkeypatch.setattr(
        expand_mod,
        "rrulestr",
        lambda *_args, **_kwargs: _CountingRule(),
    )
    feb30 = _event(
        start_value="19000101T090000",
        end_value="19000101T100000",
        rrules=("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",),
    )
    assert (
        expand_object(
            CalendarObject(uid="feb30", version="1", components=(feb30,)),
            datetime(2032, 1, 1, tzinfo=UTC),
            datetime(2100, 1, 1, tzinfo=UTC),
        )
        == []
    )
    assert calls["next"] == 11  # 10 kept + 1 that trips steps_left < 0

    # Real unsatisfiable rule still finishes (until=window_end stops dateutil).
    monkeypatch.undo()
    real = _event(
        start_value="19000101T090000",
        end_value="19000101T100000",
        rrules=("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",),
    )
    assert (
        expand_object(
            CalendarObject(uid="feb30-real", version="1", components=(real,)),
            datetime(2032, 1, 1, tzinfo=UTC),
            datetime(2100, 1, 1, tzinfo=UTC),
        )
        == []
    )


def test_expand_caps_rrule_and_rdate_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expand_mod, "_MAX_RRULES", 1)
    monkeypatch.setattr(expand_mod, "_MAX_RDATES", 1)
    master = _event(
        rrules=("FREQ=DAILY;COUNT=2", "FREQ=WEEKLY;COUNT=5"),
        rdates=(
            Mark(value="20320608T150000", all_day=False, timezone="UTC"),
            Mark(value="20320609T150000", all_day=False, timezone="UTC"),
        ),
    )
    found = expand_object(
        CalendarObject(uid="capped-rules", version="1", components=(master,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 15, tzinfo=UTC),
    )
    starts = [item.start for item in found]
    assert "2032-06-01T09:00:00" in starts
    assert "2032-06-02T09:00:00" in starts
    assert "2032-06-08T15:00:00" in starts
    assert "2032-06-09T15:00:00" not in starts


def test_expand_swallows_overflow_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom:
        def __iter__(self):
            raise OverflowError("year out of range")

    monkeypatch.setattr(
        expand_mod,
        "rrulestr",
        lambda *_args, **_kwargs: _Boom(),
    )
    master = _event(rrules=("FREQ=DAILY;COUNT=3",))
    found = expand_object(
        CalendarObject(uid="overflow", version="1", components=(master,)),
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert found == []


def test_map_rrule_rejects_subdaily_by_and_extreme_interval() -> None:
    from app.domain.errors import TimeValueError
    from app.domain.time_values import map_rrule

    assert map_rrule("FREQ=DAILY;INTERVAL=2") == "FREQ=DAILY;INTERVAL=2"
    for bad in (
        "FREQ=DAILY;BYSECOND=1",
        "FREQ=WEEKLY;BYHOUR=9",
        "FREQ=MONTHLY;BYMINUTE=30",
        "FREQ=DAILY;INTERVAL=500",
        "FREQ=YEARLY;BYSETPOS=0",
        "FREQ=MONTHLY;BYSETPOS=400",
    ):
        with pytest.raises(TimeValueError):
            map_rrule(bad)
