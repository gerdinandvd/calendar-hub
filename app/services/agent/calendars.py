"""Legacy calendar listing facade delegating to SqliteUnitOfWork."""

from __future__ import annotations

from sqlalchemy.engine import Engine

from app.adapters.sqlite import SqliteUnitOfWork
from app.domain.agent import WRITABLE_KINDS


def list_agent_calendars(engine: Engine) -> list[dict]:
    with SqliteUnitOfWork(engine).begin() as tx:
        rows = [row for row in tx.sources.list_all() if row.enabled]
    return [
        {
            "id": row.id,
            "name": row.name,
            "kind": row.kind.value,
            "timezone": row.timezone,
            "writable": row.kind in WRITABLE_KINDS,
        }
        for row in rows
    ]
