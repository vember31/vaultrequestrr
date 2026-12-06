# AGENTS.md — VaultRequestrr fork

Last updated: 2026-12-04

- Fork: <https://github.com/vember31/vaultrequestrr>
- Upstream: <https://github.com/vancityactivist/vaultrequestrr>
- Default branch: `main`
- Container image: `ghcr.io/vember31/vaultrequestrr:latest`

This file is the working context for agents/developers picking this repo up on
another machine. It documents the fork-specific behavior, the architecture, the
configuration precedence, and the gotchas that are easy to reintroduce.

## What this project is

A Discord bot for requesting movies/TV through Seerr, with self-service Plex
account linking so requests are attributed to each user's Seerr account and
their quotas/permissions apply.

The upstream project uses a single SQLite file. This fork adds PostgreSQL and
makes the bot deployable without a PVC, plus several behavior/permission fixes
and quality-of-life features listed below.

## Fork-specific behavior (important)

1. **Seerr auto-approve follows the linked user, not the API-key owner.**
   - `SeerrClient.create_request` sends `X-API-User: <linked seerr user id>` and
     omits `userId` from the JSON body when impersonating.
   - Do not send both the header and a body `userId`: Seerr rejects non-admin
     callers trying to set another user.
   - `impersonate=False` is available as an escape hatch (body `userId`), but
     normal bot requests must impersonate.
   - `RequestCog._apply_pending_routing` applies anime server/profile/root
     overrides with the admin key via `PUT /request/{id}` when the request is
     pending and the impersonated user lacks `REQUEST_ADVANCED`.

2. **Requests are public by default in this fork.**
   - `PUBLIC_REQUEST_FLOW=true` makes the slash-command search results, season
     picker, and confirmation public instead of ephemeral.
   - `PUBLIC_REQUESTS=true` posts a separate announcement card. It is skipped
     when the interaction flow is already public in the same channel; set
     `REQUESTS_CHANNEL_ID` to mirror announcements into a dedicated channel.
   - Set `PUBLIC_REQUEST_FLOW=false` to restore the upstream private search
     flow while keeping announcement cards if desired.
   - Public confirmation/announcement cards are remembered in
     `request_messages`; their Status field shows `Pending`, `Downloading`
     (a soft 20-cell `▰`/`▱` bar, percentage, downloaded/total size, live
     qBittorrent speed and a Discord-relative ETA) or `Now available`.
     Declines show `Not available`; approval is not a visible status.
     Ephemeral responses are not stored (they cannot be fetched again).
   - Seerr exposes download progress as `media.downloadStatus` /
     `downloadStatus4k` on `GET /request/{id}`. Items are de-duplicated by
     `downloadId` (season packs appear once per episode); if any size is
     unknown the percentage is omitted rather than guessed. Seerr's own
     Download Sync job refreshes that snapshot once a minute, so Seerr alone
     cannot show a fast grab before it is already finished.
   - **Live progress sources.** The poller watches the Radarr/Sonarr queue
     directly (`ArrManager.download_progress`, using the bot's own arr
     connections or, when none are configured, the servers in Seerr's
     settings) and answers a Radarr/Sonarr **On Grab** webhook at
     `/webhook/arr`. Both supply the `downloadId` immediately, so a card can
     switch to Downloading before Seerr's once-a-minute snapshot catches up.
     The webhook payload also seeds the torrent hash, letting the first 2s
     check query qBittorrent even before Seerr/arr report it. Point Radarr and
     Sonarr at Settings → Connect → Webhook with On Grab + On Import, using
     the same `WEBHOOK_SECRET` token as the Seerr webhook. Without the
     webhook, the arr queue poll is the fallback.
   - **Optional live qBittorrent progress.** When `QBITTORRENT_URL` (plus
     username/password) is set via env or Dashboard → Settings → Services, the
     bot queries qBittorrent's `torrents/info?hashes=…` every 2s while a
     download is active. Seerr is still the source of approval/availability
     status; while a qBittorrent client is configured its request status is
     cached and refreshed at most every 30s, and webhook checks bypass that
     cache. If qBittorrent is unreachable, returns no matching hashes, or a
     request has no `downloadId`, progress falls back to the arr queue or
     Seerr's snapshot.
   - "Downloading" is only shown when an item has actually started (Seerr/arr
     reports `status=downloading`, or bytes have moved). A title that is merely
     monitored/PROCESSING — or queued at 0% — stays "Pending" until then.
   - When the queue item reports `completed`/importing, or disappears after an
     active download while Seerr still says PROCESSING, the card shows
     "📦 Download complete — pending import to Plex". Seerr has no first-class
     "imported, awaiting Plex scan" state; the bot persists `download_state`
     ('downloading'/'finished') on `tracked_requests` so the state survives a
     restart and `/myrequests` can show it too.
   - The poller is adaptive: requests waiting for approval or the arr grab are
     checked every 30s, and newly submitted/approved requests are watched every
     2s for 15 minutes (or until the queue starts) so a fast grab can't slip
     between checks. Active downloads stay at 2s until they finish. Once nothing
     is in flight it relaxes to `POLL_INTERVAL_SECONDS` (polling-only setups
     without a webhook stay at 120s for external-request discovery). Seerr
     webhooks signal request/issue transitions; the Radarr/Sonarr webhook
     additionally signals the grab and import.
   - `channel_id`/`message_id` in `request_messages` and `issue_messages` are
     `BIGINT` on PostgreSQL; Discord snowflakes exceed 32-bit INTEGER. Older
     PostgreSQL databases are widened automatically on connect.

