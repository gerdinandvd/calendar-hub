"""Layer-2 tests for ICS feed fetcher: SSRF, redirect auth policy, size, timeout."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adapters.http_feed.fetcher import HttpFeedFetcher
from app.adapters.http_feed.ssrf import (
    is_blocked_ip,
    resolve_and_check,
    same_origin_for_auth,
)
from app.domain.errors import FeedFetchError
from app.domain.types import FeedCursor, NotModified

_VALID_ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
    b"BEGIN:VEVENT\r\nUID:one\r\nDTSTAMP:20260101T000000Z\r\n"
    b"DTSTART:20260102T100000Z\r\nSUMMARY:Hi\r\n"
    b"END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def _feed_server(handler_cls) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, server.server_address[1]


def _stop_server(server: ThreadingHTTPServer) -> None:
    server.shutdown()
    server.server_close()


def test_fetcher_rejects_blocked_ip_and_crlf_auth() -> None:
    fetcher = HttpFeedFetcher(resolver=lambda _host: ["127.0.0.1"])
    with pytest.raises(FeedFetchError) as exc:
        fetcher.fetch(
            "https://evil.example/feed.ics",
            allow_http=False,
            authorization=None,
            cursor=None,
            source_timezone="UTC",
        )
    assert exc.value.args[0] == "feed_fetch"

    with pytest.raises(FeedFetchError):
        fetcher.fetch(
            "https://ok.example/feed.ics",
            allow_http=False,
            authorization="Bearer bad\r\nX-Inject: 1",
            cursor=None,
            source_timezone="UTC",
        )


@pytest.mark.parametrize(
    ("raw", "blocked"),
    [
        ("127.0.0.1", True),
        ("10.0.0.1", True),
        ("172.16.0.1", True),
        ("192.168.1.1", True),
        ("169.254.169.254", True),
        ("100.64.1.1", True),
        ("0.0.0.0", True),
        ("224.0.0.1", True),
        ("::1", True),
        ("::", True),
        ("fe80::1", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:169.254.169.254", True),
        ("not-an-ip", True),
        ("8.8.8.8", False),
        ("2606:4700:4700::1111", False),
    ],
)
def test_ssrf_is_blocked_ip(raw: str, blocked: bool) -> None:
    assert is_blocked_ip(raw) is blocked


def test_ssrf_same_origin_for_auth_and_resolve_and_check() -> None:
    assert same_origin_for_auth("https://feed.example/a", "https://feed.example:443/b")
    assert same_origin_for_auth("http://feed.example/a", "http://FEED.EXAMPLE:80/b")
    assert not same_origin_for_auth(
        "https://feed.example/a", "https://feed.example:8443/b"
    )
    assert not same_origin_for_auth("https://feed.example/a", "http://feed.example/a")
    assert not same_origin_for_auth("https://feed.example/a", "https://other.example/a")

    assert resolve_and_check("ok.example", resolver=lambda _h: ["93.184.216.34"]) == [
        "93.184.216.34"
    ]
    with pytest.raises(ValueError, match="blocked host"):
        resolve_and_check("mixed.example", resolver=lambda _h: ["8.8.8.8", "10.0.0.1"])
    with pytest.raises(ValueError, match="blocked host"):
        resolve_and_check("empty.example", resolver=lambda _h: [])

    def _boom(_host: str) -> list[str]:
        raise OSError("dns failure")

    with pytest.raises(ValueError, match="blocked host"):
        resolve_and_check("err.example", resolver=_boom)

    # Explicit private host allowlist only applies to the named host and rejects non-IPs.
    assert resolve_and_check(
        "host.docker.internal",
        resolver=lambda _h: ["172.17.0.1"],
        allow_private_hosts=frozenset({"host.docker.internal"}),
    ) == ["172.17.0.1"]
    with pytest.raises(ValueError, match="blocked host"):
        resolve_and_check(
            "other.internal",
            resolver=lambda _h: ["172.17.0.1"],
            allow_private_hosts=frozenset({"host.docker.internal"}),
        )
    with pytest.raises(ValueError, match="blocked host"):
        resolve_and_check(
            "host.docker.internal",
            resolver=lambda _h: ["not-an-ip"],
            allow_private_hosts=frozenset({"host.docker.internal"}),
        )


def test_fetcher_rejects_redirect_to_blocked_ip_and_scheme_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client

    class RedirectHandler(BaseHTTPRequestHandler):
        location = "http://metadata.example/latest"

        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", RedirectHandler.location)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server, port = _feed_server(RedirectHandler)
    try:
        # Hop 1 resolves to a public IP (routed to local server); hop 2 redirects
        # to a host resolving to AWS metadata IP -> SSRF check blocks hop 2.
        connected: list[str] = []

        def _fake_open(
            scheme: str, address: str, _port: int, timeout: float, server_hostname: str
        ) -> http.client.HTTPConnection:
            connected.append(address)
            return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)

        monkeypatch.setattr(
            "app.adapters.http_feed.fetcher._open_connection", _fake_open
        )

        def _resolve(host: str) -> list[str]:
            if host == "public.example":
                return ["93.184.216.34"]
            return ["169.254.169.254"]

        fetcher = HttpFeedFetcher(resolver=_resolve)
        with pytest.raises(FeedFetchError) as ssrf_exc:
            fetcher.fetch(
                f"http://public.example:{port}/start",
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
            )
        assert ssrf_exc.value.args[0] == "feed_fetch"
        assert connected == ["93.184.216.34"]

        # Scheme change on redirect (http -> https) is rejected.
        RedirectHandler.location = f"https://other.example:{port}/cal.ics"
        local = HttpFeedFetcher(host_addresses=lambda _host: ["127.0.0.1"])
        with pytest.raises(FeedFetchError) as scheme_exc:
            local.fetch(
                f"http://feeds.example:{port}/start",
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
            )
        assert scheme_exc.value.args[0] == "feed_fetch"

        # Redirect loop (>5 hops) is rejected.
        RedirectHandler.location = f"http://feeds.example:{port}/loop"
        with pytest.raises(FeedFetchError) as loop_exc:
            local.fetch(
                f"http://feeds.example:{port}/loop",
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
            )
        assert loop_exc.value.args[0] == "feed_fetch"
    finally:
        _stop_server(server)


def test_fetcher_never_reattaches_authorization_after_cross_origin_hop() -> None:
    seen: list[tuple[str, str | None]] = []
    ports: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/a1":
                self.send_response(302)
                self.send_header("Location", f"http://b.example:{ports['b']}/b")
                self.end_headers()
                return
            if self.path == "/b":
                self.send_response(302)
                self.send_header("Location", f"http://a.example:{ports['a']}/a2")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(_VALID_ICS)))
            self.end_headers()
            self.wfile.write(_VALID_ICS)

        def log_message(self, format: str, *args: object) -> None:
            return

    server_a, port_a = _feed_server(Handler)
    server_b, port_b = _feed_server(Handler)
    ports["a"] = port_a
    ports["b"] = port_b
    try:
        fetcher = HttpFeedFetcher(host_addresses=lambda _host: ["127.0.0.1"])
        result = fetcher.fetch(
            f"http://a.example:{port_a}/a1",
            allow_http=True,
            authorization="Bearer secret",
            cursor=None,
            source_timezone="UTC",
            timeout=2,
        )
        assert not isinstance(result, NotModified)
        assert seen == [
            ("/a1", "Bearer secret"),
            ("/b", None),
            ("/a2", None),
        ]
    finally:
        _stop_server(server_a)
        _stop_server(server_b)


def test_fetcher_invalid_port_is_feed_error() -> None:
    fetcher = HttpFeedFetcher(host_addresses=lambda _host: ["127.0.0.1"])
    with pytest.raises(FeedFetchError) as exc:
        fetcher.fetch(
            "http://feeds.example:99999/cal.ics",
            allow_http=True,
            authorization=None,
            cursor=None,
            source_timezone="UTC",
        )
    assert exc.value.args[0] == "feed_fetch"


def test_fetcher_slow_drip_respects_wall_clock_budget() -> None:
    import time as _time

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            # Slow-drip body chunks; client must stop under the wall-clock budget.
            for _ in range(40):
                try:
                    self.wfile.write(b"x" * 256)
                    self.wfile.flush()
                except OSError:
                    return
                _time.sleep(0.05)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, port = _feed_server(Handler)
    try:
        # Multi-IP list: budget must cover every address attempt + read chunks.
        addresses = ["127.0.0.1", "127.0.0.1"]
        fetcher = HttpFeedFetcher(host_addresses=lambda _host: list(addresses))
        started = _time.monotonic()
        with pytest.raises(FeedFetchError) as exc:
            fetcher.fetch(
                f"http://feeds.example:{port}/slow",
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
                timeout=0.2,
            )
        elapsed = _time.monotonic() - started
        assert exc.value.args[0] == "feed_timeout"
        # timeout + small skew for scheduling; must not run out the full drip.
        assert elapsed < 0.55
    finally:
        _stop_server(server)


def test_fetcher_strips_authorization_on_port_or_host_change() -> None:
    seen: list[str | None] = []
    target_url: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            if self.path.startswith("/start"):
                self.send_response(302)
                self.send_header("Location", target_url[0])
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(_VALID_ICS)))
            self.end_headers()
            self.wfile.write(_VALID_ICS)

        def log_message(self, format: str, *args: object) -> None:
            return

    first, port_a = _feed_server(Handler)
    second, port_b = _feed_server(Handler)
    try:
        fetcher = HttpFeedFetcher(host_addresses=lambda _host: ["127.0.0.1"])

        target_url[:] = [f"http://feeds.example:{port_b}/next"]
        result = fetcher.fetch(
            f"http://feeds.example:{port_a}/start",
            allow_http=True,
            authorization="Bearer secret",
            cursor=None,
            source_timezone="UTC",
            timeout=2,
        )
        assert not isinstance(result, NotModified)
        assert seen == ["Bearer secret", None]

        seen.clear()
        target_url[:] = [f"http://other.example:{port_a}/next"]
        result2 = fetcher.fetch(
            f"http://feeds.example:{port_a}/start",
            allow_http=True,
            authorization="Bearer secret",
            cursor=None,
            source_timezone="UTC",
            timeout=2,
        )
        assert not isinstance(result2, NotModified)
        assert seen == ["Bearer secret", None]
    finally:
        _stop_server(first)
        _stop_server(second)


def test_fetcher_success_not_modified_bad_parse_and_http_error() -> None:
    mode = {"value": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("If-None-Match") == '"e1"' and mode["value"] == "ok":
                self.send_response(304)
                self.end_headers()
                return
            if mode["value"] == "error":
                self.send_response(502)
                self.end_headers()
                return
            body = _VALID_ICS if mode["value"] == "ok" else b"not a calendar"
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
        url = f"http://feeds.example:{port}/cal.ics"
        snap = fetcher.fetch(
            url, allow_http=True, authorization=None, cursor=None, source_timezone="UTC"
        )
        assert not isinstance(snap, NotModified)
        assert len(snap.objects) == 1
        assert snap.etag == '"e1"'

        again = fetcher.fetch(
            url,
            allow_http=True,
            authorization=None,
            cursor=FeedCursor(etag='"e1"', last_modified=None),
            source_timezone="UTC",
        )
        assert isinstance(again, NotModified)

        mode["value"] = "bad"
        with pytest.raises(FeedFetchError) as bad_exc:
            fetcher.fetch(
                url,
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
            )
        assert bad_exc.value.args[0] == "feed_read"

        mode["value"] = "error"
        with pytest.raises(FeedFetchError) as err_exc:
            fetcher.fetch(
                url,
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
            )
        assert err_exc.value.args[0] == "feed_fetch"
    finally:
        _stop_server(server)


def test_fetcher_enforces_streaming_declared_size_and_timeout() -> None:
    hold = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/stream":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * 100)
                return
            if self.path == "/declared":
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"x" * 10)
                return
            hold.wait(2)
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(_VALID_ICS)))
                self.end_headers()
                self.wfile.write(_VALID_ICS)
            except OSError:
                return

        def log_message(self, format: str, *args: object) -> None:
            return

    server, port = _feed_server(Handler)
    try:
        fetcher = HttpFeedFetcher(
            host_addresses=lambda _host: ["127.0.0.1"], max_bytes=50
        )
        for path in ("/stream", "/declared"):
            with pytest.raises(FeedFetchError) as size_exc:
                fetcher.fetch(
                    f"http://feeds.example:{port}{path}",
                    allow_http=True,
                    authorization=None,
                    cursor=None,
                    source_timezone="UTC",
                )
            assert size_exc.value.args[0] == "feed_size"

        with pytest.raises(FeedFetchError) as timeout_exc:
            fetcher.fetch(
                f"http://feeds.example:{port}/slow",
                allow_http=True,
                authorization=None,
                cursor=None,
                source_timezone="UTC",
                timeout=0.1,
            )
        assert timeout_exc.value.args[0] == "feed_timeout"
    finally:
        hold.set()
        _stop_server(server)
