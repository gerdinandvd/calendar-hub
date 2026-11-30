"""FastAPI process. Opens the database on startup and closes it on shutdown."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from app.access import install_access
from app.adapters.crypto import AesGcmCipher
from app.adapters.http_feed import HttpFeedFetcher
from app.adapters.radicale import RadicaleCalendarStore
from app.adapters.sqlite import SqliteUnitOfWork, initialize_schema, make_sqlite_engine
from app.adapters.sync import InProcessSyncCoordinator, Scheduler
from app.adapters.system import (
    InMemoryConfirmStore,
    InMemoryRateLimiter,
    StructuredAuditLogger,
    SystemClock,
)
from app.application.agent import AgentService
from app.application.ics_sync import IcsSyncService
from app.application.sources import SourceService
from app.application.tokens import TokenService
from app.config import Settings
from app.health import Heartbeat
from app.health_http import router as health_router
from app.log import configure_logging
from app.mcp.auth import AgentBearerMiddleware
from app.mcp.runtime import bind as bind_mcp
from app.mcp.runtime import clear as clear_mcp
from app.mcp.server import build_mcp_app
from app.mcp.server import mcp as mcp_server
from app.ports.calendar_store import CalendarStore
from app.ports.feed import FeedFetcher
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


def bind_calendar_store(app: FastAPI, store: CalendarStore) -> None:
    """Keep calendar store and services pointing at the same store."""

    app.state.calendar_store = store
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
    feed_fetcher = HttpFeedFetcher(
        default_timeout=settings.ics_timeout,
        allow_private_hosts=settings.ics_allow_hosts,
    )
    app.state.feed_fetcher = feed_fetcher
    calendar_store = RadicaleCalendarStore(
        base_url=settings.radicale_url,
        username=settings.radicale_internal_user,
        password=settings.radicale_internal_password,
    )
    app.state.calendar_store = calendar_store
    coordinator = InProcessSyncCoordinator(uow=uow, clock=clock, audit=audit)
    app.state.coordinator = coordinator
    app.state.source_service = SourceService(
        uow=uow,
        calendar_store=calendar_store,
        clock=clock,
        audit=audit,
        settings=settings,
        coordinator=coordinator,
        cipher=cipher,
    )
    app.state.ics_sync_service = IcsSyncService(
        uow=uow,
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
    mcp_mount: _McpMount = app.state.mcp_mount
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        initialize_schema(engine)
        app.state.agent_rates = InMemoryRateLimiter()
        app.state.failed_auth_rates = InMemoryRateLimiter(limit=20, window=60.0)
        app.state.agent_confirms = InMemoryConfirmStore(clock=clock)
        app.state.token_service = TokenService(
            uow=uow,
            clock=clock,
            audit=audit,
        )
        app.state.agent_service = AgentService(
            uow=uow,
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
        mcp_mount.app = AgentBearerMiddleware(
            mcp_asgi,
            agent_service=app.state.agent_service,
            trusted_proxies=settings.trusted_proxies,
        )
        coordinator.arm()
        app.state.ics_sync_service.reset_stuck_running()
        heartbeat = Heartbeat(settings)
        app.state.heartbeat = heartbeat
        heartbeat.start()
        scheduler = Scheduler(
            driver=app.state.ics_sync_service,
            coordinator=coordinator,
        )
        app.state.scheduler = scheduler
        scheduler.start()
        async with mcp_server.session_manager.run():
            yield
    finally:
        mcp_mount.app = None
        clear_mcp()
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
    mcp_mount = _McpMount()
    application.state.mcp_mount = mcp_mount
    install_access(application)
    application.include_router(health_router)
    application.include_router(pages_router)
    application.mount("/mcp", mcp_mount)
    return application


app = create_app()
