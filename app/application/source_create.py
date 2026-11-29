"""Shared create-slot helpers for SourceService."""

from __future__ import annotations

from typing import Any

from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConflictError,
)
from app.domain.sources import MAX_SOURCES
from app.ports.calendar_store import CalendarStore


def ensure_create_slot(tx: Any, name: str) -> None:
    if tx.sources.count() >= MAX_SOURCES:
        raise CapacityError(
            f"You can add at most {MAX_SOURCES} sources.",
            code="max_sources",
            limit=MAX_SOURCES,
        )
    if tx.sources.get_by_name(name) is not None:
        raise ConflictError(
            "That name is already in use.",
            field="name",
            code="name_in_use",
        )


def assert_create_slot(uow: Any, name: str) -> None:
    with uow.begin() as tx:
        ensure_create_slot(tx, name)


def create_collection(store: CalendarStore, path: str, name: str, color: str) -> None:
    try:
        store.create_collection(path, name, color)
    except CalendarStoreError as exc:
        raise CalendarStoreError(
            "The calendar could not be saved.",
            operation="create",
        ) from exc
