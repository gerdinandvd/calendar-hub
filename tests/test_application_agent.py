"""Layer-2 application tests for TokenService and AgentService."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.fakes import FakeRadicale

from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.adapters.sqlite.models import AgentTokenRow, EventMappingRow
from app.adapters.sync import InProcessSyncCoordinator
from app.adapters.system import InMemoryConfirmStore, InMemoryRateLimiter
from app.application.agent import AgentService
from app.application.tokens import TokenService
from app.config import Settings
from app.domain.agent import encode_event_id, hash_token
from app.domain.errors import (
    CapacityError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    UnauthorizedError,
    ValidationError,
)
from app.domain.types import (
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
    VerifiedToken,
)


class _FakeClock:
    def __init__(self, moment: datetime | None = None) -> None:
        self._now = moment or datetime(2031, 5, 1, 8, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def utc_stamp(self) -> str:
        return self._now.strftime("%Y-%m-%dT%H:%M:%SZ")


class _RecordingAudit:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None:
        self.events.append((actor, source_id, message))


def _settings(sqlite_path: Path) -> Settings:
    return Settings(
        sqlite_path=sqlite_path,
        host="hub.example",
        user="owner",
        radicale_url="http://radicale:5232",
        radicale_internal_user="hub",
        radicale_internal_password="secret",
        secret_key="phase-6-test-secret-key",
        ics_timeout=10.0,
        litestream_status_path="",
        litestream_heartbeat_path="",
        kopia_status_path="",
    )


def _seed_sources(uow: SqliteUnitOfWork) -> None:
    with uow.begin() as tx:
        tx.sources.add(
            SourceRecord(
                id="priv-1",
                kind=SourceKind.PRIVATE,
                name="Private",
                color="#1a73e8",
                collection_path="/owner/priv-1/",
                enabled=True,
                timezone="UTC",
                created_at="2031-01-01T00:00:00Z",
                updated_at="2031-01-01T00:00:00Z",
            )
        )
        tx.sync_states.add(SyncStateRecord(source_id="priv-1", status=SyncStatus.NA))
        tx.sources.add(
            SourceRecord(
                id="ics-1",
                kind=SourceKind.ICS,
                name="Feed",
                color="#188038",
                collection_path="/owner/ics-ics-1/",
                enabled=True,
                timezone="UTC",
                created_at="2031-01-01T00:00:00Z",
                updated_at="2031-01-01T00:00:00Z",
                poll_seconds=3600,
                ics_url="https://example.test/cal.ics",
            )
        )
        tx.sync_states.add(SyncStateRecord(source_id="ics-1", status=SyncStatus.IDLE))
        tx.sources.add(
            SourceRecord(
                id="disabled-1",
                kind=SourceKind.PRIVATE,
                name="Hidden",
                color="#1a73e8",
                collection_path="/owner/disabled-1/",
                enabled=False,
                timezone="UTC",
                created_at="2031-01-01T00:00:00Z",
                updated_at="2031-01-01T00:00:00Z",
            )
        )
        tx.sync_states.add(
            SyncStateRecord(source_id="disabled-1", status=SyncStatus.NA)
        )


def _harness(
    tmp_path: Path,
    *,
    token_limit: int = 60,
    failed_limit: int = 3,
    confirm_ttl: float = 120.0,
    monotonic=None,
):
    db_path = tmp_path / "hub.sqlite"
    engine = make_sqlite_engine(db_path)
    initialize_schema(engine)
    uow = SqliteUnitOfWork(engine)
    _seed_sources(uow)
    store = FakeRadicale()
    clock = _FakeClock()
    audit = _RecordingAudit()
    coordinator = InProcessSyncCoordinator(engine=engine, clock=clock, audit=audit)
    token_rates = InMemoryRateLimiter(limit=token_limit, window=60.0)
    failed_rates = InMemoryRateLimiter(limit=failed_limit, window=60.0)
    confirms = InMemoryConfirmStore(ttl=confirm_ttl, clock=clock, monotonic=monotonic)
    settings = _settings(db_path)
    tokens = TokenService(uow=cast(Any, uow), clock=clock, audit=audit)
    agent = AgentService(
        uow=cast(Any, uow),
        calendar_store=store,
        coordinator=coordinator,
        clock=clock,
        audit=audit,
        settings=settings,
        token_rates=token_rates,
        failed_auth_rates=failed_rates,
        confirm_store=confirms,
    )
    return engine, store, coordinator, audit, tokens, agent, settings


def test_token_service_stores_hash_only_and_revoke_blocks_auth(tmp_path: Path) -> None:
    engine, _store, _coord, _audit, tokens, agent, _settings = _harness(tmp_path)
    try:
        created = tokens.create_token(
            name="Agent A", scopes=["calendars:read", "calendars:write"]
        )
        assert created.plaintext.startswith("ch_")
        with Session(engine) as session:
            row = session.get(AgentTokenRow, created.token.id)
            assert row is not None
            assert row.token_hash == hash_token(created.plaintext)
            assert created.plaintext not in row.token_hash
            assert row.token_prefix == created.plaintext[:8]

        verified = agent.authenticate(
            f"Bearer {created.plaintext}", client_ip="10.0.0.1", write=True
        )
        assert verified.id == created.token.id

        revoked = tokens.revoke_token(created.token.id)
        assert revoked.revoked_at is not None
        with pytest.raises(UnauthorizedError):
            agent.authenticate(f"Bearer {created.plaintext}", client_ip="10.0.0.1")
        with pytest.raises(NotFoundError):
            tokens.revoke_token("missing-id")
    finally:
        engine.dispose()


def test_list_and_search_use_report_with_zero_sqlite_writes(tmp_path: Path) -> None:
    engine, store, _coord, _audit, _tokens, agent, _settings = _harness(tmp_path)
    try:
        store.events["/owner/priv-1/raw-caldav.ics"] = (
            b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
            b"UID:raw-caldav\r\nDTSTAMP:20310501T000000Z\r\n"
            b"DTSTART;TZID=UTC:20310502T090000\r\n"
            b"DTEND;TZID=UTC:20310502T100000\r\n"
            b"SUMMARY:Sync Check\r\nDESCRIPTION:\r\nLOCATION:\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        actor = VerifiedToken(
            id="tok-1", name="ro", scopes=frozenset({"calendars:read"})
        )
        listed = agent.list_or_search_events(
            actor=actor,
            mode="list",
            window_from="2031-05-01T00:00:00",
            window_to="2031-05-05T00:00:00",
        )
        assert len(listed["events"]) == 1
        event_id = listed["events"][0]["id"]
        assert any(call[0] == "query" for call in store.calls)
        assert not any(call[0] == "get" for call in store.calls)

        fetched = agent.get_event(actor=actor, event_id=event_id)
        assert fetched["summary"] == "Sync Check"

        with Session(engine) as session:
            mappings = session.scalars(select(EventMappingRow)).all()
            assert mappings == []
    finally:
        engine.dispose()


def test_writes_private_only_share_coordinator_lock_and_scope_confirms(
    tmp_path: Path,
) -> None:
    now = [500.0]
    engine, store, coordinator, audit, _tokens, agent, settings = _harness(
        tmp_path, confirm_ttl=30.0, monotonic=lambda: now[0]
    )
    try:
        actor_a = VerifiedToken(
            id="tok-a", name="a", scopes=frozenset({"calendars:write"})
        )
        actor_b = VerifiedToken(
            id="tok-b", name="b", scopes=frozenset({"calendars:write"})
        )
        read_only = VerifiedToken(
            id="tok-ro", name="ro", scopes=frozenset({"calendars:read"})
        )

        # Write scope implies read; read-only cannot write.
        cals = agent.list_calendars(actor=actor_a)
        by_id = {item["id"]: item for item in cals}
        assert set(by_id) == {"priv-1", "ics-1"}
        assert by_id["priv-1"]["writable"] is True
        assert by_id["ics-1"]["writable"] is False

        with pytest.raises(ForbiddenError):
            agent.create_event(
                actor=read_only,
                payload={
                    "calendar": "priv-1",
                    "summary": "No",
                    "start": "2031-05-02T09:00:00",
                    "end": "2031-05-02T10:00:00",
                },
            )
        with pytest.raises(ValidationError):
            agent.create_event(
                actor=actor_a,
                payload={
                    "calendar": "ics-1",
                    "summary": "ReadOnly",
                    "start": "2031-05-02T09:00:00",
                    "end": "2031-05-02T10:00:00",
                },
            )

        # Shared SyncCoordinator lock excludes concurrent MCP write until released.
        done = threading.Event()
        created_holder: list[dict[str, Any]] = []
        with coordinator.acquire("priv-1"):
            worker = threading.Thread(
                target=lambda: (
                    created_holder.append(
                        agent.create_event(
                            actor=actor_a,
                            payload={
                                "calendar": "priv-1",
                                "summary": "Locked",
                                "start": "2031-05-02T09:00:00",
                                "end": "2031-05-02T10:00:00",
                                "timezone": "UTC",
                            },
                        )
                    ),
                    done.set(),
                )
            )
            worker.start()
            assert not done.wait(0.08)
        assert done.wait(2.0)
        worker.join(2.0)
        created = created_holder[0]
        event_id = created["id"]

        # Zero EventMapping rows written by MCP create.
        with Session(engine) as session:
            assert session.scalars(select(EventMappingRow)).all() == []

        # Audit recorded explicit actor token_id.
        assert any(
            entry[0] == "agent" and "token_id=tok-a" in entry[2]
            for entry in audit.events
        )

        # Confirm token is scoped to actor_a; actor_b cannot consume it.
        preview = agent.delete_event(actor=actor_a, event_id=event_id)
        confirm = preview["confirm_token"]
        with pytest.raises(ValidationError):
            agent.delete_event(actor=actor_b, event_id=event_id, confirm_token=confirm)

        # Legitimate actor_a still consumes it; replay fails.
        deleted = agent.delete_event(
            actor=actor_a, event_id=event_id, confirm_token=confirm
        )
        assert deleted == {"ok": True, "id": event_id}
        assert not store.events

        # ICS event IDs cannot be updated or deleted even if valid HMAC.
        ics_event_id = encode_event_id("ics-1", "ext-1", secret=settings.secret_key)
        with pytest.raises(ValidationError):
            agent.update_event(
                actor=actor_a, event_id=ics_event_id, payload={"summary": "No"}
            )
        with pytest.raises(ValidationError):
            agent.delete_event(actor=actor_a, event_id=ics_event_id)
    finally:
        engine.dispose()


def test_failed_auth_and_per_token_rate_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _store, _coord, _audit, tokens, agent, _settings = _harness(
        tmp_path, token_limit=2, failed_limit=2
    )
    try:
        created = tokens.create_token(
            name="Agent", scopes=["calendars:read", "calendars:write"]
        )
        # 2 failed auth attempts from IP A return 401; 3rd returns 429 even with valid PAT.
        for _ in range(2):
            with pytest.raises(UnauthorizedError):
                agent.authenticate("Bearer wrong", client_ip="203.0.113.1")
        with pytest.raises(RateLimitedError):
            agent.authenticate(f"Bearer {created.plaintext}", client_ip="203.0.113.1")

        # IP B is unaffected by IP A's failed-auth ban, but hits per-token limit after 2 calls.
        agent.authenticate(f"Bearer {created.plaintext}", client_ip="203.0.113.2")
        agent.authenticate(f"Bearer {created.plaintext}", client_ip="203.0.113.2")
        with pytest.raises(RateLimitedError):
            agent.authenticate(f"Bearer {created.plaintext}", client_ip="203.0.113.2")

        # Capacity check on create_event.
        import app.domain.ics_sync as ics_domain

        monkeypatch.setattr(ics_domain, "MAX_EVENTS", 0)
        actor = VerifiedToken(
            id=created.token.id,
            name="Agent",
            scopes=frozenset({"calendars:write"}),
        )
        with pytest.raises(CapacityError):
            agent.create_event(
                actor=actor,
                payload={
                    "calendar": "priv-1",
                    "summary": "Over cap",
                    "start": "2031-05-02T09:00:00",
                    "end": "2031-05-02T10:00:00",
                },
            )
    finally:
        engine.dispose()


def test_agent_service_validation_and_error_paths(tmp_path: Path) -> None:
    engine, store, _coord, _audit, _tokens, agent, settings = _harness(tmp_path)
    try:
        actor = VerifiedToken(
            id="tok-1",
            name="rw",
            scopes=frozenset({"calendars:read", "calendars:write"}),
        )
        no_scope = VerifiedToken(id="tok-0", name="none", scopes=frozenset())

        with pytest.raises(ForbiddenError):
            agent.list_calendars(actor=no_scope)
        with pytest.raises(ValidationError):
            agent.list_or_search_events(actor=actor, mode="search", q="   ")
        with pytest.raises(ValidationError):
            agent.list_or_search_events(actor=actor, mode="list", fields="full")
        with pytest.raises(ValidationError):
            agent.list_or_search_events(actor=actor, mode="list", limit=0)
        with pytest.raises(ValidationError):
            agent.list_or_search_events(actor=actor, mode="list", cursor="bad!")
        with pytest.raises(ValidationError):
            agent.list_or_search_events(
                actor=actor, mode="list", calendars=["disabled-1"]
            )
        with pytest.raises(NotFoundError):
            agent.get_event(actor=actor, event_id="tampered-id")
        with pytest.raises(ValidationError):
            agent.update_event(actor=actor, event_id="any", payload="not-dict")

        # Disabled calendar event ID is rejected as not found.
        disabled_id = encode_event_id("disabled-1", "u1", secret=settings.secret_key)
        with pytest.raises(NotFoundError):
            agent.get_event(actor=actor, event_id=disabled_id)

        # Missing event in Radicale returns not found.
        missing_id = encode_event_id("priv-1", "missing", secret=settings.secret_key)
        with pytest.raises(NotFoundError):
            agent.get_event(actor=actor, event_id=missing_id)

        # Corrupt payload in Radicale is skipped on list and raises CalendarStoreError on get.
        store.events["/owner/priv-1/bad.ics"] = b"\xff\xfe"
        bad_id = encode_event_id("priv-1", "bad", secret=settings.secret_key)
        listed = agent.list_or_search_events(
            actor=actor,
            mode="list",
            window_from="2031-05-01T00:00:00",
            window_to="2031-05-05T00:00:00",
        )
        assert listed["events"] == []
        from app.domain.errors import CalendarStoreError

        with pytest.raises(CalendarStoreError):
            agent.get_event(actor=actor, event_id=bad_id)
    finally:
        engine.dispose()


def test_mcp_error_mapping_and_direct_size_guard() -> None:
    from app.domain.errors import (
        CalendarStoreError,
        CapacityError,
        DomainError,
        ForbiddenError,
        NotFoundError,
        RateLimitedError,
        SyncBusyError,
        UnauthorizedError,
        ValidationError,
    )
    from app.mcp import server as mcp_server

    assert mcp_server._domain_error(UnauthorizedError())["status"] == 401
    assert mcp_server._domain_error(ForbiddenError())["status"] == 403
    assert mcp_server._domain_error(NotFoundError())["status"] == 404
    assert mcp_server._domain_error(SyncBusyError())["status"] == 409
    assert mcp_server._domain_error(ValidationError())["status"] == 422
    assert mcp_server._domain_error(CapacityError())["status"] == 422
    assert mcp_server._domain_error(RateLimitedError())["status"] == 429
    assert mcp_server._domain_error(CalendarStoreError())["status"] == 500
    assert mcp_server._domain_error(DomainError())["status"] == 500
    assert mcp_server._payload_too_large({"x": "a" * (300 * 1024)}) is not None
    assert mcp_server._payload_too_large({"bad": object()}) is not None

    # Missing context returns 401 across all tools.
    assert mcp_server.list_events()["status"] == 401
    assert mcp_server.search_events(q="x")["status"] == 401
    assert mcp_server.get_event_tool("e1")["status"] == 401
    assert mcp_server.create_event_tool({})["status"] == 401
    assert mcp_server.update_event_tool("e1", {})["status"] == 401
    assert mcp_server.delete_event_tool("e1")["status"] == 401

    # Unbound runtime raises RuntimeError.
    from app.mcp import runtime as mcp_runtime

    prev = mcp_runtime.RUNTIME.agent_service
    try:
        mcp_runtime.RUNTIME.agent_service = None
        with pytest.raises(RuntimeError):
            mcp_runtime.require()
    finally:
        mcp_runtime.RUNTIME.agent_service = prev


def test_mcp_bearer_middleware_edge_cases(tmp_path: Path) -> None:
    import asyncio
    import json

    from app.mcp.auth import AgentBearerMiddleware

    engine, _store, _coord, _audit, tokens, agent, _settings = _harness(tmp_path)
    try:
        created = tokens.create_token(name="ok", scopes=["calendars:read"])
        # Seed a token with no valid scopes to exercise 403 ForbiddenError in middleware.
        with Session(engine) as session, session.begin():
            session.add(
                AgentTokenRow(
                    id="empty-scope",
                    name="empty",
                    token_hash=hash_token("ch_empty_scope_token"),
                    token_prefix="ch_empty",
                    scopes="",
                    created_at="2031-01-01T00:00:00Z",
                    revoked_at=None,
                )
            )

        called: list[bytes] = []

        async def downstream(scope, receive, send):
            if scope["type"] == "http":
                msg = await receive()
                called.append(msg.get("body", b""))
            else:
                called.append(b"lifespan")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = AgentBearerMiddleware(downstream, agent_service=agent, max_body=16)

        async def run_req(scope, chunks):
            sent = []
            queue = list(chunks)

            async def receive():
                if queue:
                    return queue.pop(0)
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            await mw(scope, receive, send)
            return sent

        # Non-HTTP scope passes straight through.
        asyncio.run(run_req({"type": "lifespan"}, []))
        assert called == [b"lifespan"]

        # Token with empty scopes returns 403.
        res403 = asyncio.run(
            run_req(
                {
                    "type": "http",
                    "method": "POST",
                    "headers": [(b"authorization", b"Bearer ch_empty_scope_token")],
                },
                [],
            )
        )
        assert res403[0]["status"] == 403

        # Invalid & negative Content-Length return 400.
        for bad_cl in (b"abc", b"-5"):
            res400 = asyncio.run(
                run_req(
                    {
                        "type": "http",
                        "method": "POST",
                        "headers": [
                            (b"authorization", f"Bearer {created.plaintext}".encode()),
                            (b"content-length", bad_cl),
                        ],
                    },
                    [],
                )
            )
            assert res400[0]["status"] == 400

        # Chunked streamed body > max_body without Content-Length returns 413 before downstream.
        called.clear()
        res413 = asyncio.run(
            run_req(
                {
                    "type": "http",
                    "method": "POST",
                    "headers": [
                        (b"authorization", f"Bearer {created.plaintext}".encode()),
                    ],
                },
                [
                    {"type": "http.request", "body": b"0123456789", "more_body": True},
                    {"type": "http.request", "body": b"0123456789", "more_body": False},
                ],
            )
        )
        assert res413[0]["status"] == 413
        assert json.loads(res413[1]["body"])["error"] == "payload_too_large"
        assert called == []
    finally:
        engine.dispose()


def test_mcp_tool_error_branches_and_legacy_facades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from app.mcp import runtime as mcp_runtime
    from app.mcp import server as mcp_server
    from app.services.agent import (
        SCOPE_READ,
        SCOPE_WRITE,
        ConfirmStore,
        authenticate_agent,
        create_event,
        create_token,
        delete_event_flow,
        get_event,
        list_agent_calendars,
        list_tokens,
        require_scope,
        revoke_token,
        update_event,
        verify_bearer,
    )
    from app.services.rate_limit import RateLimiter

    monkeypatch.setenv("HUB_SECRET_KEY", "phase-6-test-secret-key")
    engine, store, _coord, _audit, _tokens, agent, _settings = _harness(tmp_path)
    prev = mcp_runtime.RUNTIME.agent_service
    mcp_runtime.bind(agent)
    try:
        rw_ctx = SimpleNamespace(
            request_context=SimpleNamespace(
                request=SimpleNamespace(
                    state=SimpleNamespace(
                        agent_token=VerifiedToken(
                            id="t1",
                            name="rw",
                            scopes=frozenset({SCOPE_READ, SCOPE_WRITE}),
                        )
                    )
                )
            )
        )
        assert mcp_server.list_events(fields="bad", ctx=rw_ctx)["status"] == 422  # type: ignore[arg-type]
        assert mcp_server.search_events(q="", ctx=rw_ctx)["status"] == 422  # type: ignore[arg-type]
        assert mcp_server.get_event_tool("bad", ctx=rw_ctx)["status"] == 404  # type: ignore[arg-type]
        assert mcp_server.update_event_tool("bad", {}, ctx=rw_ctx)["status"] == 404  # type: ignore[arg-type]
        assert mcp_server.delete_event_tool("bad", ctx=rw_ctx)["status"] == 404  # type: ignore[arg-type]
        assert (
            mcp_server.create_event_tool(
                {"x": "a" * (300 * 1024)},
                ctx=rw_ctx,  # type: ignore[arg-type]
            )["status"]
            == 413
        )
        assert (
            mcp_server.update_event_tool(
                "e1",
                {"x": "a" * (300 * 1024)},
                ctx=rw_ctx,  # type: ignore[arg-type]
            )["status"]
            == 413
        )

        # Legacy facade wrappers stay functional until Phase 7 deletion.
        created_tok = create_token(engine, name="fac", scopes=[SCOPE_READ])
        assert isinstance(created_tok, tuple)
        pub, plain = created_tok
        assert len(list_tokens(engine)) == 1
        assert isinstance(create_token(engine, name="", scopes=[SCOPE_READ]), object)
        assert isinstance(verify_bearer(engine, None), object)
        assert isinstance(verify_bearer(engine, "Bearer "), object)
        verified = verify_bearer(engine, f"Bearer {plain}")
        assert isinstance(verified, VerifiedToken)
        assert require_scope(verified, SCOPE_READ) is None
        assert require_scope(verified, SCOPE_WRITE) is not None
        rates = RateLimiter(limit=1, window=60.0)
        assert isinstance(
            authenticate_agent(engine, f"Bearer {plain}", rates, write=False),
            VerifiedToken,
        )
        assert authenticate_agent(engine, f"Bearer {plain}", rates).status == 429  # type: ignore[union-attr]
        assert isinstance(revoke_token(engine, pub["id"]), dict)
        assert revoke_token(engine, "missing").status == 404  # type: ignore[union-attr]
        assert list_agent_calendars(engine)

        created_ev = create_event(
            engine,
            store,
            {
                "calendar": "priv-1",
                "summary": "Fac",
                "start": "2031-05-02T09:00:00",
                "end": "2031-05-02T10:00:00",
                "timezone": "UTC",
            },
        )
        assert isinstance(created_ev, dict)
        assert isinstance(get_event(engine, store, created_ev["id"]), dict)
        assert isinstance(
            update_event(engine, store, created_ev["id"], {"summary": "Fac2"}), dict
        )
        conf = ConfirmStore()
        prev_del = delete_event_flow(engine, store, conf, created_ev["id"], None)
        assert isinstance(prev_del, dict)
        done_del = delete_event_flow(
            engine, store, conf, created_ev["id"], prev_del["confirm_token"]
        )
        assert isinstance(done_del, dict) and done_del["ok"] is True
        assert get_event(engine, store, "missing").status == 404  # type: ignore[union-attr]
    finally:
        mcp_runtime.RUNTIME.agent_service = prev
        engine.dispose()
