# calendling

The user's calendars from Google, Outlook and iCloud, any number of accounts of each, as one
read-only calendar: JSON for scripts, MCP for Claude conversations, CalDAV for AFFiNE, and a page
to look at. It cannot write to a calendar. The Google and Microsoft logins ask for read-only scopes. An
iCloud app password could write, but no code here does.

```
Google ×n  ─┐                       ┌─ /api/   scripts
Outlook ×n ─┼─ every 10 min ─▶ DB ──┼─ /mcp    Claude conversations
iCloud ×n  ─┘                       ├─ /dav/   AFFiNE
                                    └─ /       an agenda, and how fresh each source is
```

## What it keeps

Single occurrences, not series: Google and Graph expand recurring events, and calendling expands
CalDAV's. Each sync reads a window (`PAST_DAYS` back, `FUTURE_DAYS` ahead). What leaves the window's
past edge stays in the database as history.

- **A failed read changes nothing.** The last good copy is served, and every answer says how old its
  oldest source is (`as_of`) and which calendars are `stale`. An event missing from a stale
  calendar doesn't mean the user is free.
- **Deletions are careful.** An occurrence counts as deleted only when a complete read of its
  calendar, well inside the window, no longer has it. If one event can't be read, nothing is
  deleted. If most of a calendar disappears at once, it's deleted only when the next sync agrees.
- **Copies are merged when asked, not when stored.** JSON and MCP answers show a meeting that is in
  several calendars once, with `also_in`. Copies match on UID and time. CalDAV shows every calendar
  as it is.

## API

| | |
|---|---|
| `GET /api/events?from&to&calendar&q&include_declined&merge` | Events overlapping a range, earliest first (default: 7 days from today) |
| `GET /api/events/{id}` | One event |
| `GET /api/free-busy?from&to&calendar&day_start&day_end&min_minutes` | Busy times merged across calendars, and the free slots of each day |
| `GET /api/calendars` | The calendars |
| `GET /api/status` | Per account and calendar: last read, errors. 503 if anything is stale |
| `POST /api/sync` | Read the sources now |

Dates are `2026-11-29` or `2026-11-29T14:00`, in `TIMEZONE`. A bare date as `to` includes that day. An
all-day event has dates, and its end is exclusive. `calendar` is the name or ID of a calendar or account.
`/docs` has the schema.

MCP tools, at `/mcp` (Streamable HTTP, stateless): `list_calendars`, `list_events`, `search_events`,
`get_event`, `free_busy`, `source_status`.

## Access

The app does no authentication: whoever can reach a path can read what is there. Access control
belongs to the infrastructure in front of it, by path: `/` and `/api/` for people and scripts, `/mcp`
for agents, `/dav/` and `/.well-known/caldav` for AFFiNE. `/healthz` and `/readyz` hold no data.

## Accounts

`ACCOUNTS` is a JSON array. It holds the credentials, so it comes from a Secret.

```json
[
  {"id": "home", "provider": "google", "name": "Home", "client_id": "…", "client_secret": "…", "refresh_token": "…"},
  {"id": "work", "provider": "outlook", "client_id": "…", "tenant": "organizations", "refresh_token": "…",
   "calendars": ["Calendar", "Team"]},
  {"id": "family", "provider": "icloud", "username": "me@example.com", "app_password": "xxxx-xxxx-xxxx-xxxx",
   "emails": ["other-address@example.com"]},
  {"id": "club", "provider": "caldav", "url": "https://dav.example.com/", "username": "me", "app_password": "…"}
]
```

- `id` is lowercase letters, digits and dashes. Calendar IDs start with it, so changing it makes new
  calendars.
- `calendars` (names or provider IDs) narrows what is read. Without it: for Google the calendars ticked in
  Google Calendar, for the others all of them. A name that doesn't exist fails the account.
- `emails` are more of the user's own addresses, to find their answer to an invitation (CalDAV only).

Each provider, once:

