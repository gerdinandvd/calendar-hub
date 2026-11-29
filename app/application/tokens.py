"""Agent PAT management use-cases. Domain + ports only."""

from __future__ import annotations

import secrets
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol

from app.domain.agent import (
    hash_token,
    normalize_token_scopes,
    validate_token_name,
)
from app.domain.errors import NotFoundError
from app.domain.types import AgentTokenRecord
from app.ports.repositories import TokenRepository
from app.ports.system import AuditLogger, Clock

_TOKEN_BYTES = 32
_PREFIX_LEN = 8


class _TokenTransaction(Protocol):
    tokens: TokenRepository


class _TokenUnitOfWork(Protocol):
    def begin(self) -> AbstractContextManager[_TokenTransaction]: ...


@dataclass(frozen=True)
class TokenView:
    id: str
    name: str
    scopes: tuple[str, ...]
    token_prefix: str
    created_at: str
    revoked_at: str | None


@dataclass(frozen=True)
class CreatedTokenView:
    token: TokenView
    plaintext: str


class TokenService:
    """Create, list, and revoke personal access tokens (hash-only storage)."""

    def __init__(
        self,
        *,
        uow: _TokenUnitOfWork,
        clock: Clock,
        audit: AuditLogger,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._audit = audit

    def create_token(
        self,
        *,
        name: str,
        scopes: list[str],
        actor: str = "owner",
    ) -> CreatedTokenView:
        cleaned = validate_token_name(name)
        normalized = normalize_token_scopes(scopes)
        plaintext = f"ch_{secrets.token_urlsafe(_TOKEN_BYTES)}"
        token_id = str(uuid.uuid4())
        stamp = self._clock.utc_stamp()
        record = AgentTokenRecord(
            id=token_id,
            name=cleaned,
            token_hash=hash_token(plaintext),
            token_prefix=plaintext[:_PREFIX_LEN],
            scopes=normalized,
            created_at=stamp,
            revoked_at=None,
        )
        with self._uow.begin() as tx:
            tx.tokens.add(record)
        self._audit.log_mutation(
            actor=actor,
            source_id="-",
            message=f"created token {token_id}",
        )
        return CreatedTokenView(token=_to_view(record), plaintext=plaintext)

    def list_tokens(self) -> list[TokenView]:
        with self._uow.begin() as tx:
            rows = tx.tokens.list_all()
        return [_to_view(row) for row in rows]

    def revoke_token(self, token_id: str, *, actor: str = "owner") -> TokenView:
        with self._uow.begin() as tx:
            row = tx.tokens.get(token_id)
            if row is None:
                raise NotFoundError("Not found.")
            if row.revoked_at is None:
                updated = AgentTokenRecord(
                    id=row.id,
                    name=row.name,
                    token_hash=row.token_hash,
                    token_prefix=row.token_prefix,
                    scopes=row.scopes,
                    created_at=row.created_at,
                    revoked_at=self._clock.utc_stamp(),
                )
                tx.tokens.save(updated)
                row = updated
        self._audit.log_mutation(
            actor=actor,
            source_id="-",
            message=f"revoked token {token_id}",
        )
        return _to_view(row)


def _to_view(record: AgentTokenRecord) -> TokenView:
    return TokenView(
        id=record.id,
        name=record.name,
        scopes=tuple(sorted(record.scopes)),
        token_prefix=record.token_prefix,
        created_at=record.created_at,
        revoked_at=record.revoked_at,
    )
