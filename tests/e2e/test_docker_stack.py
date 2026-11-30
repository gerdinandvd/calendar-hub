"""Cold start, access boundary, CalDAV ACLs, and Docker E2E checks."""

import base64
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_SERVICES = {"hub", "radicale", "caddy", "litestream", "backup"}
HTTPS_PORT = 8443
_PERF_EVENT_COUNT_DEFAULT = 200
_PERF_TIMEOUT_SECONDS_DEFAULT = 60.0


def _perf_event_count() -> int:
    raw = os.environ.get("PERF_EVENT_COUNT", "").strip()
    if not raw:
        return _PERF_EVENT_COUNT_DEFAULT
    try:
        count = int(raw)
    except ValueError:
        pytest.fail(f"PERF_EVENT_COUNT must be an integer, got {raw!r}")
    if count < 1:
        pytest.fail(f"PERF_EVENT_COUNT must be at least 1, got {count}")
    return count


def _perf_timeout_seconds() -> float:
    raw = os.environ.get("PERF_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return _PERF_TIMEOUT_SECONDS_DEFAULT
    try:
        timeout = float(raw)
    except ValueError:
        pytest.fail(f"PERF_TIMEOUT_SECONDS must be a number, got {raw!r}")
    if timeout <= 0:
        pytest.fail(f"PERF_TIMEOUT_SECONDS must be greater than 0, got {timeout}")
    return timeout


def _compose(
    root: Path, *args: str, override: Path | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", "-f", "compose.yaml"]
    if override is not None:
        cmd.extend(["-f", str(override)])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _env_map(service: dict) -> dict[str, str]:
    raw = service.get("environment") or {}
    if isinstance(raw, dict):
        return {
            str(key): "" if value is None else str(value) for key, value in raw.items()
        }
    found: dict[str, str] = {}
    for item in raw:
        key, value = str(item).split("=", 1)
        found[key] = value
    return found


def _parse_ps(stdout: str) -> list[dict]:
    text = stdout.strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else [parsed]
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _basic(user: str, password: str) -> str:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def _https(
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, bytes, bool]:
    context = ssl._create_unverified_context()
    connection = http.client.HTTPSConnection(
        "localhost",
        HTTPS_PORT,
        context=context,
        timeout=15,
    )
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        payload = response.read()
        secure = isinstance(connection.sock, ssl.SSLSocket)
        return response.status, payload, secure
    finally:
        connection.close()


def _exchange(
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    context = ssl._create_unverified_context()
    connection = http.client.HTTPSConnection(
        "localhost",
        HTTPS_PORT,
        context=context,
        timeout=15,
    )
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        payload = response.read()
        found = {name.lower(): value for name, value in response.getheaders()}
        return response.status, found, payload
    finally:
        connection.close()


def _hx_post(
    path: str, owner: str, fields: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    body = urlencode(fields or {}).encode("utf-8")
    return _exchange(
        "POST",
        path,
        {
            "Authorization": owner,
            "HX-Request": "true",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        body,
    )


def _create_private(owner: str, name: str) -> str:
    status, headers, raw = _hx_post("/sources", owner, {"name": name})
    assert status == 200, raw[:300]
    redirect = headers.get("hx-redirect", "")
    assert redirect.startswith("/sources/"), (headers, raw[:300])
    return redirect.rsplit("/", 1)[-1]


def _create_ics(owner: str, name: str, url: str, *, poll_seconds: int = 86400) -> str:
    status, headers, raw = _hx_post(
        "/sources?kind=ics",
        owner,
        {
            "name": name,
            "ics_url": url,
            "ics_allow_http": "1",
            "poll_seconds": str(poll_seconds),
        },
    )
    assert status == 200, raw[:300]
    redirect = headers.get("hx-redirect", "")
    assert redirect.startswith("/sources/"), (headers, raw[:300])
    return redirect.rsplit("/", 1)[-1]


def _delete_source(owner: str, source_id: str) -> None:
    status, _headers, raw = _hx_post(
        f"/sources/{source_id}/delete", owner, {"confirm": "true"}
    )
    assert status == 200, raw[:300]


def _published_ports(item: dict) -> list[int]:
    publishers = item.get("Publishers") or item.get("publishers") or []
    ports: list[int] = []
    for publisher in publishers:
        port = publisher.get("PublishedPort", publisher.get("publishedPort", 0)) or 0
        if port:
            ports.append(int(port))
    return ports


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    env_path = ROOT / ".env"
    created_env = False
    if not env_path.exists():
        env_path.write_text(
            (ROOT / ".env.example").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        created_env = True
    # Only the E2E stack allows fetching the local test feed on host.docker.internal.
    override = tmp_path_factory.mktemp("e2e-compose") / "e2e-override.yaml"
    override.write_text(
        "services:\n"
        "  hub:\n"
        "    extra_hosts:\n"
        '      - "host.docker.internal:host-gateway"\n'
        "    environment:\n"
        "      HUB_ICS_ALLOW_HOSTS: host.docker.internal\n",
        encoding="utf-8",
    )
    up = _compose(ROOT, "up", "-d", "--build", "--wait", override=override)
    try:
        if up.returncode != 0:
            logs = _compose(ROOT, "logs", "--no-color", override=override)
            raise AssertionError(
                up.stdout + "\n" + up.stderr + "\n" + logs.stdout + "\n" + logs.stderr
            )
        yield _load_env(env_path)
    finally:
        _compose(ROOT, "down", "--volumes", "--remove-orphans", override=override)
        if created_env:
            env_path.unlink(missing_ok=True)


@pytest.mark.integration
def test_stack_cold_start(stack: dict[str, str]) -> None:
    ps = _compose(ROOT, "ps", "--format", "json")
    assert ps.returncode == 0, ps.stderr
    services = {item["Service"]: item for item in _parse_ps(ps.stdout)}

    assert set(services) == EXPECTED_SERVICES
    for name, item in services.items():
        state = item.get("State") or item.get("state")
        health = item.get("Health") or item.get("health")
        assert state == "running", name
        assert health == "healthy", name
        ports = _published_ports(item)
        if name == "caddy":
            assert set(ports) == {HTTPS_PORT}, item
        else:
            assert ports == [], item

    config = _compose(ROOT, "config", "--format", "json")
    assert config.returncode == 0, config.stderr
    parsed_config = json.loads(config.stdout)
    hub_volumes = parsed_config["services"]["hub"].get("volumes") or []
    assert all("radicale" not in json.dumps(volume) for volume in hub_volumes)

    # Verify per-service secret scoping in production compose.yaml.
    service_envs = {
        name: _env_map(svc) for name, svc in parsed_config["services"].items()
    }
    assert "HUB_SECRET_KEY" in service_envs["hub"]
    for other in ("radicale", "caddy", "litestream", "backup"):
        assert "HUB_SECRET_KEY" not in service_envs[other], other
    assert "HUB_PASSWORD" not in service_envs["hub"]
    assert "HUB_INTERNAL_PASSWORD" not in service_envs["caddy"]
    assert "KOPIA_PASSWORD" not in service_envs["hub"]
    assert "HUB_ICS_ALLOW_HOSTS" not in service_envs["hub"]

    probe = socket.socket()
    probe.settimeout(2)
    try:
        assert probe.connect_ex(("127.0.0.1", 5232)) != 0
    finally:
        probe.close()

    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])
    status, headers, raw = _exchange("GET", "/api/health", {"Authorization": owner})
    assert status == 200, raw[:300]
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") == "same-origin"
    csp = headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "server" not in headers
    body = json.loads(raw)
    assert body["sqlite"] == "ok"
    assert body["radicale"] == "ok"
    assert body["radicale_error"] == ""


@pytest.mark.integration
def test_public_access_requires_owner_and_blocks_internal_account(
    stack: dict[str, str],
) -> None:
    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])

    status, body, secure = _https("GET", "/")
    assert secure
    assert status == 401
    assert b"Traceback" not in body

    status, _, _ = _https("GET", "/sources")
    assert status == 401

    status, _, _ = _https("PROPFIND", "/radicale/", {"Depth": "0"})
    assert status == 401

    status, propfind_body, _ = _https(
        "PROPFIND",
        "/radicale/",
        {"Depth": "0", "Authorization": owner},
    )
    assert status == 207, propfind_body[:300]

    internal_token = base64.b64encode(
        f"{stack['HUB_INTERNAL_USER']}:{stack['HUB_INTERNAL_PASSWORD']}".encode()
    ).decode("ascii")
    for variant in (
        f"Basic {internal_token}",
        f"basic {internal_token}",
        f"BASIC {internal_token}",
        f"Basic  {internal_token}",
        f"Basic\t{internal_token}",
    ):
        status, _, _ = _https(
            "PROPFIND",
            "/radicale/",
            {"Depth": "0", "Authorization": variant},
        )
        assert status == 401, variant

    # Cross-site browser mutations are rejected by hub's MutationGuard even with owner auth.
    status, _, _ = _exchange(
        "POST",
        "/sources",
        {
            "Authorization": owner,
            "HX-Request": "true",
            "Sec-Fetch-Site": "cross-site",
            "Origin": "https://evil.example",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        b"name=Blocked",
    )
    assert status == 403

    marker = "phase1-not-written"
    status, _, _ = _https(
        "PUT",
        f"/radicale/{quote(stack['HUB_USER'])}/{marker}.ics",
        {"Content-Type": "text/calendar"},
        b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
    )
    assert status == 401
    status, read_back, _ = _https(
        "GET",
        f"/radicale/{quote(stack['HUB_USER'])}/{marker}.ics",
        {"Authorization": owner},
    )
    assert status != 200
    assert marker.encode() not in read_back

    # /mcp bypasses Caddy Basic Auth and hits hub's Bearer PAT middleware.
    status, mcp_body, _ = _https(
        "POST", "/mcp/", {"Content-Type": "application/json"}, b"{}"
    )
    assert status == 401
    assert json.loads(mcp_body)["error"] == "unauthorized"

    users = _compose(ROOT, "exec", "-T", "radicale", "cat", "/data/users")
    assert users.returncode == 0, users.stderr
    assert stack["HUB_PASSWORD"] not in users.stdout
    assert stack["HUB_INTERNAL_PASSWORD"] not in users.stdout
    assert users.stdout.count("$2") == 2

    internal_direct = _compose(
        ROOT,
        "exec",
        "-T",
        "radicale",
        "curl",
        "-s",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "-u",
        f"{stack['HUB_INTERNAL_USER']}:{stack['HUB_INTERNAL_PASSWORD']}",
        "-X",
        "PROPFIND",
        "-H",
        "Depth: 0",
        "http://127.0.0.1:5232/",
    )
    assert internal_direct.returncode == 0, internal_direct.stderr
    assert internal_direct.stdout.strip() == "207"


def _propfind(path: str, auth: str) -> tuple[int, bytes]:
    body = (
        b"<?xml version='1.0' encoding='utf-8'?>"
        b"<D:propfind xmlns:D='DAV:' xmlns:A='http://apple.com/ns/ical/'>"
        b"<D:prop><D:displayname/><A:calendar-color/></D:prop>"
        b"</D:propfind>"
    )
    status, payload, _ = _https(
        "PROPFIND",
        path,
        {
            "Authorization": auth,
            "Depth": "0",
            "Content-Type": "application/xml",
        },
        body,
    )
    return status, payload


@pytest.mark.integration
def test_private_collection_roundtrip(stack: dict[str, str]) -> None:
    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])
    user = quote(stack["HUB_USER"])
    source_id = _create_private(owner, "Home")
    collection = f"/radicale/{user}/{source_id}/"

    status, page, _ = _https("GET", f"/sources/{source_id}", {"Authorization": owner})
    assert status == 200
    assert collection.encode() in page
    assert stack["HUB_INTERNAL_USER"].encode() not in page
    assert stack["HUB_PASSWORD"].encode() not in page

    status, props = _propfind(collection, owner)
    assert status == 207, props[:300]
    assert b"Home" in props
    assert b"#1a73e8" in props

    event = collection + "event-1.ics"
    calendar = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//calendar-hub//EN\r\n"
        b"BEGIN:VEVENT\r\nUID:event-1\r\nDTSTAMP:20261008T060000Z\r\n"
        b"DTSTART:20261008T090000Z\r\nDTEND:20261008T100000Z\r\n"
        b"SUMMARY:First title\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    status, _, _ = _https(
        "PUT",
        event,
        {"Authorization": owner, "Content-Type": "text/calendar"},
        calendar,
    )
    assert status in {201, 204}, status
    status, stored, _ = _https("GET", event, {"Authorization": owner})
    assert status == 200
    assert b"SUMMARY:First title" in stored

    status, _, _ = _https(
        "PUT",
        event,
        {"Authorization": owner, "Content-Type": "text/calendar"},
        b"this is not a calendar\r\n",
    )
    assert status >= 400
    status, stored, _ = _https("GET", event, {"Authorization": owner})
    assert status == 200
    assert b"SUMMARY:First title" in stored
    assert b"UID:event-1" in stored

    updated = calendar.replace(b"First title", b"Second title")
    status, _, _ = _https(
        "PUT",
        event,
        {"Authorization": owner, "Content-Type": "text/calendar"},
        updated,
    )
    assert status in {200, 201, 204}, status

    status, _headers, renamed = _hx_post(
        f"/sources/{source_id}",
        owner,
        {"name": "Home renamed", "timezone": "Europe/Amsterdam"},
    )
    assert status == 200, renamed[:300]
    status, props = _propfind(collection, owner)
    assert status == 207, props[:300]
    assert b"Home renamed" in props
    assert b"#1a73e8" in props
    status, stored, _ = _https("GET", event, {"Authorization": owner})
    assert b"SUMMARY:Second title" in stored
    assert b"UID:event-1" in stored

    _create_private(owner, "Other")
    status, stored, _ = _https("GET", event, {"Authorization": owner})
    assert b"SUMMARY:Second title" in stored

    status, _headers, disabled = _hx_post(
        f"/sources/{source_id}/enabled", owner, {"enabled": "0"}
    )
    assert status == 200, disabled[:300]
    status, props = _propfind(collection, owner)
    assert status == 207, props[:300]

    status, _, _ = _https("DELETE", event, {"Authorization": owner})
    assert status in {200, 204}
    status, gone, _ = _https("GET", event, {"Authorization": owner})
    assert status != 200
    assert b"Second title" not in gone

    status, _headers, refused = _hx_post(f"/sources/{source_id}/delete", owner, {})
    assert status == 200
    assert b"Deletion requires confirmation." in refused
    status, still, _ = _https("GET", f"/sources/{source_id}", {"Authorization": owner})
    assert status == 200
    assert b"Home renamed" in still

    _delete_source(owner, source_id)
    status, _, _ = _https("GET", f"/sources/{source_id}", {"Authorization": owner})
    assert status == 404
    status, props = _propfind(collection, owner)
    assert status != 207


