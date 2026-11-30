"""Slow wall-clock performance benchmarks (skipped in default pytest)."""

import math
import time

import pytest
from tests.helpers import (
    Feed,
    close_feed_server,
    create_ics_source,
    create_private_source,
    source_state,
    start_feed_server,
    trigger_sync,
)


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    rank = math.ceil(0.95 * len(ordered))
    return ordered[rank - 1]


@pytest.mark.slow
def test_list_pages_stay_under_300ms(hub_client) -> None:
    client = hub_client
    for number in range(20):
        create_private_source(client, name=f"Source {number}")
    samples: list[float] = []
    for path in ("/sources", "/calendars", "/sync"):
        for _repeat in range(10):
            started = time.perf_counter()
            response = client.get(path)
            samples.append(time.perf_counter() - started)
            assert response.status_code == 200
    assert len(samples) == 30
    assert _p95(samples) < 0.3


@pytest.mark.slow
def test_five_thousand_events_finish_within_ten_minutes(
    hub_client, fake_radicale
) -> None:
    feed = Feed()
    server, base = start_feed_server(feed)
    client, fake = hub_client, fake_radicale
    try:
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
        for number in range(5000):
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:e{number}",
                    "DTSTAMP:20261001T080000Z",
                    "DTSTART;TZID=Europe/Amsterdam:20261007T090015",
                    "DTEND;TZID=Europe/Amsterdam:20261007T100015",
                    f"SUMMARY:e{number}",
                    "END:VEVENT",
                ]
            )
        lines.append("END:VCALENDAR")
        feed.default = ("\r\n".join(lines) + "\r\n").encode()
        created = create_ics_source(client, f"{base}/feed.ics", name="Large")
        app_id = id(client.app)
        started = time.perf_counter()
        trigger_sync(client, created["id"])
        assert client.app.state.coordinator.wait_for(created["id"], timeout=600) == "ok"
        assert time.perf_counter() - started < 600
        assert id(client.app) == app_id
        assert len(fake.events) == 5000
        state = source_state(client.app.state.engine, created["id"])
        assert state["events_seen"] == 5000
        assert state["events_upserted"] == 5000
    finally:
        close_feed_server(server)
