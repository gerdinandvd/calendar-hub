"""ICS sync use-cases. Domain + ports + Settings only."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

import app.domain.ics_sync as ics_domain
from app.application.ics_sync_apply import apply_deletes, apply_feed_meta, write_upserts
from app.config import Settings
from app.domain.agent import uid_from_href
from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    FeedFetchError,
    NotFoundError,
    SecretKeyError,
    SyncBusyError,
    SyncStoppedError,
    ValidationError,
)
from app.domain.ics_sync import (
    dump_cursor,
    load_cursor,
    plan_snapshot,
    select_due_source_ids,
)
from app.domain.sources import KIND_STYLES, STATUS_LABELS, KindStyle
from app.domain.types import (
    ImportResult,
    NotModified,
    RunStats,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)
from app.ports.calendar_store import CalendarStore
from app.ports.feed import FeedFetcher
from app.ports.repositories import (
    MappingRepository,
    SecretStore,
    SourceRepository,
    SyncStateRepository,
    TokenRepository,
)
from app.ports.sync import SyncCoordinator
from app.ports.system import AuditLogger, Cipher, Clock

# Stored on sync_states; UI present() maps sentence.* keys.
_PROCESS_STOPPED = "sentence.process_stopped"


class _Transaction(Protocol):
    sources: SourceRepository
    mappings: MappingRepository
    sync_states: SyncStateRepository
    tokens: TokenRepository
    secrets: SecretStore


class _UnitOfWorkGateway(Protocol):
    def begin(self) -> AbstractContextManager[_Transaction]: ...


@dataclass(frozen=True)
class SyncStatusView:
    id: str
    name: str
    kind: str
    kind_label: str
    status: str
    status_label: str
    last_success_at: str | None
    last_error_at: str | None
    last_error_message: str | None
    events_seen: int | None
    events_upserted: int | None
    events_deleted: int | None


class IcsSyncService:
    """ICS feed import, manual sync, and scheduler tick."""

    def __init__(
        self,
        uow: _UnitOfWorkGateway,
        calendar_store: CalendarStore,
        feed_fetcher: FeedFetcher,
        coordinator: SyncCoordinator,
        clock: Clock,
        audit: AuditLogger,
        settings: Settings,
        cipher: Cipher | None = None,
    ) -> None:
        self._uow = uow
        self._store = calendar_store
        self._fetcher = feed_fetcher
        self._coordinator = coordinator
        self._clock = clock
        self._audit = audit
        self._settings = settings
        self._cipher = cipher

    def import_source(self, source_id: str) -> ImportResult:
        if self._coordinator.is_stopping():
            raise SyncStoppedError()
        with self._uow.begin() as tx:
            row = tx.sources.get(source_id)
            state = tx.sync_states.get(source_id)
            if row is None or state is None:
                raise FeedFetchError("feed_fetch")
            if row.kind is not SourceKind.ICS:
                raise ValidationError(
                    "Sync is not used for this source.",
                    code="sync_not_supported",
                )
            timezone_name = row.timezone
            url = row.ics_url or ""
            allow_http = row.ics_allow_http
            cursor_raw = state.cursor
            collection = row.collection_path
            cipher_text = tx.secrets.get_ics_authorization(source_id)
        authorization = self._decrypt(cipher_text)
        try:
            loaded = self._fetcher.fetch(
                url,
                allow_http=allow_http,
                authorization=authorization,
                cursor=load_cursor(cursor_raw),
                source_timezone=timezone_name,
            )
        except FeedFetchError:
            raise
        if isinstance(loaded, NotModified):
            return ImportResult(RunStats(), None, False)
        if self._coordinator.is_stopping():
            raise SyncStoppedError()
        stats = self._apply_snapshot(
            source_id,
            collection,
            loaded.objects,
            stop=self._coordinator.is_stopping,
        )
        if self._coordinator.is_stopping():
            raise SyncStoppedError(stats=stats)
        apply_feed_meta(
            uow=self._uow,
            store=self._store,
            clock=self._clock,
            source_id=source_id,
            collection=collection,
            cal_name=loaded.cal_name,
            cal_timezone=loaded.cal_timezone,
            stats=stats,
        )
        return ImportResult(
            stats,
            dump_cursor(loaded.etag, loaded.last_modified),
            True,
        )

    def reset_stuck_running(self) -> int:
        """Mark abandoned running syncs as error so they become due again.

        Call from process startup before the scheduler starts. Safe when the
        scheduler is disabled in tests — expose this callable rather than
        relying on lifespan alone.
        """

        stamp = self._clock.utc_stamp()
        reset = 0
        with self._uow.begin() as tx:
            for state in tx.sync_states.list_all():
                if state.status is not SyncStatus.RUNNING:
                    continue
                tx.sync_states.save(
                    replace(
                        state,
                        status=SyncStatus.ERROR,
                        last_error_at=stamp,
                        last_error_message=_PROCESS_STOPPED,
                    )
                )
                reset += 1
        return reset

    def start_sync(self, source_id: str, *, actor: str = "owner") -> None:
        def prepare() -> None:
            with self._uow.begin() as tx:
                row = tx.sources.get(source_id)
            if row is None:
                raise NotFoundError("Not found.")
            if row.kind is not SourceKind.ICS:
                raise ValidationError(
                    "Sync is not used for this source.",
                    code="sync_not_supported",
                )
            if not row.enabled:
                raise ValidationError(
                    "Sync is turned off for this source.",
                    code="sync_disabled",
                )

        def work() -> ImportResult:
            return self.import_source(source_id)

        try:
            self._coordinator.start_background(
                source_id, actor=actor, work=work, prepare=prepare
            )
        except SyncBusyError:
            raise

    def due_source_ids(self, now: datetime | None = None) -> list[str]:
        moment = now if now is not None else self._clock.now()
        with self._uow.begin() as tx:
            sources = tx.sources.list_all()
            states = {row.source_id: row for row in tx.sync_states.list_all()}
        return select_due_source_ids(sources, states, moment)

    def tick(self, now: datetime | None = None) -> list[str]:
        started: list[str] = []
        for source_id in self.due_source_ids(now):
            try:
                self.start_sync(source_id, actor="scheduler")
            except (SyncBusyError, ValidationError, NotFoundError):
                continue
            started.append(source_id)
        return started

    def list_sync_status(self) -> list[SyncStatusView]:
        with self._uow.begin() as tx:
            sources = tx.sources.list_all()
            states = {row.source_id: row for row in tx.sync_states.list_all()}
        views: list[SyncStatusView] = []
        for row in sources:
            state = states.get(row.id)
            views.append(self._status_view(row, state))
        return views

    def rebind_store(self, calendar_store: CalendarStore) -> None:
        self._store = calendar_store

    def rebind_fetcher(self, feed_fetcher: FeedFetcher) -> None:
        self._fetcher = feed_fetcher

    def _decrypt(self, cipher_text: str | None) -> str | None:
        if not cipher_text:
            return None
        if self._cipher is None:
            raise FeedFetchError("feed_fetch")
        try:
            return self._cipher.decrypt(cipher_text)
        except SecretKeyError as exc:
            raise FeedFetchError("feed_fetch") from exc

    def _apply_snapshot(
        self,
        source_id: str,
        collection: str,
        objects: tuple,
        *,
        stop: Callable[[], bool],
    ) -> RunStats:
        stats = RunStats(seen=len(objects))
        try:
            hrefs = self._store.list_event_hrefs(collection)
        except CalendarStoreError as exc:
            raise CalendarStoreError(
                "The calendar could not be saved.",
                operation="count",
                stats=stats,
            ) from exc
        live = len(hrefs)
        occupied = frozenset(uid_from_href(href) for href in hrefs)
        with self._uow.begin() as tx:
            existing = tx.mappings.list_for_source(source_id)
        plan = plan_snapshot(
            source_id,
            collection,
            objects,
            existing,
            live_count=live,
            max_events=ics_domain.MAX_EVENTS,
            occupied_ical_uids=occupied,
        )
        cancel = threading.Event()

        def should_stop() -> bool:
            return stop() or cancel.is_set()

        try:
            written = write_upserts(
                uow=self._uow,
                store=self._store,
                clock=self._clock,
                source_id=source_id,
                collection=collection,
                items=list(plan.to_upsert),
                stop=should_stop,
                cancel=cancel,
            )
            stats.upserted += written
        except (SyncStoppedError, CalendarStoreError, CapacityError) as exc:
            if getattr(exc, "stats", None) is None:
                exc.stats = stats  # type: ignore[attr-defined]
            raise
        if plan.capacity_exceeded:
            raise CapacityError(
                "This calendar already has 20000 events.",
                code="max_events",
                limit=ics_domain.MAX_EVENTS,
                stats=stats,
            )
        if should_stop():
            raise SyncStoppedError(stats=stats)
        deleted = apply_deletes(
            uow=self._uow,
            store=self._store,
            clock=self._clock,
            collection=collection,
            items=list(plan.to_delete),
            stop=should_stop,
        )
        stats.deleted += deleted
        return stats

    def _status_view(
        self, row: SourceRecord, state: SyncStateRecord | None
    ) -> SyncStatusView:
        style = KIND_STYLES.get(
            row.kind.value,
            KindStyle(row.color, row.color, row.kind.value),
        )
        if row.kind is SourceKind.PRIVATE:
            status = SyncStatus.NA.value
            private = True
        else:
            status = (state.status if state is not None else SyncStatus.IDLE).value
            private = False
        return SyncStatusView(
            id=row.id,
            name=row.name,
            kind=row.kind.value,
            kind_label=style.label,
            status=status,
            status_label=STATUS_LABELS.get(status, status),
            last_success_at=None if private or state is None else state.last_success_at,
            last_error_at=None if private or state is None else state.last_error_at,
            last_error_message=(
                None if private or state is None else state.last_error_message
            ),
            events_seen=None if private or state is None else state.events_seen,
            events_upserted=(
                None if private or state is None else state.events_upserted
            ),
            events_deleted=None if private or state is None else state.events_deleted,
        )
