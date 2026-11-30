"""ICS source create/update mixins for SourceService."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from app.application.source_create import (
    assert_create_slot,
    create_collection,
    ensure_create_slot,
)
from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.domain.sources import (
    KIND_STYLES,
    IcsReady,
    ics_collection_path,
    prepare_ics_fields,
    require_owner_and_host,
    validate_ics_create,
    validate_private_update,
)
from app.domain.types import SourceKind, SourceRecord, SyncStateRecord, SyncStatus

if TYPE_CHECKING:
    from app.application.sources import SourceView


class IcsLifecycleMixin:
    """ICS create/update operations mixed into SourceService."""

    def create_ics(  # type: ignore[misc]
        self: Any,
        *,
        name: str,
        ics_url: str | None,
        timezone_name: str | None = None,
        enabled: bool = True,
        ics_allow_http: bool | None = None,
        poll_seconds: int | None = None,
        ics_authorization_header: str | None = None,
        actor: str = "owner",
    ) -> SourceView:
        cleaned, zone, bit, ready = validate_ics_create(
            name,
            timezone_name,
            enabled,
            ics_url=ics_url,
            ics_allow_http=ics_allow_http,
            poll_seconds=poll_seconds,
            ics_authorization_header=ics_authorization_header,
        )
        header_cipher = self._encrypt_header(ready.header)
        owner, host = require_owner_and_host(self._settings.user, self._settings.host)
        style = KIND_STYLES["ics"]
        source_id = str(uuid.uuid4())
        path = ics_collection_path(owner, source_id)
        stamp = self._clock.utc_stamp()
        assert_create_slot(self._uow, cleaned)
        create_collection(self._store, path, cleaned, style.color)
        record = SourceRecord(
            id=source_id,
            kind=SourceKind.ICS,
            name=cleaned,
            color=style.color,
            collection_path=path,
            enabled=bit,
            timezone=zone,
            created_at=stamp,
            updated_at=stamp,
            poll_seconds=ready.poll_seconds,
            ics_url=ready.url,
            ics_allow_http=ready.allow_http,
        )
        state = SyncStateRecord(source_id=source_id, status=SyncStatus.IDLE)
        try:
            with self._uow.begin() as tx:
                ensure_create_slot(tx, cleaned)
                tx.sources.add(record)
                tx.sync_states.add(state)
                if header_cipher is not None:
                    tx.secrets.set_ics_authorization(source_id, header_cipher)
        except (CapacityError, ConflictError):
            self._drop_collection(path)
            raise
        except Exception:
            self._drop_collection(path)
            raise
        self._audit.log_mutation(
            actor=actor, source_id=source_id, message="created source"
        )
        return self._view(
            record, state, host, authorization_set=header_cipher is not None
        )

    def update_ics(  # type: ignore[misc]
        self: Any,
        source_id: str,
        *,
        name: str | None = None,
        timezone_name: str | None = None,
        enabled: bool | None = None,
        ics_url: str | None = None,
        ics_allow_http: bool | None = None,
        poll_seconds: int | None = None,
        ics_authorization_header: str | None = None,
        clear_ics_authorization: bool = False,
        actor: str = "owner",
    ) -> SourceView:
        validate_private_update(name, timezone_name, enabled)
        host = require_owner_and_host(self._settings.user, self._settings.host)[1]
        with self._coordinator.acquire(source_id, wait=False):
            current, auth_set = self._load_ics_current(source_id)
            ready, header_action, header_cipher = self._prepare_ics_update(
                current,
                ics_url=ics_url,
                ics_allow_http=ics_allow_http,
                poll_seconds=poll_seconds,
                ics_authorization_header=ics_authorization_header,
                clear_ics_authorization=clear_ics_authorization,
            )
            new_name = current.name if name is None else name.strip()
            new_zone = (
                current.timezone if timezone_name is None else timezone_name.strip()
            )
            new_enabled = current.enabled if enabled is None else enabled
            renamed = new_name != current.name
            if renamed:
                self._rename_collection(source_id, current, new_name)
            stamp = self._clock.utc_stamp()
            updated = SourceRecord(
                id=source_id,
                kind=SourceKind.ICS,
                name=new_name,
                color=current.color,
                collection_path=current.collection_path,
                enabled=new_enabled,
                timezone=new_zone,
                created_at=current.created_at,
                updated_at=stamp,
                poll_seconds=(
                    ready.poll_seconds if ready is not None else current.poll_seconds
                ),
                ics_url=ready.url if ready is not None else current.ics_url,
                ics_allow_http=(
                    ready.allow_http if ready is not None else current.ics_allow_http
                ),
            )
            drop_cursor = new_zone != current.timezone or (
                ready is not None and ready.url != current.ics_url
            )
            if header_action != "keep":
                drop_cursor = True
            try:
                auth_set = self._persist_ics_update(
                    source_id,
                    updated,
                    header_action=header_action,
                    header_cipher=header_cipher,
                    drop_cursor=drop_cursor,
                    auth_set=auth_set,
                )
                state = self._load_sync_state(source_id)
            except NotFoundError:
                if renamed:
                    self._restore_name(
                        current.collection_path, current.name, current.color
                    )
                raise
            except ConflictError:
                if renamed:
                    self._restore_name(
                        current.collection_path, current.name, current.color
                    )
                raise
            except Exception:
                if renamed:
                    self._restore_name(
                        current.collection_path, current.name, current.color
                    )
                raise
            self._audit.log_mutation(
                actor=actor, source_id=source_id, message="updated source"
            )
            return self._view(
                updated,
                state or SyncStateRecord(source_id=source_id, status=SyncStatus.IDLE),
                host,
                authorization_set=auth_set,
            )

    def _load_ics_current(self: Any, source_id: str) -> tuple[SourceRecord, bool]:
        with self._uow.begin() as tx:
            current = tx.sources.get(source_id)
            if current is None:
                raise NotFoundError("Not found.")
            if current.kind is not SourceKind.ICS:
                raise ValidationError(
                    "Those fields are only for an external ICS source.",
                    code="not_ics",
                )
            auth_set = bool(tx.secrets.get_ics_authorization(source_id))
        return current, auth_set

    def _prepare_ics_update(
        self: Any,
        current: SourceRecord,
        *,
        ics_url: str | None,
        ics_allow_http: bool | None,
        poll_seconds: int | None,
        ics_authorization_header: str | None,
        clear_ics_authorization: bool,
    ) -> tuple[IcsReady | None, str, str | None]:
        ics_change = (
            any(
                value is not None
                for value in (ics_url, ics_allow_http, ics_authorization_header)
            )
            or clear_ics_authorization
            or poll_seconds is not None
        )
        ready: IcsReady | None = None
        header_cipher: str | None = None
        header_action = "keep"
        if not ics_change:
            return ready, header_action, header_cipher
        ready = prepare_ics_fields(
            current.ics_url if ics_url is None else ics_url,
            current.ics_allow_http if ics_allow_http is None else ics_allow_http,
            current.poll_seconds if poll_seconds is None else poll_seconds,
            ics_authorization_header,
        )
        if clear_ics_authorization and not ready.header:
            header_action = "clear"
        elif ready.header:
            header_action = "replace"
            header_cipher = self._encrypt_header(ready.header)
        return ready, header_action, header_cipher

    def _rename_collection(
        self: Any, source_id: str, current: SourceRecord, new_name: str
    ) -> None:
        with self._uow.begin() as tx:
            other = tx.sources.get_by_name(new_name)
            if other is not None and other.id != source_id:
                raise ConflictError(
                    "That name is already in use.",
                    field="name",
                    code="name_in_use",
                )
        try:
            self._store.update_properties(
                current.collection_path, new_name, current.color
            )
        except CalendarStoreError as exc:
            raise CalendarStoreError(
                "The calendar could not be saved.",
                operation="update",
            ) from exc

    def _persist_ics_update(
        self: Any,
        source_id: str,
        updated: SourceRecord,
        *,
        header_action: str,
        header_cipher: str | None,
        drop_cursor: bool,
        auth_set: bool,
    ) -> bool:
        with self._uow.begin() as tx:
            row = tx.sources.get(source_id)
            if row is None:
                raise NotFoundError("Not found.")
            tx.sources.save(updated)
            if header_action == "clear":
                tx.secrets.set_ics_authorization(source_id, None)
                auth_set = False
            elif header_action == "replace":
                tx.secrets.set_ics_authorization(source_id, header_cipher)
                auth_set = True
            state = tx.sync_states.get(source_id)
            if drop_cursor and state is not None:
                tx.sync_states.save(
                    SyncStateRecord(
                        source_id=state.source_id,
                        status=state.status,
                        cursor=None,
                        last_started_at=state.last_started_at,
                        last_success_at=state.last_success_at,
                        last_error_at=state.last_error_at,
                        last_error_message=state.last_error_message,
                        events_seen=state.events_seen,
                        events_upserted=state.events_upserted,
                        events_deleted=state.events_deleted,
                    )
                )
        return auth_set

    def _load_sync_state(self: Any, source_id: str) -> SyncStateRecord | None:
        with self._uow.begin() as tx:
            return tx.sync_states.get(source_id)
