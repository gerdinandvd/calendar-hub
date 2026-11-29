"""ASGI wrapper enforcing Bearer PAT auth, IP/token limits, and pre-parse body cap."""

from __future__ import annotations

import json
from collections.abc import Mapping

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.application.agent import AgentService
from app.domain.agent import MAX_BODY
from app.domain.errors import ForbiddenError, RateLimitedError, UnauthorizedError

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class AgentBearerMiddleware:
    """Authenticate Bearer PATs and cap body bytes before MCP parses JSON."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        agent_service: AgentService,
        max_body: int = MAX_BODY,
    ) -> None:
        self.app = app
        self.agent_service = agent_service
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = _header_map(scope)
        client_ip = _client_ip(scope, headers)
        try:
            verified = self.agent_service.authenticate(
                headers.get("authorization"),
                client_ip=client_ip,
                write=False,
            )
        except UnauthorizedError as exc:
            await _json(send, 401, "unauthorized", str(exc))
            return
        except RateLimitedError as exc:
            await _json(send, 429, "rate_limited", str(exc))
            return
        except ForbiddenError as exc:
            await _json(send, 403, "forbidden", str(exc))
            return

        length_error = _check_content_length(headers, self.max_body)
        if length_error is not None:
            status, error, detail = length_error
            await _json(send, status, error, detail)
            return

        next_receive = receive
        if scope.get("method", "").upper() in _BODY_METHODS:
            buffered = await _read_bounded(receive, self.max_body)
            if buffered is None:
                await _json(send, 413, "payload_too_large", "Body is too large.")
                return
            next_receive = _replay_receive(buffered, receive)

        scope.setdefault("state", {})
        scope["state"]["agent_token"] = verified
        await self.app(scope, next_receive, send)


def _header_map(scope: Scope) -> dict[str, str]:
    found: dict[str, str] = {}
    for name, value in scope.get("headers", []):
        key = name.decode("latin-1").lower()
        if key not in found:
            found[key] = value.decode("latin-1")
    return found


def _client_ip(scope: Scope, headers: Mapping[str, str]) -> str:
    forwarded = headers.get("x-forwarded-for", "")
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            return parts[-1]
    client = scope.get("client")
    if isinstance(client, tuple | list) and client:
        return str(client[0])
    return "unknown"


def _check_content_length(
    headers: Mapping[str, str], max_body: int
) -> tuple[int, str, str] | None:
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        size = int(raw)
    except ValueError:
        return 400, "bad_request", "The request is invalid."
    if size < 0:
        return 400, "bad_request", "The request is invalid."
    if size > max_body:
        return 413, "payload_too_large", "Body is too large."
    return None


async def _read_bounded(receive: Receive, max_body: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        if message["type"] != "http.request":
            continue
        chunk = message.get("body", b"")
        if chunk:
            total += len(chunk)
            if total > max_body:
                return None
            chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay_receive(body: bytes, downstream: Receive) -> Receive:
    delivered = False

    async def _receive() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await downstream()

    return _receive


async def _json(send: Send, status: int, error: str, detail: str) -> None:
    body = json.dumps({"error": error, "detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
