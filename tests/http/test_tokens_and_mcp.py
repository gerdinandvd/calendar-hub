"""Layer-3 thin HTTP/ASGI contracts for Tokens UI and MCP mount."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import create_private_source

from app.adapters.sqlite.models import AgentTokenRow, EventMappingRow
from app.domain.agent import MAX_BODY
from app.domain.types import VerifiedToken
from app.mcp import server as mcp_server


def _bearer(client: TestClient, scopes: list[str] | None = None) -> str:
    created = client.app.state.token_service.create_token(
        name="agent",
        scopes=scopes or ["calendars:read", "calendars:write"],
    )
    return created.plaintext


def _fake_mcp_ctx(token: VerifiedToken) -> object:
    return SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(state=SimpleNamespace(agent_token=token))
        )
    )


def _mcp_call(
    client: TestClient,
    token: str,
    method: str,
    params: dict | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **(extra_headers or {}),
    }
    response = client.post(
        "/mcp/",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert response.status_code == 200, response.text
    ctype = response.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in response.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"No SSE data frame in: {response.text}")
    return response.json()


def test_admin_tokens_page_one_time_reveal_and_revoke(hub_client) -> None:
    client = hub_client
    assert client.get("/tokens").status_code == 200

    created = client.post(
        "/tokens",
        data={"name": "Cursor", "scope": ["calendars:read", "calendars:write"]},
        headers={"HX-Request": "true"},
    )
    assert created.status_code == 200
    assert created.headers.get("cache-control") == "no-store"
    match = re.search(rb"ch_[A-Za-z0-9_-]+", created.content)
    assert match is not None
    plaintext = match.group(0).decode("ascii")

    # Plaintext is hidden on reload and never stored in SQLite.
    reloaded = client.get("/tokens")
    assert reloaded.status_code == 200
    assert plaintext.encode("ascii") not in reloaded.content
    with Session(client.app.state.engine) as session:
        rows = session.query(AgentTokenRow).all()
        assert len(rows) == 1
        assert rows[0].token_hash != plaintext
        assert plaintext not in rows[0].token_hash
        token_id = rows[0].id

    # Revoking blocks MCP auth immediately.
    revoked = client.post(
        f"/tokens/{token_id}/revoke",
        headers={"HX-Request": "true"},
    )
    assert revoked.status_code == 200
    denied = client.post(
        "/mcp/",
        headers={"Authorization": f"Bearer {plaintext}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert denied.status_code == 401


def test_tokens_ui_validation_errors(hub_client) -> None:
    client = hub_client
    bad_name = client.post(
        "/tokens",
        data={"name": "   ", "scope": ["calendars:read"]},
        headers={"HX-Request": "true"},
    )
    assert bad_name.status_code == 200
    assert "Enter a name." in bad_name.text
    assert "cache-control" not in bad_name.headers

    bad_scope = client.post(
        "/tokens",
        data={"name": "NoScopes"},
        headers={"HX-Request": "true"},
    )
    assert bad_scope.status_code == 200
    assert "Choose at least one scope." in bad_scope.text

    client.cookies.set("hub_lang", "nl")
    bad_scope_nl = client.post(
        "/tokens",
        data={"name": "NoScopes"},
        headers={"HX-Request": "true"},
    )
    assert bad_scope_nl.status_code == 200
    assert "Kies minstens één scope." in bad_scope_nl.text

    missing_revoke = client.post(
        "/tokens/does-not-exist/revoke",
        headers={"HX-Request": "true"},
    )
    assert missing_revoke.status_code == 200
    assert (
        "Not found." in missing_revoke.text or "Niet gevonden." in missing_revoke.text
    )


def test_mcp_requires_bearer_and_exposes_expected_tools(hub_client) -> None:
    client = hub_client
    assert client.post("/mcp/").status_code == 401
    token = _bearer(client)
    names = {tool.name for tool in mcp_server.mcp._tool_manager.list_tools()}
    assert names == {
        "list_calendars",
        "list_events",
        "search_events",
        "get_event",
        "create_event",
        "update_event",
        "delete_event",
    }
    assert token.startswith("ch_")


def test_mcp_tools_crud_and_recurrence_integrity(hub_client, fake_radicale) -> None:
    client, fake = hub_client, fake_radicale
    source = create_private_source(client, name="Desk", timezone_name="UTC")
    ctx = _fake_mcp_ctx(
        VerifiedToken(
            id="mcp-rw",
            name="mcp",
            scopes=frozenset({"calendars:read", "calendars:write"}),
        )
    )
    ro_ctx = _fake_mcp_ctx(
        VerifiedToken(id="mcp-ro", name="ro", scopes=frozenset({"calendars:read"}))
    )

    assert mcp_server.list_calendars()["status"] == 401
    assert mcp_server.list_calendars(ctx=ctx)["calendars"]  # type: ignore[arg-type]

    # Read-only token is forbidden on write tools.
    denied = mcp_server.create_event_tool(
        {
            "calendar": source["id"],
            "summary": "Nope",
            "start": "2033-01-02T10:00:00",
            "end": "2033-01-02T11:00:00",
            "timezone": "UTC",
        },
        ctx=ro_ctx,  # type: ignore[arg-type]
    )
    assert denied["status"] == 403

    # Full create -> list -> get -> update -> confirm delete -> search flow.
    created = mcp_server.create_event_tool(
        {
            "calendar": source["id"],
            "summary": "Via MCP",
            "start": "2033-01-02T10:00:00",
            "end": "2033-01-02T11:00:00",
            "timezone": "UTC",
        },
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert "id" in created
    listed = mcp_server.list_events(
        window_from="2033-01-01T00:00:00",
        window_to="2033-01-08T00:00:00",
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert listed["events"]
    assert (
        mcp_server.get_event_tool(created["id"], fields="standard", ctx=ctx)["summary"]
        == "Via MCP"
    )  # type: ignore[arg-type]
    assert (
        mcp_server.update_event_tool(created["id"], {"summary": "MCP2"}, ctx=ctx)[
            "summary"
        ]
        == "MCP2"
    )  # type: ignore[arg-type]
    preview = mcp_server.delete_event_tool(created["id"], ctx=ctx)  # type: ignore[arg-type]
    done = mcp_server.delete_event_tool(
        created["id"],
        confirm_token=preview["confirm_token"],
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert done.get("ok") is True
    searched = mcp_server.search_events(
        q="missing-no-hits",
        window_from="2033-01-01T00:00:00",
        window_to="2033-01-08T00:00:00",
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert searched["events"] == []

    # Patching a recurring series preserves EXDATE and RECURRENCE-ID with zero mapping rows.
    series_path = f"{source['collection_path'].rstrip('/')}/keep-series.ics"
    fake.events[series_path] = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        b"BEGIN:VEVENT\r\nUID:keep-series\r\nDTSTAMP:20350301T000000Z\r\n"
        b"DTSTART:20350301T090000Z\r\nDTEND:20350301T100000Z\r\n"
        b"SUMMARY:Series\r\nRRULE:FREQ=DAILY;COUNT=5\r\n"
        b"EXDATE:20350303T090000Z\r\nEND:VEVENT\r\n"
        b"BEGIN:VEVENT\r\nUID:keep-series\r\nRECURRENCE-ID:20350302T090000Z\r\n"
        b"DTSTAMP:20350301T000000Z\r\nDTSTART:20350302T110000Z\r\n"
        b"DTEND:20350302T120000Z\r\nSUMMARY:Moved\r\nEND:VEVENT\r\n"
        b"END:VCALENDAR\r\n"
    )
    series_list = mcp_server.list_events(
        window_from="2035-03-01T00:00:00",
        window_to="2035-03-06T00:00:00",
        ctx=ctx,  # type: ignore[arg-type]
    )
    patched = mcp_server.update_event_tool(
        series_list["events"][0]["id"],
        {"summary": "Series2"},
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert patched["summary"] == "Series2"
    stored = fake.events[series_path].decode("utf-8")
    assert "EXDATE" in stored
    assert "RECURRENCE-ID" in stored
    with Session(client.app.state.engine) as session:
        assert session.scalars(select(EventMappingRow)).all() == []


def test_mcp_http_scopes_body_limit_and_rate_limits(hub_client, fake_radicale) -> None:
    client, fake = hub_client, fake_radicale
    source = create_private_source(client, name="Desk", timezone_name="UTC")
    ro_token = _bearer(client, ["calendars:read"])
    rw_token = _bearer(client, ["calendars:read", "calendars:write"])

    # tools/list does not expose internal ctx parameter.
    listed_tools = _mcp_call(client, ro_token, "tools/list")
    tools = {tool["name"]: tool for tool in listed_tools["result"]["tools"]}
    assert "create_event" in tools
    assert "ctx" not in tools["create_event"]["inputSchema"].get("properties", {})

    # Read-only PAT can list calendars, cannot create events.
    cals = _mcp_call(
        client, ro_token, "tools/call", {"name": "list_calendars", "arguments": {}}
    )
    assert (
        json.loads(cals["result"]["content"][0]["text"])["calendars"][0]["id"]
        == (source["id"])
    )
    denied = _mcp_call(
        client,
        ro_token,
        "tools/call",
        {
            "name": "create_event",
            "arguments": {
                "payload": {
                    "calendar": source["id"],
                    "summary": "Blocked",
                    "start": "2036-01-01T10:00:00",
                    "end": "2036-01-01T11:00:00",
                    "timezone": "UTC",
                }
            },
        },
    )
    assert json.loads(denied["result"]["content"][0]["text"])["status"] == 403

    # Read-write PAT creates and lists via REPORT over Streamable HTTP.
    created = _mcp_call(
        client,
        rw_token,
        "tools/call",
        {
            "name": "create_event",
            "arguments": {
                "payload": {
                    "calendar": source["id"],
                    "summary": "HTTP MCP",
                    "start": "2036-01-02T10:00:00",
                    "end": "2036-01-02T11:00:00",
                    "timezone": "UTC",
                }
            },
        },
    )
    event_id = json.loads(created["result"]["content"][0]["text"])["id"]

    fake.calls.clear()
    events = _mcp_call(
        client,
        rw_token,
        "tools/call",
        {
            "name": "list_events",
            "arguments": {
                "window_from": "2036-01-01T00:00:00",
                "window_to": "2036-01-05T00:00:00",
            },
        },
    )
    assert json.loads(events["result"]["content"][0]["text"])["events"][0]["id"] == (
        event_id
    )
    assert any(call[0] == "query" for call in fake.calls)

    # Oversized invalid-JSON payload returns 413 before MCP parses JSON.
    oversized = client.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {rw_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        content=b"{" + (b"x" * (MAX_BODY + 16)),
    )
    assert oversized.status_code == 413
    assert oversized.json()["error"] == "payload_too_large"

    # Failed-auth rate limit triggers 429 by client IP (XFF ignored without trust).
    client.app.state.failed_auth_rates.limit = 2
    bad_headers = {"Authorization": "Bearer wrong", "X-Forwarded-For": "198.51.100.9"}
    assert client.post("/mcp/", headers=bad_headers, content=b"{}").status_code == 401
    assert client.post("/mcp/", headers=bad_headers, content=b"{}").status_code == 401
    throttled = client.post("/mcp/", headers=bad_headers, content=b"{}")
    assert throttled.status_code == 429
    assert throttled.json()["error"] == "rate_limited"
    client.app.state.failed_auth_rates._hits.clear()

    # Per-token rate limit triggers 429 on valid token.
    client.app.state.agent_rates.limit = 1
    fresh = _bearer(client, ["calendars:read"])
    ok_headers = {
        "Authorization": f"Bearer {fresh}",
        "Accept": "application/json, text/event-stream",
        "X-Forwarded-For": "198.51.100.10",
    }
    assert (
        client.post(
            "/mcp/",
            headers=ok_headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        ).status_code
        == 200
    )
    second = client.post(
        "/mcp/",
        headers=ok_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert second.status_code == 429
    assert second.json()["error"] == "rate_limited"
