"""Private and ICS source use-cases. Domain + ports + Settings only."""

from __future__ import annotations

import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import Protocol

from app.application.ics_lifecycle import IcsLifecycleMixin
from app.application.source_create import (
    assert_create_slot,
    create_collection,
    ensure_create_slot,
)
from app.config import Settings
from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConfigurationError,
    ConflictError,
    NotFoundError,
    SecretKeyError,
    ValidationError,
)
from app.domain.sources import (
    KIND_STYLES,
    STATUS_LABELS,
    KindStyle,
    collection_url,
    private_collection_path,
    require_owner_and_host,
    validate_private_create,
    validate_private_update,
)
from app.domain.types import SourceKind, SourceRecord, SyncStateRecord, SyncStatus
from app.ports.calendar_store import CalendarStore
from app.ports.repositories import (
    MappingRepository,
    SecretStore,
    SourceRepository,
    SyncStateRepository,
    TokenRepository,
)
from app.ports.sync import SyncCoordinator
from app.ports.system import AuditLogger, Cipher, Clock


class _Transaction(Protocol):
    sources: SourceRepository
    mappings: MappingRepository
    sync_states: SyncStateRepository
    tokens: TokenRepository
    secrets: SecretStore


class _UnitOfWorkGateway(Protocol):
    def begin(self) -> AbstractContextManager[_Transaction]: ...


@dataclass(frozen=True)
class SourceView:  # pylint: disable=too-many-instance-attributes
    id: str
    kind: str
    kind_label: str
    name: str
    color: str
    color_name: str
    collection_path: str
    collection_url: str
    enabled: int
    timezone: str
    status: str
    status_label: str
    created_at: str
    updated_at: str
    poll_seconds: int | None = None
    ics_url: str | None = None
    ics_allow_http: int | None = None
    ics_authorization_set: bool = False


@dataclass(frozen=True)
class CalDavCollectionView:
    name: str
    url: str
    color: str
    color_name: str


@dataclass(frozen=True)
class CalDavInfoView:
    host: str
    username: str
    collections: tuple[CalDavCollectionView, ...]


