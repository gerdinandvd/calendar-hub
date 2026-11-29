"""Legacy confirm-store facade delegating to InMemoryConfirmStore."""

from __future__ import annotations

from app.adapters.system import InMemoryConfirmStore
from app.domain.agent import CONFIRM_TTL_SECONDS
from app.domain.types import ConfirmRecord

_LEGACY_TOKEN_ID = "legacy"


class ConfirmStore:
    """Compatibility wrapper over token-scoped InMemoryConfirmStore."""

    def __init__(self, ttl: float = CONFIRM_TTL_SECONDS) -> None:
        self._store = InMemoryConfirmStore(ttl=ttl)

    def issue(
        self, event_id: str, preview: dict, *, token_id: str = _LEGACY_TOKEN_ID
    ) -> tuple[str, float]:
        token, expires_at = self._store.issue(
            token_id=token_id, event_id=event_id, preview=preview
        )
        return token, expires_at.timestamp()

    def consume(
        self, token: str, event_id: str, *, token_id: str = _LEGACY_TOKEN_ID
    ) -> ConfirmRecord | None:
        return self._store.consume(token, token_id=token_id, event_id=event_id)
