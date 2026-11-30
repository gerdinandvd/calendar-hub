"""ICS snapshot apply helpers: upserts, deletes, and feed metadata."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed

from app.domain.errors import CalendarStoreError, ConflictError, SyncStoppedError
from app.domain.ical import build_object, with_stored_uid
from app.domain.ics_sync import (
    DeletePlan,
    FeedMetaPlan,
    UpsertPlan,
    event_path,
    plan_feed_meta,
)
from app.domain.types import EventMappingRecord, RunStats, SourceRecord
from app.ports.calendar_store import CalendarStore
from app.ports.repositories import UnitOfWork
from app.ports.system import Clock

_WRITE_WORKERS = 8
_PARALLEL_AT = 32
_FLUSH_EVERY = 16


def write_upserts(
    *,
    uow: UnitOfWork,
    store: CalendarStore,
    clock: Clock,
    source_id: str,
    collection: str,
    items: list[UpsertPlan],
    stop: Callable[[], bool],
    cancel: threading.Event,
) -> int:
    if not items:
        return 0
    pending: list[EventMappingRecord] = []
    when = clock.utc_stamp()

    def flush() -> None:
        _flush_mappings(uow, pending)

    def one(item: UpsertPlan) -> EventMappingRecord | None:
        return _upsert_one(
            store,
            source_id=source_id,
            collection=collection,
            item=item,
            when=when,
            stop=stop,
        )

    try:
        if len(items) < _PARALLEL_AT:
            upserted = _write_serial(items, one, pending, flush, stop)
        else:
            upserted = _write_parallel(
                items, one, pending, flush, stop=stop, cancel=cancel
            )
        flush()
    except Exception:
        flush()
        raise
    return upserted


def apply_deletes(
    *,
    uow: UnitOfWork,
    store: CalendarStore,
    clock: Clock,
    collection: str,
    items: list[DeletePlan],
    stop: Callable[[], bool],
) -> int:
    if not items:
        return 0
    deleted = 0
    flushed: list[str] = []
    when = clock.utc_stamp()

    def flush() -> None:
        nonlocal flushed
        if not flushed:
            return
        batch = flushed
        flushed = []
        with uow.begin() as tx:
            tx.mappings.remember_delete_batch(batch, when)

    try:
        for item in items:
            if stop():
                raise SyncStoppedError()
            path = event_path(collection, item.ical_uid)
            try:
                store.delete_event(path)
            except CalendarStoreError as exc:
                raise CalendarStoreError(
                    "The calendar could not be saved.",
                    operation="delete",
                ) from exc
            flushed.append(item.mapping_id)
            deleted += 1
            if len(flushed) >= _FLUSH_EVERY:
                flush()
        flush()
    except (SyncStoppedError, CalendarStoreError):
        flush()
        raise
    return deleted


def apply_feed_meta(
    *,
    uow: UnitOfWork,
    store: CalendarStore,
    clock: Clock,
    source_id: str,
    collection: str,
    cal_name: str | None,
    cal_timezone: str | None,
    stats: RunStats | None = None,
) -> None:
    if not cal_name and not cal_timezone:
        return
    # Re-read after the (possibly long) feed fetch so an owner rename
    # during sync is not planned against a stale pre-fetch name.
    with uow.begin() as tx:
        row = tx.sources.get(source_id)
        if row is None:
            return
        current_name = row.name
        current_color = row.color
        current_timezone = row.timezone
        taken = {item.name for item in tx.sources.list_all() if item.id != source_id}
    plan = plan_feed_meta(
        current_name,
        current_timezone,
        taken,
        cal_name=cal_name,
        cal_timezone=cal_timezone,
    )
    if plan.rename is None and plan.timezone is None:
        return
    renamed_in_store = False
    if plan.rename is not None:
        _proppatch(store, collection, plan.rename, current_color, stats=stats)
        renamed_in_store = True
    stamp = clock.utc_stamp()
    try:
        _save_feed_meta(uow, source_id, plan=plan, stamp=stamp)
    except ConflictError:
        _recover_rename_conflict(
            uow=uow,
            store=store,
            source_id=source_id,
            collection=collection,
            current_name=current_name,
            current_color=current_color,
            plan=plan,
            stamp=stamp,
            renamed_in_store=renamed_in_store,
            stats=stats,
        )


def _flush_mappings(uow: UnitOfWork, pending: list[EventMappingRecord]) -> None:
    if not pending:
        return
    batch = list(pending)
    pending.clear()
    with uow.begin() as tx:
        tx.mappings.remember_batch(batch)


def _upsert_one(
    store: CalendarStore,
    *,
    source_id: str,
    collection: str,
    item: UpsertPlan,
    when: str,
    stop: Callable[[], bool],
) -> EventMappingRecord | None:
    if stop():
        raise SyncStoppedError()
    path = event_path(collection, item.ical_uid)
    body = build_object(with_stored_uid(item.obj, item.ical_uid)).encode("utf-8")
    if item.verify_unchanged:
        try:
            current = store.get_event(path)
        except CalendarStoreError as exc:
            raise CalendarStoreError(
                "The calendar could not be saved.",
                operation="get",
            ) from exc
        if current == body:
            return None
    try:
        store.put_event(path, body, fresh=item.is_new)
    except CalendarStoreError as exc:
        raise CalendarStoreError(
            "The calendar could not be saved.",
            operation="put",
        ) from exc
    return EventMappingRecord(
        id=str(uuid.uuid4()),
        source_id=source_id,
        external_id=item.obj.uid,
        ical_uid=item.ical_uid,
        external_version=item.obj.version,
        last_synced_at=when,
        deleted_at=None,
    )


def _write_serial(
    items: list[UpsertPlan],
    one: Callable[[UpsertPlan], EventMappingRecord | None],
    pending: list[EventMappingRecord],
    flush: Callable[[], None],
    stop: Callable[[], bool],
) -> int:
    upserted = 0
    for item in items:
        if stop():
            raise SyncStoppedError()
        record = one(item)
        if record is not None:
            pending.append(record)
            upserted += 1
            if len(pending) >= _FLUSH_EVERY:
                flush()
    return upserted


def _cancel_futures(
    cancel: threading.Event, futures: list[Future[EventMappingRecord | None]]
) -> None:
    cancel.set()
    for future in futures:
        future.cancel()


def _retain_completed(
    futures: list[Future[EventMappingRecord | None]],
    seen: set[int],
    pending: list[EventMappingRecord],
) -> int:
    added = 0
    for future in futures:
        if id(future) in seen:
            continue
        try:
            record = future.result(timeout=5)
        except Exception:
            continue
        seen.add(id(future))
        if record is not None:
            pending.append(record)
            added += 1
    return added


def _write_parallel(
    items: list[UpsertPlan],
    one: Callable[[UpsertPlan], EventMappingRecord | None],
    pending: list[EventMappingRecord],
    flush: Callable[[], None],
    *,
    stop: Callable[[], bool],
    cancel: threading.Event,
) -> int:
    upserted = 0
    workers = min(_WRITE_WORKERS, len(items))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures: list[Future[EventMappingRecord | None]] = []
        for item in items:
            if stop():
                _cancel_futures(cancel, futures)
                raise SyncStoppedError()
            futures.append(pool.submit(one, item))
        seen: set[int] = set()
        try:
            for future in as_completed(futures):
                seen.add(id(future))
                if stop():
                    _cancel_futures(cancel, futures)
                    upserted += _retain_completed(futures, seen, pending)
                    raise SyncStoppedError()
                record = future.result()
                if record is not None:
                    pending.append(record)
                    upserted += 1
                    if len(pending) >= _FLUSH_EVERY:
                        flush()
        except Exception:
            _cancel_futures(cancel, futures)
            upserted += _retain_completed(futures, seen, pending)
            raise
    return upserted


def _proppatch(
    store: CalendarStore,
    collection: str,
    display_name: str,
    color: str,
    *,
    stats: RunStats | None,
) -> None:
    try:
        store.update_properties(collection, display_name, color)
    except CalendarStoreError as exc:
        raise CalendarStoreError(
            "The calendar could not be saved.",
            operation="update",
            stats=stats,
        ) from exc


def _source_meta(
    row: SourceRecord, *, name: str, timezone: str, stamp: str
) -> SourceRecord:
    return SourceRecord(
        id=row.id,
        kind=row.kind,
        name=name,
        color=row.color,
        collection_path=row.collection_path,
        enabled=row.enabled,
        timezone=timezone,
        created_at=row.created_at,
        updated_at=stamp,
        poll_seconds=row.poll_seconds,
        ics_url=row.ics_url,
        ics_allow_http=row.ics_allow_http,
    )


def _save_feed_meta(
    uow: UnitOfWork, source_id: str, *, plan: FeedMetaPlan, stamp: str
) -> None:
    with uow.begin() as tx:
        row = tx.sources.get(source_id)
        if row is None:
            return
        tx.sources.save(
            _source_meta(
                row,
                name=plan.rename if plan.rename is not None else row.name,
                timezone=plan.timezone if plan.timezone is not None else row.timezone,
                stamp=stamp,
            )
        )


def _recover_rename_conflict(
    *,
    uow: UnitOfWork,
    store: CalendarStore,
    source_id: str,
    collection: str,
    current_name: str,
    current_color: str,
    plan: FeedMetaPlan,
    stamp: str,
    renamed_in_store: bool,
    stats: RunStats | None,
) -> None:
    # Name collision: keep event writes + cursor; roll back displayname.
    if renamed_in_store:
        _proppatch(store, collection, current_name, current_color, stats=stats)
    if plan.timezone is None:
        return
    with uow.begin() as tx:
        row = tx.sources.get(source_id)
        if row is None:
            return
        tx.sources.save(
            _source_meta(row, name=row.name, timezone=plan.timezone, stamp=stamp)
        )
