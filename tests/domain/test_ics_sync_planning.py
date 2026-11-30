"""Layer-1 pure domain tests for ICS sync planning, cursors, metadata, and schedule."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.errors import ValidationError
from app.domain.ics_sync import (
    MAX_FEED_NAME_LENGTH,
    deterministic_ical_uid,
    dump_cursor,
    event_path,
    is_safe_event_resource_id,
    load_cursor,
    plan_feed_meta,
    plan_snapshot,
    select_due_source_ids,
    validate_event_resource_id,
)
from app.domain.types import (
    CalendarEvent,
    CalendarObject,
    EventMappingRecord,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)


def _object(uid: str, version: str = "20261001T080000Z") -> CalendarObject:
    event = CalendarEvent(
        uid=uid,
        summary=uid,
        description="",
        location="",
        status=None,
        start_value="20261007T090015",
        end_value="20261007T100015",
        all_day=False,
        timezone="Europe/Amsterdam",
        dtstamp=version,
    )
    return CalendarObject(uid=uid, version=version, components=(event,))


def _mapping(
    source_id: str,
    external_id: str,
    *,
    ical_uid: str | None = None,
    version: str = "20261001T080000Z",
    deleted_at: str | None = None,
) -> EventMappingRecord:
    return EventMappingRecord(
        id=str(uuid.uuid4()),
        source_id=source_id,
        external_id=external_id,
        ical_uid=ical_uid or deterministic_ical_uid(source_id, external_id),
        external_version=version,
        last_synced_at="2026-01-01T00:00:00Z",
        deleted_at=deleted_at,
    )


def _ics_source(
    source_id: str,
    *,
    enabled: bool = True,
    poll_seconds: int | None = 3600,
    kind: SourceKind = SourceKind.ICS,
) -> SourceRecord:
    return SourceRecord(
        id=source_id,
        kind=kind,
        name=f"Cal {source_id}",
        color="#f9ab00",
        collection_path=f"/owner/ics-{source_id}/",
        enabled=enabled,
        timezone="UTC",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        poll_seconds=poll_seconds,
        ics_url="https://example.com/feed.ics" if kind is SourceKind.ICS else None,
    )


def test_deterministic_ical_uid_is_stable_scoped_and_url_safe() -> None:
    messy = "Ical2026-10-14T10:00:00ICT3.1 Onderzoeksplanning@rooster.avans.one"
    first = deterministic_ical_uid("src-1", messy)
    second = deterministic_ical_uid("src-1", messy)
    assert first == second
    assert " " not in first
    assert ":" not in first
    assert "/" not in first
    assert deterministic_ical_uid("src-2", messy) != first
    assert deterministic_ical_uid("src-1", "other") != first


def test_load_and_dump_cursor_edge_cases() -> None:
    assert load_cursor(None) is None
    assert load_cursor("") is None
    assert load_cursor("{") is None
    assert load_cursor("[]") is None
    assert load_cursor('{"etag":123,"last_modified":""}') is None
    assert dump_cursor(None, None) is None
    assert dump_cursor("", "") is None

    raw = dump_cursor('"e1"', "Wed, 01 Jan 2026")
    assert raw is not None
    cursor = load_cursor(raw)
    assert cursor is not None
    assert cursor.etag == '"e1"'
    assert cursor.last_modified == "Wed, 01 Jan 2026"

    etag_only = load_cursor(dump_cursor('"e2"', None))
    assert etag_only is not None
    assert etag_only.etag == '"e2"'
    assert etag_only.last_modified is None


def test_plan_snapshot_upsert_verify_resurrect_and_delete() -> None:
    source_id = "src-1"
    existing = [
        _mapping(source_id, "keep", version="v1"),
        _mapping(source_id, "edited", version="v1"),
        _mapping(source_id, "gone", version="v1"),
        _mapping(
            source_id, "already-gone", version="v1", deleted_at="2026-01-01T00:00:00Z"
        ),
        _mapping(source_id, "soft", version="v1", deleted_at="2026-01-01T00:00:00Z"),
    ]
    objects = (
        _object("keep", "v1"),
        _object("edited", "v2"),
        _object("new", "v1"),
        _object("soft", "v2"),
    )
    plan = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        objects,
        existing,
        live_count=3,
        max_events=10,
    )
    assert plan.capacity_exceeded is False
    assert plan.live_after == 5
    by_uid = {item.obj.uid: item for item in plan.to_upsert}
    assert by_uid["keep"].verify_unchanged is True
    assert by_uid["keep"].is_new is False
    assert by_uid["edited"].verify_unchanged is False
    assert by_uid["edited"].is_new is False
    assert by_uid["new"].is_new is True
    assert by_uid["soft"].is_new is True
    assert by_uid["soft"].ical_uid == existing[4].ical_uid
    assert [item.external_id for item in plan.to_delete] == ["gone"]


def test_plan_snapshot_capacity_cutoff_suppresses_deletes_and_allows_edits() -> None:
    source_id = "src-1"
    existing = [
        _mapping(source_id, "keep", version="v1"),
        _mapping(source_id, "absent", version="v1"),
    ]
    blocked = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        (_object("keep", "v2"), _object("new-a", "v1"), _object("new-b", "v1")),
        existing,
        live_count=2,
        max_events=3,
    )
    assert blocked.capacity_exceeded is True
    assert [item.obj.uid for item in blocked.to_upsert] == ["keep", "new-a"]
    assert blocked.to_delete == ()

    at_cap_edit = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        (_object("keep", "v2"), _object("absent", "v1")),
        existing,
        live_count=2,
        max_events=2,
    )
    assert at_cap_edit.capacity_exceeded is False
    assert len(at_cap_edit.to_upsert) == 2


def test_plan_snapshot_occupied_uids_are_not_net_new_for_capacity() -> None:
    """PUT-before-remember orphans already counted in live_count must not wedge."""

    source_id = "src-1"
    orphan_uid = deterministic_ical_uid(source_id, "orphan")
    plan = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        (_object("orphan", "v1"), _object("brand-new", "v1")),
        [],
        live_count=1,
        max_events=1,
        occupied_ical_uids={orphan_uid},
    )
    assert plan.capacity_exceeded is True
    by_uid = {item.obj.uid: item for item in plan.to_upsert}
    assert list(by_uid) == ["orphan"]
    assert by_uid["orphan"].is_new is False
    assert by_uid["orphan"].ical_uid == orphan_uid

    recovered = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        (_object("orphan", "v1"),),
        [],
        live_count=1,
        max_events=1,
        occupied_ical_uids={orphan_uid},
    )
    assert recovered.capacity_exceeded is False
    assert recovered.to_upsert[0].is_new is False


def test_plan_feed_meta_rules() -> None:
    empty = plan_feed_meta("Feed", "UTC", set(), cal_name=None, cal_timezone=None)
    assert empty.rename is None
    assert empty.timezone is None

    updated = plan_feed_meta(
        "Feed",
        "Europe/Amsterdam",
        {"Taken"},
        cal_name="  Avans Rooster  ",
        cal_timezone="Europe/Berlin",
    )
    assert updated.rename == "Avans Rooster"
    assert updated.timezone == "Europe/Berlin"

    same = plan_feed_meta(
        "Feed",
        "UTC",
        set(),
        cal_name="Feed",
        cal_timezone="UTC",
    )
    assert same.rename is None
    assert same.timezone is None

    for bad_name in ("Taken", "Bad\r\nName", "x" * (MAX_FEED_NAME_LENGTH + 1), "   "):
        meta = plan_feed_meta(
            "Feed",
            "UTC",
            {"Taken"},
            cal_name=bad_name,
            cal_timezone="Not/AZone",
        )
        assert meta.rename is None
        assert meta.timezone is None


def test_select_due_source_ids_respects_kind_status_interval_and_clock() -> None:
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    sources = [
        _ics_source("ics-ok", poll_seconds=3600),
        _ics_source("ics-never", poll_seconds=3600),
        _ics_source("ics-bad-stamp", poll_seconds=3600),
        _ics_source("ics-off", enabled=False, poll_seconds=60),
        _ics_source("ics-running", poll_seconds=60),
        _ics_source("ics-no-poll", poll_seconds=None),
        _ics_source("private-1", kind=SourceKind.PRIVATE, poll_seconds=60),
    ]
    states = {
        "ics-ok": SyncStateRecord(
            source_id="ics-ok",
            status=SyncStatus.OK,
            last_success_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        "ics-never": SyncStateRecord(source_id="ics-never", status=SyncStatus.IDLE),
        "ics-bad-stamp": SyncStateRecord(
            source_id="ics-bad-stamp",
            status=SyncStatus.OK,
            last_success_at="not-a-timestamp",
        ),
        "ics-off": SyncStateRecord(source_id="ics-off", status=SyncStatus.IDLE),
        "ics-running": SyncStateRecord(
            source_id="ics-running", status=SyncStatus.RUNNING
        ),
        "ics-no-poll": SyncStateRecord(source_id="ics-no-poll", status=SyncStatus.IDLE),
        "private-1": SyncStateRecord(source_id="private-1", status=SyncStatus.NA),
    }

    before = select_due_source_ids(sources, states, now + timedelta(seconds=3599))
    assert before == ["ics-never", "ics-bad-stamp"]

    at_boundary = select_due_source_ids(
        sources, states, (now + timedelta(seconds=3600)).replace(tzinfo=None)
    )
    assert at_boundary == ["ics-ok", "ics-never", "ics-bad-stamp"]


def test_select_due_source_ids_backs_off_from_last_error() -> None:
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    sources = [
        _ics_source("ics-fail", poll_seconds=3600),
        _ics_source("ics-fail-then-ok", poll_seconds=3600),
        _ics_source("ics-error-only", poll_seconds=60),
    ]
    states = {
        "ics-fail": SyncStateRecord(
            source_id="ics-fail",
            status=SyncStatus.ERROR,
            last_success_at=(now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            last_error_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        "ics-fail-then-ok": SyncStateRecord(
            source_id="ics-fail-then-ok",
            status=SyncStatus.OK,
            last_success_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            last_error_at=(now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        "ics-error-only": SyncStateRecord(
            source_id="ics-error-only",
            status=SyncStatus.ERROR,
            last_error_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    }

    # Failed feed must wait a full poll_seconds from last_error, not retry every tick.
    soon = select_due_source_ids(sources, states, now + timedelta(seconds=59))
    assert soon == []

    after_error_poll = select_due_source_ids(
        sources, states, now + timedelta(seconds=60)
    )
    assert after_error_poll == ["ics-error-only"]

    after_hour = select_due_source_ids(sources, states, now + timedelta(seconds=3600))
    assert after_hour == ["ics-fail", "ics-fail-then-ok", "ics-error-only"]


def test_event_path_quotes_safe_uid_as_collection_child() -> None:
    assert event_path("/owner/ics-1", "abc-123") == "/owner/ics-1/abc-123.ics"
    assert event_path("/owner/ics-1/", "a b@c") == "/owner/ics-1/a%20b%40c.ics"


def test_event_path_rejects_path_unsafe_identities() -> None:
    for bad in (
        "",
        "a/b",
        "a\\b",
        "..",
        ".",
        "../ics-x/y",
        "a\0b",
        "a\nb",
        "a\x7fb",
    ):
        assert is_safe_event_resource_id(bad) is False
        with pytest.raises(ValidationError) as exc_info:
            validate_event_resource_id(bad)
        assert exc_info.value.code == "invalid_event_id"
        with pytest.raises(ValidationError):
            event_path("/owner/ics-1/", bad)

    assert is_safe_event_resource_id("uid:abc-123@example") is True
    assert is_safe_event_resource_id("random-slug") is True
