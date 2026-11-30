"""Trusted-proxy XFF handling, failed-auth keying, and hub proxy secret."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.domain.net import failed_auth_key
from app.main import create_app
from app.proxy import client_ip, parse_cidrs

# Matches compose.yaml: pinned Caddy peer on the fixed internal subnet.
_CADDY_PEER = "172.28.0.10"
_SIBLING_PEER = "172.28.0.50"


def _client(
    tmp_path: Path,
    monkeypatch,
    *,
    peer: tuple[str, int] = ("testclient", 50000),
    **env: str,
) -> TestClient:
    monkeypatch.setenv("HUB_SQLITE_PATH", str(tmp_path / "hub.sqlite"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return TestClient(create_app(), client=peer)


def test_failed_auth_key_aggregates_ipv6_to_64() -> None:
    assert failed_auth_key("198.51.100.9") == "ip:198.51.100.9"
    left = failed_auth_key("2001:db8:abcd:0012:1111:2222:3333:4444")
    right = failed_auth_key("2001:db8:abcd:0012:aaaa:bbbb:cccc:dddd")
    other = failed_auth_key("2001:db8:abcd:0013::1")
    assert left == right == "ip6:2001:db8:abcd:12::/64"
    assert other == "ip6:2001:db8:abcd:13::/64"
    assert failed_auth_key("::ffff:198.51.100.9") == "ip:198.51.100.9"


def test_client_ip_ignores_xff_from_untrusted_peer() -> None:
    scope = {"client": ("198.51.100.1", 12345), "scheme": "http"}
    headers = {"x-forwarded-for": "203.0.113.9"}
    trusted = parse_cidrs("10.0.0.0/8")
    assert client_ip(scope, headers, trusted_cidrs=trusted) == "198.51.100.1"
    trusted_hit = parse_cidrs("198.51.100.0/24")
    assert client_ip(scope, headers, trusted_cidrs=trusted_hit) == "203.0.113.9"


def test_spoofed_xff_does_not_rotate_failed_auth_buckets(
    tmp_path: Path, monkeypatch
) -> None:
    with _client(
        tmp_path,
        monkeypatch,
        HUB_TRUSTED_PROXIES="10.0.0.0/8",
    ) as client:
        client.app.state.failed_auth_rates.limit = 2
        # TestClient peer is untrusted; rotating XFF must share one bucket.
        for index in range(2):
            resp = client.post(
                "/mcp/",
                headers={
                    "Authorization": "Bearer wrong",
                    "X-Forwarded-For": f"198.51.100.{index}",
                },
                content=b"{}",
            )
            assert resp.status_code == 401, index
        throttled = client.post(
            "/mcp/",
            headers={
                "Authorization": "Bearer wrong",
                "X-Forwarded-For": "198.51.100.99",
            },
            content=b"{}",
        )
        assert throttled.status_code == 429
        assert throttled.json()["error"] == "rate_limited"


def test_production_default_trust_blocks_docker_sibling_xff_rotation(
    tmp_path: Path, monkeypatch
) -> None:
    """Compose trusts only the pinned Caddy IP; siblings cannot rotate XFF buckets."""

    with _client(
        tmp_path,
        monkeypatch,
        peer=(_SIBLING_PEER, 50000),
        HUB_TRUSTED_PROXIES=f"{_CADDY_PEER}/32",
    ) as client:
        assert client.app.state.settings.trusted_proxies == frozenset(
            {f"{_CADDY_PEER}/32"}
        )
        client.app.state.failed_auth_rates.limit = 2
        for index in range(2):
            resp = client.post(
                "/mcp/",
                headers={
                    "Authorization": "Bearer wrong",
                    "X-Forwarded-For": f"198.51.100.{index}",
                },
                content=b"{}",
            )
            assert resp.status_code == 401, index
        throttled = client.post(
            "/mcp/",
            headers={
                "Authorization": "Bearer wrong",
                "X-Forwarded-For": "203.0.113.50",
            },
            content=b"{}",
        )
        assert throttled.status_code == 429
        assert throttled.json()["error"] == "rate_limited"


def test_empty_trust_leaves_settings_without_proxies(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("HUB_TRUSTED_PROXIES", raising=False)
    with _client(tmp_path, monkeypatch, HUB_TRUSTED_PROXIES="") as client:
        assert client.app.state.settings.trusted_proxies == frozenset()


def test_proxy_secret_required_for_ui_and_tokens(tmp_path: Path, monkeypatch) -> None:
    secret = "test-proxy-secret"
    hits = {"tokens": 0, "sources": 0}
    with _client(
        tmp_path,
        monkeypatch,
        peer=("198.51.100.20", 50000),
        HUB_PROXY_SECRET=secret,
    ) as client:

        @client.app.post("/tokens-probe")
        def create_token() -> dict[str, bool]:
            hits["tokens"] += 1
            return {"ok": True}

        @client.app.post("/sources-probe/delete")
        def delete_source() -> dict[str, bool]:
            hits["sources"] += 1
            return {"ok": True}

        missing = client.post(
            "/tokens-probe",
            headers={"HX-Request": "true"},
        )
        assert missing.status_code == 401
        assert hits["tokens"] == 0

        wrong = client.post(
            "/sources-probe/delete",
            headers={"HX-Request": "true", "X-Hub-Proxy-Secret": "nope"},
        )
        assert wrong.status_code == 401
        assert hits["sources"] == 0

        ok = client.post(
            "/tokens-probe",
            headers={"HX-Request": "true", "X-Hub-Proxy-Secret": secret},
        )
        assert ok.status_code == 200
        assert hits["tokens"] == 1

        # MCP stays bearer-only and does not require the proxy secret.
        mcp = client.post("/mcp/", content=b"{}")
        assert mcp.status_code == 401
        assert mcp.json()["error"] == "unauthorized"

    # Health from loopback may skip the proxy secret.
    with _client(
        tmp_path,
        monkeypatch,
        peer=("127.0.0.1", 50000),
        HUB_PROXY_SECRET=secret,
    ) as loopback:
        health = loopback.get("/api/health")
        assert health.status_code == 200


def test_pinned_caddy_peer_honors_forwarded_proto_for_https_origin(
    tmp_path: Path, monkeypatch
) -> None:
    """Production default trusts the pinned Caddy IP so browser https Origin works."""

    with _client(
        tmp_path,
        monkeypatch,
        peer=(_CADDY_PEER, 50000),
        HUB_TRUSTED_PROXIES=f"{_CADDY_PEER}/32",
    ) as client:
        hits = {"ui": 0}

        @client.app.post("/ui-probe")
        def ui_probe() -> dict[str, bool]:
            hits["ui"] += 1
            return {"ok": True}

        rejected = client.post(
            "/ui-probe",
            headers={
                "HX-Request": "true",
                "Host": "cal.example",
                "X-Forwarded-Proto": "https",
                "Origin": "http://cal.example",
            },
        )
        assert rejected.status_code == 403
        assert hits["ui"] == 0

        accepted = client.post(
            "/ui-probe",
            headers={
                "HX-Request": "true",
                "Host": "cal.example",
                "X-Forwarded-Proto": "https",
                "Origin": "https://cal.example",
            },
        )
        assert accepted.status_code == 200
        assert hits["ui"] == 1


def test_trusted_proxy_honors_forwarded_proto_for_origin(
    tmp_path: Path, monkeypatch
) -> None:
    with _client(
        tmp_path,
        monkeypatch,
        peer=("10.0.0.5", 50000),
        HUB_TRUSTED_PROXIES="10.0.0.0/8",
    ) as client:
        hits = {"ui": 0}

        @client.app.post("/ui-probe")
        def ui_probe() -> dict[str, bool]:
            hits["ui"] += 1
            return {"ok": True}

        rejected = client.post(
            "/ui-probe",
            headers={
                "HX-Request": "true",
                "Host": "cal.example",
                "X-Forwarded-Proto": "https",
                "Origin": "http://cal.example",
            },
        )
        assert rejected.status_code == 403
        assert hits["ui"] == 0

        accepted = client.post(
            "/ui-probe",
            headers={
                "HX-Request": "true",
                "Host": "cal.example",
                "X-Forwarded-Proto": "https",
                "Origin": "https://cal.example",
            },
        )
        assert accepted.status_code == 200
        assert hits["ui"] == 1
