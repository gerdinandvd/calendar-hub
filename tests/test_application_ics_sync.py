"""Layer-1 ICS sync domain rules and Layer-2 IcsSyncService behaviour."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from tests.fakes import FakeRadicale

from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.adapters.sync import InProcessSyncCoordinator
from app.application.ics_sync import IcsSyncService
from app.application.sources import SourceService
from app.config import Settings
from app.domain.errors import (
    CapacityError,
    FeedFetchError,
    SyncStoppedError,
    ValidationError,
)
from app.domain.ics_sync import (
    deterministic_ical_uid,
    dump_cursor,
    event_path,
    load_cursor,
    plan_feed_meta,
    plan_snapshot,
    select_due_source_ids,
)
from app.domain.types import (
    CalendarEvent,
    CalendarObject,
    EventMappingRecord,
    FeedCursor,
    FeedSnapshot,
    NotModified,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)


@dataclass
class FakeClock:
    stamp: str = "2026-01-01T00:00:00Z"

    def now(self):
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
        self.calls: list[dict] = []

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
        if isinstance(self.result, Exception):
            raise self.result
        assert self.result is not None
        return self.result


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


def test_deterministic_ical_uid_is_stable_and_safe() -> None:
    first = deterministic_ical_uid("src", "messy uid:with spaces")
    second = deterministic_ical_uid("src", "messy uid:with spaces")
    assert first == second
    assert " " not in first
    assert ":" not in first
    assert deterministic_ical_uid("src", "other") != first


def test_load_and_dump_cursor() -> None:
    assert load_cursor(None) is None
    assert load_cursor("{") is None
    assert dump_cursor(None, None) is None
    raw = dump_cursor('"e1"', "Wed, 01 Jan 2026")
    assert raw is not None
    cursor = load_cursor(raw)
    assert cursor is not None
    assert cursor.etag == '"e1"'
    assert cursor.last_modified == "Wed, 01 Jan 2026"


def test_plan_snapshot_upsert_verify_delete_and_capacity() -> None:
    source_id = "src-1"
    existing = [
        _mapping(source_id, "keep", version="v1"),
        _mapping(source_id, "gone", version="v1"),
        _mapping(source_id, "soft", version="v1", deleted_at="2026-01-01T00:00:00Z"),
    ]
    objects = (
        _object("keep", "v1"),
        _object("new", "v1"),
        _object("soft", "v2"),
    )
    plan = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        objects,
        existing,
        live_count=1,
        max_events=3,
    )
    assert plan.capacity_exceeded is False
    by_uid = {item.obj.uid: item for item in plan.to_upsert}
    assert by_uid["keep"].verify_unchanged is True
    assert by_uid["keep"].is_new is False
    assert by_uid["new"].is_new is True
    assert by_uid["soft"].is_new is True
    assert by_uid["soft"].ical_uid == existing[2].ical_uid
    assert [item.external_id for item in plan.to_delete] == ["gone"]

    blocked = plan_snapshot(
        source_id,
        "/owner/ics-src-1/",
        (_object("keep", "v1"), _object("new-a", "v1"), _object("new-b", "v1")),
        [_mapping(source_id, "keep")],
        live_count=2,
        max_events=3,
    )
    assert blocked.capacity_exceeded is True
    assert [item.obj.uid for item in blocked.to_upsert] == ["keep", "new-a"]
    assert blocked.to_delete == ()


def test_plan_feed_meta_rules() -> None:
    empty = plan_feed_meta("Feed", "UTC", set(), cal_name=None, cal_timezone=None)
    assert empty.rename is None
    assert empty.timezone is None
    plan = plan_feed_meta(
        "Feed",
        "Europe/Amsterdam",
        {"Taken"},
        cal_name="Avans Rooster",
        cal_timezone="Europe/Berlin",
    )
    assert plan.rename == "Avans Rooster"
    assert plan.timezone == "Europe/Berlin"
    assert (
        plan_feed_meta(
            "Feed",
            "UTC",
            {"Taken"},
            cal_name="Taken",
            cal_timezone="Not/AZone",
        ).rename
        is None
    )
    long_name = "x" * 201
    assert (
        plan_feed_meta(
            "Feed", "UTC", set(), cal_name=long_name, cal_timezone=None
        ).rename
        is None
    )


def test_select_due_source_ids() -> None:
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    sources = [
        SourceRecord(
            id="ics-1",
            kind=SourceKind.ICS,
            name="Feed",
            color="#f9ab00",
            collection_path="/owner/ics-ics-1/",
            enabled=True,
            timezone="UTC",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            poll_seconds=3600,
            ics_url="https://example.com/feed.ics",
        ),
        SourceRecord(
            id="private-1",
            kind=SourceKind.PRIVATE,
            name="Home",
            color="#1a73e8",
            collection_path="/owner/private-1/",
            enabled=True,
            timezone="UTC",
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        ),
    ]
    states = {
        "ics-1": SyncStateRecord(
            source_id="ics-1",
            status=SyncStatus.OK,
            last_success_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        "private-1": SyncStateRecord(source_id="private-1", status=SyncStatus.NA),
    }
    assert select_due_source_ids(sources, states, now + timedelta(seconds=3599)) == []
    assert select_due_source_ids(sources, states, now + timedelta(seconds=3600)) == [
        "ics-1"
    ]


def _service(
    engine: Engine,
    store: FakeRadicale | None = None,
    fetcher: FakeFeedFetcher | None = None,
) -> tuple[IcsSyncService, SourceService, FakeRadicale, FakeFeedFetcher]:
    initialize_schema(engine)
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
    return sync, sources, fake_store, fake_feed


def test_import_idempotent_after_put_before_remember_crash(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        sync, sources, store, feed = _service(engine)
        created = sources.create_ics(
            name="Feed",
            ics_url="https://example.com/feed.ics",
            ics_allow_http=False,
        )
        obj = _object("one")
        feed.result = FeedSnapshot(
            objects=(obj,),
            etag='"e1"',
            last_modified=None,
        )
        # Simulate crash after PUT: write event with deterministic uid, no mapping.
        ical_uid = deterministic_ical_uid(created.id, "one")
        path = event_path(created.collection_path, ical_uid)
        body = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            f"UID:{ical_uid}\r\nDTSTAMP:20261001T080000Z\r\n"
            "DTSTART;TZID=Europe/Amsterdam:20261007T090015\r\n"
            "DTEND;TZID=Europe/Amsterdam:20261007T100015\r\n"
            "SUMMARY:one\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ).encode()
        store.events[path] = body
        result = sync.import_source(created.id)
        assert result.save_cursor is True
        assert (
            len([p for p in store.events if p.startswith(created.collection_path)]) == 1
        )
        with SqliteUnitOfWork(engine).begin() as tx:
            rows = tx.mappings.list_for_source(created.id)
        assert len(rows) == 1
        assert rows[0].ical_uid == ical_uid
    finally:
        engine.dispose()


def test_fail_safe_fetch_error_leaves_collection(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        sync, sources, store, feed = _service(engine)
        created = sources.create_ics(
            name="Feed",
            ics_url="https://example.com/feed.ics",
        )
        feed.result = FeedSnapshot(
            objects=(_object("one"),),
            etag='"e1"',
            last_modified=None,
        )
        sync.import_source(created.id)
        before = dict(store.events)
        feed.result = FeedFetchError("feed_read")
        with pytest.raises(FeedFetchError):
            sync.import_source(created.id)
        assert store.events == before
    finally:
        engine.dispose()


def test_capacity_cutoff_keeps_partial_writes(tmp_path: Path, monkeypatch) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        monkeypatch.setattr("app.domain.ics_sync.MAX_EVENTS", 2)
        sync, sources, store, feed = _service(engine)
        created = sources.create_ics(
            name="Feed",
            ics_url="https://example.com/feed.ics",
        )
        feed.result = FeedSnapshot(
            objects=(_object("one"), _object("two"), _object("three")),
            etag='"e1"',
            last_modified=None,
        )
        with pytest.raises(CapacityError) as raised:
            sync.import_source(created.id)
        assert raised.value.code == "max_events"
        assert raised.value.stats is not None
        assert raised.value.stats.upserted == 2
        assert len(store.events) == 2
        with SqliteUnitOfWork(engine).begin() as tx:
            assert len(tx.mappings.list_live(created.id)) == 2
    finally:
        engine.dispose()


def test_parallel_write_respects_stop(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        sync, sources, store, feed = _service(engine)
        created = sources.create_ics(
            name="Feed",
            ics_url="https://example.com/feed.ics",
        )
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
        assert store.put_started.wait(2)
        sync._coordinator.stop_all(timeout=0.05)
        gate.set()
        thread.join(5)
        assert "error" in box
        assert isinstance(box["error"], SyncStoppedError)
        with SqliteUnitOfWork(engine).begin() as tx:
            assert tx.sources.get(created.id) is not None
    finally:
        if store.block_put is not None:
            store.block_put.set()
        engine.dispose()


def test_start_sync_rejects_private_and_tick_starts_due(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        sync, sources, _store, feed = _service(engine)
        private = sources.create_private(name="Home")
        with pytest.raises(ValidationError) as raised:
            sync.start_sync(private.id)
        assert raised.value.code == "sync_not_supported"
        with SqliteUnitOfWork(engine).begin() as tx:
            assert tx.mappings.list_for_source(private.id) == []

        ics = sources.create_ics(
            name="Feed",
            ics_url="https://example.com/feed.ics",
            poll_seconds=60,
        )
        feed.result = FeedSnapshot(
            objects=(_object("one"),),
            etag='"e1"',
            last_modified=None,
        )
        started = sync.tick(datetime(2026, 1, 1, 0, 2, tzinfo=UTC))
        assert ics.id in started
        assert sync._coordinator.wait_for(ics.id, timeout=2) == "ok"
    finally:
        engine.dispose()


def test_event_path_quotes_uid() -> None:
    assert event_path("/owner/ics-1/", "abc-123") == "/owner/ics-1/abc-123.ics"
