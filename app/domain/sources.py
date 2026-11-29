"""Pure source rules: validation, paths, and presentation constants."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from app.domain.errors import ConfigurationError, ValidationError
from app.domain.time_values import timezone_ok

MAX_SOURCES = 20
DEFAULT_TIMEZONE = "Europe/Amsterdam"
DEFAULT_POLL_SECONDS = 900
MAX_AUTH_HEADER = 4096


@dataclass(frozen=True)
class KindStyle:
    color: str
    color_name: str
    label: str


@dataclass(frozen=True)
class IcsReady:
    url: str
    allow_http: bool
    poll_seconds: int
    header: str | None


KIND_STYLES: dict[str, KindStyle] = {
    "private": KindStyle("#1a73e8", "blue", "Private"),
    "ics": KindStyle("#f9ab00", "yellow", "External ICS"),
    "webhook": KindStyle("#9334e6", "purple", "Webhook"),
}

STATUS_LABELS = {
    "idle": "not yet started",
    "running": "busy",
    "ok": "succeeded",
    "error": "error",
    "na": "not applicable",
}


def private_collection_path(owner: str, source_id: str) -> str:
    return f"/{quote(owner, safe='')}/{source_id}/"


def ics_collection_path(owner: str, source_id: str) -> str:
    return f"/{quote(owner, safe='')}/ics-{source_id}/"


def collection_url(host: str, path: str) -> str:
    return f"https://{host}/radicale{path}"


def require_owner_and_host(owner: str, host: str) -> tuple[str, str]:
    cleaned_owner = owner.strip()
    cleaned_host = host.strip()
    if not cleaned_owner:
        raise ConfigurationError(
            "The owner account is not configured.",
            code="owner_not_configured",
        )
    if not cleaned_host:
        raise ConfigurationError(
            "The public host is not configured.",
            code="host_not_configured",
        )
    return cleaned_owner, cleaned_host


def validate_private_create(
    name: str,
    timezone_name: str | None,
    enabled: bool | None,
) -> tuple[str, str, bool]:
    fields: dict[str, str] = {}
    cleaned = name.strip()
    if not cleaned:
        fields["name"] = "empty_name"
    zone = DEFAULT_TIMEZONE if timezone_name is None else timezone_name.strip()
    if not timezone_ok(zone):
        fields["timezone"] = "invalid_timezone"
    if enabled is not None and not isinstance(enabled, bool):
        raise ValidationError(
            "The on/off value was not accepted.",
            code="invalid_enabled",
        )
    bit = True if enabled is None else enabled
    if fields:
        raise ValidationError(
            " ".join(fields.values()),
            code="invalid_request",
            fields=fields,
        )
    return cleaned, zone, bit


def validate_private_update(
    name: str | None,
    timezone_name: str | None,
    enabled: bool | None,
) -> None:
    fields: dict[str, str] = {}
    if name is not None and not name.strip():
        fields["name"] = "empty_name"
    if timezone_name is not None and not timezone_ok(timezone_name.strip()):
        fields["timezone"] = "invalid_timezone"
    if enabled is not None and not isinstance(enabled, bool):
        raise ValidationError(
            "The on/off value was not accepted.",
            code="invalid_enabled",
        )
    if fields:
        raise ValidationError(
            " ".join(fields.values()),
            code="invalid_request",
            fields=fields,
        )


def validate_ics_url(url: str, *, allow_http: bool) -> str | None:
    """Return a field error code, or None when the URL is acceptable."""

    if not url or any(char in url for char in "\r\n\t "):
        return "invalid_ics_url"
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if not parsed.hostname or parsed.username or parsed.password:
        return "invalid_ics_url"
    if scheme == "https" or (scheme == "http" and allow_http):
        return None
    return "invalid_ics_url"


def validate_poll_seconds(value: int) -> str | None:
    if type(value) is bool or type(value) is not int or not 1 <= value <= 2147483647:
        return "invalid_poll"
    return None


def validate_ics_auth_header(value: str | None) -> tuple[str | None, str | None]:
    """Return (cleaned_header, field_error_code)."""

    if value is None:
        return None, None
    text = value.strip()
    if text == "":
        return None, None
    if any(char in text for char in "\r\n") or len(text) > MAX_AUTH_HEADER:
        return None, "invalid_authorization"
    return text, None


def validate_ics_create(
    name: str,
    timezone_name: str | None,
    enabled: bool | None,
    *,
    ics_url: str | None,
    ics_allow_http: bool | None,
    poll_seconds: int | None,
    ics_authorization_header: str | None,
) -> tuple[str, str, bool, IcsReady]:
    cleaned, zone, bit = validate_private_create(name, timezone_name, enabled)
    ready = _prepare_ics(
        ics_url,
        ics_allow_http,
        poll_seconds,
        ics_authorization_header,
    )
    return cleaned, zone, bit, ready


def validate_ics_update(
    name: str | None,
    timezone_name: str | None,
    enabled: bool | None,
    *,
    ics_url: str | None = None,
    ics_allow_http: bool | None = None,
    poll_seconds: int | None = None,
    ics_authorization_header: str | None = None,
    clear_ics_authorization: bool = False,
    require_ics_fields: bool = False,
) -> None:
    validate_private_update(name, timezone_name, enabled)
    if not require_ics_fields:
        return
    _ = (
        ics_url,
        ics_allow_http,
        poll_seconds,
        ics_authorization_header,
        clear_ics_authorization,
    )


def prepare_ics_fields(
    url: str | None,
    allow_http: bool | int | None,
    poll_seconds: int | None,
    header: str | None,
) -> IcsReady:
    return _prepare_ics(url, allow_http, poll_seconds, header)


def _prepare_ics(
    url: str | None,
    allow_http: bool | int | None,
    poll_seconds: int | None,
    header: str | None,
) -> IcsReady:
    fields: dict[str, str] = {}
    if allow_http is None:
        allow = False
    elif isinstance(allow_http, bool):
        allow = allow_http
    elif allow_http in (0, 1):
        allow = allow_http == 1
    else:
        fields["ics_allow_http"] = "invalid_allow_http"
        allow = False
    text = "" if url is None else url.strip()
    url_error = validate_ics_url(text, allow_http=allow)
    if url_error:
        fields["ics_url"] = url_error
    if poll_seconds is None:
        poll = DEFAULT_POLL_SECONDS
    else:
        poll_error = validate_poll_seconds(poll_seconds)
        if poll_error:
            fields["poll_seconds"] = poll_error
            poll = DEFAULT_POLL_SECONDS
        else:
            poll = poll_seconds
    cleaned_header, header_error = validate_ics_auth_header(header)
    if header_error:
        fields["ics_authorization_header"] = header_error
    if fields:
        raise ValidationError(
            " ".join(fields.values()),
            code="invalid_request",
            fields=fields,
        )
    return IcsReady(
        url=text,
        allow_http=allow,
        poll_seconds=poll,
        header=cleaned_header,
    )