@pytest.mark.integration
def test_caldav_discovery_and_ics_readonly_acl(stack: dict[str, str]) -> None:
    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])
    user = stack["HUB_USER"]
    _make_room(owner, 2)
    server, feed_url = _feed_server(_calendar(1))
    private_id = ""
    ics_id = ""
    try:
        private_id = _create_private(owner, "ACL private")
        private_collection = f"/radicale/{quote(user)}/{private_id}/"

        ics_id = _create_ics(owner, "ACL feed", feed_url)
        ics_collection = f"/radicale/{quote(user)}/ics-{ics_id}/"

        list_body = (
            b"<?xml version='1.0' encoding='utf-8'?>"
            b"<D:propfind xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav' "
            b"xmlns:A='http://apple.com/ns/ical/'>"
            b"<D:prop><D:displayname/><D:resourcetype/><A:calendar-color/></D:prop>"
            b"</D:propfind>"
        )
        status, listing, _ = _https(
            "PROPFIND",
            f"/radicale/{quote(user)}/",
            {
                "Authorization": owner,
                "Depth": "1",
                "Content-Type": "application/xml",
            },
            list_body,
        )
        assert status == 207, listing[:400]
        assert private_id.encode() in listing
        assert f"ics-{ics_id}".encode() in listing

        probe = _event_bytes("acl-probe", "ACL probe")
        status, _, _ = _https(
            "PUT",
            f"{ics_collection}probe.ics",
            {"Authorization": owner, "Content-Type": "text/calendar"},
            probe,
        )
        assert status == 403, status

        status, _, _ = _https(
            "PUT",
            f"{private_collection}probe.ics",
            {"Authorization": owner, "Content-Type": "text/calendar"},
            probe,
        )
        assert status in {200, 201, 204}, status

        # Owner Rrw: event PUT works, but capital-W collection DELETE/MKCALENDAR do not.
        status, _, _ = _https("DELETE", private_collection, {"Authorization": owner})
        assert status in {401, 403}, status
        mk_body = (
            b"<?xml version='1.0' encoding='utf-8'?>"
            b"<C:mkcalendar xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
            b"<D:set><D:prop><D:displayname>orphan</D:displayname></D:prop></D:set>"
            b"</C:mkcalendar>"
        )
        status, _, _ = _https(
            "MKCALENDAR",
            f"/radicale/{quote(user)}/owner-created/",
            {"Authorization": owner, "Content-Type": "application/xml"},
            mk_body,
        )
        assert status in {401, 403}, status

        status, ics_props = _propfind(ics_collection, owner)
        assert status == 207, ics_props[:300]
        status, private_props = _propfind(private_collection, owner)
        assert status == 207, private_props[:300]
    finally:
        server.shutdown()
        server.server_close()
        for source_id in (private_id, ics_id):
            if source_id:
                _delete_source(owner, source_id)


