"""Layer-2 tests for Radicale CalendarStore REPORT query and multiget."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.adapters.radicale import RadicaleCalendarStore
from app.domain.errors import CalendarStoreError


class _ReportHandler(BaseHTTPRequestHandler):
    calls: list[tuple[str, str, bytes, str | None]] = []

    def do_REPORT(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else b""
        self.calls.append((self.command, self.path, body, self.headers.get("Depth")))
        if b"calendar-multiget" in body:
            payload = (
                b"<?xml version='1.0' encoding='utf-8'?>"
                b"<D:multistatus xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
                b"<D:response><D:href>/owner/one/a.ics</D:href>"
                b"<D:propstat><D:prop><C:calendar-data>"
                b"BEGIN:VCALENDAR\\nEND:VCALENDAR"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"<D:response><D:href>/owner/one/b.ics</D:href>"
                b"<D:propstat><D:prop><C:calendar-data>"
                b"BEGIN:VCALENDAR\\nVEVENT\\nEND:VCALENDAR"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"</D:multistatus>"
            )
        else:
            payload = (
                b"<?xml version='1.0' encoding='utf-8'?>"
                b"<D:multistatus xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
                b"<D:response><D:href>/owner/one/a.ics</D:href>"
                b"<D:propstat><D:prop><C:calendar-data>"
                b"BEGIN:VCALENDAR\\nEND:VCALENDAR"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"</D:multistatus>"
            )
        self.send_response(207)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def _server() -> tuple[ThreadingHTTPServer, str]:
    _ReportHandler.calls = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ReportHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}"


def test_query_events_sends_calendar_query_with_time_range() -> None:
    server, base = _server()
    store = RadicaleCalendarStore(base, "hub", "secret", pool_size=2)
    try:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = datetime(2026, 2, 1, tzinfo=UTC)
        rows = store.query_events("/owner/one/", start=start, end=end)
        assert len(rows) == 1
        assert rows[0][0] == "/owner/one/a.ics"
        method, path, body, depth = _ReportHandler.calls[0]
        assert method == "REPORT"
        assert path == "/owner/one/"
        assert depth == "1"
        assert b"calendar-query" in body
        assert b"time-range" in body
        assert b'start="20260101T000000Z"' in body
        assert b'end="20260201T000000Z"' in body
    finally:
        store.close()
        server.shutdown()
        server.server_close()


def test_multiget_events_short_circuits_and_fetches() -> None:
    server, base = _server()
    store = RadicaleCalendarStore(base, "hub", "secret")
    try:
        assert store.multiget_events("/owner/one/", []) == []
        rows = store.multiget_events(
            "/owner/one/", ["/owner/one/a.ics", "/owner/one/b.ics"]
        )
        assert [href for href, _ in rows] == ["/owner/one/a.ics", "/owner/one/b.ics"]
        body = _ReportHandler.calls[0][2]
        assert b"calendar-multiget" in body
        assert b"/owner/one/a.ics" in body
    finally:
        store.close()
        server.shutdown()
        server.server_close()


def test_pool_retries_after_closed_connection() -> None:
    class OnceHandler(BaseHTTPRequestHandler):
        hits = 0

        def do_PROPFIND(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            OnceHandler.hits += 1
            if OnceHandler.hits == 1:
                self.close_connection = True
                self.connection.close()
                return
            body = (
                b"<?xml version='1.0'?><D:multistatus xmlns:D='DAV:'>"
                b"<D:response><D:href>/owner/one/a.ics</D:href></D:response>"
                b"</D:multistatus>"
            )
            self.send_response(207)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    OnceHandler.hits = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), OnceHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store = RadicaleCalendarStore(
        f"http://127.0.0.1:{server.server_address[1]}", "hub", "secret", pool_size=1
    )
    try:
        hrefs = store.list_event_hrefs("/owner/one/")
        assert hrefs == ["/owner/one/a.ics"]
        assert OnceHandler.hits >= 2
    finally:
        store.close()
        server.shutdown()
        server.server_close()


def test_failed_report_raises_calendar_store_error() -> None:
    class BadHandler(BaseHTTPRequestHandler):
        def do_REPORT(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            self.send_response(500)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), BadHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store = RadicaleCalendarStore(
        f"http://127.0.0.1:{server.server_address[1]}", "hub", "secret"
    )
    try:
        try:
            store.query_events("/owner/one/")
            raised = False
        except CalendarStoreError:
            raised = True
        assert raised
    finally:
        store.close()
        server.shutdown()
        server.server_close()


def test_query_events_unescapes_xml_entities_and_cdata() -> None:
    class EscapedHandler(BaseHTTPRequestHandler):
        def do_REPORT(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            payload = (
                b"<?xml version='1.0' encoding='utf-8'?>"
                b"<D:multistatus xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
                b"<D:response><D:href>/owner/one/a.ics</D:href>"
                b"<D:propstat><D:prop><C:calendar-data>"
                b"BEGIN:VCALENDAR&#13;\nSUMMARY:R&amp;D &lt;team&gt;&#13;\nEND:VCALENDAR"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"<D:response><D:href>/owner/one/b.ics</D:href>"
                b"<D:propstat><D:prop><C:calendar-data>"
                b"<![CDATA[BEGIN:VCALENDAR\r\nSUMMARY:A&B\r\nEND:VCALENDAR]]>"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"</D:multistatus>"
            )
            self.send_response(207)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), EscapedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store = RadicaleCalendarStore(
        f"http://127.0.0.1:{server.server_address[1]}", "hub", "secret"
    )
    try:
        rows = store.query_events("/owner/one/")
        assert len(rows) == 2
        assert b"SUMMARY:R&D <team>" in rows[0][1]
        assert b"SUMMARY:A&B" in rows[1][1]
    finally:
        store.close()
        server.shutdown()
        server.server_close()
