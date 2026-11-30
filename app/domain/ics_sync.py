"""Pure ICS sync planning. Zero I/O and zero framework imports."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from app.domain.errors import ValidationError
from app.domain.time_values import timezone_ok
from app.domain.types import (
    CalendarObject,
    EventMappingRecord,
    FeedCursor,
    SourceKind,
    SourceRecord,
    SyncStateRecord,
    SyncStatus,
)

MAX_EVENTS = 20000
MAX_FEED_NAME_LENGTH = 200
_ICAL_UID_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


@dataclass(frozen=True)
class UpsertPlan:
    """One feed object to write (or verify) into the calendar store."""

    obj: CalendarObject
    ical_uid: str
    is_new: bool
    verify_unchanged: bool


@dataclass(frozen=True)
class DeletePlan:
    """One mapped event whose external id is absent from a full snapshot."""

    mapping_id: str
    external_id: str
    ical_uid: str


@dataclass(frozen=True)
class SnapshotPlan:
    to_upsert: tuple[UpsertPlan, ...]
    to_delete: tuple[DeletePlan, ...]
    capacity_exceeded: bool
    live_after: int


@dataclass(frozen=True)
class FeedMetaPlan:
    rename: str | None = None
    timezone: str | None = None


def load_cursor(raw: str | None) -> FeedCursor | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    etag = payload.get("etag")
    modified = payload.get("last_modified")
    if not isinstance(etag, str) or not etag:
        etag = None
    if not isinstance(modified, str) or not modified:
        modified = None
    if etag is None and modified is None:
        return None
    return FeedCursor(etag=etag, last_modified=modified)


def dump_cursor(etag: str | None, last_modified: str | None) -> str | None:
    if not etag and not last_modified:
        return None
    return json.dumps(
        {"etag": etag, "last_modified": last_modified},
        separators=(",", ":"),
    )


def deterministic_ical_uid(source_id: str, external_id: str) -> str:
    """Stable Radicale UID for one ICS external id. Survives PUT-then-remember crashes."""

    return str(uuid.uuid5(_ICAL_UID_NAMESPACE, f"{source_id}\0{external_id}"))


def is_safe_event_resource_id(resource_id: str) -> bool:
    """True when resource_id is a single path segment safe for CalDAV hrefs."""

    if not isinstance(resource_id, str) or not resource_id:
        return False
    if resource_id in {".", ".."}:
        return False
    if "/" in resource_id or "\\" in resource_id or "\0" in resource_id:
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in resource_id)


def validate_event_resource_id(resource_id: str) -> str:
    """Reject empty, path separators, controls, and '..' before building event paths."""

    if not is_safe_event_resource_id(resource_id):
        raise ValidationError("Invalid event identity.", code="invalid_event_id")
    return resource_id


def event_path(collection_path: str, ical_uid: str) -> str:
    """Build a collection-child href. Rejects path-unsafe resource identities."""

    validate_event_resource_id(ical_uid)
    base = collection_path if collection_path.endswith("/") else f"{collection_path}/"
    segment = quote(ical_uid, safe="")
    path = f"{base}{segment}.ics"
    parent = collection_path.rstrip("/")
    # Final href must be a direct child of the collection (no escaped traversal).
    if not path.startswith(f"{parent}/") or "/" in path[len(parent) + 1 :]:
        raise ValidationError("Invalid event identity.", code="invalid_event_id")
    return path


def plan_snapshot(
    source_id: str,
    collection_path: str,
    objects: tuple[CalendarObject, ...] | list[CalendarObject],
    existing_mappings: list[EventMappingRecord],
    *,
    live_count: int,
    max_events: int = MAX_EVENTS,
    occupied_ical_uids: set[str] | frozenset[str] | None = None,
) -> SnapshotPlan:
    """Decide upserts, deletes, and capacity cutoff for one feed snapshot.

    ``occupied_ical_uids`` are resource ids already present in the calendar
    store. Unmapped feed objects whose deterministic path is already occupied
    (PUT-before-remember crash) are not net-new for capacity and use
    ``is_new=False`` so PUT is not conditioned as a create.
    """

    _ = collection_path
    occupied = occupied_ical_uids or frozenset()
    by_external = {row.external_id: row for row in existing_mappings}
    live = live_count
    upserts: list[UpsertPlan] = []
    capacity_exceeded = False
    present: set[str] = set()

    for obj in objects:
        present.add(obj.uid)
        mapping = by_external.get(obj.uid)
        if mapping is not None:
            ical_uid = mapping.ical_uid
        else:
            ical_uid = deterministic_ical_uid(source_id, obj.uid)
        mapped_live = mapping is not None and mapping.deleted_at is None
        already_present = ical_uid in occupied
        # Capacity and fresh PUT only for objects that would add a store slot.
        needs_slot = not mapped_live and not already_present
        if needs_slot and live >= max_events:
            capacity_exceeded = True
            break
        if needs_slot:
            live += 1
        verify = (
            mapped_live
            and mapping is not None
            and mapping.external_version == obj.version
        )
        upserts.append(
            UpsertPlan(
                obj=obj,
                ical_uid=ical_uid,
                is_new=needs_slot,
                verify_unchanged=verify,
            )
        )

    deletes: list[DeletePlan] = []
    if not capacity_exceeded:
        for mapping in existing_mappings:
            if mapping.deleted_at is not None:
                continue
            if mapping.external_id in present:
                continue
            deletes.append(
                DeletePlan(
                    mapping_id=mapping.id,
                    external_id=mapping.external_id,
                    ical_uid=mapping.ical_uid,
                )
            )

    return SnapshotPlan(
        to_upsert=tuple(upserts),
        to_delete=tuple(deletes),
        capacity_exceeded=capacity_exceeded,
        live_after=live,
    )


def plan_feed_meta(
    current_name: str,
    current_timezone: str,
    taken_names: set[str] | frozenset[str],
    *,
    cal_name: str | None,
    cal_timezone: str | None,
) -> FeedMetaPlan:
    """Decide whether X-WR calendar fields should update the source row."""

    rename: str | None = None
    zone: str | None = None
    if cal_timezone:
        cleaned_zone = cal_timezone.strip()
        if (
            cleaned_zone
            and timezone_ok(cleaned_zone)
            and cleaned_zone != current_timezone
        ):
            zone = cleaned_zone
    if cal_name:
        cleaned_name = cal_name.strip()
        if (
            cleaned_name
            and not any(char in cleaned_name for char in "\r\n")
            and len(cleaned_name) <= MAX_FEED_NAME_LENGTH
            and cleaned_name != current_name
            and cleaned_name not in taken_names
        ):
            rename = cleaned_name
    return FeedMetaPlan(rename=rename, timezone=zone)


def select_due_source_ids(
    sources: list[SourceRecord],
    states: dict[str, SyncStateRecord],
    now: datetime,
) -> list[str]:
    """Return ICS source ids whose poll interval has elapsed.

    Due time is measured from the later of last_success_at and last_error_at so
    a failing feed backs off for a full poll_seconds instead of retrying every
    scheduler tick.
    """

    moment = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    chosen: list[str] = []
    for row in sources:
        if row.kind is not SourceKind.ICS or not row.enabled or not row.poll_seconds:
            continue
        state = states.get(row.id)
        if state is None or state.status in {SyncStatus.RUNNING, SyncStatus.NA}:
            continue
        anchor = _later_stamp(state.last_success_at, state.last_error_at)
        if anchor is not None:
            elapsed = _elapsed(anchor, moment)
            if elapsed is not None and elapsed < row.poll_seconds:
                continue
        chosen.append(row.id)
    return chosen


def _later_stamp(first: str | None, second: str | None) -> str | None:
    """Return the later parseable stamp, or the sole parseable one."""
    first_ok = first if first and _parse_stamp(first) is not None else None
    second_ok = second if second and _parse_stamp(second) is not None else None
    if first_ok is None:
        return second_ok
    if second_ok is None:
        return first_ok
    return first_ok if first_ok >= second_ok else second_ok


def _parse_stamp(stamp: str) -> datetime | None:
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _elapsed(stamp: str, now: datetime) -> float | None:
    last = _parse_stamp(stamp)
    if last is None:
        return None
    return (now - last).total_seconds()
