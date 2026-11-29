"""In-process MCP surface over AgentService. Explicit actor per tool call."""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from app.domain.agent import MAX_BODY
from app.domain.errors import (
    CalendarParseError,
    CalendarStoreError,
    CapacityError,
    DomainError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    SecretKeyError,
    SyncBusyError,
    UnauthorizedError,
    ValidationError,
)
from app.domain.types import VerifiedToken
from app.mcp.runtime import require

mcp = MCPServer(
    name="calendar-hub",
    instructions="Personal calendar hub agent tools. Use hub opaque event ids.",
)


def _domain_error(exc: DomainError) -> dict[str, Any]:
    if isinstance(exc, UnauthorizedError):
        return {
            "error": "unauthorized",
            "detail": str(exc) or "Authentication required.",
            "status": 401,
        }
    if isinstance(exc, ForbiddenError):
        return {
            "error": "forbidden",
            "detail": str(exc) or "Missing required scope.",
            "status": 403,
        }
    if isinstance(exc, NotFoundError):
        return {
            "error": "not_found",
            "detail": str(exc) or "Not found.",
            "status": 404,
        }
    if isinstance(exc, SyncBusyError):
        return {
            "error": "sync_running",
            "detail": "A sync is already running.",
            "status": 409,
        }
    if isinstance(exc, (ValidationError, CapacityError)):
        return {
            "error": "invalid_request",
            "detail": str(exc) or "The input is invalid.",
            "status": 422,
        }
    if isinstance(exc, RateLimitedError):
        return {
            "error": "rate_limited",
            "detail": str(exc) or "Too many requests for this token.",
            "status": 429,
        }
    if isinstance(exc, (CalendarStoreError, CalendarParseError, SecretKeyError)):
        return {
            "error": "internal_error",
            "detail": str(exc) or "The calendar could not be read.",
            "status": 500,
        }
    return {
        "error": "internal_error",
        "detail": "Something went wrong.",
        "status": 500,
    }


def _actor_from_context(ctx: Context | None) -> VerifiedToken | None:
    if ctx is None:
        return None
    try:
        request = ctx.request_context.request
    except (AttributeError, ValueError):
        return None
    state = getattr(request, "state", None)
    token = getattr(state, "agent_token", None)
    if isinstance(token, VerifiedToken):
        return token
    return None


def _unauthorized() -> dict[str, Any]:
    return {
        "error": "unauthorized",
        "detail": "Authentication required.",
        "status": 401,
    }


def _payload_too_large(payload: dict[str, Any]) -> dict[str, Any] | None:
    try:
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return {
            "error": "invalid_request",
            "detail": "The input is invalid.",
            "status": 422,
        }
    if size > MAX_BODY:
        return {
            "error": "payload_too_large",
            "detail": "Body is too large.",
            "status": 413,
        }
    return None


@mcp.tool(name="list_calendars", annotations=ToolAnnotations(read_only_hint=True))
def list_calendars(ctx: Context | None = None) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    try:
        return {"calendars": require().list_calendars(actor=actor)}
    except DomainError as exc:
        return _domain_error(exc)


@mcp.tool(name="list_events", annotations=ToolAnnotations(read_only_hint=True))
def list_events(
    q: str | None = None,
    window_from: str | None = None,
    window_to: str | None = None,
    calendars: list[str] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    fields: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    try:
        return require().list_or_search_events(
            actor=actor,
            mode="list",
            q=q,
            window_from=window_from,
            window_to=window_to,
            calendars=calendars,
            limit=limit,
            cursor=cursor,
            fields=fields,
        )
    except DomainError as exc:
        return _domain_error(exc)


@mcp.tool(name="search_events", annotations=ToolAnnotations(read_only_hint=True))
def search_events(
    q: str,
    window_from: str | None = None,
    window_to: str | None = None,
    calendars: list[str] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    fields: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    try:
        return require().list_or_search_events(
            actor=actor,
            mode="search",
            q=q,
            window_from=window_from,
            window_to=window_to,
            calendars=calendars,
            limit=limit,
            cursor=cursor,
            fields=fields,
        )
    except DomainError as exc:
        return _domain_error(exc)


@mcp.tool(name="get_event", annotations=ToolAnnotations(read_only_hint=True))
def get_event_tool(
    event_id: str,
    fields: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    try:
        return require().get_event(actor=actor, event_id=event_id, fields=fields)
    except DomainError as exc:
        return _domain_error(exc)


@mcp.tool(name="create_event")
def create_event_tool(
    payload: dict[str, Any],
    ctx: Context | None = None,
) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    oversized = _payload_too_large(payload)
    if oversized is not None:
        return oversized
    try:
        return require().create_event(actor=actor, payload=payload)
    except DomainError as exc:
        return _domain_error(exc)


@mcp.tool(name="update_event")
def update_event_tool(
    event_id: str,
    payload: dict[str, Any],
    ctx: Context | None = None,
) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    oversized = _payload_too_large(payload)
    if oversized is not None:
        return oversized
    try:
        return require().update_event(actor=actor, event_id=event_id, payload=payload)
    except DomainError as exc:
        return _domain_error(exc)


@mcp.tool(
    name="delete_event",
    annotations=ToolAnnotations(destructive_hint=True),
)
def delete_event_tool(
    event_id: str,
    confirm_token: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    actor = _actor_from_context(ctx)
    if actor is None:
        return _unauthorized()
    try:
        return require().delete_event(
            actor=actor,
            event_id=event_id,
            confirm_token=confirm_token,
        )
    except DomainError as exc:
        return _domain_error(exc)


def build_mcp_app() -> Any:
    return mcp.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
