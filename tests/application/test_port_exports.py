"""Layer-2 smoke imports for ports protocols."""

from app import ports
from app.ports import (
    AuditLogger,
    CalendarStore,
    Cipher,
    Clock,
    FeedFetcher,
    MappingRepository,
    RateLimiterPort,
    SecretStore,
    SourceRepository,
    SyncCoordinator,
    SyncStateRepository,
    TokenRepository,
    UnitOfWork,
)


def test_ports_package_exports() -> None:
    for name in (
        "CalendarStore",
        "FeedFetcher",
        "SyncCoordinator",
        "Clock",
        "AuditLogger",
        "Cipher",
        "RateLimiterPort",
        "SourceRepository",
        "MappingRepository",
        "SyncStateRepository",
        "TokenRepository",
        "SecretStore",
        "UnitOfWork",
    ):
        assert hasattr(ports, name)
    assert CalendarStore is not None
    assert FeedFetcher is not None
    assert SyncCoordinator is not None
    assert Clock is not None
    assert AuditLogger is not None
    assert Cipher is not None
    assert RateLimiterPort is not None
    assert SourceRepository is not None
    assert MappingRepository is not None
    assert SyncStateRepository is not None
    assert TokenRepository is not None
    assert SecretStore is not None
    assert UnitOfWork is not None
