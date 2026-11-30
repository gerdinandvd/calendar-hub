"""SQLite repository and UnitOfWork implementations."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.sqlite.models import (
    AgentTokenRow,
    EventMappingRow,
    SourceRow,
    SourceSecretRow,
    SyncStateRow,
)
from app.domain.errors import ConflictError
from app.domain.types import (
    AgentTokenRecord,
    EventMappingRecord,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)

_KNOWN_KINDS = frozenset(item.value for item in SourceKind)


def map_integrity_error(exc: IntegrityError) -> ConflictError:
    """Map SQLite IntegrityError to a ConflictError with a distinct code."""

    detail = " ".join(str(part) for part in getattr(exc, "args", ()) if part)
    orig = getattr(exc, "orig", None)
    if orig is not None:
        detail = f"{detail} {orig}".strip()
    lowered = detail.lower()
    if "foreign key" in lowered:
        return ConflictError(
            "Related record is missing.",
            code="foreign_key",
        )
    if "sources.name" in lowered:
        return ConflictError(
            "That name is already in use.",
            field="name",
            code="name_in_use",
        )
    if "collection_path" in lowered:
        return ConflictError(
            "That collection path is already in use.",
            code="collection_path_in_use",
        )
    if "token_hash" in lowered:
        return ConflictError(
            "That token already exists.",
            code="token_hash_in_use",
        )
    if (
        "uq_mapping_source_external" in lowered
        or "external_id" in lowered
        or "event_mappings" in lowered
    ):
        return ConflictError(
            "That external id is already mapped.",
            code="mapping_external_id_in_use",
        )
    return ConflictError(
        "The change conflicts with current data.",
        code="constraint_violation",
    )


def _source_record(row: SourceRow) -> SourceRecord | None:
    if row.kind not in _KNOWN_KINDS:
        return None
    return SourceRecord(
        id=row.id,
        kind=SourceKind(row.kind),
        name=row.name,
        color=row.color,
        collection_path=row.collection_path,
        enabled=row.enabled == 1,
        timezone=row.timezone,
        created_at=row.created_at,
        updated_at=row.updated_at,
        poll_seconds=row.poll_seconds,
        ics_url=row.ics_url,
        ics_allow_http=row.ics_allow_http == 1,
    )


def _mapping_record(row: EventMappingRow) -> EventMappingRecord:
    return EventMappingRecord(
        id=row.id,
        source_id=row.source_id,
        external_id=row.external_id,
        ical_uid=row.ical_uid,
        external_version=row.external_version,
        last_synced_at=row.last_synced_at,
        deleted_at=row.deleted_at,
    )


def _sync_record(row: SyncStateRow) -> SyncStateRecord:
    return SyncStateRecord(
        source_id=row.source_id,
        status=SyncStatus(row.status),
        cursor=row.cursor,
        last_started_at=row.last_started_at,
        last_success_at=row.last_success_at,
        last_error_at=row.last_error_at,
        last_error_message=row.last_error_message,
        events_seen=row.events_seen,
        events_upserted=row.events_upserted,
        events_deleted=row.events_deleted,
    )


def _token_record(row: AgentTokenRow) -> AgentTokenRecord:
    scopes = frozenset(part.strip() for part in row.scopes.split(",") if part.strip())
    return AgentTokenRecord(
        id=row.id,
        name=row.name,
        token_hash=row.token_hash,
        token_prefix=row.token_prefix,
        scopes=scopes,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


def _apply_source(row: SourceRow, source: SourceRecord) -> None:
    row.kind = source.kind.value
    row.name = source.name
    row.color = source.color
    row.collection_path = source.collection_path
    row.enabled = 1 if source.enabled else 0
    row.poll_seconds = source.poll_seconds
    row.timezone = source.timezone
    row.ics_url = source.ics_url
    row.ics_allow_http = 1 if source.ics_allow_http else 0
    row.created_at = source.created_at
    row.updated_at = source.updated_at


def _apply_sync(row: SyncStateRow, state: SyncStateRecord) -> None:
    row.status = state.status.value
    row.cursor = state.cursor
    row.last_started_at = state.last_started_at
    row.last_success_at = state.last_success_at
    row.last_error_at = state.last_error_at
    row.last_error_message = state.last_error_message
    row.events_seen = state.events_seen
    row.events_upserted = state.events_upserted
    row.events_deleted = state.events_deleted


def _apply_token(row: AgentTokenRow, token: AgentTokenRecord) -> None:
    row.name = token.name
    row.token_hash = token.token_hash
    row.token_prefix = token.token_prefix
    row.scopes = ",".join(sorted(token.scopes))
    row.created_at = token.created_at
    row.revoked_at = token.revoked_at


class SqliteSourceRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, source_id: str) -> SourceRecord | None:
        row = self._session.get(SourceRow, source_id)
        if row is None:
            return None
        return _source_record(row)

    def get_by_name(self, name: str) -> SourceRecord | None:
        row = self._session.scalar(select(SourceRow).where(SourceRow.name == name))
        if row is None:
            return None
        return _source_record(row)

    def list_all(self) -> list[SourceRecord]:
        rows = self._session.scalars(
            select(SourceRow).order_by(SourceRow.created_at, SourceRow.id)
        ).all()
        found: list[SourceRecord] = []
        for row in rows:
            record = _source_record(row)
            if record is not None:
                found.append(record)
        return found

    def add(self, source: SourceRecord) -> None:
        row = SourceRow(id=source.id)
        _apply_source(row, source)
        self._session.add(row)

    def save(self, source: SourceRecord) -> None:
        row = self._session.get(SourceRow, source.id)
        if row is None:
            self.add(source)
            return
        _apply_source(row, source)

    def delete(self, source_id: str) -> None:
        row = self._session.get(SourceRow, source_id)
        if row is not None:
            self._session.delete(row)

    def count(self) -> int:
        return len(self._session.scalars(select(SourceRow.id)).all())


class SqliteMappingRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_external(
        self, source_id: str, external_id: str
    ) -> EventMappingRecord | None:
        row = self._session.scalar(
            select(EventMappingRow).where(
                EventMappingRow.source_id == source_id,
                EventMappingRow.external_id == external_id,
            )
        )
        return None if row is None else _mapping_record(row)

    def list_live(self, source_id: str) -> list[EventMappingRecord]:
        rows = self._session.scalars(
            select(EventMappingRow).where(
                EventMappingRow.source_id == source_id,
                EventMappingRow.deleted_at.is_(None),
            )
        ).all()
        return [_mapping_record(row) for row in rows]

    def list_for_source(self, source_id: str) -> list[EventMappingRecord]:
        rows = self._session.scalars(
            select(EventMappingRow).where(EventMappingRow.source_id == source_id)
        ).all()
        return [_mapping_record(row) for row in rows]

    def remember(
        self,
        source_id: str,
        external_id: str,
        ical_uid: str,
        version: str,
        when: str,
        *,
        mapping_id: str | None = None,
    ) -> str:
        row = self._session.scalar(
            select(EventMappingRow).where(
                EventMappingRow.source_id == source_id,
                EventMappingRow.external_id == external_id,
            )
        )
        if row is None:
            mid = mapping_id or str(uuid.uuid4())
            self._session.add(
                EventMappingRow(
                    id=mid,
                    source_id=source_id,
                    external_id=external_id,
                    ical_uid=ical_uid,
                    external_version=version,
                    last_synced_at=when,
                    deleted_at=None,
                )
            )
            return mid
        row.ical_uid = ical_uid
        row.external_version = version
        row.last_synced_at = when
        row.deleted_at = None
        return row.id

    def remember_delete(self, mapping_id: str, when: str) -> None:
        row = self._session.get(EventMappingRow, mapping_id)
        if row is not None:
            row.deleted_at = when
            row.last_synced_at = when

    def remember_delete_batch(self, mapping_ids: list[str], when: str) -> None:
        if not mapping_ids:
            return
        rows = self._session.scalars(
            select(EventMappingRow).where(EventMappingRow.id.in_(mapping_ids))
        ).all()
        for row in rows:
            row.deleted_at = when
            row.last_synced_at = when

    def remember_batch(self, mappings: list[EventMappingRecord]) -> None:
        if not mappings:
            return
        by_source: dict[str, set[str]] = {}
        for mapping in mappings:
            by_source.setdefault(mapping.source_id, set()).add(mapping.external_id)
        existing: dict[tuple[str, str], EventMappingRow] = {}
        for source_id, external_ids in by_source.items():
            rows = self._session.scalars(
                select(EventMappingRow).where(
                    EventMappingRow.source_id == source_id,
                    EventMappingRow.external_id.in_(external_ids),
                )
            ).all()
            for row in rows:
                existing[(row.source_id, row.external_id)] = row
        for mapping in mappings:
            key = (mapping.source_id, mapping.external_id)
            row = existing.get(key)
            when = mapping.last_synced_at or ""
            if row is None:
                mid = mapping.id or str(uuid.uuid4())
                created = EventMappingRow(
                    id=mid,
                    source_id=mapping.source_id,
                    external_id=mapping.external_id,
                    ical_uid=mapping.ical_uid,
                    external_version=mapping.external_version or "",
                    last_synced_at=when,
                    deleted_at=mapping.deleted_at,
                )
                self._session.add(created)
                existing[key] = created
                continue
            row.ical_uid = mapping.ical_uid
            row.external_version = mapping.external_version or ""
            row.last_synced_at = when
            row.deleted_at = mapping.deleted_at


class SqliteSyncStateRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, source_id: str) -> SyncStateRecord | None:
        row = self._session.get(SyncStateRow, source_id)
        return None if row is None else _sync_record(row)

    def list_all(self) -> list[SyncStateRecord]:
        rows = self._session.scalars(select(SyncStateRow)).all()
        return [_sync_record(row) for row in rows]

    def add(self, state: SyncStateRecord) -> None:
        row = SyncStateRow(source_id=state.source_id)
        _apply_sync(row, state)
        self._session.add(row)

    def save(self, state: SyncStateRecord) -> None:
        row = self._session.get(SyncStateRow, state.source_id)
        if row is None:
            self.add(state)
            return
        _apply_sync(row, state)


class SqliteTokenRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, token_id: str) -> AgentTokenRecord | None:
        row = self._session.get(AgentTokenRow, token_id)
        return None if row is None else _token_record(row)

    def get_by_hash(self, token_hash: str) -> AgentTokenRecord | None:
        row = self._session.scalar(
            select(AgentTokenRow).where(AgentTokenRow.token_hash == token_hash)
        )
        return None if row is None else _token_record(row)

    def list_all(self) -> list[AgentTokenRecord]:
        rows = self._session.scalars(
            select(AgentTokenRow).order_by(AgentTokenRow.created_at, AgentTokenRow.id)
        ).all()
        return [_token_record(row) for row in rows]

    def add(self, token: AgentTokenRecord) -> None:
        row = AgentTokenRow(id=token.id)
        _apply_token(row, token)
        self._session.add(row)

    def save(self, token: AgentTokenRecord) -> None:
        row = self._session.get(AgentTokenRow, token.id)
        if row is None:
            self.add(token)
            return
        _apply_token(row, token)


class SqliteSecretStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_ics_authorization(self, source_id: str) -> str | None:
        row = self._session.get(SourceSecretRow, source_id)
        if row is None:
            return None
        return row.ics_authorization_header

    def set_ics_authorization(self, source_id: str, ciphertext: str | None) -> None:
        row = self._session.get(SourceSecretRow, source_id)
        if row is None:
            if ciphertext is None:
                return
            self._session.add(
                SourceSecretRow(
                    source_id=source_id,
                    ics_authorization_header=ciphertext,
                )
            )
            return
        if ciphertext is None:
            self._session.delete(row)
            return
        row.ics_authorization_header = ciphertext

    def delete(self, source_id: str) -> None:
        row = self._session.get(SourceSecretRow, source_id)
        if row is not None:
            self._session.delete(row)


class _SqliteTransaction:
    """One transactional boundary with its own session."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self.sources = SqliteSourceRepository(session)
        self.mappings = SqliteMappingRepository(session)
        self.sync_states = SqliteSyncStateRepository(session)
        self.tokens = SqliteTokenRepository(session)
        self.secrets = SqliteSecretStore(session)

    def commit(self) -> None:
        self._session.commit()

    def rollback(self) -> None:
        self._session.rollback()


class SqliteUnitOfWork:
    """Factory for transactional SQLite repository bundles."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @contextmanager
    def begin(self) -> Iterator[_SqliteTransaction]:
        session = Session(self._engine)
        tx = _SqliteTransaction(session)
        try:
            with session.begin():
                yield tx
        except IntegrityError as exc:
            raise map_integrity_error(exc) from exc
        finally:
            session.close()
