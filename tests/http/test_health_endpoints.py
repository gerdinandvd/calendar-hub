"""Layer-3 thin /health HTTP contract."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.i18n import EN
from app.main import create_app


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        assert EN["sentence.radicale"] in page.text
        assert EN["sentence.litestream"] in panel.text
        assert EN["sentence.backup"] in panel.text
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
        assert EN["sentence.backup"] not in current.text
        assert EN["sentence.litestream"] not in current.text
