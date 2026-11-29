"""Private sources, collections, and the admin pages, without Docker."""

import re

from sqlalchemy.orm import Session
from tests.helpers import HX, create_ics_source, create_private_source

from app.adapters.sqlite.models import SyncStateRow

SECRET_PASSWORD = "secret-password-value"
INTERNAL_USER = "internal-account-name"


def test_admin_pages_and_field_errors(hub_client, fake_radicale) -> None:
    client, fake = hub_client, fake_radicale
    home = client.get("/")
    assert home.status_code == 200
    assert "This hub keeps sources and sync in one place." in home.text
    assert "There is no source yet." in home.text
    assert "Add a source" in home.text
    assert "Sources" in home.text
    assert "Calendars" in home.text
    assert home.text.count('href="/sources"') == 1
    assert home.text.count('href="/calendars"') == 1
    assert home.text.count('href="/sync"') == 1
    assert home.text.count('href="/health"') == 1
    assert 'href="/" aria-current="page"' in home.text
    assert "Use the password of the hub user." in home.text
    assert "On Android, add this account in DAVx⁵." in home.text
    assert "On iOS, add a CalDAV account in the calendar app." in home.text
    assert (
        "In Thunderbird, add a calendar on the network and choose CalDAV." in home.text
    )
    assert SECRET_PASSWORD not in home.text
    assert INTERNAL_USER not in home.text
    assert "Sync now" not in home.text
    assert (
        "hx-on:htmx:after-settle=\"var node = document.getElementById('form-error')"
        " || document.getElementById('form-notice'); if (node) node.focus();\""
        in home.text
    )
    assert 'href="/?lang=en"' in home.text
    assert 'href="/?lang=nl"' in home.text
    assert 'href="http' not in home.text

    blocked = client.post("/sources", data={"name": "Home"})
    assert blocked.status_code == 400
    assert fake.calls == []

    form = client.get("/sources/new")
    assert 'href="/sources/new?lang=en"' in form.text
    ics_form = client.get("/sources/new?kind=ics")
    assert 'href="/sources/new?kind=ics&amp;lang=nl"' in ics_form.text
    assert 'for="name"' in form.text
    assert ">Name<" in form.text
    assert ">In this hub<" in form.text
    assert "Time zone" not in form.text
    _assert_labels(form.text)

    missing = client.post("/sources", data={"name": "  "}, headers=HX)
    assert missing.status_code == 200
    assert 'id="form-error"' in missing.text
    assert 'id="name-error"' in missing.text
    assert missing.text.count("Enter a name.") >= 2
    again = client.post("/sources", data={"name": ""}, headers=HX)
    assert "Enter a name." in again.text
    assert fake.calls == []

    created = client.post("/sources", data={"name": "Home"}, headers=HX)
    assert created.status_code == 200
    assert created.headers["hx-redirect"].startswith("/sources/")
    workplace = client.get(created.headers["hx-redirect"])
    assert "Add this URL in your calendar app." in workplace.text
    assert "no sync" in workplace.text
    assert "This calendar lives in the hub. Nothing is fetched." in workplace.text
    page = client.get("/sources")
    assert "Home" in page.text
    assert 'href="/sources" aria-current="page"' in page.text
    assert "In this hub" in page.text
    assert "no sync" in page.text
    assert "Turn off" in page.text
    assert "Edit" in page.text
    assert "This removes the calendar from this hub, including its events." in page.text
    assert "Enter a name." not in page.text
    assert "Sync now" not in page.text
    assert page.text.count('name="confirm" value="true"') == 1
    assert 'name="confirm"' not in page.text.split("<dialog")[0]
    _assert_labels(page.text)

    source_id = created.headers["hx-redirect"].rsplit("/", 1)[-1]
    bad = client.post(
        f"/sources/{source_id}",
        data={"name": "", "timezone": "Not/AZone"},
        headers=HX,
    )
    assert "Enter a name." in bad.text
    assert "Enter a valid time zone." in bad.text
    assert 'id="name-error"' in bad.text
    assert 'id="timezone-error"' in bad.text
    fixed_name = client.post(
        f"/sources/{source_id}",
        data={"name": "Home", "timezone": "Not/AZone"},
        headers=HX,
    )
    assert "Enter a name." not in fixed_name.text
    assert "Enter a valid time zone." in fixed_name.text
    saved = client.post(
        f"/sources/{source_id}",
        data={"name": "Home", "timezone": "Europe/Amsterdam"},
        headers=HX,
    )
    assert saved.headers["hx-retarget"] == "main"
    assert "Saved." in saved.text

    off = client.post(
        f"/sources/{source_id}/enabled",
        data={"enabled": "0"},
        headers=HX,
    )
    assert "Turn on" in off.text
    assert ">Off<" in off.text
    assert f"/owner/{source_id}/" in workplace.text

    calendars = client.get("/calendars")
    assert "blue" in calendars.text
    assert "#1a73e8" in calendars.text
    assert "In this hub" in calendars.text
    assert "Home" in calendars.text
    assert "<form" not in calendars.text

    home_after = client.get("/")
    assert "localhost:8443" in home_after.text
    assert ">owner<" in home_after.text
    assert "blue" in home_after.text
    assert SECRET_PASSWORD not in home_after.text
    assert INTERNAL_USER not in home_after.text

    removed = client.post(
        f"/sources/{source_id}/delete",
        data={"confirm": "true"},
        headers=HX,
    )
    assert removed.status_code == 200
    assert "Home" not in removed.text
    assert ("delete", f"/owner/{source_id}/") in fake.calls
    assert client.get(f"/sources/{source_id}").status_code == 404


def test_dutch_ui_switches_language_and_persists_cookie(hub_client) -> None:
    client = hub_client
    created = create_private_source(client, "Home")
    page = client.get("/sources?lang=nl")
    assert page.status_code == 200
    assert page.cookies.get("hub_lang") == "nl"
    assert 'lang="nl"' in page.text
    assert "In deze hub" in page.text
    assert "geen synchronisatie" in page.text
    assert "Bronnen" in page.text
    fragment = client.post(
        f"/sources/{created['id']}/enabled",
        data={"enabled": "0"},
        headers=HX,
    )
    assert fragment.status_code == 200
    assert "lang" not in fragment.request.url.query.decode()
    assert "In deze hub" in fragment.text
    assert "geen synchronisatie" in fragment.text
    assert "Aanzetten" in fragment.text


def test_errors_use_codes_and_keep_stored_sentences(hub_client) -> None:
    client = hub_client
    missing = client.post("/sources?lang=nl", data={"name": "  "}, headers=HX)
    assert missing.status_code == 200
    assert missing.text.count("Vul een naam in.") >= 2
    assert "sentence.enter_name" not in missing.text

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
    page = client.get("/sync?lang=nl")
    assert page.status_code == 200
    assert page.text.count("De afspraak kon niet worden opgeslagen.") >= 2
    assert "A custom operator note." in page.text
    assert "sentence.event_saved" not in page.text


def _assert_labels(html: str) -> None:
    for field_id in re.findall(r'<input[^>]*\sid="([^"]+)"', html):
        assert f'for="{field_id}"' in html
