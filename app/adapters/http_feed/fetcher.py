"""Bounded HTTP GET for ICS feeds with SSRF policy."""

from __future__ import annotations

import http.client
import socket
import ssl
import time
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit

from app.adapters.http_feed.ssrf import resolve_and_check, same_origin_for_auth
from app.domain.errors import CalendarParseError, FeedFetchError
from app.domain.ical import parse_feed
from app.domain.types import FeedCursor, FeedSnapshot, NotModified

MAX_BYTES = 20 * 1024 * 1024
TIMEOUT_SECONDS = 30.0
MAX_REDIRECTS = 5
REDIRECTS = frozenset({301, 302, 303, 307, 308})


class HttpFeedFetcher:
    """Fetch one ICS feed. Body is parsed only after a complete bounded read."""

    def __init__(
        self,
        *,
        default_timeout: float = TIMEOUT_SECONDS,
        max_bytes: int = MAX_BYTES,
        resolver: Callable[[str], list[str]] | None = None,
        host_addresses: Callable[[str], list[str]] | None = None,
        allow_private_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self.default_timeout = default_timeout
        self.max_bytes = max_bytes
        self._resolver = resolver
        # host_addresses bypasses SSRF (tests only). Production leaves this None.
        self._host_addresses = host_addresses
        self._allow_private_hosts = frozenset(
            host.strip().lower() for host in allow_private_hosts if host.strip()
        )

    def fetch(
        self,
        url: str,
        *,
        allow_http: bool,
        authorization: str | None,
        cursor: FeedCursor | None,
        source_timezone: str,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> FeedSnapshot | NotModified:
        if authorization and any(char in authorization for char in "\r\n"):
            raise FeedFetchError("feed_fetch")
        budget = self.default_timeout if timeout is None else timeout
        limit = self.max_bytes if max_bytes is None else max_bytes
        started = time.monotonic()
        current = _check_url(url, allow_http)
        origin = current
        auth = authorization
        auth_allowed = True
        hops = 0
        while True:
            left = _remaining(started, budget)
            status, headers, body = self._once(
                current,
                _headers(current, origin, auth if auth_allowed else None, cursor),
                left,
                limit,
                deadline=started + budget,
            )
            if status in REDIRECTS:
                hops += 1
                location = headers.get("location")
                if hops > MAX_REDIRECTS or not location:
                    raise FeedFetchError("feed_fetch")
                nxt = urljoin(current, location.strip())
                if urlsplit(nxt).scheme.lower() != urlsplit(origin).scheme.lower():
                    raise FeedFetchError("feed_fetch")
                current = _check_url(nxt, allow_http)
                if auth_allowed and not same_origin_for_auth(origin, current):
                    # Permanently drop Authorization for the rest of the chain,
                    # even if a later hop returns to the original origin.
                    auth_allowed = False
                    auth = None
                continue
            if status == 304:
                return NotModified()
            if status != 200:
                raise FeedFetchError("feed_fetch")
            try:
                text = body.decode("utf-8-sig")
                feed = parse_feed(text, source_timezone)
            except (UnicodeError, CalendarParseError) as exc:
                raise FeedFetchError("feed_read") from exc
            return FeedSnapshot(
                objects=feed.objects,
                etag=_clean(headers.get("etag")),
                last_modified=_clean(headers.get("last-modified")),
                cal_name=feed.cal_name,
                cal_timezone=feed.cal_timezone,
            )

    def _once(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
        *,
        deadline: float,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise FeedFetchError("feed_fetch")
        try:
            if self._host_addresses is not None:
                addresses = self._host_addresses(parsed.hostname)
            else:
                addresses = resolve_and_check(
                    parsed.hostname,
                    resolver=self._resolver,
                    allow_private_hosts=self._allow_private_hosts,
                )
        except ValueError as exc:
            raise FeedFetchError("feed_fetch") from exc
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError as exc:
            raise FeedFetchError("feed_fetch") from exc
        host_header = parsed.hostname
        if parsed.port is not None:
            host_header = f"{parsed.hostname}:{parsed.port}"
        request_headers = {**headers, "Host": host_header}
        last_error: FeedFetchError | None = None
        for address in addresses:
            left = max(0.0, deadline - time.monotonic())
            if left <= 0:
                raise FeedFetchError("feed_timeout")
            try:
                return _request_pinned(
                    parsed.scheme,
                    address,
                    port,
                    target,
                    request_headers,
                    timeout=min(timeout, left),
                    max_bytes=max_bytes,
                    server_hostname=parsed.hostname,
                    deadline=deadline,
                )
            except FeedFetchError as exc:
                last_error = exc
                if exc.args and exc.args[0] in {"feed_timeout", "feed_size"}:
                    raise
        if last_error is not None:
            raise last_error
        raise FeedFetchError("feed_fetch")


def _remaining(started: float, budget: float) -> float:
    left = budget - (time.monotonic() - started)
    if left <= 0:
        raise FeedFetchError("feed_timeout")
    return left


def _headers(
    url: str,
    origin: str,
    authorization: str | None,
    cursor: FeedCursor | None,
) -> dict[str, str]:
    headers = {
        "Accept": "text/calendar, text/plain, */*",
        "User-Agent": "Calendar-Hub",
    }
    if authorization and same_origin_for_auth(origin, url):
        headers["Authorization"] = authorization
    if cursor is not None and cursor.etag:
        headers["If-None-Match"] = cursor.etag
    if cursor is not None and cursor.last_modified:
        headers["If-Modified-Since"] = cursor.last_modified
    return headers


def _check_url(url: str, allow_http: bool) -> str:
    text = url.strip()
    if not text or any(char in text for char in "\r\n\t "):
        raise FeedFetchError("feed_fetch")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if parsed.username or parsed.password or not parsed.hostname:
        raise FeedFetchError("feed_fetch")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise FeedFetchError("feed_fetch") from exc
    if scheme == "https" or (scheme == "http" and allow_http):
        return text
    raise FeedFetchError("feed_fetch")


def _request_pinned(
    scheme: str,
    address: str,
    port: int,
    target: str,
    headers: dict[str, str],
    *,
    timeout: float,
    max_bytes: int,
    server_hostname: str,
    deadline: float,
) -> tuple[int, dict[str, str], bytes]:
    left = max(0.0, deadline - time.monotonic())
    if left <= 0:
        raise FeedFetchError("feed_timeout")
    connection = _open_connection(
        scheme, address, port, min(timeout, left), server_hostname
    )
    try:
        try:
            connection.request("GET", target, headers=headers)
            response = connection.getresponse()
            status = response.status
            found = {name.lower(): value for name, value in response.getheaders()}
            if status in REDIRECTS or status == 304:
                response.read(65536)
                return status, found, b""
            if status != 200:
                response.read(65536)
                return status, found, b""
            payload = _read_limited(response, max_bytes, deadline=deadline)
        except FeedFetchError:
            raise
        except TimeoutError as exc:
            raise FeedFetchError("feed_timeout") from exc
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise FeedFetchError("feed_fetch") from exc
    finally:
        connection.close()
    return status, found, payload


def _open_connection(
    scheme: str,
    address: str,
    port: int,
    timeout: float,
    server_hostname: str,
) -> http.client.HTTPConnection:
    if scheme != "https":
        return http.client.HTTPConnection(address, port, timeout=timeout)
    context = ssl.create_default_context()
    connection = http.client.HTTPSConnection(
        address,
        port,
        timeout=timeout,
        context=context,
    )

    def connect() -> None:
        sock = socket.create_connection((address, port), timeout)
        connection.sock = context.wrap_socket(sock, server_hostname=server_hostname)

    connection.connect = connect  # type: ignore[method-assign]
    return connection


def _read_limited(
    response: http.client.HTTPResponse, max_bytes: int, *, deadline: float
) -> bytes:
    declared = response.getheader("Content-Length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError as exc:
            raise FeedFetchError("feed_fetch") from exc
        if size > max_bytes:
            raise FeedFetchError("feed_size")
    chunks: list[bytes] = []
    total = 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise FeedFetchError("feed_timeout")
        _set_socket_timeout(response, left)
        try:
            # Small reads so a slow drip cannot fill a large buffer past the budget.
            chunk = response.read(512)
        except TimeoutError as exc:
            raise FeedFetchError("feed_timeout") from exc
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise FeedFetchError("feed_size")
        chunks.append(chunk)
    return b"".join(chunks)


def _set_socket_timeout(response: http.client.HTTPResponse, timeout: float) -> None:
    sock = getattr(response, "fp", None)
    raw = getattr(sock, "raw", None) if sock is not None else None
    real = getattr(raw, "_sock", None) if raw is not None else None
    if real is not None and hasattr(real, "settimeout"):
        real.settimeout(max(timeout, 0.001))


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text or any(char in text for char in "\r\n"):
        return None
    return text
