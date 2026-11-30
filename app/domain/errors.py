"""Typed domain errors. No HTTP status codes and no i18n catalog keys."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.domain.types import RunStats


class DomainError(Exception):
    """Base for all domain failures."""


class NotFoundError(DomainError):
    """The requested entity does not exist."""


class ValidationError(DomainError):
    """Input failed a domain rule."""

    def __init__(
        self,
        message: str = "",
        *,
        code: str = "",
        fields: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fields = dict(fields or {})


class ConflictError(DomainError):
    """The change conflicts with current state."""

    def __init__(
        self,
        message: str = "",
        *,
        field: str = "",
        code: str = "",
    ) -> None:
        super().__init__(message)
        self.field = field
        self.code = code


class CapacityError(DomainError):
    """A capacity limit would be exceeded."""

    def __init__(
        self,
        message: str = "",
        *,
        code: str = "max_sources",
        limit: int | None = None,
        stats: RunStats | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.limit = limit
        self.stats = stats


class ForbiddenError(DomainError):
    """The actor lacks permission for this action."""


class UnauthorizedError(DomainError):
    """Authentication is missing or invalid."""


class RateLimitedError(DomainError):
    """Too many requests for this actor or key."""


class CalendarParseError(DomainError):
    """The whole calendar document was rejected. Nothing was written."""


class TimeValueError(DomainError, ValueError):
    """Invalid calendar date, clock, status, or recurrence field."""


class FeedFetchError(DomainError):
    """An ICS feed could not be fetched or read."""

    def __init__(self, message: str = "", *, stats: RunStats | None = None) -> None:
        super().__init__(message)
        self.stats = stats


class CalendarStoreError(DomainError):
    """The calendar store could not complete a change."""

    def __init__(
        self,
        message: str = "",
        *,
        operation: str = "",
        stats: RunStats | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.stats = stats


class SyncBusyError(DomainError):
    """Another sync holds this source and the caller chose not to wait."""


class SyncStoppedError(DomainError):
    """The process is stopping; the sync did not finish."""

    def __init__(self, message: str = "", *, stats: RunStats | None = None) -> None:
        super().__init__(message)
        self.stats = stats


class SecretKeyError(DomainError):
    """HUB_SECRET_KEY is missing or not a 32-byte url-safe base64 key."""


class ConfigurationError(DomainError):
    """Required process configuration is missing or invalid."""

    def __init__(self, message: str = "", *, code: str = "") -> None:
        super().__init__(message)
        self.code = code
