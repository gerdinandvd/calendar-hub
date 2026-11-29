"""Pure agent payload parsing, patching, and event presentation."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.domain.agent import (
    DESCRIPTION_COMPACT_LEN,
    FIELD_COMPACT,
    SUMMARY_MAX_LEN,
    TEXT_MAX_LEN,
)
from app.domain.errors import TimeValueError, ValidationError
from app.domain.expand import _agent_instant
from app.domain.time_values import (
    compact_clock,
    compact_date,
    map_rrule,
    map_status,
    timezone_ok,
)
from app.domain.types import CalendarEvent, Occurrence

PATCH_KEYS = frozenset(
    {
        "summary",
        "start",
        "end",
        "all_day",
        "timezone",
        "description",
        "location",
        "rrule",
        "status",
    }
)
CREATE_KEYS = PATCH_KEYS | {"calendar"}


def parse_create_payload(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) - CREATE_KEYS:
        raise ValidationError("The input is invalid.", code="invalid_payload")
    core = _create_required(payload)
    extras = _create_optional(payload)
    return {**core, **extras}


def merge_patch_payload(
    master: CalendarEvent,
    payload: dict[str, Any],
    source_timezone: str,
    *,
    dtstamp: str,
) -> CalendarEvent:
    if set(payload) - PATCH_KEYS:
        raise ValidationError("The input is invalid.", code="invalid_payload")
    data: dict[str, Any] = {
        "summary": master.summary,
        "description": master.description,
        "location": master.location,
        "all_day": master.all_day,
        "start_value": master.start_value,
        "end_value": master.end_value,
        "timezone": master.timezone or source_timezone,
        "status": master.status,
        "rrules": master.rrules,
    }
    _patch_text_fields(data, payload)
    _patch_timing(data, payload, master)
    _patch_meta(data, payload, source_timezone)
    if data["end_value"] is not None and data["end_value"] <= data["start_value"]:
        raise ValidationError("end must be after start.", code="invalid_window")
    return replace(
        master,
        summary=data["summary"],
        description=data["description"],
        location=data["location"],
        status=data["status"],
        start_value=data["start_value"],
        end_value=data["end_value"],
        all_day=data["all_day"],
        timezone=None if data["all_day"] else data["timezone"],
        rrules=data["rrules"],
        dtstamp=dtstamp,
        recurrence_id=None,
    )


def to_calendar_event(
    parsed: dict[str, Any],
    uid: str,
    *,
    dtstamp: str,
) -> CalendarEvent:
    zone = parsed["timezone"]
    if parsed["all_day"]:
        zone = None
    elif zone is None or not timezone_ok(zone):
        zone = "UTC"
    return CalendarEvent(
        uid=uid,
        summary=parsed["summary"],
        description=parsed["description"],
        location=parsed["location"],
        status=parsed["status"],
        start_value=parsed["start_value"],
        end_value=parsed["end_value"],
        all_day=parsed["all_day"],
        timezone=zone,
        dtstamp=dtstamp,
        rrules=() if parsed["rrule"] is None else (parsed["rrule"],),
    )


def present_occurrence(
    *,
    event_id: str,
    calendar_id: str,
    item: Occurrence,
    fields: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": event_id,
        "calendar": calendar_id,
        "summary": item.event.summary,
        "start": item.start,
        "end": item.end,
        "all_day": item.all_day,
        "status": _status_out(item.event.status),
    }
    if item.is_occurrence:
        body["occurrence"] = True
        body["occurrence_start"] = item.start
    return _enrich(body, item.event, fields, item.timezone)


def present_master(
    *,
    event_id: str,
    calendar_id: str,
    event: CalendarEvent,
    fields: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": event_id,
        "calendar": calendar_id,
        "summary": event.summary,
        "start": _agent_instant(event.start_value, event.all_day),
        "end": (
            None
            if event.end_value is None
            else _agent_instant(event.end_value, event.all_day)
        ),
        "all_day": event.all_day,
        "status": _status_out(event.status),
    }
    return _enrich(body, event, fields, None if event.all_day else event.timezone)


def _create_required(payload: dict[str, Any]) -> dict[str, Any]:
    calendar = payload.get("calendar")
    if not isinstance(calendar, str) or not calendar.strip():
        raise ValidationError("Enter a calendar.", code="empty_calendar")
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValidationError("Enter a summary.", code="empty_summary")
    if len(summary) > SUMMARY_MAX_LEN:
        raise ValidationError("The input is invalid.", code="invalid_payload")
    all_day = payload.get("all_day", False)
    if not isinstance(all_day, bool):
        raise ValidationError("The input is invalid.", code="invalid_payload")
    start = payload.get("start")
    end = payload.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValidationError("Enter a start and end.", code="invalid_timing")
    try:
        start_value = compact_date(start) if all_day else compact_clock(start)
        end_value = compact_date(end) if all_day else compact_clock(end)
    except TimeValueError as exc:
        raise ValidationError(str(exc), code="invalid_timing") from exc
    if end_value <= start_value:
        raise ValidationError("end must be after start.", code="invalid_window")
    return {
        "calendar": calendar.strip(),
        "summary": summary,
        "all_day": all_day,
        "start_value": start_value,
        "end_value": end_value,
    }


def _create_optional(payload: dict[str, Any]) -> dict[str, Any]:
    timezone = payload.get("timezone")
    if timezone is not None and (
        not isinstance(timezone, str) or not timezone_ok(timezone)
    ):
        raise ValidationError("Enter a valid time zone.", code="invalid_timezone")
    description = payload.get("description", "")
    location = payload.get("location", "")
    if description is None:
        description = ""
    if location is None:
        location = ""
    if not isinstance(description, str) or not isinstance(location, str):
        raise ValidationError("The input is invalid.", code="invalid_payload")
    if len(description) > TEXT_MAX_LEN or len(location) > TEXT_MAX_LEN:
        raise ValidationError("The input is invalid.", code="invalid_payload")
    try:
        status = map_status(payload.get("status")) if "status" in payload else None
        rrule = map_rrule(payload.get("rrule")) if "rrule" in payload else None
    except TimeValueError as exc:
        raise ValidationError(str(exc), code="invalid_meta") from exc
    return {
        "description": description.replace("\r\n", "\n").replace("\r", "\n"),
        "location": location.replace("\r\n", "\n").replace("\r", "\n"),
        "timezone": timezone,
        "status": status,
        "rrule": rrule,
    }


def _patch_text_fields(data: dict[str, Any], payload: dict[str, Any]) -> None:
    if "summary" in payload:
        summary = payload["summary"]
        if summary is None or not isinstance(summary, str) or not summary.strip():
            raise ValidationError("Enter a summary.", code="empty_summary")
        if len(summary) > SUMMARY_MAX_LEN:
            raise ValidationError("The input is invalid.", code="invalid_payload")
        data["summary"] = summary
    for key in ("description", "location"):
        if key not in payload:
            continue
        value = payload[key]
        if value is None:
            data[key] = ""
        elif isinstance(value, str):
            if len(value) > TEXT_MAX_LEN:
                raise ValidationError("The input is invalid.", code="invalid_payload")
            data[key] = value.replace("\r\n", "\n").replace("\r", "\n")
        else:
            raise ValidationError("The input is invalid.", code="invalid_payload")


def _patch_timing(
    data: dict[str, Any], payload: dict[str, Any], master: CalendarEvent
) -> None:
    if "all_day" in payload:
        if not isinstance(payload["all_day"], bool):
            raise ValidationError("The input is invalid.", code="invalid_payload")
        if payload["all_day"] != master.all_day and (
            "start" not in payload or "end" not in payload
        ):
            raise ValidationError("Enter a start and end.", code="invalid_timing")
        data["all_day"] = payload["all_day"]
    if "start" in payload:
        if not isinstance(payload["start"], str):
            raise ValidationError("Enter a start.", code="invalid_timing")
        try:
            data["start_value"] = (
                compact_date(payload["start"])
                if data["all_day"]
                else compact_clock(payload["start"])
            )
        except TimeValueError as exc:
            raise ValidationError(str(exc), code="invalid_timing") from exc
    if "end" in payload:
        end_raw = payload["end"]
        if end_raw is None:
            data["end_value"] = None
        elif isinstance(end_raw, str):
            try:
                data["end_value"] = (
                    compact_date(end_raw) if data["all_day"] else compact_clock(end_raw)
                )
            except TimeValueError as exc:
                raise ValidationError(str(exc), code="invalid_timing") from exc
        else:
            raise ValidationError("Enter an end.", code="invalid_timing")


def _patch_meta(
    data: dict[str, Any], payload: dict[str, Any], source_timezone: str
) -> None:
    if "timezone" in payload:
        tz_raw = payload["timezone"]
        if tz_raw is None:
            data["timezone"] = source_timezone
        elif isinstance(tz_raw, str):
            if not timezone_ok(tz_raw):
                raise ValidationError(
                    "Enter a valid time zone.", code="invalid_timezone"
                )
            data["timezone"] = tz_raw
        else:
            raise ValidationError("Enter a valid time zone.", code="invalid_timezone")
    if "status" in payload:
        try:
            data["status"] = map_status(payload["status"])
        except TimeValueError as exc:
            raise ValidationError(str(exc), code="invalid_meta") from exc
    if "rrule" in payload:
        try:
            rule = map_rrule(payload["rrule"])
        except TimeValueError as exc:
            raise ValidationError(str(exc), code="invalid_meta") from exc
        data["rrules"] = () if rule is None else (rule,)


def _enrich(
    body: dict[str, Any],
    event: CalendarEvent,
    fields: str,
    timezone: str | None,
) -> dict[str, Any]:
    if fields == FIELD_COMPACT:
        return body
    description = event.description or ""
    if len(description) > DESCRIPTION_COMPACT_LEN:
        description = description[: DESCRIPTION_COMPACT_LEN - 1] + "…"
    body["description"] = description
    body["location"] = event.location or ""
    body["timezone"] = timezone
    body["rrule"] = event.rrules[0] if event.rrules else None
    return body


def _status_out(value: str | None) -> str | None:
    if value is None:
        return None
    mapping = {
        "CONFIRMED": "confirmed",
        "TENTATIVE": "tentative",
        "CANCELLED": "cancelled",
    }
    return mapping.get(value, value.lower())
