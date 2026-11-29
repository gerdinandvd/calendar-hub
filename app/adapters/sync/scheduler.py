"""Polls ICS sources on a fixed tick interval."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Protocol

from app.adapters.sync.coordinator import SHUTDOWN_SECONDS
from app.ports.sync import SyncCoordinator

TICK_SECONDS = 10


class _SyncDriver(Protocol):
    def tick(self, now: datetime | None = None) -> list[str]: ...


class Scheduler:
    """One asyncio loop in the process. It does not create sources or change intervals."""

    def __init__(
        self,
        *,
        driver: _SyncDriver | None = None,
        coordinator: SyncCoordinator | None = None,
        interval: float = TICK_SECONDS,
    ) -> None:
        self._driver = driver
        self._coordinator = coordinator
        self.interval = interval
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
        if self._coordinator is not None:
            await asyncio.to_thread(self._coordinator.stop_all, SHUTDOWN_SECONDS)

    async def _loop(self) -> None:
        while not self._loop_stop.is_set():
            try:
                await asyncio.wait_for(self._loop_stop.wait(), timeout=self.interval)
            except TimeoutError:
                self.tick()
