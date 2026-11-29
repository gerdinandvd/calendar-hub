"""FastAPI process. Opens the database on startup and closes it on shutdown."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI

from app.access import install_access
from app.adapters.crypto import AesGcmCipher
from app.adapters.http_feed import HttpFeedFetcher
from app.adapters.sqlite import SqliteUnitOfWork, make_sqlite_engine
from app.adapters.sync import InProcessSyncCoordinator
from app.adapters.system import (
    InMemoryConfirmStore,
    InMemoryRateLimiter,
    StructuredAuditLogger,
    SystemClock,
)
from app.api.routers.agent import router as agent_router
from app.api.routers.caldav_info import router as caldav_router
from app.api.routers.health import router as health_router
from app.api.routers.sources import router as sources_router
from app.api.routers.sync import router as sync_router
from app.api.routers.webhooks import router as webhooks_router
from app.application.agent import AgentService
from app.application.ics_sync import IcsSyncService
from app.application.sources import SourceService
from app.application.tokens import TokenService
from app.config import Settings
from app.db.models import Base
from app.health import Heartbeat
from app.log import configure_logging
from app.mcp.auth import AgentBearerMiddleware
from app.mcp.runtime import bind as bind_mcp
from app.mcp.server import build_mcp_app
from app.mcp.server import mcp as mcp_server
from app.ports.calendar_store import CalendarStore
from app.ports.feed import FeedFetcher
from app.radicale.client import RadicaleClient
from app.services.agent.query import ensure_mapping_uid_index
from app.services.sources.sync_ops import (
    ensure_sync_states,
    migrate_ics_collection_paths,
)
from app.sync.runner import arm, set_coordinator
from app.sync.scheduler import Scheduler
from app.ui.pages import router as pages_router


class _McpMount:
    """ASGI placeholder replaced during lifespan once the DB is open."""

    def __init__(self) -> None:
        self.app: Any | None = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if self.app is None:
            from starlette.responses import JSONResponse

            response = JSONResponse(
                {"error": "not_ready", "detail": "MCP is starting."},
                status_code=503,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


_mcp_mount = _McpMount()


def bind_calendar_store(app: FastAPI, store: CalendarStore) -> None:
    """Keep calendar store, scheduler, and services pointing at the same store."""

    app.state.calendar_store = store
    app.state.radicale = store
    scheduler = getattr(app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.radicale = store
    service = getattr(app.state, "source_service", None)
    if service is not None:
        service.rebind_store(store)
    sync_service = getattr(app.state, "ics_sync_service", None)
    if sync_service is not None:
        sync_service.rebind_store(store)
    agent_service = getattr(app.state, "agent_service", None)
    if agent_service is not None:
        agent_service.rebind_store(store)


def bind_feed_fetcher(app: FastAPI, fetcher: FeedFetcher) -> None:
    """Replace the ICS feed fetcher (tests bind a localhost-friendly fetcher)."""

    app.state.feed_fetcher = fetcher
    sync_service = getattr(app.state, "ics_sync_service", None)
    if sync_service is not None:
        sync_service.rebind_fetcher(fetcher)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    engine = make_sqlite_engine(settings.sqlite_path)
    app.state.engine = engine
    uow = SqliteUnitOfWork(engine)
    app.state.uow = uow
    clock = SystemClock()
    audit = StructuredAuditLogger()
    app.state.clock = clock
    app.state.audit = audit
    cipher = AesGcmCipher(settings.secret_key) if settings.secret_key else None
    app.state.cipher = cipher
    feed_fetcher = HttpFeedFetcher(default_timeout=settings.ics_timeout)
    app.state.feed_fetcher = feed_fetcher
    calendar_store = RadicaleClient(
        base_url=settings.radicale_url,
        username=settings.radicale_internal_user,
        password=settings.radicale_internal_password,
    )
    app.state.calendar_store = calendar_store
    app.state.radicale = calendar_store
    app.state.source_service = SourceService(
        uow=cast(Any, uow),
        calendar_store=calendar_store,
        clock=clock,
        audit=audit,
        settings=settings,
        cipher=cipher,
    )
    coordinator = InProcessSyncCoordinator(engine=engine, clock=clock, audit=audit)
    app.state.coordinator = coordinator
    set_coordinator(coordinator)
    app.state.ics_sync_service = IcsSyncService(
        uow=cast(Any, uow),
        calendar_store=calendar_store,
        feed_fetcher=feed_fetcher,
        coordinator=coordinator,
        clock=clock,
        audit=audit,
        settings=settings,
        cipher=cipher,
    )
    heartbeat = None
    scheduler = None
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        Base.metadata.create_all(engine)
        ensure_mapping_uid_index(engine)
        ensure_sync_states(engine)
        migrate_ics_collection_paths(engine, app.state.radicale)
        app.state.webhook_rates = InMemoryRateLimiter()
        app.state.agent_rates = InMemoryRateLimiter()
        app.state.failed_auth_rates = InMemoryRateLimiter(limit=20, window=60.0)
        app.state.agent_confirms = InMemoryConfirmStore(clock=clock)
        app.state.token_service = TokenService(
            uow=cast(Any, uow),
            clock=clock,
            audit=audit,
        )
        app.state.agent_service = AgentService(
            uow=cast(Any, uow),
            calendar_store=calendar_store,
            coordinator=coordinator,
            clock=clock,
            audit=audit,
            settings=settings,
            token_rates=app.state.agent_rates,
            failed_auth_rates=app.state.failed_auth_rates,
            confirm_store=app.state.agent_confirms,
        )
        bind_mcp(app.state.agent_service)
        mcp_asgi = build_mcp_app()
        _mcp_mount.app = AgentBearerMiddleware(
            mcp_asgi, agent_service=app.state.agent_service
        )
        arm()
        heartbeat = Heartbeat()
        app.state.heartbeat = heartbeat
        heartbeat.start()
        scheduler = Scheduler(
            engine,
            app.state.radicale,
            driver=app.state.ics_sync_service,
        )
        app.state.scheduler = scheduler
        scheduler.start()
        async with mcp_server.session_manager.run():
            yield
    finally:
        _mcp_mount.app = None
        if heartbeat is not None:
            await heartbeat.shutdown()
        if scheduler is not None:
            await scheduler.shutdown()
        coordinator.stop_all()
        calendar_store.close()
        engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    application = FastAPI(lifespan=lifespan)
    application.state.settings = settings or Settings.from_env()
    install_access(application)
    application.include_router(health_router)
    application.include_router(sources_router)
    application.include_router(sync_router)
    application.include_router(webhooks_router)
    application.include_router(caldav_router)
    application.include_router(agent_router)
    application.include_router(pages_router)
    application.mount("/mcp", _mcp_mount)
    return application


app = create_app()
