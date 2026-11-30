"""Layer-2 tests for the injectable sync coordinator and scheduler."""

from __future__ import annotations

import asyncio
import threading

import pytest

from app.adapters.sqlite import SqliteUnitOfWork
from app.adapters.sync import InProcessSyncCoordinator, Scheduler
from app.adapters.sync.coordinator import (
    CAPACITY_MESSAGE,
    PROCESS_STOPPED,
    SAVE_MESSAGE,
)
from app.adapters.system import SystemClock
from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    FeedFetchError,
    SyncBusyError,
    SyncStoppedError,
)
from app.domain.types import (
    RunStats,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)


def _seed(engine, source_id: str = "src-1", kind: SourceKind = SourceKind.ICS) -> None:
    uow = SqliteUnitOfWork(engine)
    status = SyncStatus.NA if kind is SourceKind.PRIVATE else SyncStatus.IDLE
    with uow.begin() as tx:
        tx.sources.add(
            SourceRecord(
                id=source_id,
                kind=kind,
                name=f"Feed {source_id}",
                color="#1a73e8",
                collection_path=f"/owner/{source_id}/",
                enabled=True,
                timezone="UTC",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
                poll_seconds=60 if kind is SourceKind.ICS else None,
                ics_url="https://example.com/feed.ics"
                if kind is SourceKind.ICS
                else None,
            )
        )
        tx.sync_states.add(SyncStateRecord(source_id=source_id, status=status))


def test_acquire_and_background_share_per_source_lock(db_engine) -> None:
    _seed(db_engine)
    uow = SqliteUnitOfWork(db_engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=SystemClock())

    with coordinator.acquire("src-1"):
        with pytest.raises(SyncBusyError):
            with coordinator.acquire("src-1", wait=False):
                pass
        with pytest.raises(SyncBusyError):
            coordinator.start_background(
                "src-1", actor="scheduler", work=lambda: RunStats()
            )

    # Background work holds the same lock that MCP writes acquire.
    started = threading.Event()
    release = threading.Event()
    writer_entered = threading.Event()

    def bg_work() -> RunStats:
        started.set()
        release.wait(2)
        return RunStats(seen=1)

    coordinator.start_background("src-1", actor="scheduler", work=bg_work)
    assert started.wait(2)
    writer = threading.Thread(
        target=lambda: _hold_acquire(coordinator, "src-1", writer_entered)
    )
    writer.start()
    assert not writer_entered.wait(0.05)
    release.set()
    assert writer_entered.wait(2)
    writer.join(2)
    assert coordinator.wait_for("src-1", timeout=2) == "ok"


def _hold_acquire(
    coordinator: InProcessSyncCoordinator, source_id: str, flag: threading.Event
) -> None:
    with coordinator.acquire(source_id):
        flag.set()


def test_background_records_ok_and_error_mappings(db_engine) -> None:
    _seed(db_engine)
    uow = SqliteUnitOfWork(db_engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=SystemClock())

    done = threading.Event()

    def ok_work() -> RunStats:
        done.set()
        return RunStats(seen=3, upserted=2, deleted=1)

    coordinator.start_background("src-1", actor="scheduler", work=ok_work)
    assert done.wait(2)
    assert coordinator.wait_for("src-1", timeout=2) == "ok"

    cases = [
        (CapacityError("over"), CAPACITY_MESSAGE),
        (CalendarStoreError("boom"), SAVE_MESSAGE),
        (FeedFetchError("feed_timeout"), "sentence.feed_timeout"),
        (SyncStoppedError("stopped"), PROCESS_STOPPED),
    ]
    for exc, expected in cases:
        finished = threading.Event()

        def _raise(
            error: Exception = exc, flag: threading.Event = finished
        ) -> RunStats:
            flag.set()
            raise error

        coordinator.start_background("src-1", actor="owner", work=_raise)
        assert finished.wait(2)
        assert coordinator.wait_for("src-1", timeout=2) == "error"
        with uow.begin() as tx:
            state = tx.sync_states.get("src-1")
            assert state is not None
            assert state.status is SyncStatus.ERROR
            assert state.last_error_message == expected


def test_stop_all_signals_background_work(db_engine) -> None:
    _seed(db_engine)
    uow = SqliteUnitOfWork(db_engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=SystemClock())
    started = threading.Event()
    release = threading.Event()

    def work() -> RunStats:
        started.set()
        release.wait(2)
        if coordinator.is_stopping():
            return RunStats()
        return RunStats(seen=1)

    coordinator.start_background("src-1", actor="scheduler", work=work)
    assert started.wait(2)
    coordinator.stop_all(timeout=0.05)
    release.set()
    status = coordinator.wait_for("src-1", timeout=2)
    assert status == "error"
    assert coordinator.is_stopping() is True
    coordinator.arm()
    assert coordinator.is_stopping() is False


def test_scheduler_tick_pause_and_shutdown(db_engine) -> None:
    _seed(db_engine)
    uow = SqliteUnitOfWork(db_engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=SystemClock())
    ticks: list[object] = []

    class _Driver:
        def tick(self, now=None) -> list[str]:
            ticks.append(now)
            return ["src-1"]

    scheduler = Scheduler(driver=_Driver(), coordinator=coordinator, interval=60.0)
    assert scheduler.tick() == ["src-1"]
    assert len(ticks) == 1

    async def _run_lifecycle() -> None:
        scheduler.start()
        scheduler.pause()
        await scheduler.shutdown()

    asyncio.run(_run_lifecycle())
    assert coordinator.is_stopping() is True
    assert Scheduler().tick() == []


def test_scheduler_survives_tick_exception(db_engine) -> None:
    _seed(db_engine)
    uow = SqliteUnitOfWork(db_engine)
    coordinator = InProcessSyncCoordinator(uow=uow, clock=SystemClock())
    hits = {"n": 0}

    class _FlakyDriver:
        def tick(self, now=None) -> list[str]:
            hits["n"] += 1
            if hits["n"] == 1:
                raise RuntimeError("db blip")
            return ["src-1"]

    scheduler = Scheduler(driver=_FlakyDriver(), coordinator=coordinator, interval=0.05)

    async def _run_until_second_tick() -> None:
        scheduler.start()
        deadline = asyncio.get_running_loop().time() + 2.0
        while hits["n"] < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        scheduler.pause()
        await scheduler.shutdown()

    asyncio.run(_run_until_second_tick())
    assert hits["n"] >= 2
