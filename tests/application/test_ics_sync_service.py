"""Layer-2 IcsSyncService tests: import, fail-safe, capacity, faults, metadata, shutdown."""

from __future__ import annotations

import logging
import re
import socket
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from tests.fakes import FakeRadicale
from tests.helpers import event_path as mapped_event_path
from tests.helpers import mapping_for, put_calls, source_mappings, source_state

from app.adapters.radicale import RadicaleCalendarStore
from app.adapters.sqlite import SqliteUnitOfWork
from app.adapters.sync import InProcessSyncCoordinator
from app.adapters.sync.coordinator import (
    CAPACITY_MESSAGE,
    PROCESS_STOPPED,
    SAVE_MESSAGE,
)
from app.application.ics_sync import IcsSyncService
from app.application.sources import SourceService
from app.config import Settings
from app.domain.errors import (
    FeedFetchError,
    SyncBusyError,
    SyncStoppedError,
    ValidationError,
)
from app.domain.ical import parse_feed
from app.domain.ics_sync import deterministic_ical_uid, event_path
from app.domain.types import (
    CalendarEvent,
    CalendarObject,
    FeedCursor,
    FeedSnapshot,
    NotModified,
    SyncStatus,
)


@dataclass
class FakeClock:
    stamp: str = "2026-01-01T00:00:00Z"

    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)

    def utc_stamp(self) -> str:
        return self.stamp


@dataclass
class FakeAudit:
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None:
        self.calls.append((actor, source_id, message))


@dataclass
class FakeCipher:
    def encrypt(self, plaintext: str) -> str:
        return f"enc:{plaintext}"

    def decrypt(self, stored: str) -> str:
        assert stored.startswith("enc:")
        return stored[4:]

    def equal(self, left: str, right: str) -> bool:
        return left == right


