"""Shared create/update helpers for SourceService."""

from __future__ import annotations

from collections.abc import Callable

from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConflictError,
    NotFoundError,
)
from app.domain.sources import MAX_SOURCES
from app.ports.calendar_store import CalendarStore
from app.ports.repositories import Transaction, UnitOfWork


def ensure_create_slot(tx: Transaction, name: str) -> None:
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


def assert_create_slot(uow: UnitOfWork, name: str) -> None:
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


def with_create_rollback[T](
    path: str, drop: Callable[[str], None], work: Callable[[], T]
) -> T:
    """Run create persistence; drop the CalDAV collection on any failure."""

    try:
        return work()
    except (CapacityError, ConflictError):
        drop(path)
        raise
    except Exception:
        drop(path)
        raise


def with_rename_rollback[T](
    *,
    renamed: bool,
    restore: Callable[[], None],
    work: Callable[[], T],
) -> T:
    """Run post-rename persistence; restore CalDAV display name on failure."""

    try:
        return work()
    except (NotFoundError, ConflictError):
        if renamed:
            restore()
        raise
    except Exception:
        if renamed:
            restore()
        raise


def rename_collection(
    *,
    uow: UnitOfWork,
    store: CalendarStore,
    source_id: str,
    path: str,
    color: str,
    new_name: str,
) -> None:
    with uow.begin() as tx:
        other = tx.sources.get_by_name(new_name)
        if other is not None and other.id != source_id:
            raise ConflictError(
                "That name is already in use.",
                field="name",
                code="name_in_use",
            )
    try:
        store.update_properties(path, new_name, color)
    except CalendarStoreError as exc:
        raise CalendarStoreError(
            "The calendar could not be saved.",
            operation="update",
        ) from exc
