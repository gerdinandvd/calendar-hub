"""Pure source rules: validation, paths, and presentation constants."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from app.domain.errors import ConfigurationError, ValidationError
from app.domain.time_values import timezone_ok

MAX_SOURCES = 20
DEFAULT_TIMEZONE = "Europe/Amsterdam"
DEFAULT_POLL_SECONDS = 900


@dataclass(frozen=True)
class KindStyle:
    color: str
    color_name: str
    label: str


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
