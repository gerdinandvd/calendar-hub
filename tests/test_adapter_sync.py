"""Layer-2 tests for the injectable sync coordinator."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.adapters.sync import InProcessSyncCoordinator
from app.adapters.system import SystemClock
from app.domain.errors import SyncBusyError
from app.domain.types import (
    RunStats,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)


def _seed(engine) -> None:
    uow = SqliteUnitOfWork(engine)
    with uow.begin() as tx:
        tx.sources.add(
            SourceRecord(
                id="src-1",
                kind=SourceKind.ICS,
                name="Feed",
                color="#1a73e8",
                collection_path="/owner/ics-src-1/",
                enabled=True,
                timezone="UTC",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
                poll_seconds=60,
                ics_url="https://example.com/feed.ics",
            )
        )
        tx.sync_states.add(SyncStateRecord(source_id="src-1", status=SyncStatus.IDLE))


def test_acquire_excludes_second_nonblocking_caller(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        initialize_schema(engine)
        _seed(engine)
        coordinator = InProcessSyncCoordinator(engine=engine, clock=SystemClock())
        with coordinator.acquire("src-1"):
            with pytest.raises(SyncBusyError):
                with coordinator.acquire("src-1", wait=False):
                    pass
    finally:
        engine.dispose()


def test_run_marks_ok_and_returns_stats(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        initialize_schema(engine)
        _seed(engine)
        coordinator = InProcessSyncCoordinator(engine=engine, clock=SystemClock())

        def work() -> RunStats:
            return RunStats(seen=3, upserted=2, deleted=1)

        stats = coordinator.run("src-1", actor="scheduler", work=work)
        assert stats.upserted == 2
        assert coordinator.wait_for("src-1", timeout=1) == "ok"
    finally:
        engine.dispose()


def test_stop_all_signals_background_work(tmp_path: Path) -> None:
    engine = make_sqlite_engine(tmp_path / "hub.sqlite")
    try:
        initialize_schema(engine)
        _seed(engine)
        coordinator = InProcessSyncCoordinator(engine=engine, clock=SystemClock())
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
        coordinator.stop_all(timeout=1)
        release.set()
        status = coordinator.wait_for("src-1", timeout=2)
        assert status in {"error", "ok"}
        assert coordinator.is_stopping() is True
        coordinator.arm()
        assert coordinator.is_stopping() is False
    finally:
        engine.dispose()


def test_module_globals_removed_from_runner() -> None:
    import app.sync.runner as runner

    for name in ("_GUARD", "_SLOTS", "_INFLIGHT", "_STOP", "_FINAL"):
        assert not hasattr(runner, name)
    assert hasattr(runner, "get_coordinator")
    assert hasattr(runner, "set_coordinator")