class _FeedHandler(BaseHTTPRequestHandler):
    body = b""

    def do_GET(self) -> None:
        payload = _FeedHandler.body
        self.send_response(200)
        self.send_header("Content-Type", "text/calendar")
        self.send_header("ETag", '"bench"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def _feed_server(body: bytes) -> tuple[ThreadingHTTPServer, str]:
    _FeedHandler.body = body
    server = ThreadingHTTPServer(("0.0.0.0", 0), _FeedHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://host.docker.internal:{port}/feed.ics"


def _calendar(count: int) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for number in range(count):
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
    return ("\r\n".join(lines) + "\r\n").encode()


def _listed_source_rows(owner: str) -> list[tuple[str, str]]:
    status, raw, _ = _https("GET", "/sources", {"Authorization": owner})
    assert status == 200, raw[:300]
    html = raw.decode("utf-8", errors="replace")
    return re.findall(
        r'<tr>\s*<td><a href="/sources/([^"]+)">([^<]+)</a></td>',
        html,
    )


def _make_room(owner: str, needed: int) -> None:
    sources = _listed_source_rows(owner)
    extras = [sid for sid, name in sources if name.startswith("Bench ")]
    while len(sources) + needed > 20 and extras:
        _delete_source(owner, extras.pop())
        sources = _listed_source_rows(owner)
    assert len(sources) + needed <= 20, sources


def _sync_page_status(owner: str, name: str) -> str:
    status, raw, _ = _https("GET", "/sync", {"Authorization": owner})
    assert status == 200, raw[:300]
    html = raw.decode("utf-8", errors="replace")
    match = re.search(
        rf'<td>(?:<a href="/sources/[^"]+">)?{re.escape(name)}(?:</a>)?</td>\s*<td>[^<]*</td>\s*<td>([^<]+)</td>',
        html,
    )
    assert match is not None, html[:500]
    return match.group(1).strip()


def _wait_sync(owner: str, name: str, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    state = _sync_page_status(owner, name)
    while state == "running" and time.monotonic() < deadline:
        time.sleep(0.5)
        state = _sync_page_status(owner, name)
    return state


def _start_sync(owner: str, source_id: str) -> None:
    status, _headers, raw = _hx_post(f"/sources/{source_id}/sync?view=sync", owner)
    assert status == 200, raw[:300]


def _memory_bytes(text: str) -> int:
    match = re.match(r"([0-9]+(?:[.,][0-9]+)?)\s*([A-Za-z]+)", text.strip())
    assert match is not None, text
    number = float(match.group(1).replace(",", "."))
    unit = match.group(2).lower()
    scale = {
        "b": 1,
        "kib": 1024,
        "kb": 1000,
        "mib": 1024**2,
        "mb": 1000**2,
        "gib": 1024**3,
        "gb": 1000**3,
    }
    assert unit in scale, text
    return int(number * scale[unit])


def _sample_hub(container: str) -> tuple[int, float]:
    stats = subprocess.run(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{.MemUsage}}\t{{.CPUPerc}}",
            container,
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert stats.returncode == 0, stats.stderr
    line = stats.stdout.strip().splitlines()[-1]
    memory, cpu = line.split("\t")
    assert cpu.endswith("%"), cpu
    return _memory_bytes(memory.split("/")[0]), float(cpu[:-1].strip())


def _event_bytes(uid: str, summary: str) -> bytes:
    text = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//calendar-hub//EN\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nDTSTAMP:20261008T060000Z\r\n"
        "DTSTART:20261008T090000Z\r\nDTEND:20261008T100000Z\r\n"
        f"SUMMARY:{summary}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    return text.encode()


def _put_event(path: str, owner: str, body: bytes) -> None:
    status, _, _ = _https(
        "PUT",
        path,
        {"Authorization": owner, "Content-Type": "text/calendar"},
        body,
    )
    assert status in {200, 201, 204}, status


def _get_event(path: str, owner: str) -> tuple[str, bytes]:
    status, headers, payload = _exchange("GET", path, {"Authorization": owner})
    assert status == 200, payload[:200]
    return headers.get("etag", ""), payload


@pytest.mark.integration
@pytest.mark.slow
def test_large_ics_import_stays_within_memory_and_cpu(stack: dict[str, str]) -> None:
    count = _perf_event_count()
    timeout = _perf_timeout_seconds()
    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])
    have = len(_listed_source_rows(owner))
    assert have <= 19, have
    for number in range(19 - have):
        _create_private(owner, f"Bench {number}")
    server, url = _feed_server(_calendar(count))
    try:
        source_id = _create_ics(owner, "Large feed", url)
        assert len(_listed_source_rows(owner)) == 20
        container = _compose(ROOT, "ps", "-q", "hub").stdout.strip()
        assert container
        peaks = {"memory": 0, "cpu": 0.0, "samples": 0}
        stop = threading.Event()

        def sample() -> None:
            while not stop.is_set():
                try:
                    memory, cpu = _sample_hub(container)
                except (AssertionError, OSError):
                    stop.wait(15)
                    continue
                peaks["memory"] = max(peaks["memory"], memory)
                peaks["cpu"] = max(peaks["cpu"], cpu)
                peaks["samples"] += 1
                stop.wait(15)

        sampler = threading.Thread(target=sample)
        sampler.start()
        try:
            _start_sync(owner, source_id)
            state = _wait_sync(owner, "Large feed", timeout)
        finally:
            stop.set()
            sampler.join(30)
        assert state == "succeeded", state
        assert peaks["samples"] > 0
        assert peaks["memory"] < 512 * 1024 * 1024, peaks["memory"]
        assert peaks["cpu"] < 100, peaks["cpu"]
        collection = f"/radicale/{quote(stack['HUB_USER'])}/ics-{source_id}/"
        status, listing, _ = _https(
            "PROPFIND",
            collection,
            {"Authorization": owner, "Depth": "1", "Content-Type": "application/xml"},
            b"<?xml version='1.0' encoding='utf-8'?><D:propfind xmlns:D='DAV:'><D:prop><D:getetag/></D:prop></D:propfind>",
        )
        assert status == 207, listing[:300]
        assert b".ics" in listing
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.integration
def test_caldav_survives_hub_and_radicale_restarts(stack: dict[str, str]) -> None:
    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])
    user = quote(stack["HUB_USER"])
    _make_room(owner, 1)
    private_id = _create_private(owner, "Restart private")
    collection = f"/radicale/{user}/{private_id}/"
    event = f"{collection}restart-1.ics"
    _put_event(event, owner, _event_bytes("restart-1", "Restart title"))
    etag, body = _get_event(event, owner)
    assert b"UID:restart-1" in body
    assert b"SUMMARY:Restart title" in body

    outcome: dict[str, subprocess.CompletedProcess[str]] = {}

    def restart_hub() -> None:
        outcome["hub"] = _compose(ROOT, "restart", "hub")

    worker = threading.Thread(target=restart_hub)
    worker.start()
    saw_propfind = False
    saw_event = False
    deadline = time.monotonic() + 90
    while worker.is_alive() and time.monotonic() < deadline:
        try:
            status, _payload = _propfind(collection, owner)
            read_status, stored, _ = _https("GET", event, {"Authorization": owner})
        except (TimeoutError, OSError, http.client.HTTPException):
            time.sleep(0.2)
            continue
        if status == 207:
            saw_propfind = True
        if read_status == 200 and stored == body:
            saw_event = True
        time.sleep(0.2)
    worker.join(30)
    assert outcome["hub"].returncode == 0, outcome["hub"].stderr
    assert saw_propfind
    assert saw_event
    kept_etag, kept = _get_event(event, owner)
    assert kept == body
    assert kept_etag == etag

    restarted = _compose(ROOT, "restart", "radicale")
    assert restarted.returncode == 0, restarted.stderr
    found = 0
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            found, _payload = _propfind(collection, owner)
        except (TimeoutError, OSError, http.client.HTTPException):
            found = 0
        if found == 207:
            break
        time.sleep(1)
    assert found == 207
    _restored_etag, restored = _get_event(event, owner)
    assert b"UID:restart-1" in restored
    assert b"SUMMARY:Restart title" in restored


