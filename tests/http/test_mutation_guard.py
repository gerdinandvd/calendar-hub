"""Mutation requirements and error responses, without Docker."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def _client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("HUB_SQLITE_PATH", str(tmp_path / "hub.sqlite"))
    return TestClient(create_app())


def test_json_mutation_without_content_type_does_not_run(
    tmp_path: Path, monkeypatch
) -> None:
    hit = {"value": False}
    with _client(tmp_path, monkeypatch) as client:

        @client.app.post("/api/guard-probe")
        def create_source() -> dict[str, bool]:
            hit["value"] = True
            return {"ok": True}

        rejected = client.post("/api/guard-probe", content=b"name=x")
        assert rejected.status_code == 415
        assert rejected.json() == {
            "error": "unsupported_media_type",
            "detail": "Content-Type must be application/json.",
        }
        assert "Traceback" not in rejected.text
        assert hit["value"] is False
        assert "access-control-allow-origin" not in rejected.headers

        accepted = client.post(
            "/api/guard-probe",
            content=b"{}",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        assert accepted.status_code == 200
        assert hit["value"] is True


def test_html_mutation_without_hx_request_does_not_run(
    tmp_path: Path, monkeypatch
) -> None:
    hit = {"value": False}
    with _client(tmp_path, monkeypatch) as client:

        @client.app.post("/source")
        def update_source() -> dict[str, bool]:
            hit["value"] = True
            return {"ok": True}

        rejected = client.post("/source", content=b"name=x")
        assert rejected.status_code == 400
        assert "HX-Request" in rejected.text
        assert "Traceback" not in rejected.text
        assert hit["value"] is False

        accepted = client.post("/source", headers={"HX-Request": "true"})
        assert accepted.status_code == 200
        assert hit["value"] is True


def test_unexpected_error_hides_cause_and_traceback(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    secret = "super-secret-token"
    with _client(tmp_path, monkeypatch) as client:

        @client.app.get("/api/boom")
        def boom() -> None:
            raise RuntimeError(f"token={secret} summary=SecretTitle")

        with caplog.at_level("ERROR", logger="app"):
            response = client.get("/api/boom")

    assert response.status_code == 500
    assert response.json() == {
        "error": "internal_error",
        "detail": "Something went wrong.",
    }
    assert secret not in response.text
    assert "SecretTitle" not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text
    assert secret not in caplog.text
    assert "SecretTitle" not in caplog.text


def test_api_not_found_is_json_without_cors_and_mcp_is_guard_exempt(
    tmp_path: Path, monkeypatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        response = client.get("/api/missing")
        assert response.status_code == 404
        assert response.json()["error"] == "not_found"
        assert "Traceback" not in response.text
        assert "access-control-allow-origin" not in response.headers

        # MCP bypasses MutationGuard (no HX-Request required) and hits bearer auth (401).
        mcp = client.post(
            "/mcp/",
            content=b"{}",
            headers={
                "Origin": "https://evil.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert mcp.status_code == 401
        assert mcp.json()["error"] == "unauthorized"


def test_mutation_guard_enforces_sec_fetch_site_and_origin(
    tmp_path: Path, monkeypatch
) -> None:
    hits = {"ui": 0, "api": 0}
    with _client(tmp_path, monkeypatch) as client:

        @client.app.post("/ui-probe")
        def ui_probe() -> dict[str, bool]:
            hits["ui"] += 1
            return {"ok": True}

        @client.app.post("/api/origin-probe")
        def api_probe() -> dict[str, bool]:
            hits["api"] += 1
            return {"ok": True}

        # Cross-site and same-site Sec-Fetch-Site are rejected even with HX-Request.
        for bad_site in ("cross-site", "same-site", "unexpected"):
            resp = client.post(
                "/ui-probe",
                headers={"HX-Request": "true", "Sec-Fetch-Site": bad_site},
            )
            assert resp.status_code == 403, bad_site
            assert hits["ui"] == 0

            api_resp = client.post(
                "/api/origin-probe",
                content=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Sec-Fetch-Site": bad_site,
                },
            )
            assert api_resp.status_code == 403, bad_site
            assert api_resp.json()["error"] == "forbidden"
            assert hits["api"] == 0

        # Mismatched, null, malformed, or scheme-mismatched Origin is rejected.
        for bad_headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": "not-a-url"},
            {"Origin": "http://testserver:9999"},
            {"Origin": "http://testserver/extra"},
            {"Origin": "https://testserver"},
            {"Origin": "http://testserver", "Host": ""},
        ):
            resp = client.post(
                "/ui-probe",
                headers={"HX-Request": "true", **bad_headers},
            )
            assert resp.status_code == 403, bad_headers
            assert hits["ui"] == 0

        # Spoofed X-Forwarded-Proto from an untrusted peer is ignored (no trust configured).
        spoofed = client.post(
            "/ui-probe",
            headers={
                "HX-Request": "true",
                "Origin": "http://testserver",
                "X-Forwarded-Proto": "https",
            },
        )
        assert spoofed.status_code == 200
        assert hits["ui"] == 1

        # Duplicate Origin / Sec-Fetch-Site fail closed.
        dup = client.post(
            "/ui-probe",
            headers=[
                ("HX-Request", "true"),
                ("Origin", "http://testserver"),
                ("Origin", "https://evil.example"),
            ],
        )
        assert dup.status_code == 403
        assert hits["ui"] == 1

        # Allowed Sec-Fetch-Site and matching Origin pass through.
        for ok_headers in (
            {"Sec-Fetch-Site": "same-origin", "Origin": "http://testserver"},
            {"Sec-Fetch-Site": "none"},
        ):
            resp = client.post(
                "/ui-probe",
                headers={"HX-Request": "true", **ok_headers},
            )
            assert resp.status_code == 200, ok_headers
        assert hits["ui"] == 3


def test_security_headers_and_static_app_script(hub_client: TestClient) -> None:
    client = hub_client
    for path, expected_status in (
        ("/", 200),
        ("/app.js", 200),
        ("/api/missing", 404),
    ):
        resp = client.get(path)
        assert resp.status_code == expected_status, path
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("referrer-policy") == "same-origin"
        csp = resp.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "'unsafe-eval'" not in csp
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp

    rejected = client.post("/sources", content=b"name=x")
    assert rejected.status_code == 400
    assert rejected.headers.get("x-frame-options") == "DENY"
    assert rejected.headers.get("x-content-type-options") == "nosniff"
