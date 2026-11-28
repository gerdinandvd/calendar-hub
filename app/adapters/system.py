"""Injectable clock and audit logger adapters."""

from __future__ import annotations

from datetime import UTC, datetime

from app.log import log_mutation


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def utc_stamp(self) -> str:
        return self.now().strftime("%Y-%m-%dT%H:%M:%SZ")


class StructuredAuditLogger:
    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None:
        log_mutation(actor=actor, source_id=source_id, message=message)
