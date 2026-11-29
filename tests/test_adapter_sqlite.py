"""Layer-2 tests for the SQLite adapter: schema, FK cascade, repositories."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.domain.types import (
    AgentTokenRecord,
    EventMappingRecord,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)


def _source(source_id: str = "src-1") -> SourceRecord:
    return SourceRecord(
        id=source_id,
        kind=SourceKind.ICS,
        name=f"Calendar {source_id}",
        color="#1a73e8",
        collection_path=f"/owner/ics-{source_id}/",
        enabled=True,
        timezone="UTC",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        poll_seconds=300,
        ics_url="https://example.com/feed.ics",
        ics_allow_http=False,
    )


def test_engine_enables_foreign_keys(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        engine.dispose()


def test_fresh_schema_has_no_webhook_or_google_columns(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        initialize_schema(engine)
        inspector = inspect(engine)
        source_cols = {col["name"] for col in inspector.get_columns("sources")}
        secret_cols = {col["name"] for col in inspector.get_columns("source_secrets")}
        assert "google_calendar_id" not in source_cols
        assert "webhook_secret" not in secret_cols
        assert "oauth_refresh_token" not in secret_cols
        assert "ics_authorization_header" in secret_cols
        fks = inspector.get_foreign_keys("event_mappings")
        assert any(
            fk["referred_table"] == "sources"
            and fk.get("options", {}).get("ondelete") in {None, "CASCADE"}
            or "CASCADE" in str(fk).upper()
            for fk in fks
        )
    finally:
        engine.dispose()


def test_source_delete_cascades_children(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        initialize_schema(engine)
        uow = SqliteUnitOfWork(engine)
        with uow.begin() as tx:
            tx.sources.add(_source("src-1"))
            tx.sync_states.add(
                SyncStateRecord(source_id="src-1", status=SyncStatus.IDLE)
            )
            tx.secrets.set_ics_authorization("src-1", "cipher-text")
            tx.mappings.remember(
                "src-1", "ext-1", "uid-1", "v1", "2026-01-01T00:00:00Z"
            )
        with uow.begin() as tx:
            tx.sources.delete("src-1")
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT count(*) FROM sources")).scalar() == 0
            )
            assert (
                connection.execute(text("SELECT count(*) FROM sync_states")).scalar()
                == 0
            )
            assert (
                connection.execute(text("SELECT count(*) FROM source_secrets")).scalar()
                == 0
            )
            assert (
                connection.execute(text("SELECT count(*) FROM event_mappings")).scalar()
                == 0
            )
    finally:
        engine.dispose()


def test_repositories_round_trip_records(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        initialize_schema(engine)
        uow = SqliteUnitOfWork(engine)
        with uow.begin() as tx:
            tx.sources.add(_source("src-2"))
            tx.sync_states.add(
                SyncStateRecord(source_id="src-2", status=SyncStatus.OK, events_seen=2)
            )
            tx.tokens.add(
                AgentTokenRecord(
                    id="tok-1",
                    name="Agent",
                    token_hash="hash",
                    token_prefix="ch_abc",
                    scopes=frozenset({"calendars:read"}),
                    created_at="2026-01-01T00:00:00Z",
                )
            )
            tx.mappings.remember_batch(
                [
                    EventMappingRecord(
                        id="map-1",
                        source_id="src-2",
                        external_id="ext-2",
                        ical_uid="uid-2",
                        external_version="v2",
                        last_synced_at="2026-01-01T00:00:00Z",
                    )
                ]
            )
        with uow.begin() as tx:
            source = tx.sources.get("src-2")
            assert source is not None
            assert source.kind is SourceKind.ICS
            assert tx.sync_states.get("src-2") is not None
            assert tx.tokens.get_by_hash("hash") is not None
            assert tx.mappings.get_by_external("src-2", "ext-2") is not None
            assert len(tx.mappings.list_live("src-2")) == 1
            assert len(tx.mappings.list_for_source("src-2")) == 1
            tx.mappings.remember_delete("map-1", "2026-01-02T00:00:00Z")
            assert tx.mappings.list_live("src-2") == []
            assert len(tx.mappings.list_for_source("src-2")) == 1
            tx.mappings.remember_delete_batch(["map-1"], "2026-01-03T00:00:00Z")
            deleted = tx.mappings.list_for_source("src-2")[0]
            assert deleted.deleted_at == "2026-01-03T00:00:00Z"
            assert deleted.last_synced_at == "2026-01-03T00:00:00Z"
    finally:
        engine.dispose()
