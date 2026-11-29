"""Layer-1 pure domain and in-memory system tests for MCP + tokens."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.adapters.system import InMemoryConfirmStore, InMemoryRateLimiter
from app.domain.agent import (
    MAX_RESPONSE_BYTES,
    decode_cursor,
    decode_event_id,
    encode_cursor,
    encode_event_id,
    event_matches_query,
    fit_response_budget,
    has_read_scope,
    has_write_scope,
    hash_token,
    normalize_token_scopes,
    parse_bound,
    parse_window,
    resolve_list_window,
    resolve_search_window,
    uid_from_href,
    validate_token_name,
)
from app.domain.agent_payload import (
    merge_patch_payload,
    parse_create_payload,
    present_master,
    to_calendar_event,
)
from app.domain.errors import SecretKeyError, ValidationError
from app.domain.types import CalendarEvent, VerifiedToken


def test_opaque_event_id_roundtrip_and_determinism() -> None:
    secret = "test-secret-key"
    first = encode_event_id("src-1", "uid:abc/123@example", secret=secret)
    second = encode_event_id("src-1", "uid:abc/123@example", secret=secret)
    assert first == second
    assert "/" not in first
    assert "=" not in first
    assert decode_event_id(first, secret=secret) == ("src-1", "uid:abc/123@example")


def test_opaque_event_id_rejects_tampering_and_wrong_key() -> None:
    secret = "test-secret-key"
    valid = encode_event_id("src-1", "uid-1", secret=secret)
    version, payload, mac = valid.split(".")
    flipped_mac = mac[:-1] + ("A" if mac[-1] != "A" else "B")
    flipped_payload = payload[:-1] + ("A" if payload[-1] != "A" else "B")

    assert decode_event_id(f"{version}.{payload}.{flipped_mac}", secret=secret) is None
    assert decode_event_id(f"{version}.{flipped_payload}.{mac}", secret=secret) is None
    assert decode_event_id(f"v2.{payload}.{mac}", secret=secret) is None
    assert decode_event_id(valid, secret="other-secret") is None
    assert decode_event_id("not-an-id", secret=secret) is None
    assert decode_event_id("", secret=secret) is None
    assert decode_event_id("v1.bad=.mac", secret=secret) is None
    assert decode_event_id("v1.é.mac", secret=secret) is None
    assert decode_event_id("v1.a.b", secret=secret) is None

    # Signed non-JSON or malformed JSON payloads must still return None.
    import base64
    import hashlib
    import hmac

    key = hashlib.sha256(
        b"calendar-hub:opaque-event-id:v1:" + secret.encode("utf-8")
    ).digest()
    for bad_raw in (b"not-json", b'["only-one"]', b'["", "uid"]', b"[1, 2]"):
        enc = base64.urlsafe_b64encode(bad_raw).rstrip(b"=").decode("ascii")
        sig = (
            base64.urlsafe_b64encode(
                hmac.new(key, f"v1.{enc}".encode("ascii"), hashlib.sha256).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        assert decode_event_id(f"v1.{enc}.{sig}", secret=secret) is None

    # Invalid calendar dates, clock times, boolean cursor, naive UTC helper.
    with pytest.raises(ValidationError):
        parse_bound("2031-02-31")
    with pytest.raises(ValidationError):
        parse_bound("2031-05-01T25:00:00")
    with pytest.raises(ValidationError):
        parse_bound("garbage")
    bad_cursor = base64.urlsafe_b64encode(b'{"o":true}').decode("ascii")
    assert decode_cursor(bad_cursor) is None
    naive_win, _ = resolve_list_window(None, None, now=datetime(2031, 5, 1, 0, 0))
    assert naive_win.start.tzinfo == UTC


def test_opaque_event_id_requires_secret_and_nonempty_parts() -> None:
    with pytest.raises(SecretKeyError):
        encode_event_id("src-1", "uid-1", secret="   ")
    with pytest.raises(SecretKeyError):
        decode_event_id("v1.a.b", secret="")
    with pytest.raises(ValidationError):
        encode_event_id("", "uid-1", secret="secret")
    with pytest.raises(ValidationError):
        encode_event_id("src-1", "", secret="secret")


def test_token_validation_and_scopes() -> None:
    assert validate_token_name("  Cursor Agent  ") == "Cursor Agent"
    with pytest.raises(ValidationError):
        validate_token_name("   ")
    with pytest.raises(ValidationError):
        validate_token_name("x" * 121)

    assert normalize_token_scopes(["calendars:read"]) == frozenset({"calendars:read"})
    assert normalize_token_scopes(["calendars:write"]) == frozenset({"calendars:write"})
    with pytest.raises(ValidationError):
        normalize_token_scopes([])
    with pytest.raises(ValidationError):
        normalize_token_scopes(["admin:all"])

    read_only = VerifiedToken(id="1", name="ro", scopes=frozenset({"calendars:read"}))
    write_only = VerifiedToken(id="2", name="wo", scopes=frozenset({"calendars:write"}))
    empty = VerifiedToken(id="3", name="none", scopes=frozenset())
    assert has_read_scope(read_only) is True
    assert has_write_scope(read_only) is False
    assert has_read_scope(write_only) is True
    assert has_write_scope(write_only) is True
    assert has_read_scope(empty) is False
    assert has_write_scope(empty) is False
    assert len(hash_token("ch_sample")) == 64


def test_windows_cursors_and_budget() -> None:
    now = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
    list_win, list_defaults = resolve_list_window(None, None, now=now)
    assert list_defaults == {"window": "now/+7d"}
    assert (list_win.end - list_win.start).days == 7

    search_win, search_defaults = resolve_search_window(None, None, now=now)
    assert search_defaults == {"window": "±366d"}
    assert (search_win.end - search_win.start).days == 732

    assert parse_bound("2030-05-01") == datetime(2030, 5, 1, tzinfo=UTC)
    with pytest.raises(ValidationError):
        parse_window("2030-05-01", None)
    with pytest.raises(ValidationError):
        parse_window("2030-05-05", "2030-05-01")
    with pytest.raises(ValidationError):
        parse_window("2030-01-01", "2032-01-01")

    token = encode_cursor(25)
    assert decode_cursor(token) == 25
    assert decode_cursor(None) == 0
    assert decode_cursor("not-base64!") is None

    assert uid_from_href("/owner/priv/abc%20123.ics") == "abc 123"

    big_events = [{"id": f"e{i}", "summary": "x" * 200} for i in range(20)]
    body = {
        "events": big_events,
        "pagination": {"count": 20, "truncated": False, "next_cursor": None},
    }
    fitted = fit_response_budget(body, 0, max_bytes=1024)
    assert fitted["pagination"]["truncated"] is True
    assert fitted["pagination"]["count"] == 10
    assert fitted["pagination"]["next_cursor"] == encode_cursor(10)
    assert MAX_RESPONSE_BYTES == 1024 * 1024


def test_payload_parse_patch_and_present() -> None:
    parsed = parse_create_payload(
        {
            "calendar": "cal-1",
            "summary": "Standup",
            "start": "2031-01-01T09:00:00",
            "end": "2031-01-01T09:30:00",
            "timezone": "UTC",
            "description": "a" * 400,
            "rrule": "FREQ=WEEKLY",
            "status": "confirmed",
        }
    )
    event = to_calendar_event(parsed, "uid-1", dtstamp="20310101T000000Z")
    assert event.rrules == ("FREQ=WEEKLY",)
    assert event_matches_query(event, "standup") is True

    shown = present_master(
        event_id="evt-1", calendar_id="cal-1", event=event, fields="standard"
    )
    assert shown["description"].endswith("…")
    assert shown["rrule"] == "FREQ=WEEKLY"

    cleared = merge_patch_payload(
        event,
        {"rrule": None, "summary": "Updated"},
        "UTC",
        dtstamp="20310101T010000Z",
    )
    assert cleared.rrules == ()
    assert cleared.summary == "Updated"

    with pytest.raises(ValidationError):
        merge_patch_payload(
            event,
            {"all_day": True},
            "UTC",
            dtstamp="20310101T010000Z",
        )
    assert isinstance(event, CalendarEvent)


def test_payload_validation_edge_cases() -> None:
    base = {
        "calendar": "cal-1",
        "summary": "Meet",
        "start": "2031-01-01T09:00:00",
        "end": "2031-01-01T10:00:00",
    }
    for bad in (
        "not-a-dict",
        {**base, "unknown": 1},
        {**base, "calendar": ""},
        {**base, "summary": ""},
        {**base, "summary": "x" * 600},
        {**base, "all_day": "yes"},
        {**base, "start": 123},
        {**base, "start": "bad-date"},
        {**base, "end": "2031-01-01T08:00:00"},
        {**base, "timezone": "Not/Zone"},
        {**base, "description": 123},
        {**base, "location": "x" * 9000},
        {**base, "status": "bogus"},
        {**base, "rrule": "BAD"},
    ):
        with pytest.raises(ValidationError):
            parse_create_payload(bad)

    all_day_parsed = parse_create_payload(
        {
            "calendar": "cal-1",
            "summary": "Trip",
            "all_day": True,
            "start": "2031-01-01",
            "end": "2031-01-03",
            "description": None,
            "location": None,
        }
    )
    all_day_event = to_calendar_event(
        all_day_parsed, "uid-ad", dtstamp="20310101T000000Z"
    )
    assert all_day_event.all_day is True
    assert all_day_event.timezone is None

    patched = merge_patch_payload(
        all_day_event,
        {
            "all_day": False,
            "start": "2031-01-01T09:00:00",
            "end": "2031-01-01T10:00:00",
            "timezone": None,
            "status": "tentative",
            "rrule": "FREQ=DAILY",
            "description": "hello\r\nworld",
            "location": None,
        },
        "UTC",
        dtstamp="20310101T010000Z",
    )
    assert patched.all_day is False
    assert patched.timezone == "UTC"
    assert patched.status == "TENTATIVE"
    assert patched.rrules == ("FREQ=DAILY",)
    assert patched.description == "hello\nworld"

    cleared_end = merge_patch_payload(
        patched,
        {"end": None, "timezone": "Europe/Amsterdam"},
        "UTC",
        dtstamp="20310101T020000Z",
    )
    assert cleared_end.end_value is None
    assert cleared_end.timezone == "Europe/Amsterdam"

    for bad_patch in (
        {"unknown": 1},
        {"summary": ""},
        {"summary": "x" * 600},
        {"description": 42},
        {"location": "x" * 9000},
        {"all_day": "nope"},
        {"start": 42},
        {"start": "bad"},
        {"end": 42},
        {"end": "bad"},
        {"end": "2031-01-01T08:00:00"},
        {"timezone": "Bad/Zone"},
        {"timezone": 99},
        {"status": "bogus"},
        {"rrule": "BAD"},
    ):
        with pytest.raises(ValidationError):
            merge_patch_payload(patched, bad_patch, "UTC", dtstamp="20310101T020000Z")


def test_rate_limiter_isolation_non_extending_ban_and_bounded_keys() -> None:
    limiter = InMemoryRateLimiter(limit=2, window=60.0, max_keys=3)
    assert limiter.is_limited("ip:1", now=10.0) is False
    assert limiter.allow("ip:1", now=10.0) is True
    assert limiter.allow("ip:1", now=11.0) is True
    assert limiter.is_limited("ip:1", now=12.0) is True
    # Denied calls do not extend the ban window, and other keys stay unaffected.
    assert limiter.allow("ip:1", now=13.0) is False
    assert limiter.is_limited("ip:2", now=13.0) is False
    assert limiter.allow("ip:2", now=13.0) is True
    assert limiter.is_limited("ip:1", now=71.0) is False
    assert limiter.allow("ip:1", now=71.0) is True

    for idx in range(10):
        assert limiter.allow(f"ip:{idx}", now=100.0 + idx) is True
    assert len(limiter._hits) <= 3


def test_window_and_budget_boundary_cases() -> None:
    # Exact 366-day window allowed; 367-day rejected.
    win = parse_window("2030-01-01", "2031-01-02")
    assert (win.end - win.start).days == 366
    with pytest.raises(ValidationError):
        parse_window("2030-01-01", "2031-01-03")

    # Under budget stays untouched; single oversized item still keeps 1 event with offset cursor.
    small = {
        "events": [{"id": "e0", "summary": "hi"}],
        "pagination": {"count": 1, "truncated": False, "next_cursor": None},
    }
    assert fit_response_budget(small, 5, max_bytes=1024) is small

    single_big = {
        "events": [{"id": "e0", "summary": "x" * 200}],
        "pagination": {"count": 1, "truncated": False, "next_cursor": None},
    }
    trimmed = fit_response_budget(single_big, 5, max_bytes=50)
    assert trimmed["pagination"]["count"] == 1
    assert trimmed["pagination"]["truncated"] is True
    assert trimmed["pagination"]["next_cursor"] == encode_cursor(6)


def test_confirm_store_scopes_to_token_id_and_enforces_ttl_and_replay() -> None:
    now = [1000.0]
    store = InMemoryConfirmStore(ttl=30.0, monotonic=lambda: now[0])

    token, _expires = store.issue(
        token_id="tok-a",
        event_id="evt-1",
        preview={"id": "evt-1"},
    )
    # Wrong actor token_id must fail AND keep token intact for legitimate owner.
    assert store.consume(token, token_id="tok-b", event_id="evt-1") is None
    # Wrong event_id must fail AND keep token intact.
    assert store.consume(token, token_id="tok-a", event_id="evt-2") is None
    # Legitimate actor + event consumes once.
    consumed = store.consume(token, token_id="tok-a", event_id="evt-1")
    assert consumed is not None
    assert consumed.token_id == "tok-a"
    # Replay is rejected.
    assert store.consume(token, token_id="tok-a", event_id="evt-1") is None

    # Expired confirm token is rejected.
    expiring, _ = store.issue(
        token_id="tok-a",
        event_id="evt-2",
        preview={"id": "evt-2"},
    )
    now[0] += 31.0
    assert store.consume(expiring, token_id="tok-a", event_id="evt-2") is None
