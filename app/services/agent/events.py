"""Legacy agent event facade delegating to AgentService."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy.engine import Engine

from app.adapters.sqlite import SqliteUnitOfWork
from app.adapters.sync import InProcessSyncCoordinator
from app.adapters.system import (
    InMemoryConfirmStore,
    InMemoryRateLimiter,
    StructuredAuditLogger,
    SystemClock,
)
from app.application.agent import AgentService
from app.config import Settings
from app.domain.errors import (
    DomainError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    UnauthorizedError,
    ValidationError,
)
from app.domain.types import VerifiedToken
from app.ports.calendar_store import CalendarStore
from app.services.agent.types import (
    AgentError,
    forbidden,
    internal,
    invalid,
    not_found,
    rate_limited,
)

_LEGACY_ACTOR = VerifiedToken(
    id="legacy",
    name="legacy",
    scopes=frozenset({"calendars:read", "calendars:write"}),
)


def _service(engine: Engine, radicale: Any, confirm_store: Any = None) -> AgentService:
    clock = SystemClock()
    audit = StructuredAuditLogger()
    return AgentService(
        uow=cast(Any, SqliteUnitOfWork(engine)),
        calendar_store=cast(CalendarStore, radicale),
        coordinator=InProcessSyncCoordinator(engine=engine, clock=clock, audit=audit),
        clock=clock,
        audit=audit,
        settings=Settings.from_env(),
        token_rates=InMemoryRateLimiter(),
        failed_auth_rates=InMemoryRateLimiter(),
        confirm_store=confirm_store or InMemoryConfirmStore(clock=clock),
    )


def _wrap(exc: DomainError) -> AgentError:
    if isinstance(exc, UnauthorizedError):
        return AgentError(401, "unauthorized", str(exc))
    if isinstance(exc, ForbiddenError):
        return forbidden(str(exc))
    if isinstance(exc, NotFoundError):
        return not_found(str(exc))
    if isinstance(exc, ValidationError):
        return invalid(str(exc))
    if isinstance(exc, RateLimitedError):
        return rate_limited()
    return internal(str(exc))


def list_or_search_events(
    engine: Engine,
    radicale: Any,
    *,
    mode: str,
    q: str | None,
    window_from: str | None,
    window_to: str | None,
    calendars: list[str] | None,
    limit: int | None,
    cursor: str | None,
    fields: str | None,
) -> dict | AgentError:
    try:
        return _service(engine, radicale).list_or_search_events(
            actor=_LEGACY_ACTOR,
            mode=mode,
            q=q,
            window_from=window_from,
            window_to=window_to,
            calendars=calendars,
            limit=limit,
            cursor=cursor,
            fields=fields,
        )
    except DomainError as exc:
        return _wrap(exc)


def get_event(
    engine: Engine,
    radicale: Any,
    event_id: str,
    *,
    fields: str | None = None,
) -> dict | AgentError:
    try:
        return _service(engine, radicale).get_event(
            actor=_LEGACY_ACTOR, event_id=event_id, fields=fields
        )
    except DomainError as exc:
        return _wrap(exc)


def create_event(engine: Engine, radicale: Any, payload: object) -> dict | AgentError:
    try:
        return _service(engine, radicale).create_event(
            actor=_LEGACY_ACTOR, payload=payload
        )
    except DomainError as exc:
        return _wrap(exc)


def update_event(
    engine: Engine, radicale: Any, event_id: str, payload: object
) -> dict | AgentError:
    try:
        return _service(engine, radicale).update_event(
            actor=_LEGACY_ACTOR, event_id=event_id, payload=payload
        )
    except DomainError as exc:
        return _wrap(exc)


def delete_event_flow(
    engine: Engine,
    radicale: Any,
    confirm_store: Any,
    event_id: str,
    confirm_token: str | None,
) -> dict | AgentError:
    store = getattr(confirm_store, "_store", confirm_store)
    try:
        return _service(engine, radicale, confirm_store=store).delete_event(
            actor=_LEGACY_ACTOR,
            event_id=event_id,
            confirm_token=confirm_token,
        )
    except DomainError as exc:
        return _wrap(exc)
