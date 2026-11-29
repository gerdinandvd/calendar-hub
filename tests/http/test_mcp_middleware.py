"""Layer-3 bearer-middleware contract checks for the MCP mount."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy.orm import Session
from tests.fakes import FakeRadicale

from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.adapters.sqlite.models import AgentTokenRow
from app.adapters.sync import InProcessSyncCoordinator
from app.adapters.system import InMemoryConfirmStore, InMemoryRateLimiter
from app.application.agent import AgentService
from app.application.tokens import TokenService
from app.config import Settings
from app.domain.agent import hash_token
from app.domain.types import SourceKind, SourceRecord, SyncStateRecord, SyncStatus
from app.mcp.auth import AgentBearerMiddleware


class _FakeClock:
    def __init__(self) -> None:
        self._now = datetime(2031, 5, 1, 8, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def utc_stamp(self) -> str:
        return self._now.strftime("%Y-%m-%dT%H:%M:%SZ")


class _RecordingAudit:
    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None:
        del actor, source_id, message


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


def _harness(tmp_path: Path) -> tuple[object, TokenService, AgentService]:
    db_path = tmp_path / "hub.sqlite"
    engine = make_sqlite_engine(db_path)
    initialize_schema(engine)
    uow = SqliteUnitOfWork(engine)
    _seed_sources(uow)
    clock = _FakeClock()
    audit = _RecordingAudit()
    agent = AgentService(
        uow=cast(Any, uow),
        calendar_store=FakeRadicale(),
        coordinator=InProcessSyncCoordinator(engine=engine, clock=clock, audit=audit),
        clock=clock,
        audit=audit,
        settings=_settings(db_path),
        token_rates=InMemoryRateLimiter(limit=60, window=60.0),
        failed_auth_rates=InMemoryRateLimiter(limit=3, window=60.0),
        confirm_store=InMemoryConfirmStore(ttl=120.0, clock=clock),
    )
    tokens = TokenService(uow=cast(Any, uow), clock=clock, audit=audit)
    return engine, tokens, agent


def test_mcp_bearer_middleware_edge_cases(tmp_path: Path) -> None:
    engine, tokens, agent = _harness(tmp_path)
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
