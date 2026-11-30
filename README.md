# Calendar Hub

A personal calendar hub that brings private CalDAV calendars and external ICS feeds together behind HTTPS, with an Admin HTMX UI, an MCP server for AI agents, and automated SQLite/Radicale backups.

## Quick start

1. Copy the example environment file:

```sh
cp .env.example .env
```

2. Edit `.env` and set your credentials (`HUB_USER`, `HUB_PASSWORD`, `HUB_INTERNAL_USER`, `HUB_INTERNAL_PASSWORD`, `HUB_SECRET_KEY`, `HUB_PROXY_SECRET`, and `KOPIA_PASSWORD`). Keep `HUB_SECRET_KEY` outside your backup destinations.

3. Start the stack:

```sh
docker compose up -d --build
```

4. Open `https://localhost:8443/` and sign in with `HUB_USER` and `HUB_PASSWORD`.

## Features

- **Private calendars** — Add a private source from **Sources**. The **Calendars** page lists its name, color, and CalDAV collection URL (`/radicale/<HUB_USER>/<id>/`). CalDAV clients sign in as `HUB_USER`. Turning a source off keeps the collection; deleting a source removes the collection and its events after confirmation.
- **External ICS feeds** — Add an external ICS source from **Sources** with an optional poll interval and `Authorization` header (stored encrypted with AES-GCM via `HUB_SECRET_KEY`). The hub polls feeds into read-only Radicale collections (`/radicale/<HUB_USER>/ics-<id>/`) so CalDAV clients cannot write back to them. Outbound fetches enforce size/timeout/redirect caps, SSRF IP blocking, and cross-origin `Authorization` stripping.
- **MCP for AI agents** — `/mcp` is the sole agent surface (Streamable HTTP, stateless). Create personal access tokens on **Agent tokens** (`/tokens`); tokens are stored as SHA-256 hashes and shown in plaintext only once (`Cache-Control: no-store`).
  - Authenticate requests with `Authorization: Bearer <token>`.
  - Available scopes: `calendars:read` (read calendars and events) and `calendars:write` (implies read; allows creating, updating, and deleting events on enabled `private` calendars only — `ics` calendars remain read-only).
  - Exposed tools: `list_calendars`, `list_events`, `search_events`, `get_event`, `create_event`, `update_event`, and `delete_event` (two-step confirmation token scoped to the calling PAT).
  - Agent event IDs are stateless HMAC-authenticated opaque tokens; MCP reads query Radicale directly via CalDAV `REPORT` without writing to SQLite.
- **Health and backups** — **Health** (`/health` and `/api/health`) reports SQLite, Radicale, free disk space, and backup freshness. Litestream replicates SQLite continuously and Kopia snapshots the Radicale volume periodically (local volumes by default, or Backblaze B2 when configured in `.env`).

## Security architecture

- **Edge authentication**: Caddy terminates TLS and enforces an owner `basic_auth` allowlist (`HUB_USER`) on both the Admin UI and `/radicale/*`. The internal Radicale account (`HUB_INTERNAL_USER`) is only reachable on the internal Docker network and is never provided to Caddy.
- **Headers & CSRF protection**: Edge and app responses set `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, and a strict `Content-Security-Policy` (`script-src 'self'`, `frame-ancestors 'none'`, `object-src 'none'`). State-changing UI requests enforce `Sec-Fetch-Site` (`same-origin`/`none`), `Origin` matching, and `HX-Request`.
- **Per-service env scoping**: `compose.yaml` injects only the variables each container needs rather than mounting the full `.env` into every service (for example, `HUB_SECRET_KEY` is only passed to `hub`, and backup credentials stay isolated to `litestream` and `backup`).

## Stop

```sh
docker compose down
```
