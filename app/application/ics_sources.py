"""ICS create/update helpers for SourceService."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace

from app.application.source_create import (
    assert_create_slot,
    create_collection,
    ensure_create_slot,
    rename_collection,
    with_create_rollback,
    with_rename_rollback,
)
from app.config import Settings
from app.domain.errors import NotFoundError, SecretKeyError, ValidationError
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
from app.ports.calendar_store import CalendarStore
from app.ports.repositories import UnitOfWork
from app.ports.sync import SyncCoordinator
from app.ports.system import AuditLogger, Cipher, Clock


@dataclass(frozen=True)
class IcsSourceDeps:
    uow: UnitOfWork
    store: CalendarStore
    clock: Clock
    audit: AuditLogger
    settings: Settings
    coordinator: SyncCoordinator
    cipher: Cipher | None
    drop_collection: Callable[[str], None]
    restore_name: Callable[[str, str, str], None]


def create_ics_source(
    deps: IcsSourceDeps,
    *,
    name: str,
    ics_url: str | None,
    timezone_name: str | None = None,
    enabled: bool = True,
    ics_allow_http: bool | None = None,
    poll_seconds: int | None = None,
    ics_authorization_header: str | None = None,
    actor: str = "owner",
) -> tuple[SourceRecord, SyncStateRecord, str, bool]:
    cleaned, zone, bit, ready = validate_ics_create(
        name,
        timezone_name,
        enabled,
        ics_url=ics_url,
        ics_allow_http=ics_allow_http,
        poll_seconds=poll_seconds,
        ics_authorization_header=ics_authorization_header,
    )
    header_cipher = _encrypt_header(deps.cipher, ready.header)
    owner, host = require_owner_and_host(deps.settings.user, deps.settings.host)
    style = KIND_STYLES["ics"]
    source_id = str(uuid.uuid4())
    path = ics_collection_path(owner, source_id)
    stamp = deps.clock.utc_stamp()
    assert_create_slot(deps.uow, cleaned)
    create_collection(deps.store, path, cleaned, style.color)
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

    def persist() -> None:
        with deps.uow.begin() as tx:
            ensure_create_slot(tx, cleaned)
            tx.sources.add(record)
            tx.sync_states.add(state)
            if header_cipher is not None:
                tx.secrets.set_ics_authorization(source_id, header_cipher)

    with_create_rollback(path, deps.drop_collection, persist)
    deps.audit.log_mutation(actor=actor, source_id=source_id, message="created source")
    return record, state, host, header_cipher is not None


def update_ics_source(
    deps: IcsSourceDeps,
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
) -> tuple[SourceRecord, SyncStateRecord, str, bool]:
    validate_private_update(name, timezone_name, enabled)
    host = require_owner_and_host(deps.settings.user, deps.settings.host)[1]
    with deps.coordinator.acquire(source_id, wait=False):
        current, auth_set = _load_ics_current(deps.uow, source_id)
        ready, header_action, header_cipher = _prepare_ics_update(
            deps.cipher,
            current,
            ics_url=ics_url,
            ics_allow_http=ics_allow_http,
            poll_seconds=poll_seconds,
            ics_authorization_header=ics_authorization_header,
            clear_ics_authorization=clear_ics_authorization,
        )
        new_name = current.name if name is None else name.strip()
        new_zone = current.timezone if timezone_name is None else timezone_name.strip()
        new_enabled = current.enabled if enabled is None else enabled
        renamed = new_name != current.name
        if renamed:
            rename_collection(
                uow=deps.uow,
                store=deps.store,
                source_id=source_id,
                path=current.collection_path,
                color=current.color,
                new_name=new_name,
            )
        stamp = deps.clock.utc_stamp()
        updated = replace(
            current,
            name=new_name,
            enabled=new_enabled,
            timezone=new_zone,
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

        def persist() -> tuple[bool, SyncStateRecord | None]:
            set_auth = _persist_ics_update(
                deps.uow,
                source_id,
                updated,
                header_action=header_action,
                header_cipher=header_cipher,
                drop_cursor=drop_cursor,
                auth_set=auth_set,
            )
            with deps.uow.begin() as tx:
                state = tx.sync_states.get(source_id)
            return set_auth, state

        auth_set, state = with_rename_rollback(
            renamed=renamed,
            restore=lambda: deps.restore_name(
                current.collection_path, current.name, current.color
            ),
            work=persist,
        )
        deps.audit.log_mutation(
            actor=actor, source_id=source_id, message="updated source"
        )
        return (
            updated,
            state or SyncStateRecord(source_id=source_id, status=SyncStatus.IDLE),
            host,
            auth_set,
        )


def _encrypt_header(cipher: Cipher | None, header: str | None) -> str | None:
    if not header:
        return None
    if cipher is None:
        raise SecretKeyError("The secret key is not configured.")
    return cipher.encrypt(header)


def _load_ics_current(uow: UnitOfWork, source_id: str) -> tuple[SourceRecord, bool]:
    with uow.begin() as tx:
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
    cipher: Cipher | None,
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
        header_cipher = _encrypt_header(cipher, ready.header)
    return ready, header_action, header_cipher


def _persist_ics_update(
    uow: UnitOfWork,
    source_id: str,
    updated: SourceRecord,
    *,
    header_action: str,
    header_cipher: str | None,
    drop_cursor: bool,
    auth_set: bool,
) -> bool:
    with uow.begin() as tx:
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
            tx.sync_states.save(replace(state, cursor=None))
    return auth_set
