"""Layer-2 SourceService lifecycle tests (private and ICS sources)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from tests.fakes import FakeRadicale

from app.adapters.crypto import AesGcmCipher
from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema
from app.adapters.sync import InProcessSyncCoordinator
from app.application.sources import SourceService
from app.config import Settings
from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConflictError,
    NotFoundError,
    SecretKeyError,
    SyncBusyError,
    ValidationError,
)
from app.domain.types import EventMappingRecord, SyncStatus


@dataclass
class FakeClock:
    stamp: str = "2026-01-01T00:00:00Z"

    def now(self):
        from datetime import UTC, datetime

        return datetime(2026, 1, 1, tzinfo=UTC)

    def utc_stamp(self) -> str:
        return self.stamp


@dataclass
class FakeAudit:
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None:
        self.calls.append((actor, source_id, message))


def _settings(**overrides) -> Settings:
    values = {
        "sqlite_path": Path("hub.sqlite"),
        "host": "localhost:8443",
        "user": "owner",
        "radicale_url": "http://radicale:5232",
        "radicale_internal_user": "internal",
        "radicale_internal_password": "secret",
        "secret_key": "",
        "ics_timeout": 30.0,
        "litestream_status_path": "",
        "litestream_heartbeat_path": "",
        "kopia_status_path": "",
    }
    values.update(overrides)
    return Settings(**values)


def _service(
    engine: Engine, store: FakeRadicale | None = None
) -> tuple[SourceService, FakeRadicale, FakeAudit, InProcessSyncCoordinator]:
    initialize_schema(engine)
    fake = store or FakeRadicale()
    audit = FakeAudit()
    clock = FakeClock()
    uow = SqliteUnitOfWork(engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=clock, audit=audit)
    service = SourceService(
        uow=uow,
        calendar_store=fake,
        clock=clock,
        audit=audit,
        settings=_settings(),
        coordinator=coordinator,
    )
    return service, fake, audit, coordinator


def test_create_list_get_private_source(db_engine: Engine) -> None:
    service, fake, audit, _coord = _service(db_engine)
    created = service.create_private(name="Home", enabled=False)
    assert created.kind == "private"
    assert created.color == "#1a73e8"
    assert created.color_name == "blue"
    assert created.enabled == 0
    assert created.timezone == "Europe/Amsterdam"
    assert created.status == "na"
    assert created.collection_path == f"/owner/{created.id}/"
    assert created.collection_url.endswith(created.collection_path)
    assert fake.calls == [("create", created.collection_path, "Home", "#1a73e8")]
    assert audit.calls == [("owner", created.id, "created source")]

    listed = service.list_sources()
    assert len(listed) == 1
    assert listed[0].id == created.id
    found = service.get_source(created.id)
    assert found is not None
    assert found.name == "Home"


def test_rename_updates_radicale_and_rolls_back_on_conflict(db_engine: Engine) -> None:
    service, fake, _audit, _coord = _service(db_engine)
    first = service.create_private(name="Home")
    second = service.create_private(name="Other")
    renamed = service.update_private(first.id, name="Home renamed")
    assert renamed.name == "Home renamed"
    assert fake.calls[-1] == (
        "proppatch",
        first.collection_path,
        "Home renamed",
        "#1a73e8",
    )
    with pytest.raises(ConflictError):
        service.update_private(second.id, name="Home renamed")


def test_timezone_only_update_skips_radicale(db_engine: Engine) -> None:
    service, fake, _audit, _coord = _service(db_engine)
    created = service.create_private(name="Home")
    before = len(fake.calls)
    updated = service.update_private(created.id, timezone_name="Europe/Berlin")
    assert updated.timezone == "Europe/Berlin"
    assert len(fake.calls) == before


def test_set_enabled_and_confirm_delete_cascades(db_engine: Engine) -> None:
    service, fake, audit, _coord = _service(db_engine)
    created = service.create_private(name="Home", enabled=False)
    enabled = service.set_enabled(created.id, enabled=True)
    assert enabled.enabled == 1
    assert all(call[0] != "proppatch" for call in fake.calls)

    with pytest.raises(ValidationError) as raised:
        service.delete_source(created.id, confirm=False)
    assert raised.value.code == "confirm_required"

    with service._uow.begin() as tx:
        tx.secrets.set_ics_authorization(created.id, "cipher")
        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id="map-del",
                    source_id=created.id,
                    external_id="ext",
                    ical_uid="uid",
                    external_version="v1",
                    last_synced_at="2026-01-01T00:00:00Z",
                )
            ]
        )

    service.delete_source(created.id, confirm=True)
    assert ("delete", created.collection_path) in fake.calls
    assert ("owner", created.id, "deleted source") in audit.calls
    assert service.get_source(created.id) is None
    with db_engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM sources")).scalar() == 0
        assert (
            connection.execute(text("SELECT count(*) FROM sync_states")).scalar() == 0
        )
        assert (
            connection.execute(text("SELECT count(*) FROM source_secrets")).scalar()
            == 0
        )
        assert (
            connection.execute(text("SELECT count(*) FROM event_mappings")).scalar()
            == 0
        )


def test_capacity_and_duplicate_name(db_engine: Engine) -> None:
    service, fake, _audit, _coord = _service(db_engine)
    service.create_private(name="Home")
    with pytest.raises(ConflictError):
        service.create_private(name="Home")
    for number in range(19):
        service.create_private(name=f"Source {number}")
    with pytest.raises(CapacityError):
        service.create_private(name="Source 20")
    assert len([call for call in fake.calls if call[0] == "create"]) == 20


def test_radicale_create_failure_leaves_no_row(db_engine: Engine) -> None:
    service, fake, _audit, _coord = _service(db_engine)
    fake.fail_create = True
    with pytest.raises(CalendarStoreError) as raised:
        service.create_private(name="Away")
    assert raised.value.operation == "create"
    assert service.list_sources() == []


def test_missing_source_raises_not_found(db_engine: Engine) -> None:
    service, _fake, _audit, _coord = _service(db_engine)
    with pytest.raises(NotFoundError):
        service.update_private("missing", name="Nope")
    with pytest.raises(NotFoundError):
        service.delete_source("missing", confirm=True)


def test_caldav_info(db_engine: Engine) -> None:
    service, _fake, _audit, _coord = _service(db_engine)
    created = service.create_private(name="Home")
    info = service.build_caldav_info()
    assert info.host == "localhost:8443"
    assert info.username == "owner"
    assert info.collections[0].name == "Home"
    assert info.collections[0].url == created.collection_url
    assert info.collections[0].color_name == "blue"


def test_private_sync_status_is_na(db_engine: Engine) -> None:
    service, _fake, _audit, _coord = _service(db_engine)
    created = service.create_private(name="Home")
    with service._uow.begin() as tx:
        state = tx.sync_states.get(created.id)
    assert state is not None
    assert state.status is SyncStatus.NA


def test_ics_source_lifecycle_create_update_toggle_and_delete(
    db_engine: Engine,
) -> None:
    initialize_schema(db_engine)
    key = base64.urlsafe_b64encode(b"calendar-hub-local-dev-key-32b!!").decode()
    fake = FakeRadicale()
    audit = FakeAudit()
    clock = FakeClock()
    uow = SqliteUnitOfWork(db_engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=clock, audit=audit)
    service = SourceService(
        uow=uow,
        calendar_store=fake,
        clock=clock,
        audit=audit,
        settings=_settings(secret_key=key),
        coordinator=coordinator,
        cipher=AesGcmCipher(key),
    )
    created = service.create_ics(
        name="Feed One",
        ics_url="https://example.test/feed.ics",
        poll_seconds=600,
        ics_authorization_header="Bearer secret-token",
    )
    assert created.kind == "ics"
    assert created.ics_authorization_set is True
    assert created.poll_seconds == 600

    updated = service.update_ics(
        created.id,
        name="Feed Renamed",
        timezone_name="Europe/Amsterdam",
        ics_url="http://example.test/feed.ics",
        ics_allow_http=True,
        poll_seconds=900,
        clear_ics_authorization=True,
    )
    assert updated.name == "Feed Renamed"
    assert updated.ics_authorization_set is False
    assert updated.ics_allow_http == 1
    assert updated.poll_seconds == 900

    rotated = service.update_ics(
        created.id,
        ics_authorization_header="Bearer rotated-token",
    )
    assert rotated.ics_authorization_set is True

    toggled = service.set_enabled(created.id, enabled=False)
    assert toggled.enabled == 0

    with pytest.raises(NotFoundError):
        service.update_ics("missing-id", name="Nope")

    other = service.create_private(name="Private One")
    with pytest.raises(ValidationError):
        service.update_ics(other.id, name="Wrong Kind")
    with pytest.raises(ConflictError):
        service.update_ics(created.id, name="Private One")

    service.delete_source(created.id, confirm=True)
    assert service.get_source(created.id) is None

    # Create ICS rollback on store failure & secret key error when cipher absent.
    fake.fail_create = True
    with pytest.raises(CalendarStoreError):
        service.create_ics(
            name="FailFeed",
            ics_url="https://example.test/fail.ics",
            poll_seconds=600,
        )
    no_cipher = SourceService(
        uow=SqliteUnitOfWork(db_engine),
        calendar_store=FakeRadicale(),
        clock=FakeClock(),
        audit=FakeAudit(),
        settings=_settings(secret_key=""),
        coordinator=InProcessSyncCoordinator(
            uow=SqliteUnitOfWork(db_engine), clock=FakeClock()
        ),
    )
    with pytest.raises(SecretKeyError):
        no_cipher.create_ics(
            name="NeedsKey",
            ics_url="https://example.test/auth.ics",
            poll_seconds=600,
            ics_authorization_header="Bearer x",
        )


def test_delete_and_update_reject_when_sync_slot_held(db_engine: Engine) -> None:
    service, _fake, _audit, coordinator = _service(db_engine)
    private = service.create_private(name="Home")
    ics = service.create_ics(
        name="Feed",
        ics_url="https://example.test/feed.ics",
        poll_seconds=600,
    )
    with coordinator.acquire(private.id):
        with pytest.raises(SyncBusyError):
            service.delete_source(private.id, confirm=True)
        with pytest.raises(SyncBusyError):
            service.update_private(private.id, name="Renamed")
        with pytest.raises(SyncBusyError):
            service.set_enabled(private.id, enabled=False)
    with coordinator.acquire(ics.id):
        with pytest.raises(SyncBusyError):
            service.update_ics(ics.id, name="Feed Renamed")
        with pytest.raises(SyncBusyError):
            service.delete_source(ics.id, confirm=True)
    service.delete_source(private.id, confirm=True)
    service.delete_source(ics.id, confirm=True)
