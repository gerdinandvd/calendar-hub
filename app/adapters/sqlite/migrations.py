"""Startup DDL for the fresh SQLite schema."""

from __future__ import annotations

from sqlalchemy.engine import Engine

from app.adapters.sqlite.models import Base


def initialize_schema(engine: Engine) -> None:
    """Create control-plane tables. Safe to call on every boot."""

    Base.metadata.create_all(engine)
