"""Shared FastAPI dependencies. Explicit actor return; no ContextVar."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from app.access import json_error
from app.domain.errors import ForbiddenError, RateLimitedError, UnauthorizedError
from app.domain.types import VerifiedToken


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            return parts[-1]
    if request.client is not None:
        return request.client.host
    return "unknown"


def require_agent(
    request: Request, *, write: bool = False
) -> VerifiedToken | JSONResponse:
    try:
        return request.app.state.agent_service.authenticate(
            request.headers.get("authorization"),
            client_ip=_client_ip(request),
            write=write,
        )
    except UnauthorizedError as exc:
        return json_error(401, "unauthorized", str(exc))
    except RateLimitedError as exc:
        return json_error(429, "rate_limited", str(exc))
    except ForbiddenError as exc:
        return json_error(403, "forbidden", str(exc))