class SourceService(IcsLifecycleMixin):
    """Owner-facing source lifecycle for the Admin UI."""

    def __init__(
        self,
        uow: _UnitOfWorkGateway,
        calendar_store: CalendarStore,
        clock: Clock,
        audit: AuditLogger,
        settings: Settings,
        coordinator: SyncCoordinator,
        cipher: Cipher | None = None,
    ) -> None:
        self._uow = uow
        self._store = calendar_store
        self._clock = clock
        self._audit = audit
        self._settings = settings
        self._coordinator = coordinator
        self._cipher = cipher

    def create_private(
        self,
        *,
        name: str,
        timezone_name: str | None = None,
        enabled: bool = True,
        actor: str = "owner",
    ) -> SourceView:
        cleaned, zone, bit = validate_private_create(name, timezone_name, enabled)
        owner, host = require_owner_and_host(self._settings.user, self._settings.host)
        style = KIND_STYLES["private"]
        source_id = str(uuid.uuid4())
        path = private_collection_path(owner, source_id)
        stamp = self._clock.utc_stamp()
        assert_create_slot(self._uow, cleaned)
        create_collection(self._store, path, cleaned, style.color)
        record = SourceRecord(
            id=source_id,
            kind=SourceKind.PRIVATE,
            name=cleaned,
            color=style.color,
            collection_path=path,
            enabled=bit,
            timezone=zone,
            created_at=stamp,
            updated_at=stamp,
        )
        state = SyncStateRecord(source_id=source_id, status=SyncStatus.NA)
        try:
            with self._uow.begin() as tx:
                ensure_create_slot(tx, cleaned)
                tx.sources.add(record)
                tx.sync_states.add(state)
        except (CapacityError, ConflictError):
            self._drop_collection(path)
            raise
        except Exception:
            self._drop_collection(path)
            raise
        self._audit.log_mutation(
            actor=actor, source_id=source_id, message="created source"
        )
        return self._view(record, state, host)

    def update_private(
        self,
        source_id: str,
        *,
        name: str | None = None,
        timezone_name: str | None = None,
        enabled: bool | None = None,
        actor: str = "owner",
    ) -> SourceView:
        validate_private_update(name, timezone_name, enabled)
        _owner, host = require_owner_and_host(self._settings.user, self._settings.host)
        with self._coordinator.acquire(source_id, wait=False):
            with self._uow.begin() as tx:
                current = tx.sources.get(source_id)
                if current is None:
                    raise NotFoundError("Not found.")
                if current.kind is not SourceKind.PRIVATE:
                    raise ValidationError(
                        "Those fields are only for a private source.",
                        code="not_private",
                    )
                current_name = current.name
                current_zone = current.timezone
                current_enabled = current.enabled
                current_path = current.collection_path
                current_color = current.color
                current_created = current.created_at
            new_name = current_name if name is None else name.strip()
            new_zone = current_zone if timezone_name is None else timezone_name.strip()
            new_enabled = current_enabled if enabled is None else enabled
            renamed = new_name != current_name
            if renamed:
                with self._uow.begin() as tx:
                    other = tx.sources.get_by_name(new_name)
                    if other is not None and other.id != source_id:
                        raise ConflictError(
                            "That name is already in use.",
                            field="name",
                            code="name_in_use",
                        )
                try:
                    self._store.update_properties(current_path, new_name, current_color)
                except CalendarStoreError as exc:
                    raise CalendarStoreError(
                        "The calendar could not be saved.",
                        operation="update",
                    ) from exc
            stamp = self._clock.utc_stamp()
            updated = SourceRecord(
                id=source_id,
                kind=SourceKind.PRIVATE,
                name=new_name,
                color=current_color,
                collection_path=current_path,
                enabled=new_enabled,
                timezone=new_zone,
                created_at=current_created,
                updated_at=stamp,
            )
            try:
                with self._uow.begin() as tx:
                    row = tx.sources.get(source_id)
                    if row is None:
                        raise NotFoundError("Not found.")
                    tx.sources.save(updated)
                    state = tx.sync_states.get(source_id)
            except NotFoundError:
                if renamed:
                    self._restore_name(current_path, current_name, current_color)
                raise
            except ConflictError:
                if renamed:
                    self._restore_name(current_path, current_name, current_color)
                raise
            except Exception:
                if renamed:
                    self._restore_name(current_path, current_name, current_color)
                raise
            self._audit.log_mutation(
                actor=actor, source_id=source_id, message="updated source"
            )
            return self._view(
                updated,
                state or SyncStateRecord(source_id=source_id, status=SyncStatus.NA),
                host,
            )

    def set_enabled(
        self,
        source_id: str,
        *,
        enabled: bool,
        actor: str = "owner",
    ) -> SourceView:
        with self._uow.begin() as tx:
            current = tx.sources.get(source_id)
            if current is None:
                raise NotFoundError("Not found.")
            kind = current.kind
        if kind is SourceKind.PRIVATE:
            return self.update_private(source_id, enabled=enabled, actor=actor)
        if kind is SourceKind.ICS:
            return self.update_ics(source_id, enabled=enabled, actor=actor)
        raise ValidationError(
            "Those fields are only for a private or ICS source.",
            code="unsupported_kind",
        )

    def delete_source(
        self,
        source_id: str,
        *,
        confirm: bool,
        actor: str = "owner",
    ) -> None:
        if not confirm:
            raise ValidationError(
                "Deletion requires confirmation.",
                code="confirm_required",
            )
        with self._coordinator.acquire(source_id, wait=False):
            with self._uow.begin() as tx:
                current = tx.sources.get(source_id)
                if current is None:
                    raise NotFoundError("Not found.")
                if current.kind not in {SourceKind.PRIVATE, SourceKind.ICS}:
                    raise ValidationError(
                        "Those fields are only for a private or ICS source.",
                        code="unsupported_kind",
                    )
                path = current.collection_path
            try:
                self._store.delete_collection(path)
            except CalendarStoreError as exc:
                raise CalendarStoreError(
                    "The calendar could not be deleted.",
                    operation="delete",
                ) from exc
            with self._uow.begin() as tx:
                row = tx.sources.get(source_id)
                if row is None:
                    return
                tx.sources.delete(source_id)
            self._audit.log_mutation(
                actor=actor, source_id=source_id, message="deleted source"
            )

    def get_source(self, source_id: str) -> SourceView | None:
        try:
            _, host = require_owner_and_host(self._settings.user, self._settings.host)
        except ConfigurationError:
            host = self._settings.host.strip()
        with self._uow.begin() as tx:
            record = tx.sources.get(source_id)
            if record is None:
                return None
            state = tx.sync_states.get(source_id)
            auth_set = bool(tx.secrets.get_ics_authorization(source_id))
        return self._view(
            record,
            state
            or SyncStateRecord(
                source_id=source_id,
                status=SyncStatus.NA
                if record.kind is SourceKind.PRIVATE
                else SyncStatus.IDLE,
            ),
            host,
            authorization_set=auth_set,
        )

    def list_sources(self) -> list[SourceView]:
        try:
            _, host = require_owner_and_host(self._settings.user, self._settings.host)
        except ConfigurationError:
            host = self._settings.host.strip()
        with self._uow.begin() as tx:
            records = tx.sources.list_all()
            states = {row.source_id: row for row in tx.sync_states.list_all()}
            auth = {
                record.id: bool(tx.secrets.get_ics_authorization(record.id))
                for record in records
            }
        views: list[SourceView] = []
        for record in records:
            state = states.get(record.id) or SyncStateRecord(
                source_id=record.id,
                status=SyncStatus.NA
                if record.kind is SourceKind.PRIVATE
                else SyncStatus.IDLE,
            )
            views.append(
                self._view(
                    record,
                    state,
                    host,
                    authorization_set=auth.get(record.id, False),
                )
            )
        return views

    def build_caldav_info(self) -> CalDavInfoView:
        owner, host = require_owner_and_host(self._settings.user, self._settings.host)
        collections: list[CalDavCollectionView] = []
        for item in self.list_sources():
            collections.append(
                CalDavCollectionView(
                    name=item.name,
                    url=item.collection_url,
                    color=item.color,
                    color_name=item.color_name,
                )
            )
        return CalDavInfoView(
            host=host,
            username=owner,
            collections=tuple(collections),
        )

    def rebind_store(self, calendar_store: CalendarStore) -> None:
        """Replace the calendar store (used by tests and composition helpers)."""

        self._store = calendar_store

    def _encrypt_header(self, header: str | None) -> str | None:
        if not header:
            return None
        if self._cipher is None:
            raise SecretKeyError("The secret key is not configured.")
        return self._cipher.encrypt(header)

    def _view(
        self,
        record: SourceRecord,
        state: SyncStateRecord,
        host: str,
        *,
        authorization_set: bool = False,
    ) -> SourceView:
        style = KIND_STYLES.get(
            record.kind.value,
            KindStyle(record.color, record.color, record.kind.value),
        )
        status = (
            SyncStatus.NA.value
            if record.kind is SourceKind.PRIVATE
            else state.status.value
        )
        view = SourceView(
            id=record.id,
            kind=record.kind.value,
            kind_label=style.label,
            name=record.name,
            color=record.color,
            color_name=style.color_name,
            collection_path=record.collection_path,
            collection_url=collection_url(host, record.collection_path),
            enabled=1 if record.enabled else 0,
            timezone=record.timezone,
            status=status,
            status_label=STATUS_LABELS.get(status, status),
            created_at=record.created_at,
            updated_at=record.updated_at,
        )
        if record.kind is SourceKind.ICS:
            return replace(
                view,
                poll_seconds=record.poll_seconds,
                ics_url=record.ics_url,
                ics_allow_http=1 if record.ics_allow_http else 0,
                ics_authorization_set=authorization_set,
            )
        return view

    def _drop_collection(self, path: str) -> None:
        try:
            self._store.delete_collection(path)
        except CalendarStoreError:
            return

    def _restore_name(self, path: str, name: str, color: str) -> None:
        try:
            self._store.update_properties(path, name, color)
        except CalendarStoreError:
            return