def _create_pat(owner: str, name: str = "E2E MCP") -> str:
    status, headers, raw = _exchange(
        "POST",
        "/tokens",
        {
            "Authorization": owner,
            "HX-Request": "true",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        urlencode({"name": name, "scope": "calendars:read"}).encode(),
    )
    assert status == 200, raw[:300]
    assert headers.get("cache-control") == "no-store"
    match = re.search(rb"ch_[A-Za-z0-9_-]+", raw)
    assert match is not None, raw[:300]
    return match.group(0).decode("ascii")


def _mcp_tool(pat: str, name: str, arguments: dict) -> dict:
    status, _headers, raw = _exchange(
        "POST",
        "/mcp/",
        {
            "Authorization": f"Bearer {pat}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        ).encode(),
    )
    assert status == 200, raw[:400]
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in (_headers.get("content-type") or "") or text.startswith(
        "event:"
    ):
        payload = None
        for line in text.splitlines():
            if line.startswith("data: "):
                payload = json.loads(line[6:])
                break
        assert payload is not None, text[:400]
    else:
        payload = json.loads(text)
    # MCP tool results are nested under result.content or structured result.
    if "result" in payload:
        result = payload["result"]
        if isinstance(result, dict) and "structuredContent" in result:
            return result["structuredContent"]
        if isinstance(result, dict) and "content" in result:
            for block in result["content"]:
                if block.get("type") == "text":
                    try:
                        return json.loads(block["text"])
                    except json.JSONDecodeError:
                        continue
        return result if isinstance(result, dict) else {"raw": result}
    return payload


@pytest.mark.integration
def test_mcp_list_search_report_window_against_radicale(stack: dict[str, str]) -> None:
    """E2E: MCP list/search via real Radicale REPORT must keep boundary events."""
    owner = _basic(stack["HUB_USER"], stack["HUB_PASSWORD"])
    user = quote(stack["HUB_USER"])
    source_id = _create_private(owner, "MCP Report")
    collection = f"/radicale/{user}/{source_id}/"
    pat = _create_pat(owner)

    events = {
        "tzid-meeting.ics": (
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\nUID:tzid-meeting\r\nDTSTAMP:20320601T000000Z\r\n"
            b"DTSTART;TZID=Europe/Amsterdam:20320603T090000\r\n"
            b"DTEND;TZID=Europe/Amsterdam:20320603T100000\r\n"
            b"SUMMARY:Amsterdam standup\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
        "allday-holiday.ics": (
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\nUID:allday-holiday\r\nDTSTAMP:20320601T000000Z\r\n"
            b"DTSTART;VALUE=DATE:20320602\r\nDTEND;VALUE=DATE:20320603\r\n"
            b"SUMMARY:Midweek holiday\r\n"
            b"RRULE:FREQ=DAILY;UNTIL=20320602\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
        "recurring-series.ics": (
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\nUID:recurring-series\r\nDTSTAMP:20320501T000000Z\r\n"
            b"DTSTART:20320528T230000Z\r\nDTEND:20320529T010000Z\r\n"
            b"SUMMARY:Overnight series\r\nRRULE:FREQ=DAILY;COUNT=8\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
        "far-future.ics": (
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\nUID:far-future\r\nDTSTAMP:20320601T000000Z\r\n"
            b"DTSTART:20320901T090000Z\r\nDTEND:20320901T100000Z\r\n"
            b"SUMMARY:September only\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
    }
    for name, body in events.items():
        status, _, raw = _https(
            "PUT",
            f"{collection}{name}",
            {"Authorization": owner, "Content-Type": "text/calendar"},
            body,
        )
        assert status in {201, 204}, (name, status, raw[:200])

    listed = _mcp_tool(
        pat,
        "list_events",
        {
            "calendars": [source_id],
            "window_from": "2032-06-01T00:00:00",
            "window_to": "2032-06-04T00:00:00",
        },
    )
    summaries = {item.get("summary") for item in listed.get("events", [])}
    assert "Amsterdam standup" in summaries, listed
    assert "Midweek holiday" in summaries, listed
    # Recurring overnight that starts before the window but overlaps 1 Jun must appear.
    assert "Overnight series" in summaries, listed
    assert "September only" not in summaries, listed

    searched = _mcp_tool(
        pat,
        "search_events",
        {
            "q": "Amsterdam",
            "calendars": [source_id],
            "window_from": "2032-06-01T00:00:00",
            "window_to": "2032-06-04T00:00:00",
        },
    )
    search_summaries = {item.get("summary") for item in searched.get("events", [])}
    assert search_summaries == {"Amsterdam standup"}, searched