class FakeFeedFetcher:
    def __init__(self) -> None:
        self.result: FeedSnapshot | NotModified | Exception | None = None
        self.by_url: dict[str, FeedSnapshot | NotModified | Exception] = {}
        self.calls: list[dict] = []
        self.hold: threading.Event | None = None
        self.fetch_started = threading.Event()

    def fetch(
        self,
        url: str,
        *,
        allow_http: bool,
        authorization: str | None,
        cursor: FeedCursor | None,
        source_timezone: str,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> FeedSnapshot | NotModified:
        self.calls.append(
            {
                "url": url,
                "allow_http": allow_http,
                "authorization": authorization,
                "cursor": cursor,
                "source_timezone": source_timezone,
            }
        )
        self.fetch_started.set()
        if self.hold is not None:
            self.hold.wait(5)
        outcome = self.by_url.get(url, self.result)
        if isinstance(outcome, Exception):
            raise outcome
        assert outcome is not None
        return outcome


def _settings(**overrides) -> Settings:
    values = {
        "sqlite_path": Path("hub.sqlite"),
        "host": "localhost:8443",
        "user": "owner",
        "radicale_url": "http://radicale:5232",
        "radicale_internal_user": "internal",
        "radicale_internal_password": "secret",
        "secret_key": "key",
        "ics_timeout": 30.0,
        "litestream_status_path": "",
        "litestream_heartbeat_path": "",
        "kopia_status_path": "",
    }
    values.update(overrides)
    return Settings(**values)


def _object(
    uid: str,
    version: str = "20261001T080000Z",
    *,
    summary: str | None = None,
) -> CalendarObject:
    event = CalendarEvent(
        uid=uid,
        summary=summary or uid,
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


def _service(
    engine: Engine,
    store: FakeRadicale | None = None,
    fetcher: FakeFeedFetcher | None = None,
) -> tuple[
    IcsSyncService,
    SourceService,
    FakeRadicale,
    FakeFeedFetcher,
    InProcessSyncCoordinator,
]:
    fake_store = store or FakeRadicale()
    fake_feed = fetcher or FakeFeedFetcher()
    clock = FakeClock()
    audit = FakeAudit()
    settings = _settings()
    uow = SqliteUnitOfWork(engine)
    coordinator = InProcessSyncCoordinator(engine=engine, clock=clock, audit=audit)
    sources = SourceService(
        uow=uow,
        calendar_store=fake_store,
        clock=clock,
        audit=audit,
        settings=settings,
        coordinator=coordinator,
        cipher=FakeCipher(),
    )
    sync = IcsSyncService(
        uow=uow,
        calendar_store=fake_store,
        feed_fetcher=fake_feed,
        coordinator=coordinator,
        clock=clock,
        audit=audit,
        settings=settings,
        cipher=FakeCipher(),
    )
    return sync, sources, fake_store, fake_feed, coordinator


def test_import_preserves_fields_skips_unchanged_and_deletes_absent(
    db_engine: Engine,
) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    raw = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:series-1\r\nDTSTAMP:20261001T080000Z\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20261007T090015\r\n"
        "DTEND;TZID=Europe/Amsterdam:20261007T100015\r\n"
        "SUMMARY:Meet\r\nRRULE:FREQ=WEEKLY;BYDAY=MO\r\n"
        "EXDATE;TZID=Europe/Amsterdam:20261014T090015\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:series-1\r\nDTSTAMP:20261002T080000Z\r\n"
        "RECURRENCE-ID;TZID=Europe/Amsterdam:20261021T090015\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20261021T110015\r\n"
        "DTEND;TZID=Europe/Amsterdam:20261021T120015\r\n"
        "SUMMARY:Moved\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:day-1\r\nDTSTAMP:20261001T080000Z\r\n"
        "DTSTART;VALUE=DATE:20261007\r\nSUMMARY:Away\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:utc-1\r\nDTSTAMP:20261001T080000Z\r\n"
        "DTSTART:20261007T070015Z\r\nDTEND:20261007T080015Z\r\n"
        "SUMMARY:UTC\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    parsed = parse_feed(raw, "Europe/Amsterdam")
    created = sources.create_ics(
        name="Feed",
        ics_url="https://example.com/feed.ics",
        ics_authorization_header="Bearer feed-secret",
    )
    assert created.collection_path == f"/owner/ics-{created.id}/"
    local_file = created.collection_path + "local.ics"
    store.events[local_file] = b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"

    feed.result = FeedSnapshot(objects=parsed.objects, etag='"e1"', last_modified=None)
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert feed.calls[0]["authorization"] == "Bearer feed-secret"

    mappings = source_mappings(db_engine, created.id)
    assert len(mappings) == 3
    series_row = mapping_for(mappings, "series-1")
    assert series_row["ical_uid"] != "series-1"
    series_body = store.events[
        mapped_event_path(created.collection_path, mappings, "series-1")
    ].decode()
    assert series_body.count("BEGIN:VEVENT") == 2
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in series_body
    assert "EXDATE;TZID=Europe/Amsterdam:20261014T090015" in series_body
    assert "RECURRENCE-ID;TZID=Europe/Amsterdam:20261021T090015" in series_body
    assert store.events[local_file] == b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"

    puts_after_first = len(put_calls(store))
    # Second run: update series-1 only, keep day-1 unchanged, drop utc-1.
    updated_series = _object("series-1", version="20261003T080000Z", summary="Updated")
    feed.result = FeedSnapshot(
        objects=(updated_series, parsed.objects[1]),
        etag='"e2"',
        last_modified=None,
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert len(put_calls(store)) == puts_after_first + 1
    after = source_mappings(db_engine, created.id)
    assert mapping_for(after, "utc-1")["deleted_at"] is not None
    assert (
        mapped_event_path(created.collection_path, after, "utc-1") not in store.events
    )
    assert store.events[local_file] == b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"


def test_import_idempotent_after_put_before_remember_crash(db_engine: Engine) -> None:
    sync, sources, store, feed, _coord = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    obj = _object("one")
    feed.result = FeedSnapshot(objects=(obj,), etag='"e1"', last_modified=None)

    ical_uid = deterministic_ical_uid(created.id, "one")
    path = event_path(created.collection_path, ical_uid)
    store.events[path] = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"UID:{ical_uid}\r\nDTSTAMP:20261001T080000Z\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20261007T090015\r\n"
        "DTEND;TZID=Europe/Amsterdam:20261007T100015\r\n"
        "SUMMARY:one\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()

    result = sync.import_source(created.id)
    assert result.save_cursor is True
    assert len([p for p in store.events if p.startswith(created.collection_path)]) == 1
    with SqliteUnitOfWork(db_engine).begin() as tx:
        rows = tx.mappings.list_for_source(created.id)
    assert len(rows) == 1
    assert rows[0].ical_uid == ical_uid


def test_import_idempotent_after_put_before_remember_crash_near_capacity(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Orphan PUT already counted in live_count must not permanently capacity-wedge."""

    monkeypatch.setattr("app.domain.ics_sync.MAX_EVENTS", 1)
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    obj = _object("one")
    feed.result = FeedSnapshot(objects=(obj,), etag='"e1"', last_modified=None)

    ical_uid = deterministic_ical_uid(created.id, "one")
    path = event_path(created.collection_path, ical_uid)
    store.events[path] = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"UID:{ical_uid}\r\nDTSTAMP:20261001T080000Z\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20261007T090015\r\n"
        "DTEND;TZID=Europe/Amsterdam:20261007T100015\r\n"
        "SUMMARY:one\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()

    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert source_state(db_engine, created.id)["cursor"] is not None
    assert len(store.events) == 1
    with SqliteUnitOfWork(db_engine).begin() as tx:
        rows = tx.mappings.list_for_source(created.id)
    assert len(rows) == 1
    assert rows[0].ical_uid == ical_uid


def test_parallel_failure_flushes_completed_mappings(db_engine: Engine) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    objects = tuple(_object(f"e{number}") for number in range(40))
    feed.result = FeedSnapshot(objects=objects, etag='"e1"', last_modified=None)
    store.fail_after = 8
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "error"
    mapped = source_mappings(db_engine, created.id)
    assert len(mapped) >= 1
    # Every remembered mapping must correspond to a store object (no lost flushes).
    for row in mapped:
        path = event_path(created.collection_path, row["ical_uid"])
        assert path in store.events
    # Successful puts that finished before the failure must have been remembered.
    assert len(mapped) == len(store.events)


def test_not_modified_and_fail_safe_errors_preserve_collection_and_cursor(
    db_engine: Engine,
) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    feed.result = FeedSnapshot(
        objects=(_object("one"),), etag='"e1"', last_modified=None
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    before = source_state(db_engine, created.id)
    saved = dict(store.events)
    puts = len(put_calls(store))

    feed.result = NotModified()
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert feed.calls[-1]["cursor"] == FeedCursor(etag='"e1"', last_modified=None)
    assert len(put_calls(store)) == puts
    assert source_state(db_engine, created.id)["cursor"] == before["cursor"]

    for code, expected_msg in (
        ("feed_read", "sentence.feed_read"),
        ("feed_size", "sentence.feed_size"),
        ("feed_timeout", "sentence.feed_timeout"),
    ):
        feed.result = FeedFetchError(code)
        sync.start_sync(created.id)
        assert coordinator.wait_for(created.id) == "error"
        failed = source_state(db_engine, created.id)
        assert failed["last_error_message"] == expected_msg
        assert failed["cursor"] == before["cursor"]
        assert failed["last_success_at"] == before["last_success_at"]
        assert store.events == saved


def test_timeout_on_one_source_does_not_affect_other_source(db_engine: Engine) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    steady = sources.create_ics(name="Steady", ics_url="https://example.com/ok.ics")
    slow = sources.create_ics(name="Slow", ics_url="https://example.com/slow.ics")
    feed.by_url["https://example.com/ok.ics"] = FeedSnapshot(
        objects=(_object("keep"),), etag='"ok"', last_modified=None
    )
    feed.by_url["https://example.com/slow.ics"] = FeedFetchError("feed_timeout")

    sync.start_sync(steady.id)
    assert coordinator.wait_for(steady.id) == "ok"
    before = source_state(db_engine, steady.id)

    sync.start_sync(slow.id)
    assert coordinator.wait_for(slow.id) == "error"
    assert source_state(db_engine, slow.id)["last_error_message"] == (
        "sentence.feed_timeout"
    )
    assert source_mappings(db_engine, slow.id) == []
    assert source_state(db_engine, steady.id)["status"] == "ok"
    assert (
        source_state(db_engine, steady.id)["last_success_at"]
        == (before["last_success_at"])
    )
    assert len(store.events) == 1


def test_partial_write_failure_keeps_saved_events_and_cursor_until_retry(
    db_engine: Engine,
) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    feed.result = FeedSnapshot(
        objects=(_object("one"), _object("two")), etag='"e1"', last_modified=None
    )
    store.fail_after = 1
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "error"
    failed = source_state(db_engine, created.id)
    assert failed["last_error_message"] == SAVE_MESSAGE
    assert failed["cursor"] is None
    assert len(store.events) == 1
    assert len(source_mappings(db_engine, created.id)) == 1

    store.fail_after = None
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert len(store.events) == 2
    assert source_state(db_engine, created.id)["cursor"] is not None


def test_stopped_radicale_and_failed_etag_retry_record_clean_errors(
    db_engine: Engine, caplog
) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    feed.result = FeedSnapshot(
        objects=(_object("keep"),), etag='"e1"', last_modified=None
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    before = source_state(db_engine, created.id)

    # Stopped Radicale -> SAVE_MESSAGE, no HTTP status code, no traceback.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    down = RadicaleCalendarStore(f"http://127.0.0.1:{closed_port}", "hub", "secret")
    sync.rebind_store(down)
    feed.result = FeedSnapshot(
        objects=(_object("keep"), _object("next")), etag='"e2"', last_modified=None
    )
    with caplog.at_level(logging.INFO, logger="app"):
        sync.start_sync(created.id)
        assert coordinator.wait_for(created.id) == "error"
    down.close()
    failed = source_state(db_engine, created.id)
    assert failed["last_error_message"] == SAVE_MESSAGE
    assert failed["cursor"] == before["cursor"]
    assert "radicale_error method=PROPFIND status=none" in caplog.text
    assert re.search(r"status=\d{3}", caplog.text) is None
    assert "Traceback" not in caplog.text

    # Real RadicaleCalendarStore hitting 412 then 500 on second write keeps first write.
    stored_events = dict(store.events)
    state = {"puts": 0, "retried": False, "deletes": []}

    class _FlakyRadicale(BaseHTTPRequestHandler):
        def do_PROPFIND(self) -> None:
            self._drain()
            rows = "".join(
                f"<D:response><D:href>{p}</D:href></D:response>" for p in stored_events
            )
            body = (
                "<?xml version='1.0' encoding='utf-8'?>"
                f"<D:multistatus xmlns:D='DAV:'>{rows}</D:multistatus>"
            ).encode()
            self.send_response(207)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            body = stored_events.get(self.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("ETag", '"v1"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self) -> None:
            payload = self._drain()
            if state["puts"] >= 1:
                if not state["retried"]:
                    state["retried"] = True
                    self.send_response(412)
                    self.end_headers()
                    return
                self.send_response(500)
                self.end_headers()
                return
            state["puts"] += 1
            stored_events[self.path] = payload
            self.send_response(204)
            self.end_headers()

        def do_DELETE(self) -> None:
            self._drain()
            state["deletes"].append(self.path)
            self.send_response(204)
            self.end_headers()

        def _drain(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length else b""

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FlakyRadicale)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    real_store = RadicaleCalendarStore(
        f"http://127.0.0.1:{server.server_address[1]}", "hub", "secret"
    )
    try:
        sync.rebind_store(real_store)
        feed.result = FeedSnapshot(
            objects=(_object("added"), _object("blocked")),
            etag='"e3"',
            last_modified=None,
        )
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="app"):
            sync.start_sync(created.id)
            assert coordinator.wait_for(created.id) == "error"
        rows = {
            row["external_id"]: row for row in source_mappings(db_engine, created.id)
        }
        assert "added" in rows
        assert "blocked" not in rows
        assert state["deletes"] == []
        assert source_state(db_engine, created.id)["cursor"] == before["cursor"]
        assert "radicale_error method=PUT status=500" in caplog.text
        assert "Traceback" not in caplog.text
    finally:
        real_store.close()
        server.shutdown()
        server.server_close()


def test_capacity_cutoff_keeps_partial_writes_and_allows_subsequent_edits(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.domain.ics_sync.MAX_EVENTS", 2)
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    feed.result = FeedSnapshot(
        objects=(_object("one"), _object("two"), _object("three")),
        etag='"e1"',
        last_modified=None,
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "error"
    assert source_state(db_engine, created.id)["last_error_message"] == CAPACITY_MESSAGE
    assert len(store.events) == 2

    # Updating an existing event at capacity succeeds without exceeding cap.
    feed.result = FeedSnapshot(
        objects=(_object("one", version="20261002T080000Z"), _object("two")),
        etag='"e2"',
        last_modified=None,
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert len(store.events) == 2
    assert source_state(db_engine, created.id)["cursor"] is not None


def test_feed_meta_rename_conflict_soft_fails_and_keeps_cursor(
    db_engine: Engine,
) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    feed.result = FeedSnapshot(
        objects=(_object("one"),),
        etag='"e1"',
        last_modified=None,
        cal_name="Claimed",
        cal_timezone="Europe/Berlin",
    )

    def steal_name_after_proppatch(path: str, display_name: str, color: str) -> None:
        store.calls.append(("proppatch", path, display_name, color))
        if display_name == "Claimed":
            # Race: another source claims the name after plan_feed_meta ran.
            sources.create_ics(
                name="Claimed", ics_url="https://example.com/claimed.ics"
            )

    store.update_properties = steal_name_after_proppatch  # type: ignore[method-assign]
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    state = source_state(db_engine, created.id)
    assert state["status"] == "ok"
    assert state["cursor"] is not None
    detail = sources.get_source(created.id)
    assert detail is not None
    assert detail.name == "Feed"
    assert detail.timezone == "Europe/Berlin"
    assert len(store.events) == 1
    # Colliding PROPPATCH must be rolled back to the pre-sync displayname.
    assert ("proppatch", created.collection_path, "Claimed", "#f9ab00") in store.calls
    assert ("proppatch", created.collection_path, "Feed", "#f9ab00") in store.calls


def test_feed_meta_re_reads_owner_rename_during_sync(db_engine: Engine) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    feed.hold = threading.Event()
    feed.result = FeedSnapshot(
        objects=(_object("one"),),
        etag='"e1"',
        last_modified=None,
        cal_name="Owner Name",
        cal_timezone=None,
    )
    sync.start_sync(created.id)
    assert feed.fetch_started.wait(2)
    # Simulate an out-of-band rename while the feed fetch is in flight. SourceService
    # mutations are locked during sync; re-read must still see the latest row.
    with SqliteUnitOfWork(db_engine).begin() as tx:
        row = tx.sources.get(created.id)
        assert row is not None
        tx.sources.save(replace(row, name="Owner Name"))
    feed.hold.set()
    assert coordinator.wait_for(created.id) == "ok"
    detail = sources.get_source(created.id)
    assert detail is not None
    assert detail.name == "Owner Name"
    # Re-read saw the owner rename already matching cal_name → no PROPPATCH.
    assert not any(call[0] == "proppatch" for call in store.calls)


def test_messy_uid_metadata_update_and_url_change_clears_cursor(
    db_engine: Engine,
) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(
        name="Feed", ics_url="https://example.com/feed.ics", poll_seconds=60
    )
    messy = "Ical2026-10-14T10:00:00ICT3.1 Onderzoeksplanning@rooster.avans.one"
    feed.result = FeedSnapshot(
        objects=(_object(messy),),
        etag='"e1"',
        last_modified=None,
        cal_name="Avans Rooster",
        cal_timezone="Europe/Berlin",
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"

    detail = sources.get_source(created.id)
    assert detail is not None
    assert detail.name == "Avans Rooster"
    assert detail.timezone == "Europe/Berlin"
    assert (
        "proppatch",
        created.collection_path,
        "Avans Rooster",
        "#f9ab00",
    ) in store.calls
    rows = source_mappings(db_engine, created.id)
    assert rows[0]["external_id"] == messy
    assert " " not in rows[0]["ical_uid"]
    assert ":" not in rows[0]["ical_uid"]

    # Updating URL resets cursor so next fetch does not send stale ETag.
    sources.update_ics(created.id, ics_url="https://example.com/other.ics")
    assert source_state(db_engine, created.id)["cursor"] is None
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id) == "ok"
    assert feed.calls[-1]["url"] == "https://example.com/other.ics"
    assert feed.calls[-1]["cursor"] is None


def test_parallel_write_and_shutdown_respect_stop(db_engine: Engine) -> None:
    sync, sources, store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(name="Feed", ics_url="https://example.com/feed.ics")
    objects = tuple(_object(f"e{number}") for number in range(40))
    feed.result = FeedSnapshot(objects=objects, etag='"e1"', last_modified=None)
    gate = threading.Event()
    store.block_put = gate
    box: dict = {}

    def run() -> None:
        try:
            box["result"] = sync.import_source(created.id)
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert store.put_started.wait(2)
        coordinator.stop_all(timeout=0.05)
        gate.set()
        thread.join(5)
    finally:
        gate.set()
    assert isinstance(box.get("error"), SyncStoppedError)

    # Blocked background sync during shutdown is marked PROCESS_STOPPED.
    coordinator.arm()
    store.block_put = None
    feed.hold = threading.Event()
    try:
        sync.start_sync(created.id)
        assert feed.fetch_started.wait(2)
        coordinator.stop_all(timeout=0.05)
        stopped = source_state(db_engine, created.id)
        assert stopped["status"] == "error"
        assert stopped["last_error_message"] == PROCESS_STOPPED
        feed.hold.set()
        assert coordinator.wait_for(created.id) == "error"
    finally:
        feed.hold.set()


def test_start_sync_rejects_private_disabled_busy_and_tick_runs_due(
    db_engine: Engine,
) -> None:
    sync, sources, _store, feed, coordinator = _service(db_engine)
    private = sources.create_private(name="Home")
    with pytest.raises(ValidationError) as private_exc:
        sync.start_sync(private.id)
    assert private_exc.value.code == "sync_not_supported"

    ics = sources.create_ics(
        name="Feed",
        ics_url="https://example.com/feed.ics",
        poll_seconds=60,
        enabled=False,
    )
    with pytest.raises(ValidationError) as disabled_exc:
        sync.start_sync(ics.id)
    assert disabled_exc.value.code == "sync_disabled"

    sources.set_enabled(ics.id, enabled=True)
    feed.result = FeedSnapshot(
        objects=(_object("one"),), etag='"e1"', last_modified=None
    )
    feed.hold = threading.Event()
    try:
        sync.start_sync(ics.id)
        assert feed.fetch_started.wait(2)
        with pytest.raises(SyncBusyError):
            sync.start_sync(ics.id)
    finally:
        feed.hold.set()
    assert coordinator.wait_for(ics.id, timeout=2) == "ok"

    feed.hold = None
    started = sync.tick(datetime(2026, 1, 1, 0, 2, tzinfo=UTC))
    assert ics.id in started
    assert coordinator.wait_for(ics.id, timeout=2) == "ok"
    assert sync.due_source_ids(datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)) == []
    assert sync.due_source_ids(datetime(2026, 1, 1, 0, 1, 0, tzinfo=UTC)) == [ics.id]
    assert sync.due_source_ids(
        datetime(2026, 1, 1, 0, 0, tzinfo=UTC) + timedelta(minutes=2)
    ) == [ics.id]


def test_reset_stuck_running_allows_due_and_manual_sync(db_engine: Engine) -> None:
    sync, sources, _store, feed, coordinator = _service(db_engine)
    created = sources.create_ics(
        name="Feed",
        ics_url="https://example.com/feed.ics",
        poll_seconds=60,
    )
    uow = SqliteUnitOfWork(db_engine)
    with uow.begin() as tx:
        state = tx.sync_states.get(created.id)
        assert state is not None
        tx.sync_states.save(replace(state, status=SyncStatus.RUNNING))

    assert sync.due_source_ids(datetime(2026, 1, 1, 0, 2, tzinfo=UTC)) == []
    assert sync.reset_stuck_running() == 1
    stuck = source_state(db_engine, created.id)
    assert stuck["status"] == "error"
    assert stuck["last_error_message"] == PROCESS_STOPPED
    assert sync.reset_stuck_running() == 0
    assert created.id in sync.due_source_ids(datetime(2026, 1, 1, 0, 2, tzinfo=UTC))

    feed.result = FeedSnapshot(
        objects=(_object("one"),), etag='"e1"', last_modified=None
    )
    sync.start_sync(created.id)
    assert coordinator.wait_for(created.id, timeout=2) == "ok"


def test_start_sync_prepare_sees_disabled_under_lock(db_engine: Engine) -> None:
    sync, sources, _store, feed, _coordinator = _service(db_engine)
    created = sources.create_ics(
        name="Feed",
        ics_url="https://example.com/feed.ics",
        poll_seconds=60,
    )
    sources.set_enabled(created.id, enabled=False)
    with pytest.raises(ValidationError) as raised:
        sync.start_sync(created.id)
    assert raised.value.code == "sync_disabled"
    assert feed.calls == []
