"""Polls ICS sources."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db.models import Source, SyncState
from app.domain.ics_sync import select_due_source_ids
from app.domain.types import (
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)
from app.radicale.client import RadicaleClient
from app.sync.runner import SHUTDOWN_SECONDS, stop_runs

TICK_SECONDS = 10


class _SyncDriver(Protocol):
    def tick(self, now: datetime | None = None) -> list[str]: ...


class Scheduler:
    """One asyncio loop in the process. It does not create sources or change intervals."""

    def __init__(
        self,
        engine: Engine,
        radicale: RadicaleClient,
        interval: float = TICK_SECONDS,
        *,
        driver: _SyncDriver | None = None,
    ) -> None:
        self.engine = engine
        self.radicale = radicale
        self.interval = interval
        self._driver = driver
        self._loop_stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    def pause(self) -> None:
        self._loop_stop.set()

    def tick(self, now: datetime | None = None) -> list[str]:
        if self._driver is not None:
            return self._driver.tick(now)
        return []

    async def shutdown(self) -> None:
        self._loop_stop.set()
        if self._task is not None:
            await self._task
        await asyncio.to_thread(stop_runs, self.engine, SHUTDOWN_SECONDS)

    async def _loop(self) -> None:
        while not self._loop_stop.is_set():
            try:
                await asyncio.wait_for(self._loop_stop.wait(), timeout=self.interval)
            except TimeoutError:
                self.tick()


def due_source_ids(engine: Engine, now: datetime) -> list[str]:
    """Compatibility wrapper used by existing ICS tests."""

    moment = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    with Session(engine) as session:
        rows = session.scalars(
            select(Source).order_by(Source.created_at, Source.id)
        ).all()
        sources: list[SourceRecord] = []
        states: dict[str, SyncStateRecord] = {}
        for row in rows:
            if row.kind not in {"private", "ics"}:
                continue
            sources.append(
                SourceRecord(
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
            )
            state = session.get(SyncState, row.id)
            if state is not None:
                states[row.id] = SyncStateRecord(
                    source_id=state.source_id,
                    status=SyncStatus(state.status),
                    cursor=state.cursor,
                    last_started_at=state.last_started_at,
                    last_success_at=state.last_success_at,
                    last_error_at=state.last_error_at,
                    last_error_message=state.last_error_message,
                    events_seen=state.events_seen,
                    events_upserted=state.events_upserted,
                    events_deleted=state.events_deleted,
                )
    return select_due_source_ids(sources, states, moment)
