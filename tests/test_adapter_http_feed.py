"""Layer-2 tests for ICS feed fetcher SSRF and redirect auth policy."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adapters.http_feed.fetcher import HttpFeedFetcher
from app.adapters.http_feed.ssrf import is_blocked_ip, same_origin_for_auth
from app.domain.errors import FeedFetchError
from app.domain.types import FeedCursor, NotModified


def test_blocked_ip_ranges() -> None:
    assert is_blocked_ip("127.0.0.1")
    assert is_blocked_ip("10.0.0.1")
    assert is_blocked_ip("192.168.1.1")
    assert is_blocked_ip("169.254.169.254")
    assert is_blocked_ip("100.64.1.1")
    assert is_blocked_ip("::1")
    assert is_blocked_ip("::ffff:127.0.0.1")
    assert not is_blocked_ip("8.8.8.8")


def test_same_origin_strips_on_port_change() -> None:
    assert same_origin_for_auth("https://feed.example/a", "https://feed.example/b")
    assert not same_origin_for_auth(
        "https://feed.example/a", "https://feed.example:8443/b"
    )
    assert not same_origin_for_auth("https://feed.example/a", "http://feed.example/a")
    assert not same_origin_for_auth("https://feed.example/a", "https://other.example/a")


def test_fetcher_rejects_blocked_resolved_ip() -> None:
    fetcher = HttpFeedFetcher(resolver=lambda _host: ["127.0.0.1"])
    with pytest.raises(FeedFetchError):
        fetcher.fetch(
            "https://evil.example/feed.ics",
            allow_http=False,
            authorization=None,
            cursor=None,
            source_timezone="UTC",
        )


def _feed_server(handler_cls) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def test_fetcher_strips_authorization_when_port_changes() -> None:
    seen: list[str | None] = []
    ports: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            if self.path.startswith("/start"):
                other = ports["other"]
                self.send_response(302)
                self.send_header("Location", f"http://feeds.example:{other}/next")
                self.end_headers()
                return
            body = (
                b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
                b"BEGIN:VEVENT\r\nUID:one\r\nDTSTAMP:20260101T000000Z\r\n"
                b"DTSTART:20260102T100000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
            )
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    first, port_a = _feed_server(Handler)
    second, port_b = _feed_server(Handler)
    ports["other"] = port_b
    try:
        fetcher = HttpFeedFetcher(host_addresses=lambda _host: ["127.0.0.1"])
        result = fetcher.fetch(
            f"http://feeds.example:{port_a}/start",
            allow_http=True,
            authorization="Bearer secret",
            cursor=None,
            source_timezone="UTC",
            timeout=2,
        )
        assert not isinstance(result, NotModified)
        assert seen[0] == "Bearer secret"
        assert seen[1] is None
    finally:
        first.shutdown()
        first.server_close()
        second.shutdown()
        second.server_close()


def test_fetcher_success_and_not_modified() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("If-None-Match") == '"e1"':
                self.send_response(304)
                self.end_headers()
                return
            body = (
                b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
                b"BEGIN:VEVENT\r\nUID:one\r\nDTSTAMP:20260101T000000Z\r\n"
                b"DTSTART:20260102T100000Z\r\nSUMMARY:Hi\r\n"
                b"END:VEVENT\r\nEND:VCALENDAR\r\n"
            )
            self.send_response(200)
            self.send_header("ETag", '"e1"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, port = _feed_server(Handler)
    try:
        fetcher = HttpFeedFetcher(host_addresses=lambda _host: ["127.0.0.1"])
        snap = fetcher.fetch(
            f"http://feeds.example:{port}/cal.ics",
            allow_http=True,
            authorization=None,
            cursor=None,
            source_timezone="UTC",
        )
        assert not isinstance(snap, NotModified)
        assert len(snap.objects) == 1
        assert snap.etag == '"e1"'
        again = fetcher.fetch(
            f"http://feeds.example:{port}/cal.ics",
            allow_http=True,
            authorization=None,
            cursor=FeedCursor(etag='"e1"', last_modified=None),
            source_timezone="UTC",
        )
        assert isinstance(again, NotModified)
    finally:
        server.shutdown()
        server.server_close()


def test_fetcher_enforces_size_without_content_length() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x" * 100)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, port = _feed_server(Handler)
    try:
        fetcher = HttpFeedFetcher(
            host_addresses=lambda _host: ["127.0.0.1"], max_bytes=50
        )
        with pytest.raises(FeedFetchError) as exc:
            fetcher.fetch(
                f"http://feeds.example:{port}/big.ics",
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
            )
        assert exc.value.args[0] == "feed_size"
    finally:
        server.shutdown()
        server.server_close()
