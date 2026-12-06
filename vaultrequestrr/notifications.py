"""Background poller that DMs requesters when their media lands or is declined.

Requests submitted through the bot are recorded at submit time (which is also
where we capture the title — the Seerr request payload doesn't include one).
Requests made outside the bot (e.g. the Seerr web UI) are *adopted* into the
same tracking table when their requester has linked their account: instantly
via the Seerr webhook, or discovered by the poller's external sweep. The poller
checks each not-yet-finalised request and notifies on the first transition to
available / declined, then stops tracking it.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace

import discord
from discord.ext import tasks

from . import brand_label
from .arr import ArrDownload, ArrError
from .presentation import seasons_label, title_link
from .qbittorrent import QBittorrentError, aggregate_progress
from .request_cards import sync_request_status
from .seerr import (
    ISSUE_RESOLVED,
    ISSUE_TYPE_LABELS,
    REQUEST_APPROVED,
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
    STATUS_PARTIALLY_AVAILABLE,
    PendingRequest,
    RequestInfo,
    SeerrError,
    format_quota_line,
)
from .store import TrackedIssue, TrackedRequest

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubscriptionResult:
    subscribed: int
    already_available: bool = False
    declined: bool = False

# Adaptive polling. Requests waiting for approval only need a status check
# every 30s. Once a request is approved we watch it at the live cadence for a
# short window so a fast grab can't start and finish between checks; after that
# they fall back to APPROVED_POLL_SECONDS. Active downloads are checked every
# 2s (qBittorrent/arr supply the live numbers). When nothing is in flight the
# poller relaxes to POLL_INTERVAL_SECONDS (600s by default) unless no webhook is
# configured, in which case it stays at a 120s discovery cadence so web-UI
# requests are still adopted.
PENDING_POLL_SECONDS = 30
APPROVED_POLL_SECONDS = 30
STARTING_POLL_SECONDS = 2
DOWNLOADING_POLL_SECONDS = 2
ACTIVE_POLL_SECONDS = 120
MIN_POLL_SECONDS = 2

# How long a newly submitted/approved request is checked every 2s to catch the
# grab before a fast download completes. Re-armed whenever Seerr reports a
# transition to approved (including via the webhook).
DOWNLOAD_WATCH_SECONDS = 15 * 60

# With a qBittorrent/Radarr/Sonarr progress source configured, the loop still
# ticks every 2s while downloading, but Seerr only needs to supply
# request/media status (its queue snapshot refreshes once a minute anyway).
# Refresh it less often, with a tighter cadence while first watching for a grab.
SEERR_REFRESH_SECONDS = 30
SEERR_WATCH_REFRESH_SECONDS = 10

# The main loop may tick every 2s while downloading, but these side tasks do
# not need that frequency. Gate them independently so a tight request cadence
# doesn't hammer Seerr's request list, issues or arr queue.
EXTERNAL_SYNC_SECONDS = 120
ISSUE_POLL_SECONDS = 60
REGRAB_POLL_SECONDS = 30

# Re-grab import watching: give the download client a moment to surface the
# queue item before judging, and only call a re-grab dead once the queue has
# been empty with no file for a while (covers post-download import lag).
REGRAB_QUEUE_GRACE_SECONDS = 120
REGRAB_FAIL_SECONDS = 15 * 60

# External-request discovery: high-water mark (newest createdAt adopted so far)
# persisted in app_settings, and page limits for each sweep of GET /request.
EXTERNAL_CURSOR_KEY = "external_requests_cursor"
EXTERNAL_PAGE_SIZE = 100
EXTERNAL_MAX_PAGES = 5


def _parse_tracked_seasons(seasons: str | None) -> list[int]:
    """Season numbers from a TrackedRequest.seasons string, or [] for "all"/none."""
    if not seasons or seasons == "all":
        return []
    numbers: list[int] = []
    for part in seasons.split(","):
        part = part.strip()
        if part.isdigit():
            numbers.append(int(part))
    return numbers


def _request_available(tracked: TrackedRequest, info: RequestInfo) -> bool:
    """Whether a tracked request's content has landed and should trigger a DM.

    The show-level ``media_status`` is only a rollup: for TV, PARTIALLY_AVAILABLE
    means *some* season is present, not necessarily the requested one. So when a
    request targets specific seasons we consult the per-season status instead —
    otherwise a season that was already on the server (e.g. an existing S4) would
    make a brand-new S1 request report "available" on the very next poll.
    """
    if info.media_status == STATUS_AVAILABLE:
        return True
    if tracked.media_type != "tv":
        return False

    wanted = _parse_tracked_seasons(tracked.seasons)
    if wanted and info.season_status:
        landed = (STATUS_AVAILABLE, STATUS_PARTIALLY_AVAILABLE)
        return all(info.season_status.get(n) in landed for n in wanted)

    # "All seasons" (or no per-season detail): fall back to the show-level rollup,
    # where partial availability means content has started landing.
    return info.media_status == STATUS_PARTIALLY_AVAILABLE


class NotificationService:
    def __init__(self, bot) -> None:  # type: ignore[no-untyped-def]
        self.bot = bot
        # Start tight; the first poll re-evaluates and relaxes if a webhook exists.
        self._loop = tasks.loop(seconds=self._floor(ACTIVE_POLL_SECONDS))(self._poll)
        self._loop.before_loop(self._before_loop)
        # Side-task schedules, independent of the request-status tick. Start
        # due so the first poll always runs each one.
        self._last_external_sync = float("-inf")
        self._last_issue_poll = float("-inf")
        self._last_regrab_poll = float("-inf")
        # Per-request Seerr snapshots used while qBittorrent supplies the live
        # progress. Without a qBittorrent client these stay empty and every
        # check polls Seerr as before.
        self._last_info: dict[int, RequestInfo] = {}
        self._last_seerr_poll: dict[int, float] = {}
        # Requests recently submitted/approved are watched at 2s until this
        # monotonic deadline so a quick grab isn't missed between 30s checks.
        self._download_watch: dict[int, float] = {}
        # qBittorrent hashes supplied by Radarr/Sonarr's On Grab webhook. They
        # let the first 2s check query the torrent before Seerr (or even the
        # arr queue) has reported it.
        self._download_seeds: dict[int, str] = {}

    def start(self) -> None:
        if not self._loop.is_running():
            self._loop.start()

    def stop(self) -> None:
        self._loop.cancel()

    async def _before_loop(self) -> None:
        await self.bot.wait_until_ready()

    # -- fast download watch -----------------------------------------------

    def watch_download(self, request_id: int) -> None:
        """Watch a freshly submitted/approved request at the live cadence.

        Seerr's queue snapshot refreshes once a minute, so a short download can
        otherwise start and finish between two 30s pending checks. Arming the
        watch wakes the poller immediately (2s) until a queue item is seen; the
        transition to "downloading" keeps the tight cadence until it finishes.
        """
        request_id = int(request_id)
        self._download_watch[request_id] = (
            time.monotonic() + DOWNLOAD_WATCH_SECONDS
        )
        if self._loop.is_running():
            self._loop.change_interval(seconds=STARTING_POLL_SECONDS)

    def _watching(self, request_id: int) -> bool:
        until = self._download_watch.get(request_id)
        return until is not None and until > time.monotonic()

    def _prune_watches(self, active: list[TrackedRequest]) -> None:
        now = time.monotonic()
        by_id = {tracked.request_id: tracked for tracked in active}
        for request_id in list(self._download_watch):
            tracked = by_id.get(request_id)
            expired = self._download_watch[request_id] <= now
            if tracked is None or expired:
                self._download_watch.pop(request_id, None)
                # Keep the webhook seed while a long download is still active;
                # otherwise a grab that never materialised would keep querying
                # qBittorrent with a stale hash forever.
                if tracked is None or tracked.download_state != "downloading":
                    self._download_seeds.pop(request_id, None)

    async def arr_event(
        self,
        *,
        media_type: str,
        tmdb_id: int,
        seasons: list[int] | None = None,
        download_id: str | None = None,
        event_type: str = "Grab",
    ) -> None:
        """Handle a Radarr/Sonarr webhook for one movie/series.

        On Grab, arm the 2s watch and (when the payload has one) seed the
        qBittorrent hash so the first check can read live progress. On Import,
        just force a status check — Seerr/Plex may need a moment to catch up.
        """
        try:
            pending = await self.bot.store.pending_tracked()
        except Exception:  # noqa: BLE001 - a bad webhook must not break the poller
            logger.exception("Failed to load pending requests for arr webhook")
            return

        grabbed = event_type.strip().lower() == "grab"
        wanted_seasons = set(seasons or [])
        matched: list[int] = []
        for tracked in pending:
            if tracked.media_type != media_type or tracked.tmdb_id != int(tmdb_id):
                continue
            if media_type == "tv" and wanted_seasons:
                requested = set(_parse_tracked_seasons(tracked.seasons))
                if requested and not requested.intersection(wanted_seasons):
                    continue
            if grabbed:
                self.watch_download(tracked.request_id)
                if download_id:
                    self._download_seeds[tracked.request_id] = download_id
            matched.append(tracked.request_id)

        for request_id in matched:
            try:
                await self.check_request(request_id)
            except Exception:  # noqa: BLE001 - one request can't stall the rest
                logger.exception(
                    "Error checking request %s from arr webhook", request_id
                )

    # -- adaptive cadence --------------------------------------------------

    def _floor(self, seconds: int) -> int:
        return max(seconds, MIN_POLL_SECONDS)

    async def _target_interval(self) -> int:
        """2s while watching/downloading, 30s while waiting on Seerr.

        Status webhooks only fire on transitions; they don't continuously carry
        download progress, so in-flight requests must keep polling even when a
        webhook is configured.
        """
        backstop = self._floor(self.bot.config.poll_interval_seconds)
        try:
            active = await self.bot.store.pending_tracked()
        except Exception:  # noqa: BLE001 - never let cadence logic break the poll
            active = []
        if active:
            self._prune_watches(active)
            if any(
                tracked.download_state == "downloading" for tracked in active
            ):
                return DOWNLOADING_POLL_SECONDS
            if any(
                self._watching(tracked.request_id)
                and tracked.request_status != REQUEST_PENDING
                and tracked.download_state != "finished"
                for tracked in active
            ):
                return STARTING_POLL_SECONDS
            if any(
                tracked.request_status == REQUEST_APPROVED
                and tracked.download_state != "finished"
                for tracked in active
            ):
                return APPROVED_POLL_SECONDS
            return PENDING_POLL_SECONDS
        try:
            has_webhook = bool(await self.bot.effective_webhook_secret())
        except Exception:  # noqa: BLE001 - never let cadence logic break the poll
            has_webhook = False
        if not has_webhook:
            # Polling is the only way to discover web-UI requests.
            return min(backstop, self._floor(ACTIVE_POLL_SECONDS))
        return backstop

    async def _adapt_interval(self) -> None:
        target = await self._target_interval()
        if round(self._loop.seconds or 0) != target:
            self._loop.change_interval(seconds=target)
            logger.debug("Poll cadence set to %ds (webhook backstop adapts)", target)

    # -- approvals ---------------------------------------------------------

    async def notify_pending_approval(
        self,
        request_id: int,
        *,
        media_type: str | None,
        tmdb_id: int | None,
        title: str | None,
        requester_label: str | None,
        seasons: str | None,
    ) -> None:
        """Announce a request awaiting approval: DM each admin and post to the channel."""
        from .approvals import build_approval_embeds, build_approval_view

        embeds = await build_approval_embeds(
            self.bot,
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=title,
            requester_label=requester_label,
            seasons=seasons,
        )
        await self._broadcast(
            embeds,
            lambda: build_approval_view(request_id),
            recipient_ids=await self.bot.admin_ids(),
            channel_id=await self.bot.approvals_channel_id(),
        )

    async def notify_issue_filed(
        self,
        issue_id: int,
        *,
        media_type: str | None,
        tmdb_id: int | None,
        title: str | None,
        issue_type: int | None,
        reporter_label: str | None,
        season: int | None,
        episode: int | None,
        message: str | None,
    ) -> None:
        """Announce a freshly reported issue: DM each admin and post to the channel."""
        from .issue_actions import build_issue_embeds, build_issue_view

        embeds = await build_issue_embeds(
            self.bot,
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=title,
            issue_type=issue_type,
            reporter_label=reporter_label,
            season=season,
            episode=episode,
            message=message,
        )
        sent = await self._broadcast(
            embeds,
            lambda: build_issue_view(issue_id),
            recipient_ids=await self.bot.issue_notify_ids(),
            channel_id=await self.bot.issues_channel_id(),
        )
        await self._record_issue_messages(issue_id, sent)

    async def _broadcast(self, embeds, make_view, *, recipient_ids, channel_id) -> list:  # type: ignore[no-untyped-def]
        """DM each recipient and post to the channel; a fresh view per send.

        Returns the messages that were actually sent, so issue cards can be
        tracked and later edited in sync (see ``issue_actions.sync_issue_cards``).
        """
        sent = []
        for user_id in recipient_ids:
            try:
                user = await self.bot.fetch_user(user_id)
            except (discord.NotFound, discord.HTTPException, ValueError) as exc:
                logger.warning("Could not resolve recipient %s: %s", user_id, exc)
                continue
            try:
                sent.append(await user.send(embeds=embeds, view=make_view()))
            except discord.Forbidden:
                logger.info("Recipient %s has DMs disabled; skipping", user_id)
            except discord.HTTPException as exc:
                logger.warning("Failed to DM recipient %s: %s", user_id, exc)

        if channel_id is not None:
            try:
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(
                    channel_id
                )
                sent.append(await channel.send(embeds=embeds, view=make_view()))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Could not post to channel %s: %s", channel_id, exc)
        return sent

    async def _record_issue_messages(self, issue_id: int, messages: list) -> None:
        """Remember each card copy so later outcomes can be synced onto it."""
        for msg in messages:
            channel_id = getattr(getattr(msg, "channel", None), "id", None)
            message_id = getattr(msg, "id", None)
            if not isinstance(channel_id, int) or not isinstance(message_id, int):
                continue
            try:
                await self.bot.store.add_issue_message(issue_id, channel_id, message_id)
            except Exception:  # noqa: BLE001 - tracking is best-effort
                logger.debug(
                    "Could not record card copy for issue %s", issue_id, exc_info=True
                )

    # -- targeted checks (used by the Seerr webhook for instant delivery) ----

    async def check_request(self, request_id: int) -> None:
        """Re-check a single tracked request now (webhook-triggered).

        Requests we aren't tracking yet — made in the Seerr web UI rather than
        through the bot — get adopted first, when their requester has linked
        their account. Reuses the same finalisation path as the poller, so it's
        idempotent against the notified_* flags.
        """
        tracked = await self.bot.store.get_tracked(request_id)
        if tracked is None:
            tracked = await self._adopt_request(request_id)
        if tracked is None:
            return
        await self._check_one(tracked, force=True)

    # -- subscriptions to existing requests --------------------------------

    async def subscribe(
        self,
        discord_id: str,
        media_type: str,
        tmdb_id: int,
        title: str | None,
        seasons: list[int] | str | None,
    ) -> SubscriptionResult:
        """Add a Discord user to the notification recipients of an existing request.

        This is what the “Notify me” button uses when a title/season is already
        requested. The existing request is tracked (or adopted) so the normal
        poller handles the availability/decline DM.
        """
        refs = await self.bot.seerr.get_media_requests(media_type, tmdb_id)
        active = [
            ref
            for ref in refs
            if ref.status in (REQUEST_PENDING, REQUEST_APPROVED)
        ]
        if media_type == "tv" and seasons not in (None, "all"):
            wanted = set(seasons)  # type: ignore[arg-type]
            active = [
                ref
                for ref in active
                if not ref.seasons or wanted.intersection(ref.seasons)
            ]

        subscribed = 0
        already_available = False
        declined = False
        for ref in active:
            tracked = await self.bot.store.get_tracked(ref.id)
            if tracked is not None:
                if tracked.notified_available:
                    already_available = True
                    continue
                if tracked.notified_declined:
                    declined = True
                    continue
            else:
                links = []
                if ref.requested_by_id is not None:
                    links = await self.bot.store.list_by_seerr_user(
                        ref.requested_by_id
                    )
                if links:
                    primary = links[0].discord_id
                    owner_ids = [link.discord_id for link in links]
                else:
                    # The original requester isn't linked (or Seerr didn't tell
                    # us who it was). Use the subscriber as the track owner so
                    # the poller has someone to resolve quota/links against.
                    primary = discord_id
                    owner_ids = [discord_id]

                tracked_seasons = None
                if media_type == "tv":
                    tracked_seasons = (
                        ",".join(str(number) for number in ref.seasons)
                        if ref.seasons
                        else "all"
                    )
                await self.bot.store.add_tracked_request(
                    ref.id,
                    primary,
                    media_type,
                    tmdb_id,
                    title,
                    tracked_seasons,
                    source="seerr",
                    discord_ids=owner_ids,
                )

            await self.bot.store.add_request_subscriber(ref.id, discord_id)
            subscribed += 1

        return SubscriptionResult(
            subscribed=subscribed,
            already_available=already_available,
            declined=declined,
        )

    # -- external (web-UI) requests ----------------------------------------

    async def _adopt_request(self, request_id: int) -> TrackedRequest | None:
        """Start tracking a request that was made outside the bot.

        Returns the new tracked row, or None when external tracking is off,
        the request can't be fetched, or the requester never linked a Discord
        account (there's nobody to DM).
        """
        if not self.bot.runtime.track_external_requests:
            return None
        try:
            info = await self.bot.seerr.get_request(request_id)
        except SeerrError as exc:
            logger.debug("Could not fetch request %s for adoption: %s", request_id, exc)
            return None
        if info is None or info.requested_by_id is None or info.media_type not in ("movie", "tv"):
            return None
        links = await self.bot.store.list_by_seerr_user(info.requested_by_id)
        if not links:
            return None
        link = links[0]
        recipients = [candidate.discord_id for candidate in links]
        seasons = None
        if info.media_type == "tv":
            seasons = ",".join(str(n) for n in sorted(info.requested_seasons)) or "all"
        title = None
        if info.tmdb_id is not None:
            title = await self.bot.seerr.get_title(info.media_type, info.tmdb_id)
        await self.bot.store.add_tracked_request(
            request_id,
            link.discord_id,
            info.media_type,
            info.tmdb_id,
            title,
            seasons,
            source="seerr",
            discord_ids=recipients,
        )
        logger.info(
            "Adopted external request %s (%s) for Discord users %s",
            request_id, title or info.tmdb_id, ", ".join(recipients),
        )
        return await self.bot.store.get_tracked(request_id)

    async def _sync_external_requests(self) -> None:
        """Discover requests made outside the bot and adopt them for tracking.

        Sweeps GET /request (newest first) down to the persisted cursor. The
        very first sweep is a backfill: requests already available or declined
        are adopted pre-notified, so enabling the feature records history
        without blasting DMs for media that landed long ago.
        """
        if not self.bot.runtime.track_external_requests:
            return
        store = self.bot.store
        cursor = await store.get_setting(EXTERNAL_CURSOR_KEY)
        backfill = cursor is None
        newest = cursor
        caught_up = False
        for page in range(EXTERNAL_MAX_PAGES):
            try:
                batch = await self.bot.seerr.list_requests(
                    take=EXTERNAL_PAGE_SIZE, skip=page * EXTERNAL_PAGE_SIZE
                )
            except SeerrError as exc:
                logger.debug("Could not list requests for external sync: %s", exc)
                return
            for req in batch:
                created = req.created_at or ""
                if newest is None or created > newest:
                    newest = created
                if cursor is not None and created <= cursor:
                    caught_up = True
                    break
                try:
                    await self._adopt_listed(req, backfill=backfill)
                except Exception:  # noqa: BLE001 - one bad request can't stall the sweep
                    logger.exception("Error adopting external request %s", req.id)
            if caught_up or len(batch) < EXTERNAL_PAGE_SIZE:
                break
        if newest and newest != cursor:
            await store.set_setting(EXTERNAL_CURSOR_KEY, newest)

    async def _adopt_listed(self, req: PendingRequest, *, backfill: bool) -> None:
        """Adopt one listed request, when its requester is linked and it's new."""
        if req.id is None or req.requested_by_id is None:
            return
        if req.media_type not in ("movie", "tv"):
            return
        store = self.bot.store
        if await store.get_tracked(req.id) is not None:
            return  # bot-submitted, or already adopted (e.g. via the webhook)
        links = await store.list_by_seerr_user(req.requested_by_id)
        if not links:
            return
        link = links[0]
        recipients = [candidate.discord_id for candidate in links]
        seasons = None
        if req.media_type == "tv":
            seasons = ",".join(str(n) for n in sorted(req.seasons)) or "all"
        title = None
        if req.tmdb_id is not None:
            title = await self.bot.seerr.get_title(req.media_type, req.tmdb_id)
        # Backfilled terminal states are adopted pre-notified. That includes
        # PARTIALLY_AVAILABLE shows: the partial content may predate the
        # request, and a wrong "now available" DM is worse than a missing one.
        already_available = backfill and req.media_status in (
            STATUS_AVAILABLE,
            STATUS_PARTIALLY_AVAILABLE,
        )
        already_declined = backfill and req.request_status == REQUEST_DECLINED
        await store.add_tracked_request(
            req.id,
            link.discord_id,
            req.media_type,
            req.tmdb_id,
            title,
            seasons,
            source="seerr",
            notified_available=already_available,
            notified_declined=already_declined,
            discord_ids=recipients,
        )
        logger.info(
            "Adopted external request %s (%s) for Discord users %s%s",
            req.id, title or req.tmdb_id, ", ".join(recipients),
            " [backfill]" if backfill else "",
        )

    async def check_issue(self, issue_id: int) -> None:
        """Re-check a single tracked issue now (webhook-triggered)."""
        tracked = await self.bot.store.get_tracked_issue(issue_id)
        if tracked is None or tracked.notified_resolved:
            return
        try:
            live = await self.bot.seerr.list_issues()
        except SeerrError as exc:
            logger.debug("Could not refresh issue %s: %s", issue_id, exc)
            return
        status = {issue.id: issue.status for issue in live}.get(issue_id)
        if status is not None:
            await self._apply_issue_status(tracked, status)

    async def _poll(self) -> None:
        now = time.monotonic()

        # Discover web-UI requests first so a newly adopted one gets checked
        # (and possibly DMed) in this same cycle. The main loop may be running
        # every 2s during a download, so this sweep is gated separately.
        if now - self._last_external_sync >= EXTERNAL_SYNC_SECONDS:
            self._last_external_sync = now
            try:
                await self._sync_external_requests()
            except Exception:  # noqa: BLE001 - never let the loop die
                logger.exception("Failed to sync external requests")

        try:
            pending = await self.bot.store.pending_tracked()
        except Exception:  # noqa: BLE001 - never let the loop die
            logger.exception("Failed to load pending tracked requests")
            return

        self._prune_info_cache(pending)
        for tracked in pending:
            try:
                await self._check_one(tracked)
            except Exception:  # noqa: BLE001
                logger.exception("Error checking tracked request %s", tracked.request_id)

        if now - self._last_issue_poll >= ISSUE_POLL_SECONDS:
            self._last_issue_poll = now
            try:
                await self._poll_issues()
            except Exception:  # noqa: BLE001
                logger.exception("Failed to poll tracked issues")

        if now - self._last_regrab_poll >= REGRAB_POLL_SECONDS:
            self._last_regrab_poll = now
            try:
                await self._poll_regrabs()
            except Exception:  # noqa: BLE001
                logger.exception("Failed to poll in-flight re-grabs")

        try:
            await self._adapt_interval()
        except Exception:  # noqa: BLE001
            logger.exception("Failed to adapt poll cadence")

    def _forget_info(self, request_id: int) -> None:
        """Drop cached Seerr status for a request that is no longer pending."""
        self._last_info.pop(request_id, None)
        self._last_seerr_poll.pop(request_id, None)
        self._download_watch.pop(request_id, None)
        self._download_seeds.pop(request_id, None)

    def _prune_info_cache(self, pending: list[TrackedRequest]) -> None:
        active = {tracked.request_id for tracked in pending}
        for request_id in list(self._last_info):
            if request_id not in active:
                self._forget_info(request_id)
        for request_id in list(self._download_watch):
            if request_id not in active:
                self._download_watch.pop(request_id, None)
                self._download_seeds.pop(request_id, None)
        for request_id in list(self._download_seeds):
            if request_id not in active:
                self._download_seeds.pop(request_id, None)

    async def _refresh_info(
        self, tracked: TrackedRequest, *, force: bool
    ) -> RequestInfo | None:
        """Return the Seerr snapshot, reusing it while qBittorrent is live.

        Seerr's queue snapshot only changes once a minute, so with a qBittorrent
        client configured there is no point asking Seerr every 2 seconds. A
        webhook-triggered check passes ``force=True`` to bypass the cache.
        """
        qbittorrent = getattr(self.bot, "qbittorrent", None)
        cached = self._last_info.get(tracked.request_id)
        refresh_seconds = (
            SEERR_WATCH_REFRESH_SECONDS
            if self._watching(tracked.request_id)
            and tracked.download_state != "downloading"
            else SEERR_REFRESH_SECONDS
        )
        if (
            qbittorrent is not None
            and not force
            and cached is not None
            and time.monotonic()
            - self._last_seerr_poll.get(tracked.request_id, float("-inf"))
            < refresh_seconds
        ):
            return cached

        try:
            info = await self.bot.seerr.get_request(tracked.request_id)
        except SeerrError as exc:
            if "404" in str(exc):  # request deleted in Seerr — stop tracking
                await self.bot.store.remove_tracked(tracked.request_id)
                self._forget_info(tracked.request_id)
            elif cached is not None:
                # A transient Seerr failure shouldn't lose live progress.
                logger.debug(
                    "Could not refresh request %s; using cached status: %s",
                    tracked.request_id,
                    exc,
                )
                return cached
            else:
                logger.debug(
                    "Could not refresh request %s: %s", tracked.request_id, exc
                )
            return None

        if qbittorrent is not None:
            self._last_info[tracked.request_id] = info
            self._last_seerr_poll[tracked.request_id] = time.monotonic()
        return info

    async def _apply_live_progress(self, info: RequestInfo) -> RequestInfo:
        """Replace Seerr's stale queue numbers with qBittorrent's live ones."""
        qbittorrent = getattr(self.bot, "qbittorrent", None)
        if qbittorrent is None or not info.download_ids:
            return info
        try:
            torrents = await qbittorrent.torrents(info.download_ids)
        except QBittorrentError as exc:
            logger.debug(
                "Could not read qBittorrent progress for request %s: %s",
                info.id,
                exc,
            )
            return info
        progress = aggregate_progress(torrents)
        if progress is None:
            # The torrent may already have been removed after import; keep
            # Seerr's snapshot as the fallback.
            return info
        return replace(
            info,
            download_percent=progress.percent,
            download_eta=progress.eta,
            download_size=progress.total_bytes,
            download_left=progress.left_bytes,
            download_speed=progress.speed_bps,
            download_torrents=progress.torrent_count,
            downloading=progress.downloading,
            download_finished=progress.finished,
        )

    async def _arr_progress(
        self, tracked: TrackedRequest
    ) -> ArrDownload | None:
        """Read the arr queue directly while a request is starting/downloading.

        Seerr's Download Sync snapshot only refreshes once a minute, so a quick
        grab can be reported as already finished by the time the bot sees it.
        The arr queue has the item the moment Radarr/Sonarr grabs, letting the
        card switch to Downloading (and get the torrent hash for qBittorrent)
        immediately. Returns ``None`` when no arr connection is available or
        the title has no matching queue item.
        """
        arr = getattr(self.bot, "arr", None)
        download_progress = getattr(arr, "download_progress", None)
        if download_progress is None or tracked.tmdb_id is None:
            return None
        # Poll the queue for approved requests too (they fall back to the 30s
        # cadence), so a grab that starts after the 15-minute watch window is
        # still picked up directly instead of waiting for Seerr's snapshot.
        if tracked.request_status == REQUEST_PENDING:
            return None
        try:
            return await download_progress(
                tracked.media_type,
                tracked.tmdb_id,
                seasons=_parse_tracked_seasons(tracked.seasons),
            )
        except (ArrError, SeerrError) as exc:
            logger.debug(
                "Could not read arr queue for request %s: %s",
                tracked.request_id,
                exc,
            )
            return None

    @staticmethod
    def _merge_arr_progress(info: RequestInfo, arr: ArrDownload) -> RequestInfo:
        """Overlay live arr-queue numbers onto Seerr's slower snapshot."""
        if arr.finished:
            downloading = False
            download_finished = True
        elif arr.downloading:
            downloading = True
            download_finished = False
        else:
            # Queued at 0%: keep whatever Seerr already knew.
            downloading = info.downloading
            download_finished = info.download_finished
        return replace(
            info,
            download_ids=arr.download_ids or info.download_ids,
            download_percent=(
                arr.percent if arr.percent is not None else info.download_percent
            ),
            download_eta=arr.eta or info.download_eta,
            download_size=(
                arr.total_bytes
                if arr.total_bytes is not None
                else info.download_size
            ),
            download_left=(
                arr.left_bytes
                if arr.left_bytes is not None
                else info.download_left
            ),
            download_torrents=arr.torrent_count or info.download_torrents,
            downloading=downloading,
            download_finished=download_finished,
        )

    async def _check_one(
        self, tracked: TrackedRequest, *, force: bool = False
    ) -> None:
        runtime = self.bot.runtime
        previous_request_status = tracked.request_status
        info = await self._refresh_info(tracked, force=force)
        if info is None:
            return
        # A Radarr/Sonarr Grab webhook can hand us the torrent hash before
        # Seerr or the arr queue has it. Use it for the first qBittorrent check.
        seed = self._download_seeds.get(tracked.request_id)
        if seed is not None:
            if (
                self._watching(tracked.request_id)
                or tracked.download_state == "downloading"
            ):
                if seed not in info.download_ids:
                    info = replace(info, download_ids=(seed, *info.download_ids))
            else:
                self._download_seeds.pop(tracked.request_id, None)
        # A transition to approved is the earliest reliable "a grab is coming"
        # signal; arm the 2s watch before looking at the queue so the next
        # check catches the release leaving the arr.
        if (
            info.request_status == REQUEST_APPROVED
            and previous_request_status != REQUEST_APPROVED
        ):
            self.watch_download(tracked.request_id)
        arr_progress = await self._arr_progress(tracked)
        if arr_progress is not None:
            info = self._merge_arr_progress(info, arr_progress)
        info = await self._apply_live_progress(info)

        # Declined takes priority over availability.
        if info.request_status == REQUEST_DECLINED:
            if runtime.notify_on_declined and not tracked.notified_declined:
                await self._dm(tracked, available=False)
            await self.bot.store.mark_tracked(
                tracked.request_id,
                request_status=info.request_status,
                notified_declined=True,  # finalise either way so we stop polling it
            )
            await sync_request_status(
                self.bot,
                tracked.request_id,
                request_status=info.request_status,
                media_status=info.media_status,
            )
            self._forget_info(tracked.request_id)
            return

        if _request_available(tracked, info):
            if runtime.notify_on_available and not tracked.notified_available:
                await self._dm(tracked, available=True)
            await self.bot.store.mark_tracked(
                tracked.request_id,
                media_status=info.media_status,
                notified_available=True,
            )
            await sync_request_status(
                self.bot,
                tracked.request_id,
                request_status=info.request_status,
                media_status=info.media_status,
                available=True,
            )
            self._forget_info(tracked.request_id)
            return

        # Still in flight — just record the latest status. Only edit the card
        # when something changed, but keep refreshing while downloading so the
        # percent and ETA stay current.
        status_changed = (
            tracked.request_status != info.request_status
            or tracked.media_status != info.media_status
        )
        previous_state = tracked.download_state
        if info.downloading and info.request_status != REQUEST_PENDING:
            download_state = "downloading"
        elif (
            info.download_finished
            or previous_state in ("downloading", "finished")
        ) and info.request_status != REQUEST_PENDING:
            # The queue item disappearing after an active download means the
            # bytes landed; Seerr/Plex still needs to catch up to AVAILABLE.
            download_state = "finished"
        else:
            download_state = None
        state_changed = download_state != previous_state
        downloading = download_state == "downloading"
        download_finished = download_state == "finished"
        if download_finished:
            # Nothing left to watch; don't keep the poller at 2s while the
            # card waits for Seerr/Plex to report availability.
            self._download_watch.pop(tracked.request_id, None)
            self._download_seeds.pop(tracked.request_id, None)
        if status_changed or state_changed:
            await self.bot.store.mark_tracked(
                tracked.request_id,
                request_status=info.request_status,
                media_status=info.media_status,
                download_state=download_state,
            )
        if status_changed or state_changed or downloading:
            await sync_request_status(
                self.bot,
                tracked.request_id,
                request_status=info.request_status,
                media_status=info.media_status,
                downloading=downloading,
                download_finished=download_finished,
                download_percent=info.download_percent,
                download_eta=info.download_eta,
                download_size=info.download_size,
                download_left=info.download_left,
                download_speed=info.download_speed,
                download_torrents=info.download_torrents,
            )

    # -- issues ------------------------------------------------------------

    async def _poll_issues(self) -> None:
        pending = await self.bot.store.pending_issues()
        if not pending:
            return

        try:
            live = await self.bot.seerr.list_issues()
        except SeerrError as exc:
            logger.debug("Could not refresh issues: %s", exc)
            return
        status_by_id = {issue.id: issue.status for issue in live}

        for tracked in pending:
            status = status_by_id.get(tracked.issue_id)
            if status is not None:
                await self._apply_issue_status(tracked, status)

    async def _apply_issue_status(self, tracked: TrackedIssue, status: int) -> None:
        """Finalise a tracked issue: DM on first resolution, else keep status fresh."""
        if status != ISSUE_RESOLVED:
            if status != tracked.status:
                await self.bot.store.mark_issue(tracked.issue_id, status=status)
            return

        if self.bot.runtime.notify_on_issue_resolved and not tracked.notified_resolved:
            await self._dm_issue_resolved(tracked)
        await self.bot.store.mark_issue(
            tracked.issue_id, status=ISSUE_RESOLVED, notified_resolved=True
        )

    # -- re-grab import watching -------------------------------------------

    async def _poll_regrabs(self) -> None:
        """Finalise in-flight re-grabs: resolve on import, flag dead downloads.

        A Re-grab click only pushes a release to the download client. The issue
        must stay open until the replacement actually lands, so each poll checks
        the arr queue/file state for every issue whose re-grab hasn't imported.
        """
        for tracked in await self.bot.store.issues_awaiting_import():
            try:
                await self._check_regrab(tracked)
            except Exception:  # noqa: BLE001 - one bad issue can't stall the rest
                logger.exception("Error checking re-grab for issue %s", tracked.issue_id)

    async def _check_regrab(self, tracked: TrackedIssue) -> None:
        from .issue_actions import age_seconds

        elapsed = age_seconds(tracked.regrab_at)
        if elapsed < REGRAB_QUEUE_GRACE_SECONDS:
            return  # the download client may not have picked the grab up yet

        try:
            detail = await self.bot.arr.media_detail(
                tracked.media_type,
                tracked.tmdb_id,
                season=tracked.problem_season,
                episode=tracked.problem_episode,
            )
        except (ArrError, SeerrError) as exc:
            logger.debug(
                "Could not check re-grab for issue %s: %s", tracked.issue_id, exc
            )
            return

        if detail["queue"]:
            return  # still downloading/importing — keep waiting
        if detail["has_file"]:
            await self._finish_regrab(tracked)
        elif elapsed > REGRAB_FAIL_SECONDS:
            await self._fail_regrab(tracked)
        # else: brief window between queue removal and import — check next poll.

    async def _finish_regrab(self, tracked: TrackedIssue) -> None:
        """The replacement imported: resolve the issue and finalise every card."""
        from .issue_actions import sync_issue_cards

        try:
            await self.bot.seerr.update_issue_status(tracked.issue_id, resolved=True)
        except SeerrError as exc:
            logger.debug(
                "Imported but couldn't resolve issue %s in Seerr: %s",
                tracked.issue_id, exc,
            )
        # Reuses the normal resolution path: DMs the reporter once and marks
        # the tracked issue resolved + notified.
        await self._apply_issue_status(tracked, ISSUE_RESOLVED)
        await self.bot.store.mark_issue(tracked.issue_id, regrab_state="imported")

        release = f" (“{tracked.regrab_release}”)" if tracked.regrab_release else ""
        by = ""
        if tracked.regrab_by:  # a Discord id, or "dashboard" for web-started re-grabs
            by = (
                f" — started by <@{tracked.regrab_by}>"
                if tracked.regrab_by.isdigit()
                else f" — started via the {tracked.regrab_by}"
            )
        title = title_link(
            tracked.title or "the reported title",
            tracked.media_type,
            tracked.tmdb_id,
        )
        note = (
            f"🎯 Replacement{release} for **{title}** "
            f"downloaded & imported{by}. Issue resolved."
        )
        await sync_issue_cards(self.bot, tracked.issue_id, note)
        await self.bot.store.delete_issue_messages(tracked.issue_id)

    async def _fail_regrab(self, tracked: TrackedIssue) -> None:
        """The download vanished without importing: reopen the cards for a retry."""
        from .issue_actions import build_issue_view, sync_issue_cards

        await self.bot.store.mark_issue(tracked.issue_id, regrab_state="failed")

        title = title_link(
            tracked.title or "the reported title",
            tracked.media_type,
            tracked.tmdb_id,
        )
        note = (
            f"⚠️ The re-grabbed release for **{title}** left the download queue "
            "without importing — the download likely failed. The issue is still open."
        )
        await sync_issue_cards(self.bot, tracked.issue_id, note)

        embed = discord.Embed(
            title="⚠️ Re-grab failed",
            description=(
                f"{note}\nYou can retry the re-grab or resolve the issue manually."
            ),
            color=discord.Color.orange(),
        )
        embed.set_footer(text=brand_label())
        sent = await self._broadcast(
            [embed],
            lambda: build_issue_view(tracked.issue_id),
            recipient_ids=await self.bot.issue_notify_ids(),
            channel_id=await self.bot.issues_channel_id(),
        )
        await self._record_issue_messages(tracked.issue_id, sent)

    async def _dm_issue_resolved(self, tracked: TrackedIssue) -> None:
        try:
            user = await self.bot.fetch_user(int(tracked.discord_id))
        except (discord.NotFound, discord.HTTPException, ValueError) as exc:
            logger.warning("Could not resolve Discord user %s: %s", tracked.discord_id, exc)
            return

        title = title_link(
            tracked.title or "your reported title",
            tracked.media_type,
            tracked.tmdb_id,
        )
        label = ISSUE_TYPE_LABELS.get(tracked.issue_type or 0, "issue")
        heading = "🛠️ Issue resolved"
        description = (
            f"The **{label}** issue you reported for **{title}** has been marked resolved. "
            "If it's still happening, run `/issue` to report it again."
        )
        color = discord.Color.green()

        poster_url = None
        if tracked.tmdb_id is not None and tracked.media_type:
            try:
                poster_url = await self.bot.seerr.get_poster_url(
                    tracked.media_type, tracked.tmdb_id
                )
            except SeerrError:
                poster_url = None

        body = discord.Embed(title=heading, description=description, color=color)
        if poster_url:
            body.set_thumbnail(url=poster_url)
        body.set_footer(text=brand_label())

        try:
            await user.send(embeds=[body])
        except discord.Forbidden:
            logger.info("User %s has DMs disabled; skipping notification", tracked.discord_id)
        except discord.HTTPException as exc:
            logger.warning("Failed to DM user %s: %s", tracked.discord_id, exc)

    async def _dm(self, tracked: TrackedRequest, *, available: bool) -> None:
        title = title_link(
            tracked.title or "Your request",
            tracked.media_type,
            tracked.tmdb_id,
        )
        if tracked.media_type == "tv" and tracked.seasons:
            season_text = seasons_label(
                tracked.seasons, tracked.media_type, tracked.tmdb_id
            )
            if season_text:
                title = f"{title} ({season_text})"

        kind = "📺 TV show" if tracked.media_type == "tv" else "🎬 Movie"

        if available:
            heading = "✅ Now available"
            description = f"**{title}** is ready to watch — enjoy! 🍿"
            color = discord.Color.green()
        else:
            heading = "❌ Request declined"
            description = f"Your request for **{title}** was declined."
            color = discord.Color.red()

        # Cover art — fetch the poster for a richer DM (best-effort).
        poster_url = None
        if tracked.tmdb_id is not None:
            try:
                poster_url = await self.bot.seerr.get_poster_url(
                    tracked.media_type, tracked.tmdb_id
                )
            except SeerrError:
                poster_url = None

        body = discord.Embed(title=heading, description=description, color=color)
        if poster_url:
            body.set_thumbnail(url=poster_url)
        body.add_field(name="Type", value=kind, inline=True)

        # Remind them what's left in their quota (best-effort, when enabled).
        await self._add_quota_field(body, tracked)

        body.set_footer(text=brand_label())
        embeds = [body]

        recipients = await self.bot.store.list_tracked_request_recipients(
            tracked.request_id
        )
        # For web-UI requests, resolve the Seerr user's current links at DM time.
        # That way IDs imported after the request was adopted are included too.
        if tracked.source == "seerr":
            primary = await self.bot.store.get(tracked.discord_id)
            if primary is not None:
                links = await self.bot.store.list_by_seerr_user(primary.seerr_user_id)
                if links:
                    recipients = [link.discord_id for link in links]
        if not recipients:
            recipients = [tracked.discord_id]
        subscribers = await self.bot.store.list_request_subscribers(
            tracked.request_id
        )
        recipients = [*recipients, *subscribers]
        # A Seerr user can have several linked Discord accounts. Requests
        # adopted from the Seerr web UI DM all of them; bot-submitted requests
        # only have the original requester in this table. Explicit “Notify me”
        # subscribers are added to both.
        for discord_id in dict.fromkeys(recipients):
            try:
                user = await self.bot.fetch_user(int(discord_id))
            except (discord.NotFound, discord.HTTPException, ValueError) as exc:
                logger.warning(
                    "Could not resolve Discord user %s: %s", discord_id, exc
                )
                continue
            try:
                await user.send(embeds=embeds)
            except discord.Forbidden:
                logger.info(
                    "User %s has DMs disabled; skipping notification", discord_id
                )
            except discord.HTTPException as exc:
                logger.warning("Failed to DM user %s: %s", discord_id, exc)

    async def _add_quota_field(
        self, embed: discord.Embed, tracked: TrackedRequest
    ) -> None:
        """Append a remaining-quota reminder for the tracked media type, if enabled."""
        runtime = getattr(self.bot, "runtime", None)
        if not getattr(runtime, "show_quota_in_notifications", False):
            return
        try:
            link = await self.bot.store.get(tracked.discord_id)
            if link is None:
                return
            quota = await self.bot.seerr.get_quota(link.seerr_user_id)
        except SeerrError as exc:
            logger.debug("Could not load quota for DM to %s: %s", tracked.discord_id, exc)
            return

        status = quota.tv if tracked.media_type == "tv" else quota.movie
        label = "📺 TV quota" if tracked.media_type == "tv" else "🎬 Movie quota"
        embed.add_field(name=label, value=format_quota_line(status), inline=False)
