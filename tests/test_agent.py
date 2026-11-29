"""Agent PATs, Tokens UI, and MCP mount."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import create_private_source

from app.adapters.sqlite.models import AgentTokenRow, EventMappingRow
from app.adapters.system import InMemoryConfirmStore, InMemoryRateLimiter
from app.domain.agent import MAX_BODY
from app.domain.expand import expand_object
from app.domain.types import CalendarEvent, CalendarObject, VerifiedToken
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


def test_admin_tokens_page_and_revoke(hub_client) -> None:
    client = hub_client
    page = client.get("/tokens")
    assert page.status_code == 200
    assert b"Agent tokens" in page.content or b"agent" in page.content.lower()
    created = client.post(
        "/tokens",
        data={"name": "Cursor", "scope": ["calendars:read", "calendars:write"]},
        headers={"HX-Request": "true"},
    )
    assert created.status_code == 200
    assert created.headers.get("cache-control") == "no-store"
    assert b"ch_" in created.content

    match = re.search(rb"ch_[A-Za-z0-9_-]+", created.content)
    assert match is not None
    plaintext = match.group(0).decode("ascii")

    # Plaintext is never shown again on reload and never stored in SQLite.
    tokens = client.get("/tokens")
    assert tokens.status_code == 200
    assert plaintext.encode("ascii") not in tokens.content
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


def test_mcp_requires_bearer_and_lists_tools(hub_client) -> None:
    client = hub_client
    denied = client.post("/mcp/")
    assert denied.status_code == 401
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


def test_expand_weekly_occurrences() -> None:
    master = CalendarEvent(
        uid="series-1",
        summary="Standup",
        description="",
        location="",
        status=None,
        start_value="20320601T090000",
        end_value="20320601T093000",
        all_day=False,
        timezone="UTC",
        dtstamp="20320601T000000Z",
        rrules=("FREQ=DAILY;COUNT=3",),
    )
    obj = CalendarObject(uid="series-1", version="1", components=(master,))
    found = expand_object(
        obj,
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert len(found) == 3
    assert found[0].is_occurrence is True


def test_expand_all_day_rrule() -> None:
    master = CalendarEvent(
        uid="allday-1",
        summary="Holiday",
        description="",
        location="",
        status=None,
        start_value="20320601",
        end_value="20320602",
        all_day=True,
        timezone=None,
        dtstamp="20320601T000000Z",
        rrules=("FREQ=DAILY;COUNT=3",),
    )
    obj = CalendarObject(uid="allday-1", version="1", components=(master,))
    found = expand_object(
        obj,
        datetime(2032, 6, 1, tzinfo=UTC),
        datetime(2032, 6, 10, tzinfo=UTC),
    )
    assert len(found) == 3
    assert found[0].all_day is True
    assert found[0].start == "2032-06-01"


def test_mcp_tools_call_services(hub_client) -> None:
    client = hub_client
    source = create_private_source(client, name="Desk", timezone_name="UTC")
    ctx = _fake_mcp_ctx(
        VerifiedToken(
            id="mcp-test",
            name="mcp",
            scopes=frozenset({"calendars:read", "calendars:write"}),
        )
    )
    assert mcp_server.list_calendars()["status"] == 401
    calendars = mcp_server.list_calendars(ctx=ctx)  # type: ignore[arg-type]
    assert calendars["calendars"]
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
    got = mcp_server.get_event_tool(created["id"], fields="standard", ctx=ctx)  # type: ignore[arg-type]
    assert got["summary"] == "Via MCP"
    updated = mcp_server.update_event_tool(
        created["id"],
        {"summary": "MCP2"},
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert updated["summary"] == "MCP2"
    preview = mcp_server.delete_event_tool(created["id"], ctx=ctx)  # type: ignore[arg-type]
    assert "confirm_token" in preview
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
    assert "error" not in searched


def test_mcp_read_only_cannot_write(hub_client) -> None:
    client = hub_client
    source = create_private_source(client, name="Desk", timezone_name="UTC")
    ctx = _fake_mcp_ctx(
        VerifiedToken(id="ro", name="ro", scopes=frozenset({"calendars:read"}))
    )
    created = mcp_server.create_event_tool(
        {
            "calendar": source["id"],
            "summary": "Nope",
            "start": "2033-01-02T10:00:00",
            "end": "2033-01-02T11:00:00",
            "timezone": "UTC",
        },
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert created["error"] == "forbidden"
    assert created["status"] == 403


def test_patch_preserves_exdate_and_exceptions_without_mapping_rows(
    hub_client, fake_radicale
) -> None:
    client, fake = hub_client, fake_radicale
    source = create_private_source(client, name="Desk", timezone_name="UTC")
    new_path = f"{source['collection_path'].rstrip('/')}/keep-series.ics"
    fake.events[new_path] = (
        b"BEGIN:VCALENDAR\r\n"
        b"VERSION:2.0\r\n"
        b"BEGIN:VEVENT\r\n"
        b"UID:keep-series\r\n"
        b"DTSTAMP:20350301T000000Z\r\n"
        b"DTSTART:20350301T090000Z\r\n"
        b"DTEND:20350301T100000Z\r\n"
        b"SUMMARY:Series\r\n"
        b"RRULE:FREQ=DAILY;COUNT=5\r\n"
        b"EXDATE:20350303T090000Z\r\n"
        b"END:VEVENT\r\n"
        b"BEGIN:VEVENT\r\n"
        b"UID:keep-series\r\n"
        b"RECURRENCE-ID:20350302T090000Z\r\n"
        b"DTSTAMP:20350301T000000Z\r\n"
        b"DTSTART:20350302T110000Z\r\n"
        b"DTEND:20350302T120000Z\r\n"
        b"SUMMARY:Moved\r\n"
        b"END:VEVENT\r\n"
        b"END:VCALENDAR\r\n"
    )
    ctx = _fake_mcp_ctx(
        VerifiedToken(
            id="rw",
            name="rw",
            scopes=frozenset({"calendars:read", "calendars:write"}),
        )
    )
    listed = mcp_server.list_events(
        window_from="2035-03-01T00:00:00",
        window_to="2035-03-06T00:00:00",
        ctx=ctx,  # type: ignore[arg-type]
    )
    event_id = listed["events"][0]["id"]
    patched = mcp_server.update_event_tool(
        event_id,
        {"summary": "Series2"},
        ctx=ctx,  # type: ignore[arg-type]
    )
    assert patched["summary"] == "Series2"
    stored = fake.events[new_path].decode("utf-8")
    assert "EXDATE" in stored
    assert "RECURRENCE-ID" in stored
    assert "Series2" in stored

    with Session(client.app.state.engine) as session:
        assert session.scalars(select(EventMappingRow)).all() == []


def test_confirm_mismatch_keeps_token() -> None:
    store = InMemoryConfirmStore(ttl=60)
    token, _expires = store.issue(
        token_id="tok-1", event_id="event-a", preview={"id": "event-a"}
    )
    assert store.consume(token, token_id="tok-1", event_id="event-b") is None
    assert store.consume(token, token_id="tok-2", event_id="event-a") is None
    assert store.consume(token, token_id="tok-1", event_id="event-a") is not None


def test_rate_limiter_does_not_extend_ban() -> None:
    limiter = InMemoryRateLimiter(limit=2, window=60.0)
    assert limiter.allow("k", now=100.0) is True
    assert limiter.allow("k", now=101.0) is True
    assert limiter.allow("k", now=102.0) is False
    assert limiter.allow("k", now=103.0) is False
    assert limiter.allow("k", now=161.0) is True


def test_mcp_http_end_to_end_scopes_body_limit_and_rate_limits(
    hub_client, fake_radicale
) -> None:
    client, fake = hub_client, fake_radicale
    source = create_private_source(client, name="Desk", timezone_name="UTC")
    ro_token = client.app.state.token_service.create_token(
        name="ro", scopes=["calendars:read"]
    ).plaintext
    rw_token = client.app.state.token_service.create_token(
        name="rw", scopes=["calendars:read", "calendars:write"]
    ).plaintext

    # tools/list does not expose internal ctx parameter.
    listed_tools = _mcp_call(client, ro_token, "tools/list")
    tools = {tool["name"]: tool for tool in listed_tools["result"]["tools"]}
    assert "create_event" in tools
    assert "ctx" not in tools["create_event"]["inputSchema"].get("properties", {})

    # Read-only PAT can list calendars, cannot create events.
    cals = _mcp_call(
        client,
        ro_token,
        "tools/call",
        {"name": "list_calendars", "arguments": {}},
    )
    cals_payload = json.loads(cals["result"]["content"][0]["text"])
    assert cals_payload["calendars"][0]["id"] == source["id"]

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
    denied_payload = json.loads(denied["result"]["content"][0]["text"])
    assert denied_payload["status"] == 403
    assert denied_payload["error"] == "forbidden"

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
    created_payload = json.loads(created["result"]["content"][0]["text"])
    assert created_payload["summary"] == "HTTP MCP"
    event_id = created_payload["id"]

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
    events_payload = json.loads(events["result"]["content"][0]["text"])
    assert events_payload["events"][0]["id"] == event_id
    assert any(call[0] == "query" for call in fake.calls)

    # Oversized invalid-JSON payload returns 413 BEFORE MCP parses JSON.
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

    # Failed-auth rate limit triggers 429 by client IP.
    client.app.state.failed_auth_rates.limit = 2
    bad_headers = {"Authorization": "Bearer wrong", "X-Forwarded-For": "198.51.100.9"}
    assert client.post("/mcp/", headers=bad_headers, content=b"{}").status_code == 401
    assert client.post("/mcp/", headers=bad_headers, content=b"{}").status_code == 401
    throttled = client.post("/mcp/", headers=bad_headers, content=b"{}")
    assert throttled.status_code == 429
    assert throttled.json()["error"] == "rate_limited"

    # Per-token rate limit triggers 429 on valid token.
    client.app.state.agent_rates.limit = 1
    fresh = client.app.state.token_service.create_token(
        name="limited", scopes=["calendars:read"]
    ).plaintext
    ok_headers = {
        "Authorization": f"Bearer {fresh}",
        "Accept": "application/json, text/event-stream",
        "X-Forwarded-For": "198.51.100.10",
    }
    first = client.post(
        "/mcp/",
        headers=ok_headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert first.status_code == 200
    second = client.post(
        "/mcp/",
        headers=ok_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert second.status_code == 429
    assert second.json()["error"] == "rate_limited"


def test_tokens_ui_validation_errors(hub_client) -> None:
    client = hub_client
    bad_name = client.post(
        "/tokens",
        data={"name": "   ", "scope": ["calendars:read"]},
        headers={"HX-Request": "true"},
    )
    assert bad_name.status_code == 200
    assert "cache-control" not in bad_name.headers

    bad_scope = client.post(
        "/tokens",
        data={"name": "NoScopes"},
        headers={"HX-Request": "true"},
    )
    assert bad_scope.status_code == 200

    missing_revoke = client.post(
        "/tokens/does-not-exist/revoke",
        headers={"HX-Request": "true"},
    )
    assert missing_revoke.status_code == 200
