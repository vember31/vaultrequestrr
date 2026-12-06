# VaultRequestrr

[![CI](https://github.com/vancityactivist/vaultrequestrr/actions/workflows/ci.yml/badge.svg)](https://github.com/vancityactivist/vaultrequestrr/actions/workflows/ci.yml)
[![Docker](https://github.com/vancityactivist/vaultrequestrr/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/vancityactivist/vaultrequestrr/actions/workflows/docker-publish.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue?logo=python&logoColor=white)](Dockerfile)
[![GHCR](https://img.shields.io/badge/GHCR-vaultrequestrr-2496ED?logo=docker&logoColor=white)](https://github.com/vancityactivist/vaultrequestrr/pkgs/container/vaultrequestrr)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-vancityactivist-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/vancityactivist)

A Discord bot for requesting movies and TV shows through
[Seerr](https://github.com/seerr-team/seerr) (the unified successor to
Overseerr/Jellyseerr), with **self-service Plex account linking** so that each
user's requests are attributed to *their* Seerr account and their per-user
quotas/limits are respected.

📖 **Full documentation lives on the [wiki](https://github.com/vancityactivist/vaultrequestrr/wiki)** —
setup guides, the full configuration reference, feature deep-dives, and troubleshooting.

## Changes in this fork

- **Seerr permissions are actually enforced.** Requests are created with Seerr's
  `X-API-User` header, so Seerr evaluates the linked user's permissions instead
  of treating every API request as the owner. Users without Auto-Approve now
  land in the approval queue; the bot's Approve/Decline workflow works as
  intended. Anime routing overrides are applied to pending requests with the
  admin key when the linked user lacks `Request Advanced`.
- **Public requests.** `PUBLIC_REQUEST_FLOW=true` makes the slash-command
  search results, season picker and confirmation visible in the channel instead
  of ephemeral. `PUBLIC_REQUESTS` additionally posts a separate announcement
  card for every request (pending or auto-approved) to `REQUESTS_CHANNEL_ID`,
  or to the channel where the command was used.
- **PostgreSQL storage.** Set `DATABASE_URL=postgresql://...` to run without a
  PVC. SQLite remains the default when `DATABASE_URL` is blank.
- **Live qBittorrent download progress.** Optionally set `QBITTORRENT_URL`,
  `QBITTORRENT_USERNAME` and `QBITTORRENT_PASSWORD` (or use Dashboard →
  Settings → Services) to read percentage/ETA directly from qBittorrent every
  2 seconds instead of waiting for Seerr's once-a-minute queue snapshot.
  Seerr still supplies approval and availability status.
- **Env vars for previously dashboard-only settings.** Plex, issue notification,
  Radarr/Sonarr, time zone, “All seasons”, and the new public-request settings
  can all be defined from environment variables.
- **Command controls.** `ENABLE_ANIME_COMMAND=false` removes `/anime` from the
  Discord command tree. `/invite` is admin/approver-only by default; set
  `INVITE_ADMINS_ONLY=false` to allow any linked user.
- **Optional unauthenticated dashboard.** `WEB_AUTH_DISABLED=true` starts the
  dashboard with no login gate. Only use it behind an authenticating proxy/SSO
  or on a trusted network.
- **Quota visibility is opt-in.** Remaining quota is hidden from request
  confirmations and availability/decline DMs by default. Set
  `SHOW_QUOTA_IN_NOTIFICATIONS=true` (or enable it in Settings → General) to
  include it; `/quota` always shows the user's own quota.

## Why this exists

Tools like [requestrr](https://github.com/thomst08/requestrr) attribute a
request to the right Seerr user by matching a Discord ID that an **admin** has
to hand-enter into each Seerr user's notification settings. After the
Overseerr → Seerr migration those IDs are typically empty, so every request
falls through to a single default user (or fails) and per-user quotas stop
working.

VaultRequestrr fixes this without any admin busywork: the first time a user
requests something, the bot asks for their Plex username/email, resolves it to a
Seerr user, remembers the link, and from then on submits every request as that
user.

## Features

- **Per-user attribution** — quotas and permissions come from each user's own
  Seerr account ([Account Linking](https://github.com/vancityactivist/vaultrequestrr/wiki/Account-Linking))
- **Requests with availability at a glance** — ✅ / 🟡 / ⏳ / 🕒 badges on poster
  previews and the season picker, plus episode counts, air dates and a
  three-column season guide. Titles link to their TMDB page, and each season
  links to its TMDB season page. Set `ALLOW_ALL_SEASONS=false` to force one
  season per request
  ([Requests and Approvals](https://github.com/vancityactivist/vaultrequestrr/wiki/Requests-and-Approvals))
- **Rich request cards** — single-embed confirmations and announcements with the
  poster as a thumbnail, showing overview, rating, runtime, network,
  show/release status, genres, director/cast, and Seerr/TVDB/TMDB links, with
  the Seerr request id and submission time in the footer. Search previews and
  the pre-request confirmation load the same full metadata.
- **Approval workflow** — pending requests DM the admins with persistent
  Approve/Decline buttons, plus `/pending` and a dashboard queue
- **Public request flow** — optionally make the search, season picker and
  confirmation public, and/or announce every request in a channel (pending or
  auto-approved). Confirmation/announcement cards show the content lifecycle:
  Pending → Downloading (with percentage and a Discord-local ETA) → Download
  complete, pending import to Plex → Now available. Downloading starts only
  once an actual queue item is moving, not as soon as the title is monitored.
  Newly approved requests are watched every 2s and active downloads update
  every 2s; configure the optional Radarr/Sonarr webhooks (shown on the
  Settings page) to catch the grab instantly even when a download finishes
  quickly.
- **Live qBittorrent progress (optional)** — with `QBITTORRENT_URL` configured,
  the Downloading status is read straight from qBittorrent every 2s instead of
  Seerr's once-a-minute snapshot. Cards show a soft 20-cell progress bar,
  percentage, downloaded/total size, transfer speed and a relative ETA, while
  Seerr remains the source of approval and availability status. Configure it from the dashboard or env.
- **Admin bulk linking** — import links from Discord IDs already stored in
  Seerr's notification settings, so users don't have to self-link first
- **Notify me for existing requests** — if a movie or season is already
  requested, subscribe to its availability/decline DM instead of requesting a
  duplicate
- **Custom bot status** — configure the Discord presence text/type from env vars
  or the dashboard
- **PostgreSQL or SQLite** — choose a stateless PostgreSQL deployment or the
  original single-file SQLite store
- **Issue reporting with automated re-grab** — users report bad video/audio/subtitles;
  one button blocklists the bad release, grabs a replacement, and watches it through
  import ([Issue Reporting and Re-grab](https://github.com/vancityactivist/vaultrequestrr/wiki/Issue-Reporting-and-Re-grab))
- **DM notifications** — on availability, decline, and issue resolution — even for
  requests made in the Seerr web UI ([Notifications](https://github.com/vancityactivist/vaultrequestrr/wiki/Notifications))
- **Plex invites** — linked users can invite friends, with per-user caps and an
  admin-only permission toggle
  ([Plex Invites](https://github.com/vancityactivist/vaultrequestrr/wiki/Plex-Invites))
- **Anime routing** — `/anime` targets dedicated anime Sonarr/Radarr instances
  ([Anime Requests](https://github.com/vancityactivist/vaultrequestrr/wiki/Anime-Requests))
- **Admin dashboard** — health, links, activity, approvals, issues, invites, live
  logs, and live-editable settings ([Admin Dashboard](https://github.com/vancityactivist/vaultrequestrr/wiki/Admin-Dashboard))

## Commands

| Command | Description |
| --- | --- |
| `/movie <title>` | Search for and request a movie |
| `/tv <title>` | Search for and request a TV show (with season selection) |
| `/anime <title>` | Search anime and route it to the anime library (disabled by default in this fork; set `ENABLE_ANIME_COMMAND=true`) |
| `/issue <title>` | Report a Video/Audio/Subtitle/Other problem with media on the server |
| `/invite` | Invite a friend to Plex by email (admins/approvers by default; change this on Settings → Plex or set `INVITE_ADMINS_ONLY=false` to allow any linked user) |
| `/quota` | Show your remaining request quota and when it resets |
| `/myrequests` | List your recent requests and their current status |
| `/pending` | (Admin) Review, approve, and decline requests awaiting approval |
| `/linkstatus` | Show which Seerr account you're linked to |
| `/unlink` | Remove your link (you'll be asked again on the next request) |

## Admin bulk linking

Self-service linking still works, but users no longer have to link first. Open
**Dashboard → Import**:

- **Import from Seerr** scans every Seerr user's notification settings for
  Discord IDs and offers to import them in bulk. Every Discord ID is imported;
  existing links are kept and conflicts with a different Seerr user are skipped,
  never overwritten.

The Import page is behind the normal dashboard authentication (or
`WEB_AUTH_DISABLED` if you deliberately disabled it).

When a request made in the Seerr web UI belongs to a user with multiple linked
Discord IDs, availability/decline DMs go to **all** of them. Requests submitted
through the Discord bot still only DM the original requester.

## Already-requested media

If a movie or TV season is already requested, the picker shows **Notify me**
instead of allowing a duplicate request. Clicking it subscribes you to the
existing request's availability/decline DMs; `/myrequests` includes subscribed
items too. For web-UI requests, notifications go to every Discord ID linked to
the requesting Seerr user.

## Bot status

Set the bot's Discord presence from the dashboard **Settings → Bot status**, or
via environment variables:

```env
BOT_STATUS_TEXT=Request movies with /movie
BOT_STATUS_TYPE=watching   # playing, watching, listening, competing, streaming
BOT_STATUS_URL=            # required for streaming
```

Leave `BOT_STATUS_TEXT` blank to clear the custom activity. Env values override
the dashboard.

## Quick start

1. Create a Discord bot at <https://discord.com/developers/applications>, copy the
   **bot token**, and invite it with the `applications.commands` and `bot` scopes
   (no privileged intents needed).
2. Grab a Seerr **admin** API key (Seerr → Settings → General → API Key).
3. Configure and run:

```bash
cp .env.example .env
# edit .env: DISCORD_TOKEN, SEERR_URL, SEERR_API_KEY
# optional: SEERR_PUBLIC_URL=https://requests.example.com for user-facing links
# optional: QBITTORRENT_URL/USERNAME/PASSWORD for live 2s download progress
# set DISCORD_GUILD_ID for instant slash-command registration
docker compose up -d --build
```

`SEERR_URL` is the internal endpoint used for API calls. If users reach Seerr
through a different public hostname/reverse proxy, set `SEERR_PUBLIC_URL` so
Discord embeds use that URL without changing the API connection.

Or run the published image directly with PostgreSQL (no volume):

```bash
docker run -d --name vaultrequestrr --restart unless-stopped \
  -e DISCORD_TOKEN=... \
  -e SEERR_URL=http://10.10.0.10:5055 \
  -e SEERR_API_KEY=... \
  -e DISCORD_GUILD_ID=... \
  -e DATABASE_URL=postgresql://user:pass@postgres:5432/vaultrequestrr \
  -p 5056:5056 \
  ghcr.io/vember31/vaultrequestrr:latest
```

For SQLite instead, drop `DATABASE_URL` and mount a volume at `/data`:

```bash
docker run -d --name vaultrequestrr --restart unless-stopped \
  -e DISCORD_TOKEN=... \
  -e SEERR_URL=http://10.10.0.10:5055 \
  -e SEERR_API_KEY=... \
  -e DATABASE_PATH=/data/vaultrequestrr.sqlite3 \
  -v /path/to/data:/data \
  ghcr.io/vember31/vaultrequestrr:latest
```

Set `WEB_PASSWORD` to enable the password-protected dashboard, or
`WEB_AUTH_DISABLED=true` to serve it without a login prompt. Publishing port
`5056` is only needed if you want the dashboard.

More options — bare Python and a ready-made **Unraid template** — are on the
[Installation](https://github.com/vancityactivist/vaultrequestrr/wiki/Installation) page,
and every environment variable is documented in `.env.example` and the
[Configuration reference](https://github.com/vancityactivist/vaultrequestrr/wiki/Configuration).

## Storage and stateless deployments

- **PostgreSQL (recommended for Kubernetes/Helm):** set `DATABASE_URL` to a
  `postgresql://` DSN. The bot keeps no local state, so it needs no PVC. See
  `docker-compose.postgres.yml` and `deploy/kubernetes.yaml`.
- **SQLite:** leave `DATABASE_URL` blank. The database lives at `DATABASE_PATH`
  (default `data/vaultrequestrr.sqlite3`, or `/data/...` in the Docker image).
  Mount a volume if you need it to survive restarts.
- With PostgreSQL, one bot replica is still recommended: the Discord gateway and
  poller are not designed to run as an active/active pair.

## Web dashboard authentication

- Set `WEB_PASSWORD` for the built-in single-password login.
- Set `WEB_AUTH_DISABLED=true` to disable authentication entirely (useful when
  an ingress, reverse proxy, or SSO already protects the dashboard). **Anyone
  who can reach the port can control the bot in this mode.**
- If both are set, authentication is disabled.

## Development

```bash
pip install -r requirements.txt pytest
pytest
```

See [Development](https://github.com/vancityactivist/vaultrequestrr/wiki/Development)
for the project layout, and [RELEASING.md](RELEASING.md) for how images are
tagged and how to cut a release.
