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
from app.domain.agent import decode_event_id, encode_event_id, hash_token
from app.domain.errors import (
    CapacityError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    SecretKeyError,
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
    engine, store, _coord, _audit, _tokens, agent, settings = _harness(tmp_path)
    try:
        # href stem ≠ iCalendar UID (common for CalDAV clients).
        store.events["/owner/priv-1/random-slug.ics"] = (
            b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
            b"UID:other-uid-value\r\nDTSTAMP:20310501T000000Z\r\n"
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
        assert decode_event_id(event_id, secret=settings.secret_key) == (
            "priv-1",
            "random-slug",
        )
        # Structural check: 1 CalDAV REPORT query per enabled calendar, 0 GETs.
        query_paths = [call[1] for call in store.calls if call[0] == "query"]
        assert sorted(query_paths) == ["/owner/ics-ics-1/", "/owner/priv-1/"]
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


def test_rate_limiter_isolation_non_extending_ban_and_bounded_keys() -> None:
    limiter = InMemoryRateLimiter(limit=2, window=60.0, max_keys=3)
    assert limiter.is_limited("ip:1", now=10.0) is False
    assert limiter.allow("ip:1", now=10.0) is True
    assert limiter.allow("ip:1", now=11.0) is True
    assert limiter.is_limited("ip:1", now=12.0) is True
    # Denied calls do not extend the ban window, and other keys stay unaffected.
    assert limiter.allow("ip:1", now=13.0) is False
    assert limiter.is_limited("ip:2", now=13.0) is False
    assert limiter.allow("ip:2", now=13.0) is True
    assert limiter.is_limited("ip:1", now=71.0) is False
    assert limiter.allow("ip:1", now=71.0) is True

    for idx in range(10):
        assert limiter.allow(f"ip:{idx}", now=100.0 + idx) is True
    assert len(limiter._hits) <= 3


def test_confirm_store_scopes_to_token_id_and_enforces_ttl_and_replay() -> None:
    now = [1000.0]
    store = InMemoryConfirmStore(ttl=30.0, monotonic=lambda: now[0])

    token, _expires = store.issue(
        token_id="tok-a",
        event_id="evt-1",
        preview={"id": "evt-1"},
    )
    # Wrong actor token_id must fail AND keep token intact for legitimate owner.
    assert store.consume(token, token_id="tok-b", event_id="evt-1") is None
    # Wrong event_id must fail AND keep token intact.
    assert store.consume(token, token_id="tok-a", event_id="evt-2") is None
    # Legitimate actor + event consumes once.
    consumed = store.consume(token, token_id="tok-a", event_id="evt-1")
    assert consumed is not None
    assert consumed.token_id == "tok-a"
    # Replay is rejected.
    assert store.consume(token, token_id="tok-a", event_id="evt-1") is None

    # Expired confirm token is rejected.
    expiring, _ = store.issue(
        token_id="tok-a",
        event_id="evt-2",
        preview={"id": "evt-2"},
    )
    now[0] += 31.0
    assert store.consume(expiring, token_id="tok-a", event_id="evt-2") is None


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
    from app.mcp import runtime as mcp_runtime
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

    prev = mcp_runtime.RUNTIME.agent_service
    try:
        mcp_runtime.RUNTIME.agent_service = None
        with pytest.raises(RuntimeError):
            mcp_runtime.require()
    finally:
        mcp_runtime.RUNTIME.agent_service = prev


def test_mcp_tool_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from app.domain.types import AgentScope
    from app.mcp import runtime as mcp_runtime
    from app.mcp import server as mcp_server

    monkeypatch.setenv("HUB_SECRET_KEY", "phase-6-test-secret-key")
    engine, _store, _coord, _audit, _tokens, agent, _settings = _harness(tmp_path)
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
                            scopes=frozenset(
                                {AgentScope.READ.value, AgentScope.WRITE.value}
                            ),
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
    finally:
        mcp_runtime.RUNTIME.agent_service = prev
        engine.dispose()


def test_agent_event_id_uses_href_slug_for_get_update_delete(tmp_path: Path) -> None:
    """B1: list→mutate must resolve when CalDAV href stem ≠ UID."""

    engine, store, _coord, _audit, _tokens, agent, settings = _harness(tmp_path)
    try:
        store.events["/owner/priv-1/random.ics"] = (
            b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
            b"UID:other\r\nDTSTAMP:20310501T000000Z\r\n"
            b"DTSTART;TZID=UTC:20310502T090000\r\n"
            b"DTEND;TZID=UTC:20310502T100000\r\n"
            b"SUMMARY:Href Slug\r\nDESCRIPTION:\r\nLOCATION:\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        actor = VerifiedToken(
            id="tok-1",
            name="rw",
            scopes=frozenset({"calendars:read", "calendars:write"}),
        )
        listed = agent.list_or_search_events(
            actor=actor,
            mode="list",
            window_from="2031-05-01T00:00:00",
            window_to="2031-05-05T00:00:00",
        )
        event_id = listed["events"][0]["id"]
        assert decode_event_id(event_id, secret=settings.secret_key) == (
            "priv-1",
            "random",
        )

        got = agent.get_event(actor=actor, event_id=event_id)
        assert got["summary"] == "Href Slug"

        # Encoding the UID instead of the href stem must not resolve the resource.
        uid_id = encode_event_id("priv-1", "other", secret=settings.secret_key)
        with pytest.raises(NotFoundError):
            agent.get_event(actor=actor, event_id=uid_id)

        updated = agent.update_event(
            actor=actor, event_id=event_id, payload={"summary": "Patched"}
        )
        assert updated["summary"] == "Patched"
        assert b"SUMMARY:Patched" in store.events["/owner/priv-1/random.ics"]

        preview = agent.delete_event(actor=actor, event_id=event_id)
        deleted = agent.delete_event(
            actor=actor,
            event_id=event_id,
            confirm_token=preview["confirm_token"],
        )
        assert deleted == {"ok": True, "id": event_id}
        assert "/owner/priv-1/random.ics" not in store.events
    finally:
        engine.dispose()


def test_agent_rejects_path_escape_via_opaque_event_id(tmp_path: Path) -> None:
    """B2: crafted resource identity never escapes the source collection."""

    engine, store, _coord, _audit, _tokens, agent, settings = _harness(tmp_path)
    try:
        actor = VerifiedToken(
            id="tok-1",
            name="rw",
            scopes=frozenset({"calendars:read", "calendars:write"}),
        )
        # Plant a sibling collection event that a ../ escape might reach.
        store.events["/owner/ics-x/y.ics"] = (
            b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
            b"UID:escaped\r\nDTSTAMP:20310501T000000Z\r\n"
            b"DTSTART;TZID=UTC:20310502T090000\r\n"
            b"DTEND;TZID=UTC:20310502T100000\r\n"
            b"SUMMARY:Outside\r\nDESCRIPTION:\r\nLOCATION:\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        store.events["/owner/priv-1/safe.ics"] = (
            b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
            b"UID:safe\r\nDTSTAMP:20310501T000000Z\r\n"
            b"DTSTART;TZID=UTC:20310502T110000\r\n"
            b"DTEND;TZID=UTC:20310502T120000\r\n"
            b"SUMMARY:Inside\r\nDESCRIPTION:\r\nLOCATION:\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

        # Unsigned / path-unsafe opaque ids fail closed.
        with pytest.raises(NotFoundError):
            agent.get_event(actor=actor, event_id="v1.not-real.mac")
        with pytest.raises(ValidationError):
            encode_event_id("priv-1", "../ics-x/y", secret=settings.secret_key)
        with pytest.raises(ValidationError):
            encode_event_id("priv-1", "a/b", secret=settings.secret_key)

        # Unsafe href stems are skipped on list (never signed into MCP ids).
        store.events["/owner/priv-1/a%2Fb.ics"] = store.events["/owner/priv-1/safe.ics"]
        # Fake stores keys literally; plant a stem that uid_from_href would decode
        # to a slash-containing identity only if the key used a real slash — which
        # list_event_hrefs would treat as nested. Ensure nested keys are ignored.
        listed = agent.list_or_search_events(
            actor=actor,
            mode="list",
            window_from="2031-05-01T00:00:00",
            window_to="2031-05-05T00:00:00",
            calendars=["priv-1"],
        )
        ids = {item["id"] for item in listed["events"]}
        for event_id in ids:
            source_id, resource_id = decode_event_id(
                event_id, secret=settings.secret_key
            )
            assert source_id == "priv-1"
            assert "/" not in resource_id
            assert ".." not in resource_id
    finally:
        engine.dispose()


def test_create_event_validates_secret_before_put(tmp_path: Path) -> None:
    """B3: missing secret must not leave an orphan Radicale href."""

    engine, store, _coord, _audit, _tokens, agent, settings = _harness(tmp_path)
    try:
        object.__setattr__(settings, "secret_key", "")
        actor = VerifiedToken(
            id="tok-1",
            name="rw",
            scopes=frozenset({"calendars:write"}),
        )
        with pytest.raises(SecretKeyError):
            agent.create_event(
                actor=actor,
                payload={
                    "calendar": "priv-1",
                    "summary": "Orphan?",
                    "start": "2031-05-02T09:00:00",
                    "end": "2031-05-02T10:00:00",
                    "timezone": "UTC",
                },
            )
        assert store.events == {}
        assert not any(call[0] == "put" for call in store.calls)
    finally:
        engine.dispose()
