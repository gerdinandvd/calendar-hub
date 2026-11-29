"""Agent HTTP API v1 (scheduled for removal in Phase 7)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.access import json_error
from app.api.deps import require_agent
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

router = APIRouter(prefix="/api/agent/v1")


def _agent_service(request: Request):
    return request.app.state.agent_service


@router.get("/calendars", response_model=None)
def calendars(request: Request) -> dict | JSONResponse:
    auth = require_agent(request)
    if isinstance(auth, JSONResponse):
        return auth
    try:
        return {"calendars": _agent_service(request).list_calendars(actor=auth)}
    except DomainError as exc:
        return _domain_error(exc)


@router.get("/events", response_model=None)
def events(
    request: Request,
    q: str | None = None,
    to: str | None = None,
    calendars: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    fields: str | None = None,
) -> dict | JSONResponse:
    auth = require_agent(request)
    if isinstance(auth, JSONResponse):
        return auth
    calendar_ids = (
        [part for part in calendars.split(",") if part.strip()] if calendars else None
    )
    window_from = request.query_params.get("from")
    try:
        return _agent_service(request).list_or_search_events(
            actor=auth,
            mode="list",
            q=q,
            window_from=window_from,
            window_to=to,
            calendars=calendar_ids,
            limit=limit,
            cursor=cursor,
            fields=fields,
        )
    except DomainError as exc:
        return _domain_error(exc)


@router.get("/events/{event_id}", response_model=None)
def read_event(
    request: Request, event_id: str, fields: str | None = None
) -> dict | JSONResponse:
    auth = require_agent(request)
    if isinstance(auth, JSONResponse):
        return auth
    try:
        return _agent_service(request).get_event(
            actor=auth, event_id=event_id, fields=fields
        )
    except DomainError as exc:
        return _domain_error(exc)


@router.post("/events", response_model=None)
async def post_event(request: Request) -> dict | JSONResponse:
    auth = require_agent(request, write=True)
    if isinstance(auth, JSONResponse):
        return auth
    payload = await _json_body(request)
    if isinstance(payload, JSONResponse):
        return payload
    try:
        return _agent_service(request).create_event(actor=auth, payload=payload)
    except DomainError as exc:
        return _domain_error(exc)


@router.patch("/events/{event_id}", response_model=None)
async def patch_event(request: Request, event_id: str) -> dict | JSONResponse:
    auth = require_agent(request, write=True)
    if isinstance(auth, JSONResponse):
        return auth
    payload = await _json_body(request)
    if isinstance(payload, JSONResponse):
        return payload
    try:
        return _agent_service(request).update_event(
            actor=auth, event_id=event_id, payload=payload
        )
    except DomainError as exc:
        return _domain_error(exc)


@router.delete("/events/{event_id}", response_model=None)
def remove_event(
    request: Request, event_id: str, confirm_token: str | None = None
) -> dict | JSONResponse:
    auth = require_agent(request, write=True)
    if isinstance(auth, JSONResponse):
        return auth
    try:
        return _agent_service(request).delete_event(
            actor=auth, event_id=event_id, confirm_token=confirm_token
        )
    except DomainError as exc:
        return _domain_error(exc)


def _domain_error(exc: DomainError) -> JSONResponse:
    if isinstance(exc, UnauthorizedError):
        return json_error(401, "unauthorized", str(exc) or "Authentication required.")
    if isinstance(exc, ForbiddenError):
        return json_error(403, "forbidden", str(exc) or "Missing required scope.")
    if isinstance(exc, NotFoundError):
        return json_error(404, "not_found", str(exc) or "Not found.")
    if isinstance(exc, SyncBusyError):
        return json_error(409, "sync_running", "A sync is already running.")
    if isinstance(exc, (ValidationError, CapacityError)):
        return json_error(422, "invalid_request", str(exc) or "The input is invalid.")
    if isinstance(exc, RateLimitedError):
        return json_error(
            429, "rate_limited", str(exc) or "Too many requests for this token."
        )
    if isinstance(exc, (CalendarStoreError, CalendarParseError, SecretKeyError)):
        return json_error(
            500, "internal_error", str(exc) or "The calendar could not be read."
        )
    return json_error(500, "internal_error", "Something went wrong.")


async def _json_body(request: Request) -> object | JSONResponse:
    header = request.headers.get("content-length")
    if header is not None:
        try:
            if int(header) > MAX_BODY:
                return json_error(413, "payload_too_large", "Body is too large.")
        except ValueError:
            return json_error(400, "bad_request", "The request is invalid.")
    body = await request.body()
    if len(body) > MAX_BODY:
        return json_error(413, "payload_too_large", "Body is too large.")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return json_error(422, "invalid_request", "The input is invalid.")
