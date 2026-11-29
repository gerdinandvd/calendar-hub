"""Health checks, backup heartbeat rules, and thin /health HTTP contract."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.adapters.sqlite import make_sqlite_engine
from app.adapters.sqlite.models import Base
from app.health import (
    KOPIA_ERROR,
    LITESTREAM_ERROR,
    RADICALE_ERROR,
    report,
    write_heartbeat,
)
from app.main import create_app


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_backup_scripts_keep_the_hub_key_out_and_bound_l0_retention() -> None:
    root = Path(__file__).resolve().parents[1] / "deploy"
    text = "\n".join(
        (root / name).read_text(encoding="utf-8")
        for name in (
            "litestream-entrypoint.sh",
            "kopia-entrypoint.sh",
            "litestream.yml",
            "kopia.yml",
        )
    )
    assert "HUB_SECRET_KEY" not in text
    assert "public-read" not in text
    assert "kopia server start" not in text.lower()
    assert "restore-if-db-not-exists" not in text
    script = (root / "litestream-entrypoint.sh").read_text(encoding="utf-8")
    assert "l0-retention: 1h" in script
    assert "l0-retention-check-interval: 1h" in script
    assert "sync-interval: 1s" in script


def test_heartbeat_copies_valid_timestamp_only(tmp_path: Path, monkeypatch) -> None:
    status = tmp_path / "litestream-sync"
    beat = tmp_path / "litestream-heartbeat"
    status.write_text("2026-10-10T11:00:00Z\n", encoding="utf-8")
    monkeypatch.setenv("HUB_LITESTREAM_STATUS_PATH", str(status))
    monkeypatch.setenv("HUB_LITESTREAM_HEARTBEAT_PATH", str(beat))

    write_heartbeat()
    assert beat.read_text(encoding="utf-8") == "2026-10-10T11:00:00Z\n"

    status.write_text("not a time\n", encoding="utf-8")
    write_heartbeat()
    assert beat.read_text(encoding="utf-8") == "2026-10-10T11:00:00Z\n"

    monkeypatch.delenv("HUB_LITESTREAM_STATUS_PATH")
    beat.unlink()
    write_heartbeat()
    assert not beat.exists()


def test_health_report_ages_are_strict(
    db_engine, fake_radicale, tmp_path: Path, monkeypatch
) -> None:
    beat = tmp_path / "litestream-heartbeat"
    kopia = tmp_path / "kopia-backup"
    monkeypatch.setenv("HUB_SQLITE_PATH", str(tmp_path / "hub.sqlite"))
    monkeypatch.delenv("HUB_LITESTREAM_STATUS_PATH", raising=False)
    monkeypatch.setenv("HUB_LITESTREAM_HEARTBEAT_PATH", str(beat))
    monkeypatch.setenv("HUB_KOPIA_STATUS_PATH", str(kopia))
    moment = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)

    beat.write_text("2026-10-10T11:55:00Z\n", encoding="utf-8")
    kopia.write_text("2026-10-10T04:00:00Z\n", encoding="utf-8")
    fresh = report(db_engine, fake_radicale, now=moment)
    assert fresh["sqlite"] == "ok"
    assert fresh["radicale"] == "ok"
    assert fresh["litestream"] == "ok"
    assert fresh["kopia"] == "ok"

    beat.write_text("2026-10-10T11:54:59Z\n", encoding="utf-8")
    kopia.write_text("2026-10-10T03:59:59Z\n", encoding="utf-8")
    stale = report(db_engine, fake_radicale, now=moment)
    assert stale["litestream"] == "error"
    assert stale["litestream_error"] == LITESTREAM_ERROR
    assert stale["kopia"] == "error"
    assert stale["kopia_error"] == KOPIA_ERROR


def test_health_api_and_panel_fresh_and_stale_smoke(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "hub.sqlite"
    beat = tmp_path / "litestream-heartbeat"
    kopia = tmp_path / "kopia-backup"
    monkeypatch.setenv("HUB_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("HUB_RADICALE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("HUB_LITESTREAM_STATUS_PATH", raising=False)
    monkeypatch.setenv("HUB_LITESTREAM_HEARTBEAT_PATH", str(beat))
    monkeypatch.setenv("HUB_KOPIA_STATUS_PATH", str(kopia))
    now = datetime.now(UTC)
    old_beat = _stamp(now - timedelta(minutes=5, seconds=5))
    old_kopia = _stamp(now - timedelta(hours=8, seconds=5))
    beat.write_text(old_beat + "\n", encoding="utf-8")
    kopia.write_text(old_kopia + "\n", encoding="utf-8")

    with TestClient(create_app()) as client:
        api = client.get("/api/health")
        assert api.status_code == 200
        body = api.json()
        assert body["sqlite"] == "ok"
        assert body["radicale"] == "error"
        assert body["litestream"] == "error"
        assert body["kopia"] == "error"
        assert body["disk_free_bytes"] > 0

        page = client.get("/health")
        panel = client.get("/health/panel")
        assert page.status_code == 200
        assert panel.status_code == 200
        assert RADICALE_ERROR in page.text
        assert LITESTREAM_ERROR in panel.text
        assert KOPIA_ERROR in panel.text
        assert old_kopia in page.text
        assert "Traceback" not in page.text

        fresh_kopia = _stamp(now - timedelta(minutes=1))
        fresh_beat = _stamp(now - timedelta(seconds=30))
        kopia.write_text(fresh_kopia + "\n", encoding="utf-8")
        beat.write_text(fresh_beat + "\n", encoding="utf-8")
        current = client.get("/health/panel")
        assert current.status_code == 200
        assert fresh_kopia in current.text
        assert fresh_beat in current.text
        assert KOPIA_ERROR not in current.text
        assert LITESTREAM_ERROR not in current.text

    # Startup creates WAL database with the target 5-table schema.
    engine = make_sqlite_engine(db_path)
    try:
        with engine.connect() as connection:
            mode = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
            tables = connection.exec_driver_sql(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).all()
        assert str(mode).lower() == "wal"
        expected = {
            "sources",
            "source_secrets",
            "event_mappings",
            "sync_states",
            "agent_tokens",
        }
        assert {row[0] for row in tables} == expected
        assert set(Base.metadata.tables) == expected
    finally:
        engine.dispose()
