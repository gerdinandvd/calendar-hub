"""Sync run per source: one slot, one thread, and the status row."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.adapters.sync.coordinator import (
    PROCESS_STOPPED,
    SHUTDOWN_SECONDS,
    InProcessSyncCoordinator,
)
from app.db.models import Source, SyncState
from app.log import log_mutation
from app.radicale.client import RadicaleClient
from app.sync import ics, webhook
from app.sync.apply import SAVE_MESSAGE, ImportResult, RunError, RunStats, Stopped
from app.sync.webhook import Delete, Upsert

_PULL_KINDS = frozenset({"ics"})

_coordinator: InProcessSyncCoordinator | None = None


class SlotBusy(Exception):
    """Another run holds this source and the caller chose not to wait."""


class SyncRejected(Exception):
    def __init__(self, status: int, error: str, detail: str) -> None:
        self.status = status
        self.error = error
        self.detail = detail


class SyncFailed(Exception):
    def __init__(self, message: str, stats: RunStats | None = None) -> None:
        self.message = message
        self.stats = stats or RunStats()


def set_coordinator(coordinator: InProcessSyncCoordinator) -> None:
    global _coordinator
    _coordinator = coordinator


def get_coordinator() -> InProcessSyncCoordinator:
    global _coordinator
    if _coordinator is None:
        _coordinator = InProcessSyncCoordinator()
    return _coordinator


def run_source(
    engine: Engine,
    source_id: str,
    *,
    actor: str,
    work: Callable[[], RunStats],
    wait: bool = True,
) -> RunStats:
    coordinator = get_coordinator()
    coordinator.bind_engine(engine)
    lock = coordinator.slot(source_id)
    if not lock.acquire(blocking=wait):
        raise SlotBusy()
    run_id = str(uuid.uuid4())
    started = coordinator.now()
    try:
        try:
            try:
                coordinator.mark_running(source_id, started)
            except Exception as exc:
                message = getattr(exc, "message", SAVE_MESSAGE)
                raise SyncFailed(message) from None
            stats = work()
            if coordinator.is_stopping():
                raise SyncFailed(PROCESS_STOPPED, stats)
            coordinator.mark_ok(source_id, stats)
        except Stopped as exc:
            coordinator.mark_error(source_id, PROCESS_STOPPED)
            _log(actor, source_id, run_id, started, "error", exc.stats)
            raise SyncFailed(PROCESS_STOPPED, exc.stats) from None
        except RunError as exc:
            coordinator.mark_error(source_id, exc.message)
            _log(actor, source_id, run_id, started, "error", exc.stats)
            raise SyncFailed(exc.message, exc.stats) from None
        except SyncFailed as exc:
            coordinator.mark_error(source_id, exc.message)
            _log(actor, source_id, run_id, started, "error", exc.stats)
            raise
        except Exception:
            failed = SyncFailed(SAVE_MESSAGE)
            coordinator.mark_error(source_id, failed.message)
            _log(actor, source_id, run_id, started, "error", failed.stats)
            raise failed from None
        _log(actor, source_id, run_id, started, "ok", stats)
        return stats
    finally:
        lock.release()


def run_webhook(
    engine: Engine,
    radicale: RadicaleClient,
    source: dict,
    command: Upsert | Delete,
) -> RunStats:
    def work() -> RunStats:
        return webhook.apply(engine, radicale, source, command)

    return run_source(engine, source["id"], actor="webhook", work=work, wait=True)


def arm() -> None:
    """Allow runs again. The process calls this when it starts."""

    get_coordinator().arm()


def start_sync(
    engine: Engine,
    radicale: RadicaleClient,
    source_id: str,
    *,
    actor: str,
) -> None:
    """Mark the source running and return. The import continues in the background."""

    coordinator = get_coordinator()
    coordinator.bind_engine(engine)
    _require_pull(engine, source_id)
    lock = coordinator.try_acquire(source_id)
    if lock is None:
        raise SlotBusy()
    try:
        _require_pull(engine, source_id)
        try:
            coordinator.mark_running(source_id, coordinator.now())
        except Exception as exc:
            message = getattr(exc, "message", SAVE_MESSAGE)
            raise SyncFailed(message) from None
        _spawn(lock, engine, radicale, source_id, actor)
    except Exception:
        lock.release()
        raise


def stop_runs(engine: Engine, timeout: float = SHUTDOWN_SECONDS) -> None:
    """Wait for background runs, then mark any run that is still going."""

    coordinator = get_coordinator()
    coordinator.bind_engine(engine)
    coordinator.stop_all(timeout)


def wait_for(engine: Engine, source_id: str, timeout: float = 5) -> str:
    coordinator = get_coordinator()
    coordinator.bind_engine(engine)
    return coordinator.wait_for(source_id, timeout)


def _require_pull(engine: Engine, source_id: str) -> None:
    with Session(engine) as session:
        row = session.get(Source, source_id)
        state = session.get(SyncState, source_id)
    if row is None:
        raise SyncRejected(404, "not_found", "sentence.not_found")
    if row.kind not in _PULL_KINDS:
        raise SyncRejected(422, "sync_not_supported", "sentence.sync_unused")
    if row.enabled != 1:
        raise SyncRejected(422, "sync_disabled", "sentence.sync_off")
    if state is not None and state.status == "running":
        raise SlotBusy()


def _spawn(
    lock: threading.Lock,
    engine: Engine,
    radicale: RadicaleClient,
    source_id: str,
    actor: str,
) -> None:
    coordinator = get_coordinator()
    thread = threading.Thread(
        target=_background,
        args=(lock, engine, radicale, source_id, actor),
        name=f"sync-{source_id}",
        daemon=True,
    )
    coordinator.register_inflight(source_id, thread)
    thread.start()


def _background(
    lock: threading.Lock,
    engine: Engine,
    radicale: RadicaleClient,
    source_id: str,
    actor: str,
) -> None:
    coordinator = get_coordinator()
    run_id = str(uuid.uuid4())
    started = coordinator.now()
    stats = RunStats()
    outcome = "error"
    try:
        try:
            result = _import_pull(engine, radicale, source_id)
            stats = result.stats
            with coordinator.final_lock():
                if coordinator.is_stopping():
                    coordinator.mark_error(source_id, PROCESS_STOPPED)
                else:
                    coordinator.mark_ok(
                        source_id,
                        stats,
                        cursor=result.cursor,
                        save_cursor=result.save_cursor,
                    )
                    outcome = "ok"
        except Stopped as exc:
            stats = exc.stats
            with coordinator.final_lock():
                coordinator.mark_error(source_id, PROCESS_STOPPED)
        except RunError as exc:
            stats = exc.stats
            with coordinator.final_lock():
                message = PROCESS_STOPPED if coordinator.is_stopping() else exc.message
                coordinator.mark_error(source_id, message)
        except Exception:
            with coordinator.final_lock():
                message = PROCESS_STOPPED if coordinator.is_stopping() else SAVE_MESSAGE
                coordinator.mark_error(source_id, message)
        _log(actor, source_id, run_id, started, outcome, stats)
    finally:
        coordinator.clear_inflight(source_id, threading.current_thread())
        lock.release()


def _import_pull(
    engine: Engine, radicale: RadicaleClient, source_id: str
) -> ImportResult:
    coordinator = get_coordinator()
    if coordinator.is_stopping():
        raise Stopped()
    with Session(engine) as session:
        row = session.get(Source, source_id)
        state = session.get(SyncState, source_id)
        if row is None or state is None:
            raise RunError("sentence.feed_fetch")
        kind = row.kind
    if kind != "ics":
        raise RunError("sentence.sync_unused")
    return ics.import_source(engine, radicale, source_id, stop=coordinator.is_stopping)


def _log(
    actor: str,
    source_id: str,
    run_id: str,
    started: str,
    outcome: str,
    stats: RunStats,
) -> None:
    log_mutation(
        actor=actor,
        source_id=source_id,
        message=(
            f"run_id={run_id} outcome={outcome} started_at={started} "
            f"finished_at={get_coordinator().now()} events_seen={stats.seen} "
            f"events_upserted={stats.upserted} events_deleted={stats.deleted}"
        ),
    )
