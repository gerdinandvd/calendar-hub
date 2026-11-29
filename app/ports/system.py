"""Injectable system ports: clock, audit, crypto, rate limiting, confirm store."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from app.domain.types import ConfirmRecord


class Clock(Protocol):
    def now(self) -> datetime: ...

    def utc_stamp(self) -> str:
        """Return an ISO-8601 UTC timestamp ending in Z."""
        ...


class AuditLogger(Protocol):
    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None: ...


class Cipher(Protocol):
    def encrypt(self, plaintext: str) -> str: ...

    def decrypt(self, stored: str) -> str: ...

    def equal(self, left: str, right: str) -> bool: ...


class RateLimiterPort(Protocol):
    def allow(self, key: str, now: float | None = None) -> bool: ...

    def is_limited(self, key: str, now: float | None = None) -> bool: ...


class ConfirmStorePort(Protocol):
    def issue(
        self,
        *,
        token_id: str,
        event_id: str,
        preview: dict[str, Any],
    ) -> tuple[str, datetime]: ...

    def consume(
        self,
        confirm_token: str,
        *,
        token_id: str,
        event_id: str,
    ) -> ConfirmRecord | None: ...
