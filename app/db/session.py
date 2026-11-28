"""SQLite engine in WAL mode, without a schema."""

import os
from pathlib import Path

from sqlalchemy.engine import Engine

from app.adapters.sqlite.engine import make_sqlite_engine


def sqlite_path() -> Path:
    return Path(os.environ.get("HUB_SQLITE_PATH", "hub.sqlite"))


def make_engine(path: Path | None = None) -> Engine:
    db_path = sqlite_path() if path is None else path
    return make_sqlite_engine(db_path)
