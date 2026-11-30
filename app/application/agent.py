"""MCP / agent use-cases. Domain + ports + Settings only; explicit actor."""

from __future__ import annotations

import uuid
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol

import app.domain.ics_sync as ics_domain
from app.config import Settings
from app.domain.agent import (
    DEFAULT_LIMIT,
    FIELD_COMPACT,
    MAX_LIMIT,
    VALID_FIELDS,
    VALID_SCOPES,
    WRITABLE_KINDS,
    decode_cursor,
    decode_event_id,
    encode_cursor,
    encode_event_id,
    event_matches_query,
    fit_response_budget,
    has_read_scope,
    has_write_scope,
    hash_token,
    iso_out,
    resolve_list_window,
    resolve_search_window,
    uid_from_href,
)
from app.domain.agent_payload import (
    merge_patch_payload,
    parse_create_payload,
    present_master,
    present_occurrence,
    to_calendar_event,
)
from app.domain.errors import (
    CalendarParseError,
    CalendarStoreError,
    CapacityError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    SecretKeyError,
    UnauthorizedError,
    ValidationError,
)
from app.domain.expand import expand_object
from app.domain.ical import build_object, build_vcalendar, parse_vcalendar
from app.domain.ics_sync import event_path, is_safe_event_resource_id
from app.domain.net import failed_auth_key
from app.domain.types import (
    CalendarObject,
    SourceRecord,
    VerifiedToken,
)
from app.ports.calendar_store import CalendarStore
from app.ports.repositories import SourceRepository, TokenRepository
from app.ports.sync import SyncCoordinator
from app.ports.system import AuditLogger, Clock, ConfirmStorePort, RateLimiterPort


class _AgentTransaction(Protocol):
    sources: SourceRepository
    tokens: TokenRepository


class _AgentUnitOfWork(Protocol):
    def begin(self) -> AbstractContextManager[_AgentTransaction]: ...


