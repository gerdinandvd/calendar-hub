"""Layer-2 tests for the SQLite adapter: schema, FK cascade, repositories."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.domain.errors import ConflictError
from app.domain.types import (
    AgentTokenRecord,
    EventMappingRecord,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)


def _source(source_id: str = "src-1", name: str | None = None) -> SourceRecord:
    return SourceRecord(
        id=source_id,
        kind=SourceKind.ICS,
        name=name or f"Calendar {source_id}",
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


def test_engine_enables_foreign_keys_and_fresh_schema(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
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
            and (
                fk.get("options", {}).get("ondelete") == "CASCADE"
                or "CASCADE" in str(fk).upper()
            )
            for fk in fks
        )
    finally:
        engine.dispose()


def test_source_delete_cascades_children(db_engine) -> None:
    uow = SqliteUnitOfWork(db_engine)
    with uow.begin() as tx:
        tx.sources.add(_source("src-1"))
        tx.sync_states.add(SyncStateRecord(source_id="src-1", status=SyncStatus.IDLE))
        tx.secrets.set_ics_authorization("src-1", "cipher-text")
        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id="map-1",
                    source_id="src-1",
                    external_id="ext-1",
                    ical_uid="uid-1",
                    external_version="v1",
                    last_synced_at="2026-01-01T00:00:00Z",
                )
            ]
        )
    with uow.begin() as tx:
        tx.sources.delete("src-1")
    with db_engine.connect() as connection:
        for table in ("sources", "sync_states", "source_secrets", "event_mappings"):
            assert (
                connection.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0
            )


def test_source_secret_and_uow_conflict_repositories(db_engine) -> None:
    uow = SqliteUnitOfWork(db_engine)
    with uow.begin() as tx:
        tx.sources.add(_source("src-1", name="Unique"))
        tx.secrets.set_ics_authorization("src-1", "cipher-1")
        tx.secrets.set_ics_authorization("src-1", "cipher-2")

    with uow.begin() as tx:
        assert tx.sources.count() == 1
        found = tx.sources.get_by_name("Unique")
        assert found is not None and found.id == "src-1"
        assert tx.secrets.get_ics_authorization("src-1") == "cipher-2"
        tx.sources.save(replace(found, name="Renamed"))
        tx.secrets.set_ics_authorization("src-1", None)

    with uow.begin() as tx:
        assert tx.sources.get_by_name("Renamed") is not None
        assert tx.secrets.get_ics_authorization("src-1") is None

    with pytest.raises(ConflictError):
        with uow.begin() as tx:
            tx.sources.add(_source("src-2", name="Renamed"))


def test_mapping_remember_and_batch_are_idempotent(db_engine) -> None:
    uow = SqliteUnitOfWork(db_engine)
    with uow.begin() as tx:
        tx.sources.add(_source("src-2"))
        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id="map-1",
                    source_id="src-2",
                    external_id="ext-1",
                    ical_uid="uid-1",
                    external_version="v1",
                    last_synced_at="2026-01-01T00:00:00Z",
                )
            ]
        )
        tx.mappings.remember_delete_batch(["map-1"], "2026-01-02T00:00:00Z")
        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id="map-1",
                    source_id="src-2",
                    external_id="ext-1",
                    ical_uid="uid-1",
                    external_version="v2",
                    last_synced_at="2026-01-03T00:00:00Z",
                )
            ]
        )

    with uow.begin() as tx:
        rows = tx.mappings.list_for_source("src-2")
        assert len(rows) == 1
        assert rows[0].external_version == "v2"
        assert rows[0].deleted_at is None

        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id="map-1",
                    source_id="src-2",
                    external_id="ext-1",
                    ical_uid="uid-1",
                    external_version="v3",
                    last_synced_at="2026-01-04T00:00:00Z",
                ),
                EventMappingRecord(
                    id="map-2",
                    source_id="src-2",
                    external_id="ext-2",
                    ical_uid="uid-2",
                    external_version="v1",
                    last_synced_at="2026-01-04T00:00:00Z",
                ),
            ]
        )

    with uow.begin() as tx:
        live = [
            row
            for row in tx.mappings.list_for_source("src-2")
            if row.deleted_at is None
        ]
        assert len(live) == 2
        row1 = next(row for row in live if row.external_id == "ext-1")
        assert row1.external_version == "v3"
        tx.mappings.remember_delete_batch(["map-2"], "2026-01-05T00:00:00Z")
        rows = tx.mappings.list_for_source("src-2")
        assert len([row for row in rows if row.deleted_at is None]) == 1
        deleted = next(row for row in rows if row.external_id == "ext-2")
        assert deleted.deleted_at == "2026-01-05T00:00:00Z"


def test_remember_batch_scopes_select_and_duplicate_keys_are_idempotent(
    db_engine,
) -> None:
    from sqlalchemy import event

    uow = SqliteUnitOfWork(db_engine)
    with uow.begin() as tx:
        tx.sources.add(_source("src-batch"))
        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id=f"seed-map-{index}",
                    source_id="src-batch",
                    external_id=f"seed-{index}",
                    ical_uid=f"uid-{index}",
                    external_version="v1",
                    last_synced_at="2026-01-01T00:00:00Z",
                )
                for index in range(200)
            ]
        )

    selects: list[str] = []

    def _capture(
        _conn,
        _cursor,
        statement: str,
        _parameters,
        _context,
        _executemany,
    ) -> None:
        if (
            "event_mappings" in statement.lower()
            and statement.lstrip().upper().startswith("SELECT")
        ):
            selects.append(statement)

    event.listen(db_engine, "before_cursor_execute", _capture)
    try:
        with uow.begin() as tx:
            tx.mappings.remember_batch(
                [
                    EventMappingRecord(
                        id="dup-a",
                        source_id="src-batch",
                        external_id="dup",
                        ical_uid="uid-dup",
                        external_version="v1",
                        last_synced_at="2026-01-06T00:00:00Z",
                    ),
                    EventMappingRecord(
                        id="dup-b",
                        source_id="src-batch",
                        external_id="dup",
                        ical_uid="uid-dup",
                        external_version="v2",
                        last_synced_at="2026-01-06T00:00:00Z",
                    ),
                    EventMappingRecord(
                        id="new-1",
                        source_id="src-batch",
                        external_id="fresh",
                        ical_uid="uid-fresh",
                        external_version="v1",
                        last_synced_at="2026-01-06T00:00:00Z",
                    ),
                ]
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _capture)

    assert selects, "expected a scoped SELECT for remember_batch"
    assert len(selects) == 1
    assert " IN (" in selects[0].upper() or " IN(" in selects[0].upper()
    # Must not full-scan every mapping for the source.
    assert "seed-0" not in selects[0]

    with uow.begin() as tx:
        rows = {
            row.external_id: row for row in tx.mappings.list_for_source("src-batch")
        }
        assert rows["dup"].external_version == "v2"
        assert "fresh" in rows
        assert len(rows) == 202


def test_token_repository_stores_hash_lists_and_revokes(db_engine) -> None:
    uow = SqliteUnitOfWork(db_engine)
    tok = AgentTokenRecord(
        id="tok-1",
        name="Agent",
        token_hash="sha256-hash-only",
        token_prefix="ch_abc",
        scopes=frozenset({"calendars:read", "calendars:write"}),
        created_at="2026-01-01T00:00:00Z",
    )
    with uow.begin() as tx:
        tx.tokens.add(tok)

    with uow.begin() as tx:
        by_hash = tx.tokens.get_by_hash("sha256-hash-only")
        assert by_hash is not None
        assert by_hash.id == "tok-1"
        assert by_hash.scopes == frozenset({"calendars:read", "calendars:write"})
        assert [row.id for row in tx.tokens.list_all()] == ["tok-1"]
        tx.tokens.save(replace(by_hash, revoked_at="2026-01-02T00:00:00Z"))

    with uow.begin() as tx:
        revoked = tx.tokens.get("tok-1")
        assert revoked is not None
        assert revoked.revoked_at == "2026-01-02T00:00:00Z"


def test_integrity_errors_map_to_distinct_codes(db_engine) -> None:
    from app.adapters.sqlite.models import EventMappingRow

    uow = SqliteUnitOfWork(db_engine)
    with uow.begin() as tx:
        tx.sources.add(_source("src-1", name="Unique"))
        tx.tokens.add(
            AgentTokenRecord(
                id="tok-1",
                name="Agent",
                token_hash="same-hash",
                token_prefix="ch_abc",
                scopes=frozenset({"calendars:read"}),
                created_at="2026-01-01T00:00:00Z",
            )
        )

    with pytest.raises(ConflictError) as name_exc:
        with uow.begin() as tx:
            tx.sources.add(_source("src-2", name="Unique"))
    assert name_exc.value.code == "name_in_use"
    assert name_exc.value.field == "name"

    with pytest.raises(ConflictError) as path_exc:
        with uow.begin() as tx:
            tx.sources.add(
                replace(
                    _source("src-3", name="Other"),
                    collection_path="/owner/ics-src-1/",
                )
            )
    assert path_exc.value.code == "collection_path_in_use"

    with pytest.raises(ConflictError) as token_exc:
        with uow.begin() as tx:
            tx.tokens.add(
                AgentTokenRecord(
                    id="tok-2",
                    name="Other",
                    token_hash="same-hash",
                    token_prefix="ch_def",
                    scopes=frozenset({"calendars:read"}),
                    created_at="2026-01-01T00:00:00Z",
                )
            )
    assert token_exc.value.code == "token_hash_in_use"

    with pytest.raises(ConflictError) as fk_exc:
        with uow.begin() as tx:
            tx.sync_states.add(
                SyncStateRecord(source_id="missing-src", status=SyncStatus.IDLE)
            )
    assert fk_exc.value.code == "foreign_key"
    assert "already in use" not in str(fk_exc.value).lower()

    with uow.begin() as tx:
        tx.mappings.remember_batch(
            [
                EventMappingRecord(
                    id="map-1",
                    source_id="src-1",
                    external_id="ext-1",
                    ical_uid="uid-1",
                    external_version="v1",
                    last_synced_at="2026-01-01T00:00:00Z",
                )
            ]
        )

    with pytest.raises(ConflictError) as mapping_exc:
        with uow.begin() as tx:
            session = tx.mappings._session  # noqa: SLF001 — force unique violation
            session.add(
                EventMappingRow(
                    id="map-dup",
                    source_id="src-1",
                    external_id="ext-1",
                    ical_uid="uid-other",
                    external_version="v2",
                    last_synced_at="2026-01-02T00:00:00Z",
                    deleted_at=None,
                )
            )
    assert mapping_exc.value.code == "mapping_external_id_in_use"
