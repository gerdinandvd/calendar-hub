"""Layer-1 pure domain tests for source rules and time values."""

from __future__ import annotations

import pytest

from app.domain.agent import WRITABLE_KINDS
from app.domain.errors import ConfigurationError, TimeValueError, ValidationError
from app.domain.sources import (
    MAX_AUTH_HEADER,
    collection_url,
    ics_collection_path,
    prepare_ics_fields,
    private_collection_path,
    require_owner_and_host,
    validate_ics_auth_header,
    validate_ics_create,
    validate_ics_update,
    validate_ics_url,
    validate_poll_seconds,
    validate_private_create,
    validate_private_update,
)
from app.domain.time_values import (
    compact_clock,
    compact_date,
    map_rrule,
    map_status,
    timezone_ok,
)
from app.domain.types import SourceKind


def test_private_validation_rules() -> None:
    assert validate_private_create(" Home ", None, None) == (
        "Home",
        "Europe/Amsterdam",
        True,
    )
    with pytest.raises(ValidationError) as blank:
        validate_private_create("  ", None, True)
    assert blank.value.fields["name"] == "empty_name"

    with pytest.raises(ValidationError) as bad_tz:
        validate_private_create("Home", "Not/AZone", True)
    assert bad_tz.value.fields["timezone"] == "invalid_timezone"

    with pytest.raises(ValidationError) as bad_enabled:
        validate_private_create("Home", "UTC", "yes")  # type: ignore[arg-type]
    assert bad_enabled.value.code == "invalid_enabled"

    with pytest.raises(ValidationError) as upd_name:
        validate_private_update("", None, None)
    assert upd_name.value.fields["name"] == "empty_name"

    with pytest.raises(ValidationError) as upd_enabled:
        validate_private_update("Home", "UTC", 1)  # type: ignore[arg-type]
    assert upd_enabled.value.code == "invalid_enabled"


def test_ics_url_poll_and_auth_header_validation() -> None:
    assert validate_ics_url("https://example.com/feed.ics", allow_http=False) is None
    assert (
        validate_ics_url("http://example.com/feed.ics", allow_http=False)
        == "invalid_ics_url"
    )
    assert validate_ics_url("http://example.com/feed.ics", allow_http=True) is None
    for bad in (
        "",
        "https://example.com/a b.ics",
        "https://example.com/a\r\nb",
        "https://user:pass@example.com/feed.ics",
        "ftp://example.com/feed.ics",
        "https:///no-host",
    ):
        assert validate_ics_url(bad, allow_http=True) == "invalid_ics_url"

    assert validate_poll_seconds(1) is None
    assert validate_poll_seconds(2147483647) is None
    for bad_poll in (0, -10, True, 2147483648):
        assert validate_poll_seconds(bad_poll) == "invalid_poll"

    assert validate_ics_auth_header(None) == (None, None)
    assert validate_ics_auth_header("   ") == (None, None)
    assert validate_ics_auth_header("  Bearer tok  ") == ("Bearer tok", None)
    assert validate_ics_auth_header("Bearer bad\r\nX: 1") == (
        None,
        "invalid_authorization",
    )
    assert validate_ics_auth_header("x" * (MAX_AUTH_HEADER + 1)) == (
        None,
        "invalid_authorization",
    )


def test_prepare_and_validate_ics_create_and_update() -> None:
    name, zone, enabled, ready = validate_ics_create(
        "Feed",
        "UTC",
        True,
        ics_url="https://example.com/feed.ics",
        ics_allow_http=False,
        poll_seconds=None,
        ics_authorization_header="Bearer abc",
    )
    assert (name, zone, enabled) == ("Feed", "UTC", True)
    assert ready.poll_seconds == 900
    assert ready.header == "Bearer abc"

    assert prepare_ics_fields("http://example.com/a.ics", 1, 60, None).allow_http
    with pytest.raises(ValidationError) as bad:
        prepare_ics_fields(
            "http://example.com/a.ics",
            "bogus",  # type: ignore[arg-type]
            0,
            "bad\nheader",
        )
    assert set(bad.value.fields) == {
        "ics_allow_http",
        "ics_url",
        "poll_seconds",
        "ics_authorization_header",
    }

    validate_ics_update("Feed", "UTC", True, require_ics_fields=True)


def test_collection_paths_kind_policy_and_config_guards() -> None:
    assert private_collection_path("owner", "abc-123") == "/owner/abc-123/"
    assert ics_collection_path("owner", "abc-123") == "/owner/ics-abc-123/"
    assert collection_url("localhost:8443", "/owner/abc-123/") == (
        "https://localhost:8443/radicale/owner/abc-123/"
    )
    assert WRITABLE_KINDS == frozenset({SourceKind.PRIVATE})

    assert require_owner_and_host("owner", "host") == ("owner", "host")
    with pytest.raises(ConfigurationError) as no_owner:
        require_owner_and_host("", "host")
    assert no_owner.value.code == "owner_not_configured"
    with pytest.raises(ConfigurationError) as no_host:
        require_owner_and_host("owner", "")
    assert no_host.value.code == "host_not_configured"


def test_time_value_helpers() -> None:
    assert compact_date("2026-10-07") == "20261007"
    with pytest.raises(TimeValueError):
        compact_date("2026-02-30")
    with pytest.raises(TimeValueError):
        compact_date("not-a-date")

    assert compact_clock("2026-10-07T09:15") == "20261007T091500"
    assert compact_clock("2026-10-07T09:15", pad_seconds=False) == "20261007T0915"
    assert compact_clock("2026-10-07T09:15:30") == "20261007T091530"
    with pytest.raises(TimeValueError):
        compact_clock("2026-10-07T25:00:00")

    assert map_status(None) is None
    assert map_status("confirmed") == "CONFIRMED"
    with pytest.raises(TimeValueError):
        map_status("unknown")

    assert map_rrule(None) is None
    assert map_rrule("FREQ=WEEKLY;BYDAY=MO") == "FREQ=WEEKLY;BYDAY=MO"
    with pytest.raises(TimeValueError):
        map_rrule("FREQ=SECONDLY")

    assert timezone_ok("Europe/Amsterdam") is True
    assert timezone_ok("") is False
    assert timezone_ok(123) is False
    assert timezone_ok("No/SuchZone") is False
