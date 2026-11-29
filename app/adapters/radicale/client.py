"""CalDAV CalendarStore with connection pooling, REPORT query, and multiget."""

from __future__ import annotations

import base64
import html
import http.client
import logging
import queue
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from app.domain.errors import CalendarStoreError

logger = logging.getLogger("app")

_STATUS = re.compile(r"HTTP/\d\.\d\s+(\d{3})")
_HREF = re.compile(
    rb"<(?:[\w.-]+:)?href\b[^>]*>([^<]*)</(?:[\w.-]+:)?href>",
    re.IGNORECASE,
)
_CALENDAR_DATA = re.compile(
    rb"<(?:[\w.-]+:)?calendar-data\b[^>]*>(.*?)</(?:[\w.-]+:)?calendar-data>",
    re.IGNORECASE | re.DOTALL,
)
_DEFAULT_POOL_SIZE = 4


class RadicaleCalendarStore:
    """Creates, renames, and deletes collections for the internal account."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        pool_size: int = _DEFAULT_POOL_SIZE,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self._pool: queue.LifoQueue[http.client.HTTPConnection | None] = (
            queue.LifoQueue(maxsize=max(pool_size, 1))
        )
        for _ in range(max(pool_size, 1)):
            self._pool.put(None)

    def close(self) -> None:
        while True:
            try:
                connection = self._pool.get_nowait()
            except queue.Empty:
                break
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass

    def create_collection(self, path: str, display_name: str, color: str) -> None:
        parent = _parent_path(path)
        if parent:
            self._request("MKCOL", parent, None, ok={200, 201, 204, 405, 409})
        self._request("MKCALENDAR", path, _mkcalendar_body(display_name), ok={200, 201})
        try:
            self.update_properties(path, display_name, color)
        except CalendarStoreError:
            try:
                self._request("DELETE", path, None, ok={200, 202, 204, 404})
            except CalendarStoreError:
                logger.error("radicale_error method=DELETE status=cleanup")
            raise

    def update_properties(self, path: str, display_name: str, color: str) -> None:
        self._request(
            "PROPPATCH",
            path,
            _proppatch_body(display_name, color),
            ok={200, 207},
            check_propstat=True,
        )

    def delete_collection(self, path: str) -> None:
        self._request("DELETE", path, None, ok={200, 202, 204, 404})

    def put_event(self, path: str, body: bytes, *, fresh: bool = False) -> None:
        status = self._put(path, body, None if fresh else self._lookup_etag(path))
        if status == 412:
            status = self._put(path, body, self._lookup_etag(path))
        if status not in {200, 201, 204}:
            logger.error("radicale_error method=PUT status=%s", status)
            raise CalendarStoreError("The calendar could not be saved.")

    def delete_event(self, path: str) -> None:
        self._request("DELETE", path, None, ok={200, 202, 204, 404})

    def get_event(self, path: str) -> bytes | None:
        status, _headers, payload = self._call("GET", path, None)
        if status == 404:
            return None
        if status != 200:
            logger.error("radicale_error method=GET status=%s", status)
            raise CalendarStoreError("The calendar could not be saved.")
        return payload

    def reachable(self) -> bool:
        try:
            status, _headers, _payload = self._call(
                "PROPFIND",
                "/",
                _event_count_body(),
                depth="0",
                timeout=2,
            )
        except CalendarStoreError:
            return False
        return status in {200, 207}

    def count_events(self, path: str) -> int:
        return len(self.list_event_hrefs(path))

    def list_event_hrefs(self, path: str) -> list[str]:
        status, _headers, payload = self._call(
            "PROPFIND",
            path,
            _event_count_body(),
            depth="1",
        )
        if status not in {200, 207}:
            logger.error("radicale_error method=PROPFIND status=%s", status)
            raise CalendarStoreError("The calendar could not be saved.")
        return _list_ics_hrefs(payload, path)

    def query_events(
        self,
        path: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[tuple[str, bytes]]:
        body = _calendar_query_body(start, end)
        status, _headers, payload = self._call(
            "REPORT",
            path,
            body,
            depth="1",
            content_type="application/xml; charset=utf-8",
        )
        if status not in {200, 207}:
            logger.error("radicale_error method=REPORT status=%s", status)
            raise CalendarStoreError("The calendar could not be saved.")
        return _parse_calendar_responses(payload, path)

    def multiget_events(self, path: str, hrefs: list[str]) -> list[tuple[str, bytes]]:
        if not hrefs:
            return []
        body = _calendar_multiget_body(hrefs)
        status, _headers, payload = self._call(
            "REPORT",
            path,
            body,
            depth="1",
            content_type="application/xml; charset=utf-8",
        )
        if status not in {200, 207}:
            logger.error("radicale_error method=REPORT status=%s", status)
            raise CalendarStoreError("The calendar could not be saved.")
        return _parse_calendar_responses(payload, path)

    def _lookup_etag(self, path: str) -> str | None:
        status, headers, _payload = self._call("GET", path, None)
        if status == 404:
            return None
        if status != 200:
            logger.error("radicale_error method=GET status=%s", status)
            raise CalendarStoreError("The calendar could not be saved.")
        return headers.get("etag")

    def _put(self, path: str, body: bytes, etag: str | None) -> int:
        status, _headers, _payload = self._call(
            "PUT",
            path,
            body,
            content_type="text/calendar; charset=utf-8",
            if_match=etag,
        )
        return status

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        *,
        ok: set[int],
        check_propstat: bool = False,
    ) -> None:
        status, _headers, payload = self._call(method, path, body)
        if status not in ok or (check_propstat and _propstat_failed(payload)):
            logger.error("radicale_error method=%s status=%s", method, status)
            raise CalendarStoreError("The calendar could not be saved.")

    def _call(
        self,
        method: str,
        path: str,
        body: bytes | None,
        *,
        content_type: str | None = None,
        if_match: str | None = None,
        depth: str | None = None,
        timeout: float = 10,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = self._headers(
            body, content_type=content_type, if_match=if_match, depth=depth
        )
        try:
            return self._pooled_request(method, path, body, headers, timeout)
        except CalendarStoreError:
            raise
        except OSError:
            logger.error("radicale_error method=%s status=none", method)
            raise CalendarStoreError("The calendar could not be saved.") from None

    def _headers(
        self,
        body: bytes | None,
        *,
        content_type: str | None,
        if_match: str | None,
        depth: str | None,
    ) -> dict[str, str]:
        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode(
            "ascii"
        )
        headers = {"Authorization": f"Basic {token}", "Connection": "keep-alive"}
        if body is not None:
            headers["Content-Type"] = content_type or "application/xml; charset=utf-8"
        if if_match:
            headers["If-Match"] = if_match
        if depth:
            headers["Depth"] = depth
        return headers

    def _pooled_request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "http" or not parsed.hostname:
            logger.error("radicale_error method=%s status=none", method)
            raise CalendarStoreError("The calendar could not be saved.")
        port = parsed.port or 80
        connection = self._acquire(parsed.hostname, port, timeout)
        try:
            try:
                return self._exchange(connection, method, path, body, headers)
            except (OSError, http.client.HTTPException):
                self._discard(connection)
                connection = self._new_connection(parsed.hostname, port, timeout)
                try:
                    return self._exchange(connection, method, path, body, headers)
                except (OSError, http.client.HTTPException):
                    self._discard(connection)
                    connection = None
                    logger.error("radicale_error method=%s status=none", method)
                    raise CalendarStoreError(
                        "The calendar could not be saved."
                    ) from None
        finally:
            self._release(connection)

    def _exchange(
        self,
        connection: http.client.HTTPConnection,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        payload = response.read()
        status = response.status
        found = {name.lower(): value for name, value in response.getheaders()}
        return status, found, payload

    def _acquire(
        self, hostname: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        connection = self._pool.get()
        if connection is None:
            return self._new_connection(hostname, port, timeout)
        connection.timeout = timeout
        return connection

    def _release(self, connection: http.client.HTTPConnection | None) -> None:
        self._pool.put(connection)

    def _discard(self, connection: http.client.HTTPConnection | None) -> None:
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def _new_connection(
        self, hostname: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(hostname, port, timeout=timeout)


def _parent_path(path: str) -> str:
    trimmed = path.strip("/")
    if "/" not in trimmed:
        return ""
    return f"/{trimmed.rsplit('/', 1)[0]}/"


def _mkcalendar_body(display_name: str) -> bytes:
    safe_name = escape(display_name)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<C:mkcalendar xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        "<D:set><D:prop>"
        f"<D:displayname>{safe_name}</D:displayname>"
        "</D:prop></D:set></C:mkcalendar>"
    )
    return xml.encode("utf-8")


def _proppatch_body(display_name: str, color: str) -> bytes:
    safe_name = escape(display_name)
    safe_color = escape(color)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:propertyupdate xmlns:D="DAV:" xmlns:A="http://apple.com/ns/ical/">'
        "<D:set><D:prop>"
        f"<D:displayname>{safe_name}</D:displayname>"
        f"<A:calendar-color>{safe_color}</A:calendar-color>"
        "</D:prop></D:set></D:propertyupdate>"
    )
    return xml.encode("utf-8")


def _event_count_body() -> bytes:
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/></D:prop></D:propfind>'
    )
    return xml.encode("utf-8")


def _format_caldav_time(value: datetime) -> str:
    moment = (
        value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    )
    return moment.strftime("%Y%m%dT%H%M%SZ")


def _calendar_query_body(start: datetime | None, end: datetime | None) -> bytes:
    time_range = ""
    if start is not None or end is not None:
        attrs: list[str] = []
        if start is not None:
            attrs.append(f'start="{_format_caldav_time(start)}"')
        if end is not None:
            attrs.append(f'end="{_format_caldav_time(end)}"')
        time_range = f"<C:time-range {' '.join(attrs)}/>"
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
        '<C:filter><C:comp-filter name="VCALENDAR">'
        f'<C:comp-filter name="VEVENT">{time_range}</C:comp-filter>'
        "</C:comp-filter></C:filter>"
        "</C:calendar-query>"
    )
    return xml.encode("utf-8")


def _calendar_multiget_body(hrefs: list[str]) -> bytes:
    href_xml = "".join(f"<D:href>{escape(href)}</D:href>" for href in hrefs)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
        f"{href_xml}"
        "</C:calendar-multiget>"
    )
    return xml.encode("utf-8")


def _list_ics_hrefs(payload: bytes, collection: str) -> list[str]:
    prefix = collection if collection.endswith("/") else f"{collection}/"
    found: set[str] = set()
    for raw in _HREF.findall(payload):
        text = raw.decode("utf-8", errors="replace").strip()
        path = urlsplit(text).path or text
        if not path.startswith("/"):
            path = prefix + path.lstrip("/")
        if path.startswith(prefix) and path.lower().endswith(".ics"):
            found.add(path)
    return sorted(found)


_RESPONSE = re.compile(
    rb"<(?:[\w.-]+:)?response\b[^>]*>(.*?)</(?:[\w.-]+:)?response>",
    re.IGNORECASE | re.DOTALL,
)


def _parse_calendar_responses(
    payload: bytes, collection: str
) -> list[tuple[str, bytes]]:
    prefix = collection if collection.endswith("/") else f"{collection}/"
    results: list[tuple[str, bytes]] = []
    for block in _RESPONSE.findall(payload):
        href_match = _HREF.search(block)
        data_match = _CALENDAR_DATA.search(block)
        if href_match is None or data_match is None:
            continue
        text = href_match.group(1).decode("utf-8", errors="replace").strip()
        path = urlsplit(text).path or text
        if not path.startswith("/"):
            path = prefix + path.lstrip("/")
        calendar = _decode_calendar_data(data_match.group(1))
        if not calendar:
            continue
        results.append((path, calendar))
    return results


def _decode_calendar_data(raw: bytes) -> bytes:
    stripped = raw.strip()
    if stripped.startswith(b"<![CDATA[") and stripped.endswith(b"]]>"):
        return stripped[9:-3].strip()
    if not stripped:
        return b""
    text = html.unescape(stripped.decode("utf-8", errors="replace")).strip()
    return text.encode("utf-8")


def _propstat_failed(payload: bytes) -> bool:
    text = payload.decode("utf-8", errors="replace")
    return any(int(match) >= 400 for match in _STATUS.findall(text))
