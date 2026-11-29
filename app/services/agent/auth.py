"""Legacy PAT facade delegating to TokenService and domain helpers."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy.engine import Engine

from app.adapters.sqlite import SqliteUnitOfWork
from app.adapters.system import StructuredAuditLogger, SystemClock
from app.application.tokens import TokenService
from app.domain.agent import (
    VALID_SCOPES,
    has_read_scope,
    has_write_scope,
    hash_token,
)
from app.domain.errors import DomainError, NotFoundError
from app.domain.types import VerifiedToken
from app.services.agent.types import (
    SCOPE_WRITE,
    AgentError,
    forbidden,
    invalid,
    rate_limited,
)

if TYPE_CHECKING:
    from app.services.rate_limit import RateLimiter


def _tokens(engine: Engine) -> TokenService:
    return TokenService(
        uow=cast(Any, SqliteUnitOfWork(engine)),
        clock=SystemClock(),
        audit=StructuredAuditLogger(),
    )


def create_token(
    engine: Engine, *, name: str, scopes: list[str]
) -> tuple[dict, str] | AgentError:
    try:
        created = _tokens(engine).create_token(name=name, scopes=scopes)
    except DomainError as exc:
        return invalid(str(exc))
    payload = asdict(created.token)
    payload["scopes"] = list(created.token.scopes)
    return payload, created.plaintext


def list_tokens(engine: Engine) -> list[dict]:
    items = []
    for item in _tokens(engine).list_tokens():
        payload = asdict(item)
        payload["scopes"] = list(item.scopes)
        items.append(payload)
    return items


def revoke_token(engine: Engine, token_id: str) -> dict | AgentError:
    try:
        revoked = _tokens(engine).revoke_token(token_id)
    except NotFoundError:
        return AgentError(404, "not_found", "Not found.")
    except DomainError as exc:
        return invalid(str(exc))
    payload = asdict(revoked)
    payload["scopes"] = list(revoked.scopes)
    return payload


def verify_bearer(
    engine: Engine, authorization: str | None
) -> VerifiedToken | AgentError:
    if authorization is None or not authorization.startswith("Bearer "):
        return AgentError(401, "unauthorized", "Authentication required.")
    plain = authorization[7:].strip()
    if not plain:
        return AgentError(401, "unauthorized", "Authentication required.")
    with SqliteUnitOfWork(engine).begin() as tx:
        row = tx.tokens.get_by_hash(hash_token(plain))
    if row is None or row.revoked_at is not None:
        return AgentError(401, "unauthorized", "Authentication required.")
    scopes = frozenset(part for part in row.scopes if part in VALID_SCOPES)
    return VerifiedToken(id=row.id, name=row.name, scopes=scopes)


def require_scope(token: VerifiedToken, scope: str) -> AgentError | None:
    if scope == SCOPE_WRITE:
        return None if has_write_scope(token) else forbidden()
    return None if has_read_scope(token) else forbidden()


def authenticate_agent(
    engine: Engine,
    authorization: str | None,
    rates: RateLimiter,
    *,
    write: bool = False,
) -> VerifiedToken | AgentError:
    verified = verify_bearer(engine, authorization)
    if isinstance(verified, AgentError):
        return verified
    if not rates.allow(verified.id):
        return rate_limited()
    ok = has_write_scope(verified) if write else has_read_scope(verified)
    if not ok:
        return forbidden()
    return verified
