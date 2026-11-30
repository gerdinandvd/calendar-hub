"""Map domain errors to UI catalog keys. Presentation only."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConfigurationError,
    ConflictError,
    DomainError,
    NotFoundError,
    SecretKeyError,
    SyncBusyError,
    ValidationError,
)

_FIELD_KEYS = {
    "empty_name": "sentence.enter_name",
    "invalid_timezone": "sentence.timezone",
    "invalid_ics_url": "sentence.https",
    "invalid_poll": "sentence.poll",
    "invalid_authorization": "sentence.authorization",
    "invalid_allow_http": "sentence.allow_http",
    "name": "sentence.name_used",
}

_VALIDATION_CODES = {
    "confirm_required": "sentence.confirm_delete",
    "invalid_enabled": "sentence.enabled",
    "not_private": "sentence.fields_ics",
    "not_ics": "sentence.fields_ics",
    "sync_not_supported": "sentence.sync_unused",
    "sync_disabled": "sentence.sync_off",
    "empty_scopes": "sentence.empty_scopes",
    "invalid_scopes": "sentence.invalid_scopes",
    "empty_name": "sentence.enter_name",
}


@dataclass
class SourceFailure:
    detail: str
    fields: dict[str, str] = field(default_factory=dict)


def make_failure(
    detail: str,
    fields: dict[str, str] | None = None,
) -> SourceFailure:
    return SourceFailure(detail=detail, fields=fields or {})


def make_field_failure(name: str, message: str) -> SourceFailure:
    return make_failure(message, {name: message})


def domain_to_failure(exc: DomainError) -> SourceFailure:
    """Translate a domain error into the UI SourceFailure shape used by forms."""

    if isinstance(exc, NotFoundError):
        return make_failure("sentence.not_found")
    if isinstance(exc, SyncBusyError):
        return make_failure("sentence.sync_running")
    if isinstance(exc, CapacityError):
        if exc.code == "max_events":
            return make_failure("sentence.capacity")
        return make_failure("sentence.max_sources")
    if isinstance(exc, ConflictError):
        return make_field_failure(exc.field or "name", "sentence.name_used")
    if isinstance(exc, ConfigurationError):
        return make_failure(str(exc) if str(exc) else "sentence.secret_key")
    if isinstance(exc, SecretKeyError):
        return make_failure("sentence.secret_key")
    if isinstance(exc, CalendarStoreError):
        if exc.operation == "delete":
            return make_failure("sentence.calendar_deleted")
        return make_failure("sentence.calendar_saved")
    if isinstance(exc, ValidationError):
        mapped = _VALIDATION_CODES.get(exc.code)
        if mapped is not None:
            return make_failure(mapped)
        fields = {
            name: _FIELD_KEYS.get(code, code) for name, code in exc.fields.items()
        }
        if fields:
            return make_failure(" ".join(fields.values()), fields)
        return make_failure("sentence.enter_name")
    return make_failure("sentence.calendar_saved")


def view_as_dict(view) -> dict:
    """Flatten a SourceView (or compatible object) for Jinja templates."""

    payload = {
        "id": view.id,
        "kind": view.kind,
        "name": view.name,
        "color": view.color,
        "color_name": view.color_name,
        "collection_path": view.collection_path,
        "collection_url": view.collection_url,
        "enabled": view.enabled,
        "timezone": view.timezone,
        "status": view.status,
        "created_at": view.created_at,
        "updated_at": view.updated_at,
    }
    if view.kind == "ics":
        payload["ics_url"] = view.ics_url
        payload["poll_seconds"] = view.poll_seconds
        payload["ics_allow_http"] = view.ics_allow_http
        payload["ics_authorization_set"] = view.ics_authorization_set
    return payload