- **Google.** In a Google Cloud project, enable the Calendar API, publish the OAuth app ("In
  production": in "Testing", refresh tokens die after 7 days), and create a *Desktop app* client. Then
  `uv run calendling login google --id home --client-id … --client-secret …`.
- **Outlook.** Register an Entra app with redirect URI `http://localhost` (public client), the delegated
  permission `Calendars.Read`, and public client flows allowed. Then
  `uv run calendling login outlook --id work --client-id … --tenant organizations` (`consumers` for
  outlook.com).
- **iCloud.** Make an app-specific password at account.apple.com. Changing the Apple password revokes it.

`login` runs on a workstation, opens the consent page and prints the account's entry. Microsoft
rotates refresh tokens: the newest is kept in the database, encrypted with `TOKEN_KEY`, until the
configured one changes. Give calendling its own login rather than another program's token.

## AFFiNE

Tested with the importer's source at 0.27.4. `calendling/caldav.py` says what it needs and why. In AFFiNE's
configuration:

```json
{"calendar": {"caldav": {
  "enabled": true,
  "providers": [{"id": "calendling", "label": "Calendling", "serverUrl": "http://calendling.calendling.svc.cluster.local/dav/", "authType": "basic"}],
  "allowInsecureHttp": true,
  "blockPrivateNetwork": false,
  "allowedHosts": ["calendling.calendling.svc.cluster.local"]
}}}
```

The last three let AFFiNE reach an in-cluster address over HTTP; `allowedHosts` keeps it to this one. Then
link the account in AFFiNE with any username and password, which nothing reads, and pick the calendars. AFFiNE
polls every 30 minutes by default.

The CalDAV server isn't a general one. To get around the importer's limits, a deleted occurrence is
still sent, as cancelled.

## Settings

See `calendling/config.py` and `.env.example`: `ACCOUNTS`, `TOKEN_KEY`, `DATABASE_URL`, `TIMEZONE`,
`SYNC_INTERVAL_S`, `PAST_DAYS`, `FUTURE_DAYS`, `STALE_AFTER_S`, `HTTP_TIMEOUT_S`, `MCP_ALLOWED_HOSTS`,
`LOG_FORMAT` (`text` for a terminal), `LOG_LEVEL`. With `ACCOUNTS` missing or wrong the server still starts,
serves what it has, and `/api/status` says what is wrong.

## Development

```sh
uv sync
uv run pytest                                   # SQLite; also Postgres with TEST_DATABASE_URL
LOG_FORMAT=text uv run calendling serve         # settings from .env
uv run calendling sync                          # read every account once, print the status
```

## Layout

```
calendling/
  sources/       # google.py, outlook.py, dav.py (iCloud): calendars and occurrences
  model.py       # calendars, occurrences, UIDs
  store/         # Postgres and SQLite, one set of queries; what counts as deleted
  sync.py        # the timer, failures, rotated tokens (tokens.py)
  query.py       # what the API and the tools answer: ranges, merging, free/busy, freshness
  caldav.py      # the CalDAV server for AFFiNE
  mcp_server.py  # the MCP tools and instructions
  app.py         # FastAPI: everything above, and ui.html
  login.py       # `calendling login`
  logs.py        # JSON lines for Loki (as in remarkling)
deploy/jsonnet/  # Kubernetes objects as a jsonnet library; VERSION = the release version
scripts/release.sh
```

## Releases and deployment

As in remarkling and skimling: this repo publishes releases and deploys nothing itself. Release `vX.Y.Z`
publishes the image `ghcr.io/derfred/calendling:X.Y.Z`, and the library in `deploy/jsonnet/` at that
tag deploys exactly that image. To cut one, run the **Release** workflow with a bump, or
`scripts/release.sh [patch|minor|major]` on `main`.

`objects(config)` renders a Deployment (one pod at a time, read-only root, port 8000) and a ClusterIP Service
on port 80. Namespace, Secrets, Postgres, ingress and network policy belong to the deployment. The settings
are in `deploy/jsonnet/config.libsonnet`:

- `secretName`: its keys become env vars, here `ACCOUNTS` and `TOKEN_KEY`. Optional.
- `database`: the Secret and key with the Postgres URL.
- `env`: plain settings.
- `host`: added to `MCP_ALLOWED_HOSTS` next to the Service's in-cluster names.
- `resources`.
