"""In-memory fakes shared by the test suite."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

from app.domain.errors import CalendarParseError, CalendarStoreError
from app.domain.expand import expand_object
from app.domain.ical import parse_vcalendar


class FakeRadicale:
    """In-memory CalDAV stand-in used by HTTP and sync tests."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.events: dict[str, bytes] = {}
        self.fail_create = False
        self.fail_put = False
        self.fail_after: int | None = None
        self.block_put: threading.Event | None = None
        self.put_started = threading.Event()
        self._lock = threading.Lock()

    def create_collection(self, path: str, display_name: str, color: str) -> None:
        self.calls.append(("create", path, display_name, color))
        if self.fail_create:
            raise CalendarStoreError("The calendar could not be saved.")

    def update_properties(self, path: str, display_name: str, color: str) -> None:
        self.calls.append(("proppatch", path, display_name, color))

    def delete_collection(self, path: str) -> None:
        self.calls.append(("delete", path))
        self.events = {
            key: value for key, value in self.events.items() if not key.startswith(path)
        }

    def put_event(self, path: str, body: bytes, *, fresh: bool = False) -> None:
        with self._lock:
            self.calls.append(("put", path, body))
            if self.block_put is not None:
                self.put_started.set()
                self.block_put.wait(5)
            puts = [call for call in self.calls if call[0] == "put"]
            if self.fail_put or (
                self.fail_after is not None and len(puts) > self.fail_after
            ):
                raise CalendarStoreError("The calendar could not be saved.")
            self.events[path] = body

    def delete_event(self, path: str) -> None:
        self.calls.append(("delete-event", path))
        self.events.pop(path, None)

    def get_event(self, path: str) -> bytes | None:
        self.calls.append(("get", path))
        return self.events.get(path)

    def count_events(self, path: str) -> int:
        return len(self.list_event_hrefs(path))

    def list_event_hrefs(self, path: str) -> list[str]:
        prefix = path if path.endswith("/") else f"{path}/"
        return sorted(
            key
            for key in self.events
            if key.startswith(prefix) and key.lower().endswith(".ics")
        )

    def query_events(
        self,
        path: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[tuple[str, bytes]]:
        self.calls.append(("query", path, start, end))
        rows = [(href, self.events[href]) for href in self.list_event_hrefs(path)]
        if start is None and end is None:
            return rows
        win_start = start or datetime.min.replace(tzinfo=UTC)
        win_end = end or datetime.max.replace(tzinfo=UTC)
        if win_start.tzinfo is None:
            win_start = win_start.replace(tzinfo=UTC)
        if win_end.tzinfo is None:
            win_end = win_end.replace(tzinfo=UTC)
        return [
            (href, body)
            for href, body in rows
            if _overlaps_query_window(body, win_start, win_end)
        ]

    def reachable(self) -> bool:
        return True

    def close(self) -> None:
        self.calls.append(("close",))


def _overlaps_query_window(
    body: bytes, window_start: datetime, window_end: datetime
) -> bool:
    """Return True when any expanded occurrence overlaps the REPORT window."""
    try:
        objects = parse_vcalendar(body.decode("utf-8"), "UTC")
    except (UnicodeDecodeError, CalendarParseError):
        return False
    for obj in objects:
        try:
            if expand_object(obj, window_start, window_end):
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False
