"""Injectable clock, audit logger, rate limiter, and confirm-delete store."""

from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.domain.agent import CONFIRM_TTL_SECONDS
from app.domain.types import ConfirmRecord
from app.log import log_mutation
from app.ports.system import Clock

_DEFAULT_RATE_LIMIT = 60
_DEFAULT_RATE_WINDOW = 60.0
_DEFAULT_MAX_KEYS = 4096
_DEFAULT_MAX_CONFIRMS = 1024


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def utc_stamp(self) -> str:
        return self.now().strftime("%Y-%m-%dT%H:%M:%SZ")


class StructuredAuditLogger:
    def log_mutation(self, *, actor: str, source_id: str, message: str) -> None:
        log_mutation(actor=actor, source_id=source_id, message=message)


class InMemoryRateLimiter:
    """Sliding-window in-process rate limiter with bounded key growth."""

    def __init__(
        self,
        limit: int = _DEFAULT_RATE_LIMIT,
        window: float = _DEFAULT_RATE_WINDOW,
        *,
        max_keys: int = _DEFAULT_MAX_KEYS,
    ) -> None:
        self.limit = limit
        self.window = window
        self.max_keys = max(max_keys, 1)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def is_limited(self, key: str, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                return False
            while hits and moment - hits[0] >= self.window:
                hits.popleft()
            if not hits:
                del self._hits[key]
                return False
            return len(hits) >= self.limit

    def allow(self, key: str, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
            while hits and moment - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                if not hits:
                    del self._hits[key]
                else:
                    self._prune_idle_locked(moment)
                return False
            hits.append(moment)
            if len(self._hits) > 128 or len(self._hits) > self.max_keys:
                self._prune_idle_locked(moment)
            if len(self._hits) > self.max_keys:
                self._evict_oldest_locked()
            return True

    def _prune_idle_locked(self, moment: float) -> None:
        stale = [
            key
            for key, hits in self._hits.items()
            if not hits or moment - hits[-1] >= self.window
        ]
        for key in stale:
            del self._hits[key]

    def _evict_oldest_locked(self) -> None:
        overflow = len(self._hits) - self.max_keys
        if overflow <= 0:
            return
        ordered = sorted(
            self._hits.items(),
            key=lambda item: item[1][-1] if item[1] else float("-inf"),
        )
        for key, _hits in ordered[:overflow]:
            del self._hits[key]


class InMemoryConfirmStore:
    """Short-lived single-use delete confirm tokens scoped to (token_id, event_id)."""

    def __init__(
        self,
        ttl: float = CONFIRM_TTL_SECONDS,
        *,
        clock: Clock | None = None,
        monotonic: Callable[[], float] | None = None,
        max_entries: int = _DEFAULT_MAX_CONFIRMS,
    ) -> None:
        self.ttl = ttl
        self._clock = clock
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self._max_entries = max(max_entries, 1)
        self._items: dict[str, ConfirmRecord] = {}
        self._lock = threading.Lock()

    def issue(
        self,
        *,
        token_id: str,
        event_id: str,
        preview: dict[str, Any],
    ) -> tuple[str, datetime]:
        confirm_token = secrets.token_urlsafe(24)
        now_mono = self._monotonic()
        expires_mono = now_mono + self.ttl
        now_utc = self._clock.now() if self._clock is not None else datetime.now(UTC)
        expires_utc = now_utc + timedelta(seconds=self.ttl)
        with self._lock:
            self._purge_locked(now_mono)
            if len(self._items) >= self._max_entries:
                oldest = min(self._items, key=lambda key: self._items[key].expires_at)
                del self._items[oldest]
            self._items[confirm_token] = ConfirmRecord(
                token_id=token_id,
                event_id=event_id,
                preview=preview,
                expires_at=expires_mono,
            )
        return confirm_token, expires_utc

    def consume(
        self,
        confirm_token: str,
        *,
        token_id: str,
        event_id: str,
    ) -> ConfirmRecord | None:
        now_mono = self._monotonic()
        with self._lock:
            self._purge_locked(now_mono)
            record = self._items.get(confirm_token)
            if record is None:
                return None
            if record.token_id != token_id or record.event_id != event_id:
                return None
            del self._items[confirm_token]
            return record

    def _purge_locked(self, now_mono: float) -> None:
        expired = [
            key for key, row in self._items.items() if row.expires_at <= now_mono
        ]
        for key in expired:
            del self._items[key]
