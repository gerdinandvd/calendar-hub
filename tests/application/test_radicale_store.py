"""Layer-2 tests for Radicale CalendarStore: collections, ETag retries, REPORT, multiget, pool."""

from __future__ import annotations

import socket
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adapters.radicale import RadicaleCalendarStore
from app.domain.errors import CalendarStoreError


def _start_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _stop_server(server: ThreadingHTTPServer) -> None:
    server.shutdown()
    server.server_close()


class _CollectionHandler(BaseHTTPRequestHandler):
    calls: list[tuple[str, str, bytes]] = []
    propstat = "200"

    def _store(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else b""
        self.calls.append((self.command, self.path, body))
        return body

    def do_MKCOL(self) -> None:
        self._store()
        self.send_response(201)
        self.end_headers()

    def do_MKCALENDAR(self) -> None:
        self._store()
        self.send_response(201)
        self.end_headers()

    def do_PROPPATCH(self) -> None:
        self._store()
        payload = (
            "<?xml version='1.0'?>"
            "<D:multistatus xmlns:D='DAV:'><D:response><D:propstat>"
            f"<D:status>HTTP/1.1 {self.propstat} OK</D:status>"
            "</D:propstat></D:response></D:multistatus>"
        ).encode()
        self.send_response(207)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_DELETE(self) -> None:
        self._store()
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def test_collection_crud_escapes_xml_and_never_puts_events() -> None:
    _CollectionHandler.calls = []
    _CollectionHandler.propstat = "200"
    server, base = _start_server(_CollectionHandler)
    store = RadicaleCalendarStore(base, "hub-internal", "secret")
    try:
        store.create_collection("/owner/one/", "A & B", "#1a73e8")
        store.update_properties("/owner/one/", "A & B", "#1a73e8")
        store.delete_collection("/owner/one/")
        methods = [call[0] for call in _CollectionHandler.calls]
        assert methods == ["MKCOL", "MKCALENDAR", "PROPPATCH", "PROPPATCH", "DELETE"]
        proppatch = _CollectionHandler.calls[2][2]
        assert b"A &amp; B" in proppatch
        assert b"#1a73e8" in proppatch
        assert b"calendar-color" in proppatch
        assert "secret" not in str(_CollectionHandler.calls)
    finally:
        store.close()
        _stop_server(server)


def test_failed_proppatch_rolls_back_collection() -> None:
    _CollectionHandler.calls = []
    _CollectionHandler.propstat = "403"
    server, base = _start_server(_CollectionHandler)
    store = RadicaleCalendarStore(base, "hub-internal", "secret")
    try:
        with pytest.raises(CalendarStoreError):
            store.create_collection("/owner/one/", "Home", "#1a73e8")
        assert [call[0] for call in _CollectionHandler.calls] == [
            "MKCOL",
            "MKCALENDAR",
            "PROPPATCH",
            "DELETE",
        ]
    finally:
        store.close()
        _stop_server(server)


class _EventHandler(BaseHTTPRequestHandler):
    calls: list[tuple[str, str | None, str | None]] = []
    put_statuses: list[int] = [204]
    get_statuses: list[int] = [200]
    etags: list[str] = ['"v1"']

    def do_GET(self) -> None:
        self.calls.append(("GET", None, None))
        status = self.get_statuses.pop(0) if self.get_statuses else 200
        body = b"existing"
        etag = self.etags.pop(0) if self.etags else '"v1"'
        self.send_response(status)
        if status == 200:
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if status == 200:
            self.wfile.write(body)

    def do_PUT(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            self.rfile.read(length)
        self.calls.append(
            ("PUT", self.headers.get("If-Match"), self.headers.get("Content-Type"))
        )
        status = self.put_statuses.pop(0) if self.put_statuses else 204
        self.send_response(status)
        self.end_headers()

    def do_DELETE(self) -> None:
        self.calls.append(("DELETE", None, None))
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def _event_server() -> tuple[ThreadingHTTPServer, str]:
    _EventHandler.calls = []
    _EventHandler.put_statuses = [204]
    _EventHandler.get_statuses = [200]
    _EventHandler.etags = ['"v1"']
    return _start_server(_EventHandler)


def test_put_retries_once_after_etag_conflict(caplog) -> None:
    server, base = _event_server()
    _EventHandler.put_statuses = [412, 204]
    _EventHandler.get_statuses = [200, 200]
    _EventHandler.etags = ['"v1"', '"v2"']
    store = RadicaleCalendarStore(base, "hub-internal", "secret")
    try:
        with caplog.at_level("ERROR", logger="app"):
            store.put_event(
                "/owner/one/event.ics", b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"
            )
        assert [call[0] for call in _EventHandler.calls] == ["GET", "PUT", "GET", "PUT"]
        assert _EventHandler.calls[1][1] == '"v1"'
        assert _EventHandler.calls[3][1] == '"v2"'
        assert (_EventHandler.calls[1][2] or "").startswith("text/calendar")
        assert "status=412" not in caplog.text
    finally:
        store.close()
        _stop_server(server)


def test_put_fresh_skips_etag_lookup_and_failed_retry_logs_status(caplog) -> None:
    server, base = _event_server()
    store = RadicaleCalendarStore(base, "hub-internal", "secret")
    try:
        store.put_event(
            "/owner/one/new.ics",
            b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
            fresh=True,
        )
        assert [call[0] for call in _EventHandler.calls] == ["PUT"]
        assert _EventHandler.calls[0][1] is None

        _EventHandler.calls = []
        _EventHandler.put_statuses = [412, 500]
        _EventHandler.get_statuses = [200, 200]
        with caplog.at_level("ERROR", logger="app"):
            with pytest.raises(CalendarStoreError):
                store.put_event(
                    "/owner/one/event.ics", b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"
                )
        assert [call[0] for call in _EventHandler.calls] == ["GET", "PUT", "GET", "PUT"]
        assert "radicale_error method=PUT status=500" in caplog.text
    finally:
        store.close()
        _stop_server(server)


def test_get_and_delete_event_statuses() -> None:
    server, base = _event_server()
    _EventHandler.get_statuses = [200, 404, 500]
    store = RadicaleCalendarStore(base, "hub-internal", "secret")
    try:
        assert store.get_event("/owner/one/ok.ics") == b"existing"
        assert store.get_event("/owner/one/missing.ics") is None
        with pytest.raises(CalendarStoreError):
            store.get_event("/owner/one/boom.ics")
        store.delete_event("/owner/one/missing.ics")
        assert _EventHandler.calls[-1][0] == "DELETE"
    finally:
        store.close()
        _stop_server(server)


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
                b"BEGIN:VCALENDAR\r\nEND:VCALENDAR"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"<D:response><D:href>/owner/one/b.ics</D:href>"
                b"<D:propstat><D:prop><C:calendar-data>"
                b"BEGIN:VCALENDAR\r\nVEVENT\r\nEND:VCALENDAR"
                b"</C:calendar-data></D:prop></D:propstat></D:response>"
                b"</D:multistatus>"
            )
        else:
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


def test_query_and_multiget_events_with_time_range_and_unescaping() -> None:
    _ReportHandler.calls = []
    server, base = _start_server(_ReportHandler)
    store = RadicaleCalendarStore(base, "hub", "secret", pool_size=2)
    try:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = datetime(2026, 2, 1, tzinfo=UTC)
        rows = store.query_events("/owner/one/", start=start, end=end)
        assert len(rows) == 2
        assert b"SUMMARY:R&D <team>" in rows[0][1]
        assert b"SUMMARY:A&B" in rows[1][1]
        method, path, body, depth = _ReportHandler.calls[0]
        assert method == "REPORT"
        assert path == "/owner/one/"
        assert depth == "1"
        assert b"calendar-query" in body
        assert b'start="20260101T000000Z"' in body
        assert b'end="20260201T000000Z"' in body

        assert store.multiget_events("/owner/one/", []) == []
        got = store.multiget_events(
            "/owner/one/", ["/owner/one/a.ics", "/owner/one/b.ics"]
        )
        assert [href for href, _ in got] == ["/owner/one/a.ics", "/owner/one/b.ics"]
        assert b"calendar-multiget" in _ReportHandler.calls[1][2]
    finally:
        store.close()
        _stop_server(server)


def test_count_reachable_and_pool_retry() -> None:
    class PropHandler(BaseHTTPRequestHandler):
        hits = 0

        def do_PROPFIND(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            PropHandler.hits += 1
            if PropHandler.hits == 1:
                self.close_connection = True
                self.connection.close()
                return
            body = (
                b"<?xml version='1.0' encoding='utf-8'?>"
                b"<D:multistatus xmlns:D='DAV:'>"
                b"<D:response><D:href>/owner/one/</D:href></D:response>"
                b"<D:response><D:href>/owner/one/keep.ics</D:href></D:response>"
                b"<D:response><D:href>/owner/one/keep.ics</D:href></D:response>"
                b"<D:response><D:href>http://radicale:5232/owner/one/other.ics</D:href></D:response>"
                b"<D:response><D:href>/owner/one/notes.txt</D:href></D:response>"
                b"<D:response><D:href>/owner/two/skip.ics</D:href></D:response>"
                b"</D:multistatus>"
            )
            self.send_response(207)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    PropHandler.hits = 0
    server, base = _start_server(PropHandler)
    store = RadicaleCalendarStore(base, "hub", "secret", pool_size=1)
    try:
        assert store.count_events("/owner/one/") == 2
        assert PropHandler.hits >= 2
        assert store.reachable() is True
    finally:
        store.close()
        _stop_server(server)


def test_failed_report_and_unreachable_service_errors(caplog) -> None:
    class BadHandler(BaseHTTPRequestHandler):
        def do_REPORT(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            self.send_response(500)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server, base = _start_server(BadHandler)
    store = RadicaleCalendarStore(base, "hub", "secret")
    try:
        with pytest.raises(CalendarStoreError):
            store.query_events("/owner/one/")
        with pytest.raises(CalendarStoreError):
            store.multiget_events("/owner/one/", ["/owner/one/a.ics"])
    finally:
        store.close()
        _stop_server(server)

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    down = RadicaleCalendarStore(f"http://127.0.0.1:{port}", "hub", "secret")
    try:
        assert down.reachable() is False
        with caplog.at_level("ERROR", logger="app"):
            with pytest.raises(CalendarStoreError):
                down.count_events("/owner/one/")
        assert "radicale_error method=PROPFIND status=none" in caplog.text
        assert "Traceback" not in caplog.text
    finally:
        down.close()
