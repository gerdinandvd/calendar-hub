"""Unit coverage: FakeRadicale query_events must honour time-range filters."""

from __future__ import annotations

from datetime import UTC, datetime

from tests.fakes import FakeRadicale


def _vevent(
    uid: str,
    summary: str,
    *,
    dtstart: str,
    dtend: str,
    all_day: bool = False,
    rrule: str | None = None,
    tzid: str | None = None,
) -> bytes:
    if all_day:
        start_line = f"DTSTART;VALUE=DATE:{dtstart}"
        end_line = f"DTEND;VALUE=DATE:{dtend}"
    elif tzid:
        start_line = f"DTSTART;TZID={tzid}:{dtstart}"
        end_line = f"DTEND;TZID={tzid}:{dtend}"
    else:
        start_line = f"DTSTART:{dtstart}Z"
        end_line = f"DTEND:{dtend}Z"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        "DTSTAMP:20320601T000000Z",
        start_line,
        end_line,
        f"SUMMARY:{summary}",
    ]
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines.extend(["END:VEVENT", "END:VCALENDAR", ""])
    return "\r\n".join(lines).encode("utf-8")


def test_fake_radicale_query_events_filters_by_time_range() -> None:
    store = FakeRadicale()
    collection = "/owner/cal/"
    store.put_event(
        f"{collection}inside.ics",
        _vevent(
            "inside",
            "Inside",
            dtstart="20320615T090000",
            dtend="20320615T100000",
        ),
    )
    store.put_event(
        f"{collection}outside.ics",
        _vevent(
            "outside",
            "Outside",
            dtstart="20320715T090000",
            dtend="20320715T100000",
        ),
    )
    store.put_event(
        f"{collection}boundary.ics",
        _vevent(
            "boundary",
            "Overnight",
            dtstart="20320531T230000",
            dtend="20320601T010000",
        ),
    )

    window_start = datetime(2032, 6, 1, tzinfo=UTC)
    window_end = datetime(2032, 6, 30, tzinfo=UTC)
    rows = store.query_events(collection, start=window_start, end=window_end)
    hrefs = {href for href, _body in rows}
    assert f"{collection}inside.ics" in hrefs
    assert f"{collection}boundary.ics" in hrefs
    assert f"{collection}outside.ics" not in hrefs

    # Without a window the fake still returns everything.
    assert len(store.query_events(collection)) == 3


def test_fake_radicale_query_events_includes_recurring_across_boundary() -> None:
    store = FakeRadicale()
    collection = "/owner/cal/"
    store.put_event(
        f"{collection}series.ics",
        _vevent(
            "series",
            "Daily",
            dtstart="20320528T090000",
            dtend="20320528T100000",
            rrule="FREQ=DAILY;COUNT=10",
        ),
    )
    store.put_event(
        f"{collection}allday.ics",
        _vevent(
            "allday",
            "Holiday",
            dtstart="20320602",
            dtend="20320603",
            all_day=True,
        ),
    )
    store.put_event(
        f"{collection}tzid.ics",
        _vevent(
            "tzid",
            "Local",
            dtstart="20320603T090000",
            dtend="20320603T100000",
            tzid="Europe/Amsterdam",
        ),
    )

    rows = store.query_events(
        collection,
        start=datetime(2032, 6, 1, tzinfo=UTC),
        end=datetime(2032, 6, 4, tzinfo=UTC),
    )
    hrefs = {href for href, _body in rows}
    assert hrefs == {
        f"{collection}series.ics",
        f"{collection}allday.ics",
        f"{collection}tzid.ics",
    }

    empty = store.query_events(
        collection,
        start=datetime(2032, 8, 1, tzinfo=UTC),
        end=datetime(2032, 8, 7, tzinfo=UTC),
    )
    assert empty == []