3. **Multiple Discord IDs per Seerr user are supported.**
   - `account_links` can contain several rows with the same `seerr_user_id`.
   - Use `LinkStore.list_by_seerr_user()` when all links are needed;
     `get_by_seerr_user()` returns the oldest/primary link only.
   - The admin Import workflow imports every Discord ID found in Seerr.

4. **Notifications fan out appropriately.**
   - `tracked_request_recipients` = the request owner's Discord recipient(s).
   - `request_subscribers` = users who explicitly clicked **Notify me** on an
     existing request.
   - For `source="seerr"` tracked requests, `_dm` re-resolves the Seerr user's
     current links at send time, so IDs imported after adoption are included.
   - Subscribers are always added on top. Bot-submitted requests still only DM
     the original requester plus any explicit subscribers.

5. **“Notify me” for already-requested media.**
   - Already-requested movies/seasons show a **Notify me** button instead of
     only disabling the Request button.
   - `RequestCog.handle_notify` → `NotificationService.subscribe()` finds the
     existing Seerr request(s), creates a tracked row if needed, and records the
     subscriber. `/myrequests` includes subscribed requests.

6. **Command controls.**
   - `/anime` is disabled by default in this fork. `ENABLE_ANIME_COMMAND=false`
     removes it from the command tree; `true` restores it. The `ANIME_*` routing
     settings still exist.
   - `/invite` is admin-only by default. Allowed = IDs in `ADMIN_DISCORD_IDS` or
     Discord server administrators. The Settings → Plex checkbox toggles this;
     `INVITE_ADMINS_ONLY=false` restores the old “any linked user” behavior and
     overrides the dashboard when set.

7. **Custom bot status.**
   - `BOT_STATUS_TEXT`, `BOT_STATUS_TYPE` (`playing`, `watching`, `listening`,
     `competing`, `streaming`), and `BOT_STATUS_URL` (for streaming).
   - Also editable in Dashboard → Settings → Bot status.
   - Applied on startup and immediately when saved.

8. **Optional unauthenticated dashboard.**
   - `WEB_AUTH_DISABLED=true` starts the dashboard without a login prompt.
   - Security: anyone who can reach the port can control the bot. Only use it
     behind an authenticating proxy/SSO or on a trusted network.
   - The inbound Seerr webhook still checks `WEBHOOK_SECRET`.

9. **Discord request UX.**
   - Search results include numbered poster/metadata preview embeds; the select
     uses the same numbers so a dropdown entry maps to its preview.
   - The TV picker shows a three-column season guide (linked season, episode
     counts/air dates, Plex/Seerr status); with `ALLOW_ALL_SEASONS=false` it is
     single-select (one season per request).
   - Titles are linked to their TMDB page across request cards, DMs, approval/
     issue cards and the dashboard. TV seasons link to their TMDB season pages.
   - Already-requested titles explain that Request is disabled and **Notify me**
     subscribes to the existing request.
   - Confirmation/announcement/approval/DM cards are a single embed with the
     poster as a thumbnail — no separate full-width banner embed. They show
     overview, rating, runtime, network, show status, genres, director/cast,
     Seerr/TVDB/TMDB links and a `Seerr request #…` footer.
   - Search previews and the pre-request confirmation fetch full Seerr media
     details (runtime, credits, ...) for the current page, not just the
     lightweight search payload.

