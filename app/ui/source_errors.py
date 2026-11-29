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
    "confirm_required": (422, "sentence.confirm_delete", None),
    "invalid_enabled": (422, "sentence.enabled", None),
    "not_private": (422, "sentence.fields_ics", None),
    "not_ics": (422, "sentence.fields_ics", None),
    "sync_not_supported": (422, "sentence.sync_unused", "sync_not_supported"),
    "sync_disabled": (422, "sentence.sync_off", "sync_disabled"),
}


@dataclass
class SourceFailure:
    status: int
    error: str
    detail: str
    fields: dict[str, str] = field(default_factory=dict)


def make_failure(
    status: int,
    detail: str,
    fields: dict[str, str] | None = None,
    *,
    error: str | None = None,
) -> SourceFailure:
    found = fields or {}
    if error is not None:
        code = error
    elif status == 404:
        code = "not_found"
    elif status >= 500:
        code = "internal_error"
    else:
        code = "invalid_request"
    return SourceFailure(status=status, error=code, detail=detail, fields=found)


def make_field_failure(name: str, message: str) -> SourceFailure:
    return make_failure(422, message, {name: message})


def domain_to_failure(exc: DomainError) -> SourceFailure:
    """Translate a domain error into the UI SourceFailure shape used by forms."""

    if isinstance(exc, NotFoundError):
        return make_failure(404, "sentence.not_found")
    if isinstance(exc, SyncBusyError):
        return make_failure(409, "sentence.sync_running", error="sync_running")
    if isinstance(exc, CapacityError):
        if exc.code == "max_events":
            return make_failure(422, "sentence.capacity")
        return make_failure(422, "sentence.max_sources")
    if isinstance(exc, ConflictError):
        return make_field_failure(exc.field or "name", "sentence.name_used")
    if isinstance(exc, ConfigurationError):
        return make_failure(500, str(exc) if str(exc) else "sentence.secret_key")
    if isinstance(exc, SecretKeyError):
        return make_failure(500, "sentence.secret_key")
    if isinstance(exc, CalendarStoreError):
        if exc.operation == "delete":
            return make_failure(500, "sentence.calendar_deleted")
        return make_failure(500, "sentence.calendar_saved")
    if isinstance(exc, ValidationError):
        mapped = _VALIDATION_CODES.get(exc.code)
        if mapped is not None:
            status, detail, error = mapped
            return make_failure(status, detail, error=error)
        fields = {
            name: _FIELD_KEYS.get(code, code) for name, code in exc.fields.items()
        }
        if fields:
            return make_failure(422, " ".join(fields.values()), fields)
        return make_failure(422, "sentence.enter_name")
    return make_failure(500, "sentence.calendar_saved")


def view_as_dict(view) -> dict:
    """Flatten a SourceView (or compatible object) for Jinja templates."""

    payload = {
        "id": view.id,
        "kind": view.kind,
        "kind_label": view.kind_label,
        "name": view.name,
        "color": view.color,
        "color_name": view.color_name,
        "collection_path": view.collection_path,
        "collection_url": view.collection_url,
        "enabled": view.enabled,
        "timezone": view.timezone,
        "status": view.status,
        "status_label": view.status_label,
        "created_at": view.created_at,
        "updated_at": view.updated_at,
    }
    if view.kind == "ics":
        payload["ics_url"] = view.ics_url
        payload["poll_seconds"] = view.poll_seconds
        payload["ics_allow_http"] = view.ics_allow_http
        payload["ics_authorization_set"] = view.ics_authorization_set
    return payload
