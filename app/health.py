"""SQLite, Radicale, backup heartbeats, and free disk."""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.engine import Engine

from app.config import Settings
from app.domain.errors import CalendarStoreError
from app.ports.calendar_store import CalendarStore
from app.ports.system import Clock

logger = logging.getLogger("app")

STAMP = "%Y-%m-%dT%H:%M:%SZ"
HEARTBEAT_SECONDS = 60
LITESTREAM_MAX_AGE = timedelta(minutes=5)
KOPIA_MAX_AGE = timedelta(hours=8)

RADICALE_ERROR = "sentence.radicale"
LITESTREAM_ERROR = "sentence.litestream"
KOPIA_ERROR = "sentence.backup"


def report(
    engine: Engine,
    radicale: CalendarStore,
    settings: Settings,
    clock: Clock,
    now: datetime | None = None,
) -> dict[str, object]:
    """One reading of the health section. HTTP stays 200 when a part is unhealthy."""

    moment = _utc(now if now is not None else clock.now())
    sqlite_status = _sqlite_status(engine)
    radicale_ok = _radicale_ok(radicale)
    litestream_at, litestream_ok = _stamp_status(
        settings.litestream_heartbeat_path,
        moment,
        LITESTREAM_MAX_AGE,
    )
    kopia_at, kopia_ok = _stamp_status(
        settings.kopia_status_path,
        moment,
        KOPIA_MAX_AGE,
    )
    return {
        "sqlite": sqlite_status,
        "radicale": "ok" if radicale_ok else "error",
        "radicale_error": "" if radicale_ok else RADICALE_ERROR,
        "litestream": "ok" if litestream_ok else "error",
        "litestream_at": litestream_at,
        "litestream_error": "" if litestream_ok else LITESTREAM_ERROR,
        "kopia": "ok" if kopia_ok else "error",
        "kopia_at": kopia_at,
        "kopia_error": "" if kopia_ok else KOPIA_ERROR,
        "disk_free_bytes": _disk_free(settings.sqlite_path),
    }


def write_heartbeat(settings: Settings) -> None:
    """Copy the Litestream status time into the heartbeat file. Never writes the current time."""

    status_name = settings.litestream_status_path
    beat_name = settings.litestream_heartbeat_path
    if not status_name or not beat_name:
        return
    stamp = read_stamp(Path(status_name))
    if stamp is None:
        return
    path = Path(beat_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(stamp + "\n", encoding="utf-8")
    temporary.replace(path)


def read_stamp(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    line = text.strip().splitlines()[0] if text.strip() else ""
    parsed = _parse(line)
    if parsed is None:
        return None
    return parsed.strftime(STAMP)


class Heartbeat:
    """Writes the Litestream heartbeat once a minute while the process runs."""

    def __init__(
        self,
        settings: Settings,
        *,
        interval: float = HEARTBEAT_SECONDS,
    ) -> None:
        self.settings = settings
        self.interval = interval
        self._loop_stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        self._loop_stop.set()
        if self._task is not None:
            await self._task

    async def _loop(self) -> None:
        while not self._loop_stop.is_set():
            try:
                write_heartbeat(self.settings)
            except Exception:
                logger.error("heartbeat_error")
            try:
                await asyncio.wait_for(self._loop_stop.wait(), timeout=self.interval)
            except TimeoutError:
                continue


def _sqlite_status(engine: Engine) -> str:
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
    except Exception:
        logger.error("sqlite_error")
        return "error"
    return "ok"


def _radicale_ok(radicale: CalendarStore) -> bool:
    try:
        return radicale.reachable()
    except CalendarStoreError:
        return False


def _stamp_status(
    path_name: str, now: datetime, limit: timedelta
) -> tuple[str | None, bool]:
    if not path_name:
        return None, False
    stamp = read_stamp(Path(path_name))
    if stamp is None:
        return None, False
    parsed = _parse(stamp)
    if parsed is None or now - parsed > limit:
        return stamp, False
    return stamp, True


def _disk_free(sqlite_path: Path) -> int:
    try:
        return int(shutil.disk_usage(sqlite_path.parent).free)
    except OSError:
        logger.error("disk_error")
        return 0


def _parse(stamp: str) -> datetime | None:
    try:
        return datetime.strptime(stamp.strip(), STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def _utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)
