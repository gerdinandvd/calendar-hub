"""Layer-3 thin HTMX contracts for private/ICS sources, manual sync, and i18n."""

from __future__ import annotations

import threading

from sqlalchemy.orm import Session
from tests.conftest import SECRET_KEY
from tests.helpers import HX, create_ics_source, create_private_source

from app.adapters.crypto import AesGcmCipher
from app.adapters.sqlite.models import SourceSecretRow, SyncStateRow
from app.domain.types import CalendarEvent, CalendarObject, FeedSnapshot, NotModified
from app.main import bind_feed_fetcher

SECRET_PASSWORD = "secret-password-value"
INTERNAL_USER = "internal-account-name"
FEED_AUTH_HEADER = "Bearer feed-marker-secret"


class _StubFeedFetcher:
    def __init__(self, hold: threading.Event | None = None) -> None:
        self.hold = hold
        self.started = threading.Event()
        self.calls = 0

    def fetch(
        self,
        url: str,
        *,
        allow_http: bool,
        authorization: str | None,
        cursor,
        source_timezone: str,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> FeedSnapshot | NotModified:
        self.calls += 1
        self.started.set()
        if self.hold is not None:
            self.hold.wait(5)
        event = CalendarEvent(
            uid="one",
            summary="One",
            description="",
            location="",
            status=None,
            start_value="20261007T090000",
            end_value="20261007T100000",
            all_day=False,
            timezone=source_timezone,
            dtstamp="20261001T080000Z",
        )
        return FeedSnapshot(
            objects=(CalendarObject(uid="one", version="v1", components=(event,)),),
            etag='"e1"',
            last_modified=None,
        )


def test_private_source_htmx_lifecycle_and_secret_hygiene(
    hub_client, fake_radicale
) -> None:
    client, fake = hub_client, fake_radicale

    home = client.get("/")
    assert home.status_code == 200
    assert SECRET_PASSWORD not in home.text
    assert INTERNAL_USER not in home.text

    # Mutation guard rejects missing HX-Request before touching the calendar store.
    blocked = client.post("/sources", data={"name": "Home"})
    assert blocked.status_code == 400
    assert fake.calls == []

    # Invalid form input renders error markers without creating anything.
    missing = client.post("/sources", data={"name": "  "}, headers=HX)
    assert missing.status_code == 200
    assert 'id="form-error"' in missing.text
    assert 'id="name-error"' in missing.text
    assert fake.calls == []

    # Create private source -> HX-Redirect -> detail page shows collection path.
    created = client.post("/sources", data={"name": "Home"}, headers=HX)
    assert created.status_code == 200
    redirect = created.headers["hx-redirect"]
    assert redirect.startswith("/sources/")
    source_id = redirect.rsplit("/", 1)[-1]

    detail = client.get(redirect)
    assert detail.status_code == 200
    assert f"/owner/{source_id}/" in detail.text

    # Edit validation error, then valid save.
    bad_edit = client.post(
        f"/sources/{source_id}",
        data={"name": "", "timezone": "Not/AZone"},
        headers=HX,
    )
    assert bad_edit.status_code == 200
    assert 'id="name-error"' in bad_edit.text
    assert 'id="timezone-error"' in bad_edit.text

    saved = client.post(
        f"/sources/{source_id}",
        data={"name": "Home", "timezone": "Europe/Amsterdam"},
        headers=HX,
    )
    assert saved.status_code == 200
    assert saved.headers["hx-retarget"] == "main"

    # Toggle enabled, check calendars view, confirm-delete removes collection.
    off = client.post(
        f"/sources/{source_id}/enabled", data={"enabled": "0"}, headers=HX
    )
    assert off.status_code == 200
    assert ">Off<" in off.text

    calendars = client.get("/calendars")
    assert calendars.status_code == 200
    assert "Home" in calendars.text
    assert "<form" not in calendars.text

    removed = client.post(
        f"/sources/{source_id}/delete",
        data={"confirm": "true"},
        headers=HX,
    )
    assert removed.status_code == 200
    assert "Home" not in removed.text
    assert ("delete", f"/owner/{source_id}/") in fake.calls
    assert client.get(f"/sources/{source_id}").status_code == 404


def test_ics_form_manual_sync_and_header_redaction(
    hub_client, fake_radicale, caplog
) -> None:
    client, fake = hub_client, fake_radicale

    form = client.get("/sources/new?kind=ics")
    assert form.status_code == 200
    assert 'for="ics_url"' in form.text
    assert 'for="poll_seconds"' in form.text

    bad_url = client.post(
        "/sources?kind=ics",
        data={
            "name": "Feed",
            "ics_url": "http://example.com/feed.ics",
            "poll_seconds": "900",
        },
        headers=HX,
    )
    assert bad_url.status_code == 200
    assert 'id="form-error"' in bad_url.text
    assert fake.calls == []

    bad_poll = client.post(
        "/sources?kind=ics",
        data={
            "name": "Feed",
            "ics_url": "https://example.com/feed.ics",
            "poll_seconds": "soon",
        },
        headers=HX,
    )
    assert bad_poll.status_code == 200
    assert 'id="form-error"' in bad_poll.text
    assert fake.calls == []

    # Creating ICS with Authorization header encrypts at rest and omits from HTML/logs.
    with caplog.at_level("INFO", logger="app"):
        created = client.post(
            "/sources?kind=ics",
            data={
                "name": "Feed",
                "ics_url": "https://example.com/feed.ics",
                "poll_seconds": "900",
                "ics_authorization_header": FEED_AUTH_HEADER,
            },
            headers=HX,
        )
    assert created.status_code == 200
    ics_id = created.headers["hx-redirect"].rsplit("/", 1)[-1]
    assert FEED_AUTH_HEADER not in client.get(f"/sources/{ics_id}").text
    assert FEED_AUTH_HEADER not in client.get("/sources").text
    assert FEED_AUTH_HEADER not in caplog.text
    with Session(client.app.state.engine) as session:
        secret_row = session.get(SourceSecretRow, ics_id)
        assert secret_row is not None and secret_row.ics_authorization_header
        assert FEED_AUTH_HEADER not in secret_row.ics_authorization_header
        assert (
            AesGcmCipher(SECRET_KEY).decrypt(secret_row.ics_authorization_header)
            == FEED_AUTH_HEADER
        )

    # Manual sync HTMX contract: guard 400, disabled rejected, busy rejected, private rejected.
    private = create_private_source(client, name="Home")
    hold = threading.Event()
    stub = _StubFeedFetcher(hold=hold)
    bind_feed_fetcher(client.app, stub)
    try:
        assert client.post(f"/sources/{ics_id}/sync?view=sources").status_code == 400

        client.app.state.source_service.set_enabled(ics_id, enabled=False)
        disabled = client.post(f"/sources/{ics_id}/sync?view=sources", headers=HX)
        assert disabled.status_code == 200
        assert "Sync is turned off" in disabled.text
        assert stub.calls == 0

        client.app.state.source_service.set_enabled(ics_id, enabled=True)
        started = client.post(f"/sources/{ics_id}/sync?view=sync", headers=HX)
        assert started.status_code == 200
        assert stub.started.wait(2)

        busy = client.post(f"/sources/{ics_id}/sync?view=sync", headers=HX)
        assert busy.status_code == 200
        assert "already running" in busy.text
        assert stub.calls == 1

        unsupported = client.post(
            f"/sources/{private['id']}/sync?view=sources", headers=HX
        )
        assert unsupported.status_code == 200
        assert 'id="form-error"' in unsupported.text
    finally:
        hold.set()
        client.app.state.coordinator.wait_for(ics_id)


def test_language_switch_persists_cookie_and_translates_error_codes(hub_client) -> None:
    client = hub_client
    created = create_private_source(client, "Home")
    page = client.get("/sources?lang=nl")
    assert page.status_code == 200
    assert page.cookies.get("hub_lang") == "nl"
    assert 'lang="nl"' in page.text

    fragment = client.post(
        f"/sources/{created['id']}/enabled",
        data={"enabled": "0"},
        headers=HX,
    )
    assert fragment.status_code == 200
    assert "Aanzetten" in fragment.text

    coded = create_ics_source(client, "https://example.com/coded.ics", name="Coded")
    legacy = create_ics_source(client, "https://example.com/legacy.ics", name="Legacy")
    unknown = create_ics_source(
        client, "https://example.com/unknown.ics", name="Unknown"
    )
    with Session(client.app.state.engine) as session, session.begin():
        session.get(
            SyncStateRow, coded["id"]
        ).last_error_message = "sentence.event_saved"
        session.get(
            SyncStateRow, legacy["id"]
        ).last_error_message = "The event could not be saved."
        session.get(
            SyncStateRow, unknown["id"]
        ).last_error_message = "A custom operator note."

    sync_page = client.get("/sync?lang=nl")
    assert sync_page.status_code == 200
    assert sync_page.text.count("De afspraak kon niet worden opgeslagen.") >= 2
    assert "A custom operator note." in sync_page.text
    assert "sentence.event_saved" not in sync_page.text
    assert "Traceback" not in sync_page.text