class AgentService:
    """Stateless agent calendar reads/writes behind ports with explicit actor."""

    def __init__(
        self,
        *,
        uow: _AgentUnitOfWork,
        calendar_store: CalendarStore,
        coordinator: SyncCoordinator,
        clock: Clock,
        audit: AuditLogger,
        settings: Settings,
        token_rates: RateLimiterPort,
        failed_auth_rates: RateLimiterPort,
        confirm_store: ConfirmStorePort,
    ) -> None:
        self._uow = uow
        self._store = calendar_store
        self._coordinator = coordinator
        self._clock = clock
        self._audit = audit
        self._settings = settings
        self._token_rates = token_rates
        self._failed_auth_rates = failed_auth_rates
        self._confirm_store = confirm_store

    def rebind_store(self, calendar_store: CalendarStore) -> None:
        self._store = calendar_store

    def authenticate(
        self,
        authorization: str | None,
        *,
        client_ip: str = "unknown",
        write: bool = False,
    ) -> VerifiedToken:
        ip_key = failed_auth_key(client_ip)
        if self._failed_auth_rates.is_limited(ip_key):
            raise RateLimitedError("Too many failed authentication attempts.")
        verified = self._verify_bearer(authorization)
        if verified is None:
            if not self._failed_auth_rates.allow(ip_key):
                raise RateLimitedError("Too many failed authentication attempts.")
            raise UnauthorizedError("Authentication required.")
        if not self._token_rates.allow(verified.id):
            raise RateLimitedError("Too many requests for this token.")
        if write:
            self._require_write(verified)
        else:
            self._require_read(verified)
        return verified

    def list_calendars(self, *, actor: VerifiedToken) -> list[dict[str, Any]]:
        self._require_read(actor)
        sources = self._load_enabled_sources()
        return [
            {
                "id": source.id,
                "name": source.name,
                "kind": source.kind.value,
                "timezone": source.timezone,
                "writable": source.kind in WRITABLE_KINDS,
            }
            for source in sources
        ]

    def list_or_search_events(
        self,
        *,
        actor: VerifiedToken,
        mode: str,
        q: str | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        calendars: list[str] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        fields: str | None = None,
    ) -> dict[str, Any]:
        self._require_read(actor)
        field_level = _validate_fields(fields)
        capped = _validate_limit(limit)
        query = (q or "").strip()
        now = self._clock.now()
        if mode == "search":
            if not query:
                raise ValidationError("q is required for search.", code="empty_query")
            window, applied = resolve_search_window(window_from, window_to, now=now)
        else:
            window, applied = resolve_list_window(window_from, window_to, now=now)
        offset = decode_cursor(cursor)
        if cursor is not None and offset is None:
            raise ValidationError("cursor is invalid.", code="invalid_cursor")
        start_at = 0 if offset is None else offset
        sources = self._load_enabled_sources(calendars)
        if calendars:
            found_ids = {item.id for item in sources}
            if any(item not in found_ids for item in calendars):
                raise ValidationError(
                    "Unknown or disabled calendar filter.",
                    code="invalid_calendar_filter",
                )
        rows = self._collect_events(
            sources,
            start=window.start,
            end=window.end,
            needle=query.lower() if query else None,
            fields=field_level,
        )
        rows.sort(
            key=lambda item: (
                item["start"] or "",
                item["id"],
                item.get("occurrence_start") or "",
            )
        )
        slice_rows = rows[start_at : start_at + capped]
        truncated = len(rows) > start_at + capped
        next_cursor = encode_cursor(start_at + capped) if truncated else None
        body = {
            "events": slice_rows,
            "window": {"from": iso_out(window.start), "to": iso_out(window.end)},
            "q": query or None,
            "fields": field_level,
            "applied_defaults": applied,
            "pagination": {
                "limit": capped,
                "cursor": cursor,
                "next_cursor": next_cursor,
                "count": len(slice_rows),
                "truncated": truncated,
            },
        }
        return fit_response_budget(body, start_at)

    def get_event(
        self,
        *,
        actor: VerifiedToken,
        event_id: str,
        fields: str | None = None,
    ) -> dict[str, Any]:
        self._require_read(actor)
        field_level = _validate_fields(fields)
        source, _ical_uid, obj = self._load_live(event_id)
        return present_master(
            event_id=event_id,
            calendar_id=source.id,
            event=obj.components[0],
            fields=field_level,
        )

    def create_event(
        self,
        *,
        actor: VerifiedToken,
        payload: object,
    ) -> dict[str, Any]:
        self._require_write(actor)
        parsed = parse_create_payload(payload)
        source_id = parsed["calendar"]
        self._require_writable_source(source_id)
        ical_uid = str(uuid.uuid4())
        stamp = self._ical_stamp()
        # Validate secret / opaque id before any Radicale write so a missing
        # secret cannot leave an orphan href.
        event_id = encode_event_id(
            source_id, ical_uid, secret=self._settings.secret_key
        )
        with self._coordinator.acquire(source_id):
            source = self._require_writable_source(source_id)
            if parsed["timezone"] is None and not parsed["all_day"]:
                parsed["timezone"] = source.timezone
            occupied = self._store.count_events(source.collection_path)
            if occupied >= ics_domain.MAX_EVENTS:
                raise CapacityError(
                    "This calendar already has 20000 events.",
                    code="max_events",
                    limit=ics_domain.MAX_EVENTS,
                )
            event = to_calendar_event(parsed, ical_uid, dtstamp=stamp)
            body = build_vcalendar(event).encode("utf-8")
            path = event_path(source.collection_path, ical_uid)
            self._store.put_event(path, body, fresh=True)
        self._audit.log_mutation(
            actor="agent",
            source_id=source.id,
            message=f"action=create token_id={actor.id}",
        )
        return present_master(
            event_id=event_id,
            calendar_id=source.id,
            event=event,
            fields=FIELD_COMPACT,
        )

    def update_event(
        self,
        *,
        actor: VerifiedToken,
        event_id: str,
        payload: object,
    ) -> dict[str, Any]:
        self._require_write(actor)
        if not isinstance(payload, dict):
            raise ValidationError("The input is invalid.", code="invalid_payload")
        source_id, ical_uid = self._decode_id(event_id)
        with self._coordinator.acquire(source_id):
            source = self._require_writable_source(
                source_id, missing_detail="Not found."
            )
            obj = self._read_calendar_object(source, ical_uid)
            merged = merge_patch_payload(
                obj.components[0],
                payload,
                source.timezone,
                dtstamp=self._ical_stamp(),
            )
            updated = CalendarObject(
                uid=obj.uid,
                version=obj.version,
                components=(merged, *obj.components[1:]),
            )
            path = event_path(source.collection_path, ical_uid)
            self._store.put_event(path, build_object(updated).encode("utf-8"))
        self._audit.log_mutation(
            actor="agent",
            source_id=source.id,
            message=f"action=update token_id={actor.id}",
        )
        return present_master(
            event_id=event_id,
            calendar_id=source.id,
            event=merged,
            fields=FIELD_COMPACT,
        )

    def delete_event(
        self,
        *,
        actor: VerifiedToken,
        event_id: str,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        self._require_write(actor)
        source_id, ical_uid = self._decode_id(event_id)
        if not confirm_token:
            source = self._require_writable_source(
                source_id, missing_detail="Not found."
            )
            obj = self._read_calendar_object(source, ical_uid)
            preview = present_master(
                event_id=event_id,
                calendar_id=source.id,
                event=obj.components[0],
                fields=FIELD_COMPACT,
            )
            token, expires_at = self._confirm_store.issue(
                token_id=actor.id,
                event_id=event_id,
                preview=preview,
            )
            return {
                "preview": preview,
                "confirm_token": token,
                "expires_at": iso_out(expires_at),
            }
        with self._coordinator.acquire(source_id):
            source = self._require_writable_source(
                source_id, missing_detail="Not found."
            )
            self._read_calendar_object(source, ical_uid)
            record = self._confirm_store.consume(
                confirm_token,
                token_id=actor.id,
                event_id=event_id,
            )
            if record is None:
                raise ValidationError(
                    "confirm_token is invalid or expired.",
                    code="invalid_confirm_token",
                )
            path = event_path(source.collection_path, ical_uid)
            self._store.delete_event(path)
        self._audit.log_mutation(
            actor="agent",
            source_id=source.id,
            message=f"action=delete token_id={actor.id}",
        )
        return {"ok": True, "id": event_id}

    def _verify_bearer(self, authorization: str | None) -> VerifiedToken | None:
        if authorization is None or not authorization.startswith("Bearer "):
            return None
        plain = authorization[7:].strip()
        if not plain:
            return None
        digest = hash_token(plain)
        with self._uow.begin() as tx:
            row = tx.tokens.get_by_hash(digest)
        if row is None or row.revoked_at is not None:
            return None
        scopes = frozenset(scope for scope in row.scopes if scope in VALID_SCOPES)
        return VerifiedToken(id=row.id, name=row.name, scopes=scopes)

    def _require_read(self, actor: VerifiedToken) -> None:
        if not has_read_scope(actor):
            raise ForbiddenError("Missing required scope.")

    def _require_write(self, actor: VerifiedToken) -> None:
        if not has_write_scope(actor):
            raise ForbiddenError("Missing required scope.")

    def _load_enabled_sources(
        self, calendar_ids: list[str] | None = None
    ) -> list[SourceRecord]:
        with self._uow.begin() as tx:
            rows = tx.sources.list_all()
        allowed = set(calendar_ids) if calendar_ids else None
        return [
            row
            for row in rows
            if row.enabled and (allowed is None or row.id in allowed)
        ]

    def _require_writable_source(
        self,
        source_id: str,
        *,
        missing_detail: str = "Calendar not found.",
    ) -> SourceRecord:
        with self._uow.begin() as tx:
            source = tx.sources.get(source_id)
        if source is None or not source.enabled:
            raise NotFoundError(missing_detail)
        if source.kind not in WRITABLE_KINDS:
            raise ValidationError("This calendar is read-only.", code="read_only")
        return source

    def _decode_id(self, event_id: str) -> tuple[str, str]:
        decoded = decode_event_id(event_id, secret=self._settings.secret_key)
        if decoded is None:
            raise NotFoundError("Not found.")
        return decoded

    def _load_live(self, event_id: str) -> tuple[SourceRecord, str, CalendarObject]:
        source_id, resource_id = self._decode_id(event_id)
        with self._uow.begin() as tx:
            source = tx.sources.get(source_id)
        if source is None or not source.enabled:
            raise NotFoundError("Not found.")
        obj = self._read_calendar_object(source, resource_id)
        return source, resource_id, obj

    def _read_calendar_object(
        self, source: SourceRecord, resource_id: str
    ) -> CalendarObject:
        path = event_path(source.collection_path, resource_id)
        payload = self._store.get_event(path)
        if payload is None:
            raise NotFoundError("Not found.")
        try:
            objects = parse_vcalendar(payload.decode("utf-8"), source.timezone)
        except (UnicodeDecodeError, CalendarParseError) as exc:
            raise CalendarStoreError(
                "The calendar could not be read.", operation="get"
            ) from exc
        if not objects:
            raise NotFoundError("Not found.")
        return objects[0]

    def _collect_events(
        self,
        sources: list[SourceRecord],
        *,
        start: datetime,
        end: datetime,
        needle: str | None,
        fields: str,
    ) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        secret = self._settings.secret_key
        for source in sources:
            raw_items = self._store.query_events(
                source.collection_path,
                start=start,
                end=end,
            )
            for href, payload in raw_items:
                # Opaque MCP ids identify the CalDAV href stem, not UID.
                resource_id = uid_from_href(href)
                if not is_safe_event_resource_id(resource_id):
                    continue
                try:
                    event_id = encode_event_id(source.id, resource_id, secret=secret)
                except (ValidationError, SecretKeyError):
                    continue
                try:
                    objects = parse_vcalendar(payload.decode("utf-8"), source.timezone)
                except (UnicodeDecodeError, CalendarParseError):
                    continue
                for obj in objects:
                    try:
                        occurrences = expand_object(obj, start, end)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    for item in occurrences:
                        if needle and not event_matches_query(item.event, needle):
                            continue
                        found.append(
                            present_occurrence(
                                event_id=event_id,
                                calendar_id=source.id,
                                item=item,
                                fields=fields,
                            )
                        )
        return found

    def _ical_stamp(self) -> str:
        return self._clock.now().strftime("%Y%m%dT%H%M%SZ")


def _validate_fields(fields: str | None) -> str:
    level = fields or FIELD_COMPACT
    if level not in VALID_FIELDS:
        raise ValidationError(
            "fields must be compact or standard.", code="invalid_fields"
        )
    return level


def _validate_limit(limit: int | None) -> int:
    capped = DEFAULT_LIMIT if limit is None else limit
    if (
        not isinstance(capped, int)
        or isinstance(capped, bool)
        or capped < 1
        or capped > MAX_LIMIT
    ):
        raise ValidationError(
            f"limit must be between 1 and {MAX_LIMIT}.", code="invalid_limit"
        )
    return capped
