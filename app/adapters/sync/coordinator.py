"""Injectable per-source sync coordinator. No module-level locks."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.adapters.sqlite.models import SyncStateRow
from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    FeedFetchError,
    SecretKeyError,
    SyncBusyError,
    SyncStoppedError,
)
from app.domain.types import ImportResult, RunStats
from app.log import log_mutation
from app.ports.system import AuditLogger, Clock

SHUTDOWN_SECONDS = 30
PROCESS_STOPPED = "sentence.process_stopped"
SAVE_MESSAGE = "sentence.event_saved"
CAPACITY_MESSAGE = "sentence.capacity"
_FEED_MESSAGES = {
    "feed_fetch": "sentence.feed_fetch",
    "feed_timeout": "sentence.feed_timeout",
    "feed_size": "sentence.feed_size",
    "feed_read": "sentence.feed_read",
}


class _StatsLike(Protocol):
    seen: int
    upserted: int
    deleted: int


class InProcessSyncCoordinator:
    """Per-source exclusion used by ICS sync and MCP writes."""

    def __init__(
        self,
        *,
        engine: Engine | None = None,
        clock: Clock | None = None,
        audit: AuditLogger | None = None,
    ) -> None:
        self._engine = engine
        self._clock = clock
        self._audit = audit
        self._guard = threading.Lock()
        self._slots: dict[str, threading.Lock] = {}
        self._inflight: dict[str, threading.Thread] = {}
        self._stop = threading.Event()
        self._final = threading.Lock()

    def bind_engine(self, engine: Engine) -> None:
        self._engine = engine

    def acquire(
        self, source_id: str, *, wait: bool = True
    ) -> AbstractContextManager[None]:
        return self._acquire(source_id, wait=wait)

    @contextmanager
    def _acquire(self, source_id: str, *, wait: bool = True) -> Iterator[None]:
        lock = self._slot(source_id)
        if not lock.acquire(blocking=wait):
            raise SyncBusyError()
        try:
            yield
        finally:
            lock.release()

    def start_background(
        self,
        source_id: str,
        *,
        actor: str,
        work: Callable[[], ImportResult | RunStats],
    ) -> None:
        lock = self._slot(source_id)
        if not lock.acquire(blocking=False):
            raise SyncBusyError()
        try:
            if self._engine is not None:
                self._mark_running(source_id, self._now())
            self._spawn(lock, source_id, actor, work)
        except Exception:
            lock.release()
            raise

    def run(
        self,
        source_id: str,
        *,
        actor: str,
        work: Callable[[], ImportResult | RunStats],
        wait: bool = True,
    ) -> RunStats:
        lock = self._slot(source_id)
        if not lock.acquire(blocking=wait):
            raise SyncBusyError()
        run_id = str(uuid.uuid4())
        started = self._now()
        try:
            if self._engine is not None:
                self._mark_running(source_id, started)
            try:
                outcome = work()
                stats, cursor, save_cursor = _unpack(outcome)
                if self._stop.is_set():
                    raise SyncStoppedError(PROCESS_STOPPED, stats=stats)
                if self._engine is not None:
                    self._mark_ok(
                        source_id, stats, cursor=cursor, save_cursor=save_cursor
                    )
            except SyncStoppedError as exc:
                stats = _stats_from(exc)
                if self._engine is not None:
                    self._mark_error(source_id, PROCESS_STOPPED)
                self._log(actor, source_id, run_id, started, "error", stats)
                raise
            except Exception as exc:
                message = _message_for(exc)
                stats = _stats_from(exc)
                if self._engine is not None:
                    self._mark_error(source_id, message)
                self._log(actor, source_id, run_id, started, "error", stats)
                raise
            self._log(actor, source_id, run_id, started, "ok", stats)
            return stats
        finally:
            lock.release()

    def is_stopping(self) -> bool:
        return self._stop.is_set()

    def arm(self) -> None:
        self._stop.clear()

    def stop_all(self, timeout: float | None = None) -> None:
        limit = SHUTDOWN_SECONDS if timeout is None else timeout
        self._stop.set()
        with self._guard:
            threads = list(self._inflight.items())
        deadline = time.monotonic() + limit
        for _source_id, thread in threads:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                thread.join(remaining)
        if self._engine is None:
            return
        with self._final:
            with self._guard:
                alive = [
                    source_id
                    for source_id, thread in self._inflight.items()
                    if thread.is_alive()
                ]
            for source_id in alive:
                self._mark_error(source_id, PROCESS_STOPPED)

    def wait_for(self, source_id: str, timeout: float = 5) -> str:
        if self._engine is None:
            raise RuntimeError("coordinator engine is not bound")
        deadline = time.monotonic() + timeout
        while True:
            with Session(self._engine) as session:
                state = session.get(SyncStateRow, source_id)
                status = "" if state is None else state.status
            if status != "running":
                return status
            if time.monotonic() >= deadline:
                raise TimeoutError
            time.sleep(0.01)

    def try_acquire(self, source_id: str) -> threading.Lock | None:
        """Non-blocking slot take for legacy start_sync; caller must release."""

        lock = self._slot(source_id)
        if not lock.acquire(blocking=False):
            return None
        return lock

    def acquire_lock(self, source_id: str, *, wait: bool = True) -> threading.Lock:
        lock = self._slot(source_id)
        if not lock.acquire(blocking=wait):
            raise SyncBusyError()
        return lock

    def register_inflight(self, source_id: str, thread: threading.Thread) -> None:
        with self._guard:
            self._inflight[source_id] = thread

    def clear_inflight(self, source_id: str, thread: threading.Thread) -> None:
        with self._guard:
            if self._inflight.get(source_id) is thread:
                self._inflight.pop(source_id, None)

    def final_lock(self) -> threading.Lock:
        return self._final

    def _spawn(
        self,
        lock: threading.Lock,
        source_id: str,
        actor: str,
        work: Callable[[], ImportResult | RunStats],
    ) -> None:
        thread = threading.Thread(
            target=self._background,
            args=(lock, source_id, actor, work),
            name=f"sync-{source_id}",
            daemon=True,
        )
        self.register_inflight(source_id, thread)
        thread.start()

    def _background(
        self,
        lock: threading.Lock,
        source_id: str,
        actor: str,
        work: Callable[[], ImportResult | RunStats],
    ) -> None:
        run_id = str(uuid.uuid4())
        started = self._now()
        stats: RunStats = RunStats()
        outcome = "error"
        try:
            try:
                result = work()
                stats, cursor, save_cursor = _unpack(result)
                with self._final:
                    if self._stop.is_set():
                        if self._engine is not None:
                            self._mark_error(source_id, PROCESS_STOPPED)
                    else:
                        if self._engine is not None:
                            self._mark_ok(
                                source_id,
                                stats,
                                cursor=cursor,
                                save_cursor=save_cursor,
                            )
                        outcome = "ok"
            except Exception as exc:
                stats = _stats_from(exc, stats)
                message = PROCESS_STOPPED if self._stop.is_set() else _message_for(exc)
                with self._final:
                    if self._engine is not None:
                        self._mark_error(source_id, message)
            self._log(actor, source_id, run_id, started, outcome, stats)
        finally:
            self.clear_inflight(source_id, threading.current_thread())
            lock.release()

    def _slot(self, source_id: str) -> threading.Lock:
        with self._guard:
            lock = self._slots.get(source_id)
            if lock is None:
                lock = threading.Lock()
                self._slots[source_id] = lock
            return lock

    def _mark_running(self, source_id: str, started: str) -> None:
        assert self._engine is not None
        with Session(self._engine) as session, session.begin():
            state = session.get(SyncStateRow, source_id)
            if state is None or state.status == "na":
                error = SyncStoppedError(PROCESS_STOPPED)
                error.message = "sentence.sync_unused"  # type: ignore[attr-defined]
                raise error
            state.status = "running"
            state.last_started_at = started

    def _mark_ok(
        self,
        source_id: str,
        stats: _StatsLike,
        *,
        cursor: str | None = None,
        save_cursor: bool = False,
    ) -> None:
        assert self._engine is not None
        with Session(self._engine) as session, session.begin():
            state = session.get(SyncStateRow, source_id)
            if state is None or state.status == "na":
                return
            if save_cursor:
                state.cursor = cursor
            state.status = "ok"
            state.last_success_at = self._now()
            state.last_error_message = None
            state.events_seen = stats.seen
            state.events_upserted = stats.upserted
            state.events_deleted = stats.deleted

    def _mark_error(self, source_id: str, message: str) -> None:
        assert self._engine is not None
        with Session(self._engine) as session, session.begin():
            state = session.get(SyncStateRow, source_id)
            if state is None or state.status == "na":
                return
            state.status = "error"
            state.last_error_at = self._now()
            state.last_error_message = message

    def mark_ok(
        self,
        source_id: str,
        stats: _StatsLike,
        *,
        cursor: str | None = None,
        save_cursor: bool = False,
    ) -> None:
        if self._engine is not None:
            self._mark_ok(source_id, stats, cursor=cursor, save_cursor=save_cursor)

    def mark_error(self, source_id: str, message: str) -> None:
        if self._engine is not None:
            self._mark_error(source_id, message)

    def mark_running(self, source_id: str, started: str) -> None:
        if self._engine is not None:
            self._mark_running(source_id, started)

    def slot(self, source_id: str) -> threading.Lock:
        return self._slot(source_id)

    def now(self) -> str:
        return self._now()

    def _log(
        self,
        actor: str,
        source_id: str,
        run_id: str,
        started: str,
        outcome: str,
        stats: _StatsLike,
    ) -> None:
        message = (
            f"run_id={run_id} outcome={outcome} started_at={started} "
            f"finished_at={self._now()} events_seen={stats.seen} "
            f"events_upserted={stats.upserted} events_deleted={stats.deleted}"
        )
        if self._audit is not None:
            self._audit.log_mutation(actor=actor, source_id=source_id, message=message)
            return
        log_mutation(actor=actor, source_id=source_id, message=message)

    def _now(self) -> str:
        if self._clock is not None:
            return self._clock.utc_stamp()
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unpack(outcome: ImportResult | RunStats) -> tuple[RunStats, str | None, bool]:
    if isinstance(outcome, ImportResult):
        return outcome.stats, outcome.cursor, outcome.save_cursor
    return outcome, None, False


def _stats_from(exc: BaseException, fallback: RunStats | None = None) -> RunStats:
    stats = getattr(exc, "stats", None)
    if isinstance(stats, RunStats):
        return stats
    return fallback or RunStats()


def _message_for(exc: BaseException) -> str:
    if isinstance(exc, SyncStoppedError):
        return PROCESS_STOPPED
    if isinstance(exc, CapacityError):
        return CAPACITY_MESSAGE
    if isinstance(exc, CalendarStoreError):
        return SAVE_MESSAGE
    if isinstance(exc, SecretKeyError):
        return "sentence.feed_fetch"
    if isinstance(exc, FeedFetchError):
        key = str(exc) if str(exc) else "feed_fetch"
        return _FEED_MESSAGES.get(key, "sentence.feed_fetch")
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message:
        return message
    return SAVE_MESSAGE
