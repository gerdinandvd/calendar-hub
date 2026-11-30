"""Pure agent domain rules: opaque event IDs, scopes, windows, cursors, budgets."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

from app.domain.errors import SecretKeyError, ValidationError
from app.domain.ics_sync import is_safe_event_resource_id, validate_event_resource_id
from app.domain.types import (
    AgentScope,
    CalendarEvent,
    SourceKind,
    TimeWindow,
    VerifiedToken,
)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_WINDOW_DAYS = 366
DEFAULT_LIST_DAYS = 7
CONFIRM_TTL_SECONDS = 120
MAX_BODY = 256 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
DESCRIPTION_COMPACT_LEN = 280
SUMMARY_MAX_LEN = 512
TEXT_MAX_LEN = 8192
MAX_TOKEN_NAME_LEN = 120

FIELD_COMPACT = "compact"
FIELD_STANDARD = "standard"
VALID_FIELDS = frozenset({FIELD_COMPACT, FIELD_STANDARD})
VALID_SCOPES = frozenset({AgentScope.READ.value, AgentScope.WRITE.value})
WRITABLE_KINDS = frozenset({SourceKind.PRIVATE})

_EVENT_ID_VERSION = "v1"
_EVENT_ID_KEY_CONTEXT = b"calendar-hub:opaque-event-id:v1:"
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_CLOCK = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$")


def _event_id_key(secret: str) -> bytes:
    cleaned = secret.strip()
    if not cleaned:
        raise SecretKeyError("The secret key is not configured.")
    return hashlib.sha256(_EVENT_ID_KEY_CONTEXT + cleaned.encode("utf-8")).digest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes | None:
    if not text or not text.isascii():
        return None
    if "=" in text or "+" in text or "/" in text:
        return None
    padded = text + ("=" * (-len(text) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error):
        return None
    if _b64url_encode(decoded) != text:
        return None
    return decoded


def encode_event_id(source_id: str, resource_id: str, *, secret: str) -> str:
    """Encode (source_id, resource slug) into a deterministic, HMAC-authenticated ID.

    ``resource_id`` is the CalDAV href stem (single path segment), not necessarily
    the iCalendar UID.
    """

    if not source_id:
        raise ValidationError("Invalid event identity.", code="invalid_event_id")
    validate_event_resource_id(resource_id)
    key = _event_id_key(secret)
    raw_payload = json.dumps(
        [source_id, resource_id],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    encoded_payload = _b64url_encode(raw_payload)
    signing_input = f"{_EVENT_ID_VERSION}.{encoded_payload}".encode("ascii")
    mac = hmac.new(key, signing_input, hashlib.sha256).digest()
    return f"{_EVENT_ID_VERSION}.{encoded_payload}.{_b64url_encode(mac)}"


def decode_event_id(event_id: str, *, secret: str) -> tuple[str, str] | None:
    """Verify HMAC and decode an opaque event ID into (source_id, resource slug)."""

    key = _event_id_key(secret)
    if not isinstance(event_id, str) or not event_id or not event_id.isascii():
        return None
    parts = event_id.split(".")
    if len(parts) != 3:
        return None
    version, encoded_payload, encoded_mac = parts
    if version != _EVENT_ID_VERSION:
        return None
    provided_mac = _b64url_decode(encoded_mac)
    if provided_mac is None:
        return None
    signing_input = f"{version}.{encoded_payload}".encode("ascii")
    expected_mac = hmac.new(key, signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(provided_mac, expected_mac):
        return None
    raw_payload = _b64url_decode(encoded_payload)
    if raw_payload is None:
        return None
    try:
        parsed = json.loads(raw_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(parsed, list)
        or len(parsed) != 2
        or not isinstance(parsed[0], str)
        or not isinstance(parsed[1], str)
        or not parsed[0]
        or not parsed[1]
    ):
        return None
    if not is_safe_event_resource_id(parsed[1]):
        return None
    return parsed[0], parsed[1]


def validate_token_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or len(cleaned) > MAX_TOKEN_NAME_LEN:
        raise ValidationError("Enter a name.", code="empty_name")
    return cleaned


def normalize_token_scopes(scopes: Iterable[str]) -> frozenset[str]:
    cleaned = frozenset(scopes)
    if not cleaned:
        raise ValidationError("Choose at least one scope.", code="empty_scopes")
    if cleaned - VALID_SCOPES:
        raise ValidationError("Choose valid scopes.", code="invalid_scopes")
    return cleaned


def hash_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def has_read_scope(token: VerifiedToken) -> bool:
    """Read operations accept calendars:read or calendars:write (write implies read)."""

    return (
        AgentScope.READ.value in token.scopes or AgentScope.WRITE.value in token.scopes
    )


def has_write_scope(token: VerifiedToken) -> bool:
    """Mutating operations require explicit calendars:write scope."""

    return AgentScope.WRITE.value in token.scopes


def resolve_list_window(
    window_from: str | None,
    window_to: str | None,
    *,
    now: datetime,
) -> tuple[TimeWindow, dict[str, Any]]:
    if window_from is None and window_to is None:
        start = _as_utc(now)
        end = start + timedelta(days=DEFAULT_LIST_DAYS)
        return TimeWindow(start=start, end=end), {"window": "now/+7d"}
    return parse_window(window_from, window_to), {}


def resolve_search_window(
    window_from: str | None,
    window_to: str | None,
    *,
    now: datetime,
) -> tuple[TimeWindow, dict[str, Any]]:
    if window_from is None and window_to is None:
        moment = _as_utc(now)
        start = moment - timedelta(days=MAX_WINDOW_DAYS)
        end = moment + timedelta(days=MAX_WINDOW_DAYS)
        return TimeWindow(start=start, end=end), {"window": "±366d"}
    return parse_window(window_from, window_to), {}


def parse_window(window_from: str | None, window_to: str | None) -> TimeWindow:
    if window_from is None or window_to is None:
        raise ValidationError(
            "from and to are required together.", code="invalid_window"
        )
    start = parse_bound(window_from)
    end = parse_bound(window_to)
    if end <= start:
        raise ValidationError("to must be after from.", code="invalid_window")
    if end - start > timedelta(days=MAX_WINDOW_DAYS):
        raise ValidationError(
            f"window must be at most {MAX_WINDOW_DAYS} days.",
            code="invalid_window",
        )
    return TimeWindow(start=start, end=end)


def parse_bound(value: str) -> datetime:
    if _DATE.fullmatch(value):
        year, month, day = (int(part) for part in value.split("-"))
        try:
            return datetime(year, month, day, tzinfo=UTC)
        except ValueError as exc:
            raise ValidationError(
                "Enter a valid from/to.", code="invalid_window"
            ) from exc
    match = _CLOCK.fullmatch(value)
    if match is None:
        raise ValidationError("Enter a valid from/to.", code="invalid_window")
    year, month, day, hour, minute, second = match.groups()
    try:
        return datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second) if second is not None else 0,
            tzinfo=UTC,
        )
    except ValueError as exc:
        raise ValidationError("Enter a valid from/to.", code="invalid_window") from exc


def encode_cursor(offset: int) -> str:
    raw = json.dumps({"o": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        offset = data["o"]
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            return None
        return offset
    except (KeyError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def iso_out(value: datetime) -> str:
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def uid_from_href(href: str) -> str:
    name = unquote(href.rstrip("/").rsplit("/", 1)[-1])
    if name.lower().endswith(".ics"):
        name = name[:-4]
    return name


def event_matches_query(event: CalendarEvent, needle: str) -> bool:
    hay = f"{event.summary}\n{event.description}\n{event.location}".lower()
    return needle in hay


def fit_response_budget(
    body: dict[str, Any],
    start_at: int,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Trim events until the JSON payload fits, or a single event remains.

    Truncation and next_cursor are only set when items are removed. A single
    oversized event is kept as-is without inventing a cursor past the end.
    """
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(encoded) <= max_bytes:
        return body
    events = list(body["events"])
    original = len(events)
    while len(events) > 1:
        events = events[: max(1, len(events) // 2)]
        candidate = {
            **body,
            "events": events,
            "pagination": {
                **body["pagination"],
                "count": len(events),
                "truncated": True,
                "next_cursor": encode_cursor(start_at + len(events)),
            },
        }
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) <= max_bytes:
            return candidate
    # One event left (or started with one): do not claim truncation or invent cursor.
    return {
        **body,
        "events": events,
        "pagination": {
            **body["pagination"],
            "count": len(events),
            "truncated": False if len(events) == original else True,
            "next_cursor": (
                None
                if len(events) == original
                else encode_cursor(start_at + len(events))
            ),
        },
    }


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