10. **Quota in notifications is opt-in.**
    - Remaining quota is hidden from request confirmations and availability/
      decline DMs by default (`SHOW_QUOTA_IN_NOTIFICATIONS` unset/false).
    - Enable with `SHOW_QUOTA_IN_NOTIFICATIONS=true` or Settings → General.
      Dashboard changes persist in `app_settings`; an explicit env value wins.
    - `/quota` always works, and the out-of-quota request warning still shows
      the quota line because it explains why the request was blocked.

## Repository map

- `vaultrequestrr/bot.py` — Discord bootstrap, runtime settings restore,
  command tree, presence/status, store initialization.
- `vaultrequestrr/cogs/requests.py` — `/movie`, `/tv`, `/anime`, request flow,
  public/private interaction, **Notify me**, anime pending routing.
- `vaultrequestrr/cogs/invites.py` — `/invite`, admin gate, Plex invites.
- `vaultrequestrr/cogs/issues.py` — `/issue` and issue reporting.
- `vaultrequestrr/notifications.py` — poller, external request adoption,
  availability/decline DMs, subscriptions, fan-out.
- `vaultrequestrr/request_cards.py` — remembers public request confirmation/
  announcement messages and syncs Pending/Downloading/Now available status.
- `vaultrequestrr/presentation.py` — shared TMDB title/season links plus rating
  and runtime formatting for Discord cards and the dashboard.
- `vaultrequestrr/qbittorrent.py` — optional qBittorrent Web API v2 client and
  torrent-progress aggregation for live 2s download updates.
- `vaultrequestrr/store.py` — SQLite/PostgreSQL abstraction and all persistence.
- `vaultrequestrr/seerr.py` — Seerr API client (requests, media refs, users,
  notification settings, issues, quotas).
- `vaultrequestrr/linking.py` — account linking + admin import logic.
- `vaultrequestrr/web.py` — aiohttp admin dashboard (links, import, approvals,
  issues, activity, settings, logs).
- `vaultrequestrr/config.py` — env config and validation.
- `vaultrequestrr/runtime.py` — mutable runtime settings seeded from config.
- `tests/` — pytest suite, including a PostgreSQL integration test.
- `deploy/kubernetes.yaml` — stateless Kubernetes example (no PVC).
- `docker-compose.postgres.yml` — PostgreSQL compose example (bot has no volume).
- `.env.example` — full configuration reference.

## Request and tracking flow

1. User runs `/movie`, `/tv`, or `/anime`.
2. Bot searches Seerr, shows results, and gates linking.
3. On submit, `SeerrClient.create_request` impersonates the linked Seerr user.
4. Seerr decides pending vs auto-approved based on that user's permissions.
5. The bot records the request in `tracked_requests` and its recipient(s).
6. Pending requests DM approvers and optionally post to `APPROVALS_CHANNEL_ID`.
7. The poller/Seerr webhook checks status and DMs on available/declined.
8. If the title/season was already requested, the picker offers **Notify me**,
   which subscribes to the existing request instead of creating a duplicate.

## Storage

`LinkStore` chooses a backend:

- `DATABASE_URL` blank → SQLite at `DATABASE_PATH`.
- `DATABASE_URL=postgresql://...` → PostgreSQL via psycopg.
- Accepted schemes: `postgres://`, `postgresql://`,
  `postgresql+psycopg://`, `sqlite://`.
- `postgres://` and `postgresql+psycopg://` are normalized to `postgresql://`.

Implementation notes:

- `_SQLiteBackend` wraps `aiosqlite`.
- `_PostgresBackend` uses a single async psycopg connection, a lock, and
  autocommit. Queries are written with `?` and translated to `%s`.
- Schema is created on connect. `_MIGRATIONS` adds columns introduced after a
  table first shipped; new tables are in `_SCHEMA`.
- PostgreSQL adapts only `INTEGER PRIMARY KEY AUTOINCREMENT` → `BIGSERIAL`.
- Keep SQL compatible with both backends; avoid SQLite-only syntax unless it is
  translated/dialect-gated.

Tables:

- `account_links` — Discord ↔ Seerr links (multiple per Seerr user allowed).
- `tracked_requests` — one row per Seerr request (primary Discord id + metadata).
- `tracked_request_recipients` — owner recipients for fan-out.
- `request_subscribers` — explicit **Notify me** subscribers.
- `request_messages` — public request confirmation/announcement card copies
  whose Status field is kept in sync.
- `app_settings` — dashboard-persisted overrides.
- `tracked_issues`, `issue_messages` — issue reporting/re-grab.
- `invites` — Plex invite audit/quota.
- `arr_instances` — bot-owned Radarr/Sonarr connections.

## Admin bulk linking

Dashboard → **Import**:

- **Import from Seerr** scans each Seerr user's notification settings for
  Discord IDs and imports every non-conflicting ID.
