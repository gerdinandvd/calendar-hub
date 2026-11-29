"""Mutation requirements, security headers, and error responses. No stack trace to the client."""

import logging
from collections.abc import Mapping
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
_VALID_SCHEMES = frozenset({"http", "https"})

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (b"content-security-policy", CONTENT_SECURITY_POLICY.encode("ascii")),
)

_STATUS = {
    400: ("bad_request", "The request is invalid."),
    403: ("forbidden", "Cross-origin requests are not allowed."),
    404: ("not_found", "Not found."),
    405: ("method_not_allowed", "This method is not allowed."),
    415: ("unsupported_media_type", "Content-Type must be application/json."),
    422: ("invalid_request", "The input is invalid."),
    500: ("internal_error", "Something went wrong."),
}


def json_error(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, "detail": detail})


def _status_body(status: int) -> tuple[str, str]:
    if status in _STATUS:
        return _STATUS[status]
    return ("http_error", "The request failed.")


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def _is_mcp(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def _json_content_type(value: str) -> bool:
    media = value.split(";", 1)[0].strip().lower()
    return media == "application/json"


def _header_map(scope: Scope) -> dict[str, str]:
    found: dict[str, str] = {}
    for name, value in scope.get("headers", []):
        key = name.decode("latin-1").lower()
        if key not in found:
            found[key] = value.decode("latin-1")
    return found


def _with_security_headers(message: Message) -> Message:
    if message["type"] != "http.response.start":
        return message
    existing = list(message.get("headers", []))
    present = {name.lower() for name, _ in existing}
    for name, value in SECURITY_HEADERS:
        if name not in present:
            existing.append((name, value))
    return {**message, "headers": existing}


def _effective_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _parse_origin(raw: str) -> tuple[str, str, int] | None:
    if not raw or raw.lower() == "null":
        return None
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if (
        scheme not in _VALID_SCHEMES
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    try:
        port = _effective_port(scheme, parsed.port)
    except ValueError:
        return None
    return scheme, parsed.hostname.lower(), port


def _request_origin(
    scope: Scope, headers: Mapping[str, str]
) -> tuple[str, str, int] | None:
    host = headers.get("host", "").strip()
    if not host:
        return None
    forwarded = headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    scheme = (
        forwarded
        if forwarded in _VALID_SCHEMES
        else str(scope.get("scheme", "http")).lower()
    )
    if scheme not in _VALID_SCHEMES:
        return None
    return _parse_origin(f"{scheme}://{host}")


def _origin_matches(origin: str, scope: Scope, headers: Mapping[str, str]) -> bool:
    parsed_origin = _parse_origin(origin)
    expected = _request_origin(scope, headers)
    if parsed_origin is None or expected is None:
        return False
    return parsed_origin == expected


def _forbidden(path: str) -> Response:
    error, detail = _STATUS[403]
    if _is_api(path):
        return json_error(403, error, detail)
    return PlainTextResponse(detail, status_code=403)


class MutationGuard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message = _with_security_headers(message)
            await send(message)

        if scope["method"] in UNSAFE_METHODS:
            rejection = _reject_mutation(scope, _header_map(scope))
            if rejection is not None:
                await rejection(scope, receive, send_wrapper)
                return

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if started:
                raise
            path = scope.get("path", "")
            logging.getLogger("app").error("internal_error path=%s", path)
            error, detail = _STATUS[500]
            if _is_api(path):
                response: Response = json_error(500, error, detail)
            else:
                response = PlainTextResponse(detail, status_code=500)
            await response(scope, receive, send_wrapper)


def _reject_mutation(scope: Scope, headers: Mapping[str, str]) -> Response | None:
    path = scope["path"]
    if _is_mcp(path):
        return None
    fetch_site = headers.get("sec-fetch-site", "").strip().lower()
    if fetch_site and fetch_site not in _ALLOWED_FETCH_SITES:
        return _forbidden(path)
    origin = headers.get("origin", "").strip()
    if origin and not _origin_matches(origin, scope, headers):
        return _forbidden(path)
    if _is_api(path):
        if not _json_content_type(headers.get("content-type", "")):
            return json_error(415, "unsupported_media_type", _STATUS[415][1])
        return None
    if not headers.get("hx-request", "").strip():
        return PlainTextResponse(_hx_detail(), status_code=400)
    return None


def _hx_detail() -> str:
    return "This action requires the HX-Request header."


def install_access(app: FastAPI) -> None:
    app.add_middleware(MutationGuard)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception(request: Request, exc: StarletteHTTPException) -> Response:
        error, detail = _status_body(exc.status_code)
        if _is_api(request.url.path):
            return json_error(exc.status_code, error, detail)
        return PlainTextResponse(detail, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        request: Request, _exc: RequestValidationError
    ) -> Response:
        error, detail = _STATUS[422]
        if _is_api(request.url.path):
            return json_error(422, error, detail)
        return PlainTextResponse(detail, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, _exc: Exception) -> Response:
        logging.getLogger("app").error("internal_error path=%s", request.url.path)
        error, detail = _STATUS[500]
        if _is_api(request.url.path):
            return json_error(500, error, detail)
        return PlainTextResponse(detail, status_code=500)
