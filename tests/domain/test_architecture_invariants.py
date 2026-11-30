"""Content and layout invariants that Import Linter does not own.

Package-layer import contracts live in [tool.importlinter] (see
docs/python-toolchain.md). Keep only non-import checks here.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"

VEVENT_MARKER = "BEGIN:VEVENT"
_INLINE_JS = re.compile(r"\b(?:onclick|hx-on:)", re.IGNORECASE)


def test_admin_has_no_python() -> None:
    assert list((APP / "admin").rglob("*.py")) == []


def test_admin_templates_have_no_inline_js_handlers() -> None:
    offenders: list[str] = []
    for path in (APP / "admin").glob("*.html"):
        text = path.read_text(encoding="utf-8")
        if _INLINE_JS.search(text):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_vevent_marker_only_allowed_in_ical() -> None:
    allowed = (APP / "domain" / "ical.py").resolve()
    marker = VEVENT_MARKER.encode("ascii")
    offenders = []
    for path in APP.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.resolve() == allowed:
            continue
        if marker in path.read_bytes():
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def _compose_service_envs() -> dict[str, set[str]]:
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "env_file:" not in text
    envs: dict[str, set[str]] = {}
    in_services = False
    current_service: str | None = None
    in_env = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_services = stripped == "services:"
            current_service = None
            in_env = False
            continue
        if not in_services:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_service = stripped[:-1]
            envs[current_service] = set()
            in_env = False
        elif indent == 4 and current_service is not None:
            in_env = stripped == "environment:"
        elif indent == 6 and current_service is not None and in_env and ":" in stripped:
            key = stripped.split(":", 1)[0].strip()
            envs[current_service].add(key)
    return envs


def test_compose_scopes_secrets_per_service() -> None:
    envs = _compose_service_envs()
    assert set(envs) == {"hub", "radicale", "caddy", "litestream", "backup"}

    assert "HUB_SECRET_KEY" in envs["hub"]
    for other in ("radicale", "caddy", "litestream", "backup"):
        assert "HUB_SECRET_KEY" not in envs[other], other

    assert "HUB_PASSWORD" not in envs["hub"]
    assert "HUB_PASSWORD" not in envs["litestream"]
    assert "HUB_PASSWORD" not in envs["backup"]

    assert "HUB_INTERNAL_USER" not in envs["caddy"]
    assert "HUB_INTERNAL_PASSWORD" not in envs["caddy"]
    assert "HUB_INTERNAL_PASSWORD" not in envs["litestream"]
    assert "HUB_INTERNAL_PASSWORD" not in envs["backup"]

    for key in ("KOPIA_PASSWORD", "B2_KEY_ID", "B2_KEY"):
        assert key in envs["backup"]
        for other in ("hub", "radicale", "caddy", "litestream"):
            assert key not in envs[other], (key, other)

    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        assert key in envs["litestream"]
        for other in ("hub", "radicale", "caddy", "backup"):
            assert key not in envs[other], (key, other)

    # Production compose must never forward SSRF allowlist overrides.
    assert "HUB_ICS_ALLOW_HOSTS" not in envs["hub"]
    assert "HUB_PROXY_SECRET" in envs["hub"]
    assert "HUB_PROXY_SECRET" in envs["caddy"]
    assert "HUB_TRUSTED_PROXIES" in envs["hub"]


def test_compose_requires_kopia_and_proxy_secrets() -> None:
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "KOPIA_PASSWORD: ${KOPIA_PASSWORD:?KOPIA_PASSWORD is required}" in text
    assert "local-dev-only" not in text
    assert "HUB_PROXY_SECRET: ${HUB_PROXY_SECRET:?HUB_PROXY_SECRET is required}" in text
    # Trust only the pinned Caddy peer — never blanket RFC1918.
    assert "HUB_TRUSTED_PROXIES: ${HUB_TRUSTED_PROXIES:-172.28.0.10/32}" in text
    assert "ipv4_address: 172.28.0.10" in text
    assert "subnet: 172.28.0.0/16" in text
    assert "172.16.0.0/12,10.0.0.0/8,192.168.0.0/16" not in text


def test_caddy_uses_owner_allowlist_and_security_headers() -> None:
    caddyfile = (ROOT / "Caddyfile").read_text(encoding="utf-8")
    entrypoint = (ROOT / "deploy" / "caddy-entrypoint.sh").read_text(encoding="utf-8")
    assert "HUB_INTERNAL_BASIC" not in caddyfile
    assert "HUB_INTERNAL_BASIC" not in entrypoint
    assert "HUB_INTERNAL_PASSWORD" not in entrypoint
    assert "X-Hub-Proxy-Secret" in caddyfile
    assert caddyfile.count("basic_auth") >= 3
    for header in (
        "X-Frame-Options",
        "X-Content-Type-Options",
        "Referrer-Policy",
        "Content-Security-Policy",
    ):
        assert header in caddyfile