- Existing links are kept; additional IDs are added; a Discord ID already tied
  to a different Seerr user is skipped as a conflict.
- `AccountLinker.scan_seerr_discord_ids()` fetches notification settings with a
  concurrency cap of 8.

## Configuration precedence

Some settings are env-first, others dashboard-first. Preserve this when editing.

- `DATABASE_URL` overrides `DATABASE_PATH`.
- Dashboard starts if `WEB_PASSWORD` is set **or** `WEB_AUTH_DISABLED=true`.
  If both, auth is disabled.
- Env wins when explicitly set:
  - `PLEX_TOKEN`, `PLEX_MACHINE_ID`, `PLEX_SERVER_NAME`,
    `PLEX_INVITES_ENABLED`, `PLEX_INVITE_LIMIT`, `PLEX_SHARED_LIBRARIES`,
    `INVITE_ADMINS_ONLY`
  - `ISSUE_NOTIFY_DISCORD_IDS`, `ISSUES_CHANNEL_ID`
  - `ALLOW_ALL_SEASONS`, `DISPLAY_TIMEZONE`
  - `PUBLIC_REQUESTS`, `PUBLIC_REQUEST_FLOW`, `REQUESTS_CHANNEL_ID`
  - `SHOW_QUOTA_IN_NOTIFICATIONS`
  - `BOT_STATUS_TEXT`, `BOT_STATUS_TYPE`, `BOT_STATUS_URL`
  - `QBITTORRENT_URL`, `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD` when
    `QBITTORRENT_URL` is set (the dashboard fields are the fallback)
- Environment-defined Radarr/Sonarr connections are upserted at startup with
  stable ids: `env-radarr`, `env-radarr-4k`, `env-sonarr`, `env-sonarr-4k`.
  Dashboard-added instances are preserved.
- Dashboard-first (env is first-run default):
  - `SEERR_URL`, `SEERR_PUBLIC_URL`, `SEERR_API_KEY`, `WEBHOOK_SECRET`
  - `SEERR_URL` is the internal/API endpoint; `SEERR_PUBLIC_URL` is only for
    user-facing links and falls back to `SEERR_URL` when blank.
  - `ADMIN_DISCORD_IDS`, `APPROVALS_CHANNEL_ID`
  - `ANIME_*` routing values
  - `TRACK_EXTERNAL_REQUESTS`
- Runtime defaults:
  - `PUBLIC_REQUESTS=true`, `PUBLIC_REQUEST_FLOW=true`
  - `ENABLE_ANIME_COMMAND=false` in this fork
  - `INVITE_ADMINS_ONLY=true`
  - `ALLOW_ALL_SEASONS=true`, `DISPLAY_TIMEZONE=UTC`
  - `SHOW_QUOTA_IN_NOTIFICATIONS=false`
  - `BOT_STATUS_TYPE=watching`

## Commands / permissions

- `/movie`, `/tv` — request media; public flow controlled by
  `PUBLIC_REQUEST_FLOW`.
- `/anime` — removed unless `ENABLE_ANIME_COMMAND=true`.
- `/invite` — admins/approvers or Discord server admins by default; toggle on
  Settings → Plex.
- `/pending`, Approve/Decline buttons, dashboard approvals — gated by
  `ADMIN_DISCORD_IDS`.
- `/issue`, `/quota`, `/myrequests`, `/linkstatus`, `/unlink`.

## Testing

Install and run:

```bash
python -m pip install -r requirements-dev.txt
pytest -q
```

- Local baseline: `359 passed, 1 skipped`.
- SQLite tests always run.
- PostgreSQL integration test is skipped unless `TEST_POSTGRES_URL` is set:

```bash
TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/db pytest -q
```

- CI (`.github/workflows/ci.yml`) starts PostgreSQL 16 and sets
  `TEST_POSTGRES_URL`; the test creates a temporary schema.
- For local PostgreSQL without a server install, `pgserver` can provide a
  temporary instance (used during development).
- Run `python -m py_compile vaultrequestrr/*.py vaultrequestrr/cogs/*.py` for a
  quick syntax check.
- `git diff --check` before committing.

Useful test areas:

- `tests/test_store.py` — SQLite/PostgreSQL store behavior.
- `tests/test_seerr.py` — API client, `X-API-User`, media request refs.
- `tests/test_qbittorrent.py` — qBittorrent auth, torrent lookup, progress aggregation.
- `tests/test_linking.py` — self-service and bulk import.
- `tests/test_notifications.py` — adoption, fan-out, subscriptions, polling.
- `tests/test_views.py` — Request/Notify button state.
- `tests/test_web.py` — dashboard pages/actions/auth.
- `tests/test_status.py` — bot presence.

