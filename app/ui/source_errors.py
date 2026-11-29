"""Map domain errors to UI catalog keys. Presentation only."""

from __future__ import annotations

from app.domain.errors import (
    CalendarStoreError,
    CapacityError,
    ConfigurationError,
    ConflictError,
    DomainError,
    NotFoundError,
    ValidationError,
)
from app.services.sources.types import SourceFailure, _failure, _field

_FIELD_KEYS = {
    "empty_name": "sentence.enter_name",
    "invalid_timezone": "sentence.timezone",
    "name": "sentence.name_used",
}


def domain_to_failure(exc: DomainError) -> SourceFailure:
    """Translate a domain error into the legacy SourceFailure shape used by forms."""

    if isinstance(exc, NotFoundError):
        return _failure(404, "sentence.not_found")
    if isinstance(exc, CapacityError):
        return _failure(422, "sentence.max_sources")
    if isinstance(exc, ConflictError):
        field = exc.field or "name"
        return _field(field, "sentence.name_used")
    if isinstance(exc, ConfigurationError):
        return _failure(500, str(exc) if str(exc) else "sentence.secret_key")
    if isinstance(exc, CalendarStoreError):
        if exc.operation == "delete":
            return _failure(500, "sentence.calendar_deleted")
        return _failure(500, "sentence.calendar_saved")
    if isinstance(exc, ValidationError):
        if exc.code == "confirm_required":
            return _failure(422, "sentence.confirm_delete")
        if exc.code == "invalid_enabled":
            return _failure(422, "sentence.enabled")
        if exc.code == "not_private":
            return _failure(422, "sentence.fields_ics")
        fields = {
            name: _FIELD_KEYS.get(code, code) for name, code in exc.fields.items()
        }
        if fields:
            detail = " ".join(fields.values())
            return _failure(422, detail, fields)
        return _failure(422, "sentence.enter_name")
    return _failure(500, "sentence.calendar_saved")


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