## CI/CD and deployment

- `.github/workflows/ci.yml` — tests with PostgreSQL service on pushes and PRs.
- `.github/workflows/docker-publish.yml` — multi-arch image published only for
  published GitHub Releases (`vX.Y.Z` → `X.Y.Z`, `X.Y`, and `latest` for stable
  releases; prereleases do not move `latest`) and `dev`/manual builds (`dev` +
  `sha-…`). Normal `main` pushes do not publish an image.
- `RELEASING.md` — semver release checklist and image tag matrix.
- `docker-compose.yml` — SQLite example (bot volume).
- `docker-compose.postgres.yml` — stateless bot + PostgreSQL; no bot volume.
- `deploy/kubernetes.yaml` — Deployment/Service with no PVC; expects a Secret
  named `vaultrequestrr` containing `DATABASE_URL`, Discord/Seerr credentials,
  and dashboard auth settings.
- One bot replica only: the Discord gateway and poller are not active/active
  safe.
- GHCR packages are private by default. Add an `imagePullSecret` or make the
  package public if the cluster cannot pull the image.

## Gotchas / invariants

- **Do not** re-add `userId` to the request body while using `X-API-User`.
- Seerr's global API key authenticates as user 1 (owner/admin) unless
  `X-API-User` is sent. This was the root cause of every bot request being
  auto-approved.
- Seerr admin/owner accounts still auto-approve by design; per-user permission
  changes cannot change that. Demote the user or patch Seerr if required.
- A Seerr user can have multiple Discord IDs. Do not assume
  `seerr_user_id` is unique in `account_links`.
- `tracked_requests.request_id` is the primary key; use the recipient and
  subscriber tables for multiple Discord IDs, not duplicate tracked rows.
- Do not let the `source="seerr"` dynamic recipient lookup drop explicit
  subscribers; `_dm` unions both.
- `get_media_requests()` prefers `mediaInfo.requests` and falls back to scanning
  the request list. If subscription UX says “no active request,” check that the
  Seerr media payload actually exposes request ids.
- Seerr reports media as `PROCESSING` when Radarr/Sonarr has it monitored with
  no file — even when no Seerr request exists. TV `get_tv_details()` only marks
  `requested` from actual `mediaInfo.requests[]`; the movie picker looks up real
  requests before building `ConfirmView`. Otherwise the UI disables Request and
  offers a **Notify me** button with nothing to subscribe to. Processing-only
  media is shown as “Processing.”
- Public request flow exposes search results and season choices in the channel;
  this is intentional but may be undesirable on shared servers.
- `WEB_AUTH_DISABLED` is dangerous without an external auth layer.
- qBittorrent progress is keyed by Seerr's `downloadId`, the Radarr/Sonarr
  queue's `downloadId`, or the hash from the On Grab webhook — all torrent info
  hashes for qBittorrent downloads. If none is available (or the torrent is
  already removed from qBittorrent), progress falls back to the arr queue or
  Seerr's once-a-minute snapshot. Do not add fragile title/name matching as a
  fallback.
- Use `bot.seerr_public_url` / `_seerr_url(bot)` for anything user-facing;
  `bot.seerr_url` is the internal API endpoint and may not be reachable by users.
- Keep `AGENTS.md` and `.env.example` in sync when adding config.
- Never commit `.env` or credentials.

## Recent fork history

| PR | Merge commit | Summary |
| --- | --- | --- |
| #1 | `d0f7ee8` | Public request flow, Seerr permission fix via `X-API-User`, PostgreSQL, env config, no-auth dashboard, command controls |
| #2 | `61c9c72` | Admin bulk linking from Seerr + manual bulk mappings |
| #3 | `9be9f3a` | Import every Discord ID per Seerr user |
| #4 | `b4cae29` | DM all linked Discord IDs for external Seerr requests |
| #5 | `7c76ed9` | Resolve external DM recipients at send time (IDs linked after adoption) |
| #6 | `8866c3d` | Notify-me subscriptions for existing requests + custom bot status |

## Making changes

1. Fetch latest `fork/main` and branch from it.
2. Keep SQL portable across SQLite/PostgreSQL.
3. Add/update tests for behavior changes.
4. Run the SQLite suite, then the PostgreSQL integration test.
5. Update `.env.example`, README, and this file when behavior/config changes.
6. Push a branch, open a PR against `vember31/vaultrequestrr:main`, let CI pass,
   then merge.
