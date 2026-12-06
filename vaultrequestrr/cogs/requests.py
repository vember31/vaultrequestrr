"""Slash commands and interactive flow for requesting media via Seerr.

Flow:
  /movie or /tv  ->  search Seerr  ->  pick a result
                 ->  (TV) pick season(s)
                 ->  Request button  ->  link gate (first time only)
                 ->  submit request attributed to the user's Seerr id
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands

from .. import brand_label
from ..approvals import build_approval_embeds, build_approval_view
from ..linking import LinkStatus
from ..presentation import (
    rating_text,
    runtime_text,
    season_link,
    seasons_label,
    title_link,
    tmdb_url,
)
from ..request_cards import (
    remember_interaction_message,
    remember_request_message,
    request_status_display,
)
from ..seerr import (
    REQUEST_APPROVED,
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
    STATUS_PARTIALLY_AVAILABLE,
    STATUS_PENDING,
    STATUS_PROCESSING,
    MediaSummary,
    SearchResult,
    SeasonInfo,
    SeerrError,
    TvDetails,
    UserQuota,
    format_quota_line,
)

if TYPE_CHECKING:
    from ..bot import VaultRequestrr

logger = logging.getLogger(__name__)

MAX_SELECT_OPTIONS = 25
# Search results get a poster/metadata preview each, so page smaller than the
# 25-option Discord select limit. Eight embeds keeps a page scannable and leaves
# room under Discord's ten-embed message cap.
RESULTS_PER_PAGE = 8
INTERACTION_TIMEOUT = 180.0  # seconds before the ephemeral controls expire
# Search previews fetch full details (runtime, credits, ...) for one page at a
# time. Keep the fan-out modest and never let a slow lookup stall the picker.
SUMMARY_FETCH_CONCURRENCY = RESULTS_PER_PAGE
SUMMARY_FETCH_TIMEOUT = 5.0


class RequestCog(commands.Cog):
    def __init__(self, bot: "VaultRequestrr") -> None:
        self.bot = bot

    # -- slash commands ----------------------------------------------------

    @app_commands.command(name="movie", description="Request a movie via Seerr")
    @app_commands.describe(title="The movie title to search for")
    async def movie(self, interaction: discord.Interaction, title: str) -> None:
        await self._start_search(interaction, "movie", title)

    @app_commands.command(name="tv", description="Request a TV show via Seerr")
    @app_commands.describe(title="The TV show title to search for")
    async def tv(self, interaction: discord.Interaction, title: str) -> None:
        await self._start_search(interaction, "tv", title)

    @app_commands.command(
        name="anime", description="Request anime (routed to the anime library)"
    )
    @app_commands.describe(title="The anime title to search for")
    async def anime(self, interaction: discord.Interaction, title: str) -> None:
        # "anime" is a UI mode, not a real Seerr media type: it searches both
        # movies and series and routes each pick to the configured anime instance.
        await self._start_search(interaction, "anime", title, anime=True)

    @app_commands.command(name="linkstatus", description="Show your linked Plex/Seerr account")
    async def linkstatus(self, interaction: discord.Interaction) -> None:
        link = await self.bot.linker.get_link(str(interaction.user.id))
        if link is None:
            await interaction.response.send_message(
                "You're not linked yet. Make a request and you'll be prompted to link.",
                ephemeral=True,
            )
            return
        who = link.plex_username or link.email or f"user #{link.seerr_user_id}"
        await interaction.response.send_message(
            f"You're linked to Seerr account **{who}** (id `{link.seerr_user_id}`).",
            ephemeral=True,
        )

    @app_commands.command(name="unlink", description="Remove your Plex/Seerr account link")
    async def unlink(self, interaction: discord.Interaction) -> None:
        await self.bot.linker.unlink(str(interaction.user.id))
        await interaction.response.send_message(
            "Your account link has been removed. You'll be asked to link again on your next request.",
            ephemeral=True,
        )

    @app_commands.command(name="quota", description="Show your remaining Seerr request quota")
    async def quota(self, interaction: discord.Interaction) -> None:
        link = await self.bot.linker.get_link(str(interaction.user.id))
        if link is None:
            await interaction.response.send_message(
                "You're not linked yet. Make a request and you'll be prompted to link first.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            quota = await self.bot.seerr.get_quota(link.seerr_user_id)
        except SeerrError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return
        await interaction.followup.send(embed=_quota_embed(quota), ephemeral=True)

    @app_commands.command(
        name="myrequests", description="Show the status of your recent requests"
    )
    async def myrequests(self, interaction: discord.Interaction) -> None:
        link = await self.bot.linker.get_link(str(interaction.user.id))
        if link is None:
            await interaction.response.send_message(
                "You're not linked yet. Make a request and you'll be prompted to link first.",
                ephemeral=True,
            )
            return
        rows = await self.bot.store.list_tracked_for(str(interaction.user.id))
        if not rows:
            await interaction.response.send_message(
                "You haven't requested anything through me yet. Try `/movie` or `/tv`.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=_my_requests_embed(rows), ephemeral=True
        )

    @app_commands.command(
        name="pending", description="(Admin) Review and approve pending requests"
    )
    async def pending(self, interaction: discord.Interaction) -> None:
        if not await self.bot.is_admin(interaction.user.id):
            await interaction.response.send_message(
                "⛔ This command is for approvers only.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            requests = await self.bot.seerr.list_pending_requests()
        except SeerrError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return
        if not requests:
            await interaction.followup.send("Nothing pending — all caught up! 🎉", ephemeral=True)
            return

        # One actionable message per request (each carries its own approve/decline view).
        shown = requests[:MAX_SELECT_OPTIONS]
        await interaction.followup.send(
            f"**{len(requests)} request(s) awaiting approval**"
            + ("" if len(requests) <= len(shown) else f" (showing the oldest {len(shown)})"),
            ephemeral=True,
        )
        for req in shown:
            title = await self._resolve_pending_title(req)
            embeds = await build_approval_embeds(
                self.bot,
                media_type=req.media_type,
                tmdb_id=req.tmdb_id,
                title=title,
                requester_label=req.requested_by_name,
                seasons=",".join(str(s) for s in req.seasons) or None,
            )
            await interaction.followup.send(
                embeds=embeds, view=build_approval_view(req.id), ephemeral=True
            )

    async def _resolve_pending_title(self, req) -> str | None:  # type: ignore[no-untyped-def]
        """Prefer the locally stored title; fall back to a TMDB lookup."""
        tracked = await self.bot.store.get_tracked(req.id)
        if tracked is not None and tracked.title:
            return tracked.title
        if req.media_type and req.tmdb_id is not None:
            try:
                return await self.bot.seerr.get_title(req.media_type, req.tmdb_id)
            except SeerrError:
                return None
        return None

    # -- search entry point ------------------------------------------------

    async def _start_search(
        self, interaction: discord.Interaction, media_type: str, title: str,
        *, anime: bool = False,
    ) -> None:
        """Apply the link gate first, then run the search.

        Gating here (rather than at the Request button) means a user gets linked
        even when their search turns out to be already available — in which case
        the Request button is disabled and the old button-level gate never fired.
        """
        if self.bot.runtime.require_linking:
            link = await self.bot.linker.get_link(str(interaction.user.id))
            if link is None:
                # First interaction ever: link, then the modal continues the search.
                await interaction.response.send_modal(
                    PlexLinkModal(self, continue_search=(media_type, title, anime))
                )
                return
        await self._run_search(interaction, media_type, title, anime=anime)

    async def _run_search(
        self, interaction: discord.Interaction, media_type: str, title: str,
        *, anime: bool = False,
    ) -> None:
        """Search Seerr and show the result picker. Assumes the link gate passed."""
        if anime and await self.bot.anime_routing("tv") is None and await self.bot.anime_routing("movie") is None:
            await interaction.response.send_message(
                "🚧 Anime requests aren't set up yet. An admin can configure the anime "
                "Sonarr/Radarr instance on the dashboard's Settings page.",
                ephemeral=True,
            )
            return

        # PUBLIC_REQUEST_FLOW makes the search results and picker visible in the
        # channel. The request confirmation then edits this same public message.
        ephemeral = not getattr(self.bot.runtime, "public_request_flow", False)
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        try:
            if anime:
                # Anime can be a series or a film — search both and route per pick.
                tv_results = await self.bot.seerr.search(title, "tv")
                movie_results = await self.bot.seerr.search(title, "movie")
                results = tv_results + movie_results
            else:
                results = await self.bot.seerr.search(title, media_type)
        except SeerrError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=ephemeral)
            return

        if not results:
            if anime:
                noun = "anime"
            else:
                noun = "movies" if media_type == "movie" else "TV shows"
            await interaction.followup.send(
                f"No {noun} found for **{title}**.",
                ephemeral=ephemeral,
            )
            return

        view = ResultSelectView(self, media_type, results, anime=anime)
        # Enrich the first page before sending; later pages are loaded lazily
        # when the user navigates so a search never fetches all 50 results.
        await view.prepare_page()
        suffix = f" — {view.page_label()}" if len(results) > RESULTS_PER_PAGE else ""
        await interaction.followup.send(
            f"Found {len(results)} result(s) for **{title}**, pick one{suffix}:",
            embeds=view.preview_embeds(),
            view=view,
            ephemeral=ephemeral,
        )

    async def _has_active_request(self, media_type: str, tmdb_id: int) -> bool:
        """Whether Seerr has a real pending/approved request for this title.

        Media status alone is not enough: Seerr marks a title PROCESSING when
        Radarr/Sonarr has it monitored with no file, even if no Seerr request
        exists. A failed lookup must not block a legitimate request, so treat
        it as no known request and let Seerr decide.
        """
        try:
            refs = await self.bot.seerr.get_media_requests(media_type, tmdb_id)
        except SeerrError:
            return False
        return any(
            ref.status in (REQUEST_PENDING, REQUEST_APPROVED) for ref in refs
        )

    # -- request submission ------------------------------------------------

    async def handle_request(
        self,
        interaction: discord.Interaction,
        media_type: str,
        result: SearchResult,
        seasons: list[int] | str | None,
        *,
        anime: bool = False,
    ) -> None:
        """Entry from a Request button: apply the link gate, then submit."""
        discord_id = str(interaction.user.id)

        if self.bot.runtime.require_linking:
            link = await self.bot.linker.get_link(discord_id)
            if link is None:
                # Fallback gate: normally the user is linked at search time, but
                # this still covers require_linking being toggled on mid-session.
                await interaction.response.send_modal(
                    PlexLinkModal(self, continue_request=(media_type, result, seasons, anime))
                )
                return
            user_id = link.seerr_user_id
        else:
            user_id = self.bot.config.default_seerr_user_id

        # Deferred *update* (no new "thinking" message): we'll edit the picker
        # message in place with the result.
        await interaction.response.defer()
        await self._submit(interaction, media_type, result, seasons, user_id, anime=anime)

    async def _submit(
        self,
        interaction: discord.Interaction,
        media_type: str,
        result: SearchResult,
        seasons: list[int] | str | None,
        user_id: int | None,
        *,
        anime: bool = False,
    ) -> None:
        """Submit the request to Seerr. Assumes the interaction is deferred."""
        # Best-effort quota pre-check: catch an out-of-quota user before the API
        # rejects them, with a friendlier message. A lookup hiccup must never
        # block a legitimate request, so we fall through to the real submit.
        if user_id is not None:
            try:
                quota = await self.bot.seerr.get_quota(user_id)
                status = quota.tv if media_type == "tv" else quota.movie
                if not status.unlimited and (status.remaining or 0) <= 0:
                    label = "📺 TV" if media_type == "tv" else "🎬 Movie"
                    embed = discord.Embed(
                        title="⚠️ Out of quota",
                        description=(
                            f"You've used your {label} request quota.\n"
                            f"{format_quota_line(status)}"
                        ),
                        color=discord.Color.orange(),
                    )
                    await interaction.edit_original_response(
                        content=None, embed=embed, view=None
                    )
                    return
            except SeerrError:
                pass  # never block a request because the quota lookup failed

        # Anime requests get routed to the dedicated anime instance. If it isn't
        # configured for this media type, fall through to Seerr's default routing.
        override = await self.bot.anime_routing(media_type) if anime else None
        routed_anime = override is not None

        try:
            created = await self.bot.seerr.create_request(
                media_type,
                result.tmdb_id,
                user_id=user_id,
                seasons=seasons,
                **(override or {}),
            )
        except SeerrError as exc:
            # Keep the picker so the user can retry; report the error separately.
            await interaction.followup.send(
                f"⚠️ Couldn't submit the request: {exc}", ephemeral=True
            )
            return

        # Track it so the poller can DM this user when it lands or is declined.
        request_id = (created or {}).get("id")
        if request_id is not None:
            await self.bot.store.add_tracked_request(
                request_id=int(request_id),
                discord_id=str(interaction.user.id),
                media_type=media_type,
                tmdb_id=result.tmdb_id,
                title=result.title,
                seasons=_seasons_to_str(seasons),
            )
            # Start the 2s watch now: a request that auto-approves can hit the
            # download client before the next 30s poll would notice.
            watch_download = getattr(
                getattr(self.bot, "notifications", None), "watch_download", None
            )
            if watch_download is not None:
                watch_download(int(request_id))

        # Requests for users without auto-approve come back pending — ping the admins.
        pending = (created or {}).get("status") == REQUEST_PENDING
        if pending and request_id is not None:
            await self.bot.notifications.notify_pending_approval(
                int(request_id),
                media_type=media_type,
                tmdb_id=result.tmdb_id,
                title=result.title,
                requester_label=interaction.user.display_name,
                seasons=_seasons_to_str(seasons),
            )
            # Seerr ignores advanced routing overrides for non-advanced users.
            # Apply them with the admin key while the request is still pending.
            if override:
                await self._apply_pending_routing(
                    int(request_id), media_type, result, seasons, override, created
                )

        summary = await self._load_media_summary(media_type, result.tmdb_id)
        seerr_url = _seerr_url(self.bot)
        timezone_name = getattr(
            getattr(self.bot, "runtime", None), "display_timezone", None
        )
        status_value, status_color = request_status_display(REQUEST_PENDING, None)

        await self._announce_request(
            interaction,
            result,
            seasons,
            pending=pending,
            routed_anime=routed_anime,
            request_id=int(request_id) if request_id is not None else None,
            summary=summary,
            seerr_url=seerr_url,
            timezone_name=timezone_name,
        )

        embeds = _success_embeds(
            result,
            seasons,
            summary=summary,
            request_id=int(request_id) if request_id is not None else None,
            seerr_url=seerr_url,
            status_value=status_value,
            status_color=status_color,
            routed_anime=routed_anime,
            timezone_name=timezone_name,
        )
        body = embeds[-1]  # single card; poster is a thumbnail
        # Quota is opt-in: keep it off the confirmation card unless enabled.
        runtime = getattr(self.bot, "runtime", None)
        if user_id is not None and getattr(
            runtime, "show_quota_in_notifications", False
        ):
            try:
                quota = await self.bot.seerr.get_quota(user_id)
                line = format_quota_line(quota.movie if media_type == "movie" else quota.tv)
                body.add_field(name="Your remaining quota", value=line, inline=False)
            except SeerrError:
                pass  # never fail a successful request just because quota lookup did

        # Replace the picker message in place with the confirmation.
        await interaction.edit_original_response(content=None, embeds=embeds, view=None)
        if request_id is not None:
            await remember_interaction_message(
                self.bot, int(request_id), interaction
            )

    async def _load_media_summary(
        self, media_type: str, tmdb_id: int
    ) -> MediaSummary | None:
        """Best-effort TMDB metadata for a richer confirmation card.

        A metadata lookup must never fail the request itself; the card falls
        back to the search result's title/overview/poster.
        """
        getter = getattr(self.bot.seerr, "get_media_summary", None)
        if getter is None:
            return None
        try:
            return await getter(media_type, tmdb_id)
        except Exception as exc:  # noqa: BLE001 - metadata is best-effort only
            logger.debug(
                "Could not load media metadata for %s/%s: %s", media_type, tmdb_id, exc
            )
            return None

    async def load_media_summaries(
        self, results: list[SearchResult]
    ) -> dict[tuple[str, int], MediaSummary]:
        """Best-effort full metadata for a page of search results.

        The search payload has ratings but not runtime/credits, so previews and
        the pre-request confirmation fetch Seerr's detail endpoint per title.
        Failures/timeouts are omitted and the card falls back to search data.
        """
        unique = {(r.media_type, r.tmdb_id): r for r in results}
        semaphore = asyncio.Semaphore(SUMMARY_FETCH_CONCURRENCY)

        async def one(
            key: tuple[str, int], result: SearchResult
        ) -> tuple[tuple[str, int], MediaSummary | None]:
            async with semaphore:
                try:
                    summary = await asyncio.wait_for(
                        self._load_media_summary(result.media_type, result.tmdb_id),
                        timeout=SUMMARY_FETCH_TIMEOUT,
                    )
                except Exception:  # noqa: BLE001 - detail lookup is best-effort
                    return key, None
                return key, summary

        loaded = await asyncio.gather(
            *(one(key, result) for key, result in unique.items())
        )
        return {key: summary for key, summary in loaded if summary is not None}

    async def handle_notify(
        self,
        interaction: discord.Interaction,
        media_type: str,
        result: SearchResult,
        seasons: list[int] | str | None,
    ) -> None:
        """Subscribe the user to an existing request's availability/decline DMs."""
        discord_id = str(interaction.user.id)
        if self.bot.runtime.require_linking and await self.bot.linker.get_link(
            discord_id
        ) is None:
            await interaction.response.send_message(
                "Link your Plex/Seerr account first by making a request.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        try:
            outcome = await self.bot.notifications.subscribe(
                discord_id,
                media_type,
                result.tmdb_id,
                result.title,
                seasons,
            )
        except SeerrError as exc:
            await interaction.edit_original_response(
                content=f"⚠️ Couldn't set up notifications: {exc}",
                embed=None,
                view=None,
            )
            return

        title = result.title + (f" ({result.year})" if result.year else "")
        if isinstance(seasons, list) and seasons:
            title += f" — season(s) {', '.join(str(s) for s in seasons)}"
        elif seasons == "all":
            title += " — all seasons"

        if outcome.subscribed:
            embed = discord.Embed(
                title="🔔 Notifications enabled",
                description=f"You'll be DM'd when **{title}** is available.",
                color=discord.Color.green(),
            )
        elif outcome.already_available:
            embed = discord.Embed(
                title="✅ Already available",
                description=f"**{title}** is already available.",
                color=discord.Color.green(),
            )
        elif outcome.declined:
            embed = discord.Embed(
                title="❌ Request declined",
                description=(
                    f"The existing request for **{title}** was declined. "
                    "You can request it again with `/movie` or `/tv`."
                ),
                color=discord.Color.red(),
            )
        else:
            embed = discord.Embed(
                title="No active request found",
                description=(
                    f"I couldn't find an active Seerr request for **{title}**. "
                    "Try requesting it again."
                ),
                color=discord.Color.orange(),
            )
        embed.set_footer(text=brand_label())
        await interaction.edit_original_response(content=None, embed=embed, view=None)

    async def _apply_pending_routing(
        self,
        request_id: int,
        media_type: str,
        result: SearchResult,
        seasons: list[int] | str | None,
        override: dict[str, object],
        created: dict | None,
    ) -> None:
        """Apply anime routing to a pending request via the admin key.

        When the bot impersonates a user who lacks REQUEST_ADVANCED, Seerr
        ignores server/profile/root overrides at create time. The same request
        can still be edited by an admin while it is pending, which is exactly
        the window the approval workflow gives us.
        """
        update = getattr(self.bot.seerr, "update_request", None)
        if update is None:
            return

        season_numbers: list[int] | None = None
        if media_type == "tv":
            season_numbers = _season_numbers_from_created(created, seasons)
            if not season_numbers and seasons == "all":
                try:
                    details = await self.bot.seerr.get_tv_details(result.tmdb_id)
                    season_numbers = [s.season_number for s in details.seasons]
                except SeerrError as exc:
                    logger.warning(
                        "Could not resolve seasons to apply anime routing to request %s: %s",
                        request_id,
                        exc,
                    )
                    return
            if not season_numbers:
                return

        try:
            await update(
                request_id,
                seasons=season_numbers,
                **override,
            )
        except SeerrError as exc:
            logger.warning(
                "Could not apply routing overrides to pending request %s: %s",
                request_id,
                exc,
            )

    async def _announce_request(
        self,
        interaction: discord.Interaction,
        result: SearchResult,
        seasons: list[int] | str | None,
        *,
        pending: bool,
        routed_anime: bool,
        request_id: int | None,
        summary: MediaSummary | None = None,
        seerr_url: str | None = None,
        timezone_name: str | None = None,
    ) -> None:
        """Post an optional standalone request announcement card.

        With PUBLIC_REQUEST_FLOW the search/picker/confirmation is already
        public, so this only fires when a separate REQUESTS_CHANNEL_ID is set.
        With the flow off, it makes the request visible without exposing every
        search result or the requester's quota.
        """
        runtime = getattr(self.bot, "runtime", None)
        if not getattr(runtime, "public_requests", False):
            return

        channel_id: int | None = None
        getter = getattr(self.bot, "requests_channel_id", None)
        if getter is not None:
            try:
                channel_id = await getter()
            except Exception:  # noqa: BLE001 - announcements are best-effort
                channel_id = None

        # When the interaction itself is public, a second announcement in the
        # same channel would duplicate the request card. A dedicated requests
        # channel (different from the command channel) still gets one.
        if getattr(runtime, "public_request_flow", False):
            interaction_channel = getattr(interaction, "channel_id", None)
            if channel_id is None or channel_id == interaction_channel:
                return

        approvals_id: int | None = None
        approvals_getter = getattr(self.bot, "approvals_channel_id", None)
        if approvals_getter is not None:
            try:
                approvals_id = await approvals_getter()
            except Exception:  # noqa: BLE001
                approvals_id = None

        target_id = channel_id or getattr(interaction, "channel_id", None)
        if target_id is None:
            return
        # A pending approval card already announces the request in this channel.
        if pending and approvals_id is not None and target_id == approvals_id:
            return

        channel = None
        if channel_id is not None:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                fetch = getattr(self.bot, "fetch_channel", None)
                if fetch is not None:
                    try:
                        channel = await fetch(channel_id)
                    except Exception:  # noqa: BLE001
                        channel = None
        else:
            channel = getattr(interaction, "channel", None)

        if channel is None or not hasattr(channel, "send"):
            logger.warning(
                "Could not resolve a channel for the public request announcement "
                "(channel id %s)",
                target_id,
            )
            return

        try:
            sent = await channel.send(
                embeds=_public_request_embeds(
                    interaction.user,
                    result,
                    seasons,
                    routed_anime=routed_anime,
                    summary=summary,
                    request_id=request_id,
                    seerr_url=seerr_url,
                    timezone_name=timezone_name,
                )
            )
            if request_id is not None:
                await remember_request_message(
                    self.bot, request_id, sent, channel_id=target_id
                )
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning(
                "Could not post the public request announcement in channel %s: %s",
                target_id,
                exc,
            )


# ---------------------------------------------------------------------------
# Interactive components
# ---------------------------------------------------------------------------


class ResultSelectView(discord.ui.View):
    def __init__(
        self, cog: RequestCog, media_type: str, results: list[SearchResult],
        *, anime: bool = False,
    ) -> None:
        super().__init__(timeout=INTERACTION_TIMEOUT)
        self._cog = cog
        self._media_type = media_type
        self._anime = anime
        # De-duplicate once here so page counts, preview embeds and select
        # options always describe the same set of titles.
        unique: list[SearchResult] = []
        seen: set[int] = set()
        for result in results:
            if result.tmdb_id in seen:
                continue
            seen.add(result.tmdb_id)
            unique.append(result)
        self._results = unique
        self._page = 0
        self._summaries: dict[tuple[str, int], MediaSummary] = {}
        self._attempted: set[tuple[str, int]] = set()
        self._render()

    @property
    def _max_page(self) -> int:
        return max((len(self._results) - 1) // RESULTS_PER_PAGE, 0)

    def _page_results(self) -> list[SearchResult]:
        start = self._page * RESULTS_PER_PAGE
        return self._results[start : start + RESULTS_PER_PAGE]

    async def prepare_page(self) -> None:
        """Load full metadata for any titles on the current page not tried yet."""
        if self._cog is None:
            return
        pending = [
            result
            for result in self._page_results()
            if (result.media_type, result.tmdb_id) not in self._attempted
        ]
        if not pending:
            return
        for result in pending:
            self._attempted.add((result.media_type, result.tmdb_id))
        loaded = await self._cog.load_media_summaries(pending)
        self._summaries.update(loaded)

    async def summary_for(
        self, result: SearchResult
    ) -> MediaSummary | None:
        """Cached detail for one search result, fetching it when necessary."""
        key = (result.media_type, result.tmdb_id)
        if key in self._summaries:
            return self._summaries[key]
        if key in self._attempted or self._cog is None:
            return None
        self._attempted.add(key)
        loaded = await self._cog.load_media_summaries([result])
        self._summaries.update(loaded)
        return loaded.get(key)

    def _render(self) -> None:
        self.clear_items()
        page_results = self._page_results()
        self.add_item(
            ResultSelect(
                self._cog,
                self._media_type,
                page_results,
                anime=self._anime,
                start=self._page * RESULTS_PER_PAGE,
            )
        )
        if len(self._results) > RESULTS_PER_PAGE:
            self.add_item(_PageButton(-1, "◀ Prev", disabled=self._page == 0))
            self.add_item(_PageButton(+1, "Next ▶", disabled=self._page >= self._max_page))

    def preview_embeds(self) -> list[discord.Embed]:
        """Poster + metadata previews for the current page of results."""
        return _result_preview_embeds(
            self._page_results(),
            start=self._page * RESULTS_PER_PAGE,
            summaries=self._summaries,
        )

    def page_label(self) -> str:
        return f"Page {self._page + 1}/{self._max_page + 1}"


class _PageButton(discord.ui.Button):
    def __init__(self, delta: int, label: str, *, disabled: bool) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled, row=1)
        self._delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ResultSelectView = self.view  # type: ignore[assignment]
        # Detail lookups can exceed Discord's 3s acknowledgement window; defer
        # the component update, then edit the picker message in place.
        await interaction.response.defer()
        view._page = max(0, min(view._page + self._delta, view._max_page))
        await view.prepare_page()
        view._render()
        await interaction.edit_original_response(
            content=f"Pick a title — {view.page_label()}:",
            embeds=view.preview_embeds(),
            view=view,
        )


class ResultSelect(discord.ui.Select):
    def __init__(
        self, cog: RequestCog, media_type: str, results: list[SearchResult],
        *, anime: bool = False, start: int = 0,
    ) -> None:
        self._cog = cog
        self._media_type = media_type
        self._anime = anime
        # De-duplicate by tmdb id so the select never has duplicate option values.
        unique: list[SearchResult] = []
        seen: set[int] = set()
        for r in results:
            if r.tmdb_id in seen:
                continue
            seen.add(r.tmdb_id)
            unique.append(r)
        results = unique

        self._results = {str(r.tmdb_id): r for r in results}
        options = []
        for offset, r in enumerate(results):
            # Keep the dropdown numbers in step with the numbered preview
            # embeds (548 is the first result on page two, etc.).
            number = start + offset + 1
            emoji, status_text = _status_emoji_text(r.status)
            if r.requested and not r.available:
                status_text = f"{status_text} — Notify me available"
            description = " · ".join(
                part
                for part in (
                    rating_text(r.vote_average, r.vote_count),
                    status_text,
                    _truncate(r.overview or "", 80),
                )
                if part
            )
            options.append(
                discord.SelectOption(
                    label=_truncate(
                        f"{number}. {r.title}" + (f" ({r.year})" if r.year else ""),
                        100,
                    ),
                    value=str(r.tmdb_id),
                    description=_truncate(description, 100) or None,
                    emoji=emoji,
                )
            )
        super().__init__(placeholder="Select a title…", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        result = self._results[self.values[0]]
        # Branch on the result's own type, not the view's: in anime mode the list
        # mixes movies and series, so each pick drives its own flow.
        media_type = result.media_type
        select_view = self.view if isinstance(self.view, ResultSelectView) else None

        if media_type == "movie":
            # The search payload only has a rating; load runtime/credits now so
            # the confirmation card shows them before the user commits. Also
            # check for a real Seerr request: media status alone can say
            # PROCESSING because Radarr has the movie monitored without a file.
            await interaction.response.defer()
            summary = (
                await select_view.summary_for(result) if select_view else None
            )
            has_request = await self._cog._has_active_request(
                "movie", result.tmdb_id
            )
            view = ConfirmView(
                self._cog,
                "movie",
                result,
                seasons=None,
                anime=self._anime,
                summary=summary,
                has_active_request=has_request,
            )
            await interaction.edit_original_response(
                content=None, embed=view.embed(), view=view
            )
            return

        # TV: load seasons before showing the season picker.
        await interaction.response.defer()
        try:
            details = await self._cog.bot.seerr.get_tv_details(result.tmdb_id)
        except SeerrError as exc:
            await interaction.edit_original_response(
                content=f"⚠️ {exc}", embed=None, view=None
            )
            return

        allow_all = self._cog.bot.runtime.allow_all_seasons
        if not details.seasons:
            # No discrete seasons — request the whole show.
            summary = (
                await select_view.summary_for(result) if select_view else None
            )
            has_request = await self._cog._has_active_request(
                "tv", result.tmdb_id
            )
            view = ConfirmView(
                self._cog,
                "tv",
                result,
                seasons="all",
                anime=self._anime,
                summary=summary,
                has_active_request=has_request,
            )
            await interaction.edit_original_response(
                content=None, embed=view.embed(), view=view
            )
            return

        view = SeasonSelectView(
            self._cog, result, details, anime=self._anime, allow_all=allow_all
        )
        await interaction.edit_original_response(
            content=None, embed=view.build_embed(), view=view
        )


class SeasonSelectView(discord.ui.View):
    def __init__(
        self, cog: RequestCog, result: SearchResult, details: TvDetails,
        *, anime: bool = False, allow_all: bool = True,
    ) -> None:
        super().__init__(timeout=INTERACTION_TIMEOUT)
        self._cog = cog
        self._result = result
        self._details = details
        self._anime = anime
        # When "All seasons" is disabled (admin setting, for season-quota
        # servers) users start with nothing selected and may pick exactly one
        # season per request.
        self.allow_all = allow_all
        self.selected: list[int] | str = "all" if allow_all else []
        self._available = {s.season_number for s in details.seasons if s.available}
        self._requested = {s.season_number for s in details.seasons if s.requested}
        self._processing = {
            s.season_number for s in details.seasons if s.processing
        }
        self._all = {s.season_number for s in details.seasons}
        self.add_item(SeasonSelect(details, allow_all=allow_all))
        self.update_request_state()

    def _selected_numbers(self) -> set[int]:
        return set(self._all) if self.selected == "all" else set(self.selected)

    def _note(self) -> tuple[str, str] | None:
        """Explain the current partial/complete request state in the embed."""
        selected = self._selected_numbers()
        settled = self._available | self._requested | self._processing
        if not selected:
            if not self.allow_all and self._all and self._all <= settled:
                missing = self._all - self._available
                if not missing:
                    return (
                        "All seasons available",
                        "Every season is already available on Plex.",
                    )
                if missing <= self._requested:
                    return (
                        "All seasons requested",
                        "Every season is already requested on Seerr. Pick a season "
                        "below and press **Notify me** to be notified when it lands.",
                    )
                if missing <= self._processing:
                    return (
                        "All seasons processing",
                        "Every remaining season is already monitored in Sonarr "
                        "without a Seerr request. There's nothing left to request.",
                    )
                return (
                    "All seasons handled",
                    "Every season is already available, requested, or being "
                    "processed. There's nothing left to request.",
                )
            if not self.allow_all:
                return (
                    "Pick a season",
                    "Choose exactly one season below to request it.",
                )
            return None

        missing = selected - settled
        requested = selected & self._requested
        available = selected & self._available
        processing = selected & self._processing

        if not missing:
            if requested and available:
                return (
                    "Already handled",
                    "Some selected seasons are already available and some are "
                    "already requested. Press **Notify me** for the seasons still "
                    "in flight.",
                )
            if requested:
                noun = "season is" if len(selected) == 1 else "seasons are"
                return (
                    "Already requested",
                    f"The selected {noun} already requested on Seerr. "
                    "Press **Notify me** to get a DM when it becomes available.",
                )
            if processing and available:
                return (
                    "Already handled",
                    "Some selected seasons are already available and some are "
                    "already being processed. There's nothing left to request.",
                )
            if processing:
                noun = "season is" if len(selected) == 1 else "seasons are"
                return (
                    "Already processing",
                    f"The selected {noun} already monitored in Sonarr without "
                    "a Seerr request. There's nothing to request.",
                )
            return (
                "Already available",
                "The selected season(s) are already available on Plex.",
            )
        if requested:
            return (
                "Partly requested",
                "Some selected seasons are already requested. **Notify me** "
                "follows the ones already in flight; **Request** submits the "
                "selected seasons to Seerr.",
            )
        return None

    def build_embed(self) -> discord.Embed:
        return _season_picker_embed(
            self._result,
            self._details,
            allow_all=self.allow_all,
            note=self._note(),
        )

    def update_request_state(self) -> None:
        """Disable Request when every selected season is already settled."""
        selected = self._selected_numbers()
        settled = self._available | self._requested | self._processing
        missing = selected - settled
        processing = selected & self._processing

        # With "All seasons" enabled, keep the helpful whole-show labels.
        if self.allow_all and self._all and self._all <= settled:
            self.request.disabled = True
            remaining = self._all - self._available
            if not remaining:
                self.request.label = "All seasons on Plex"
            elif remaining <= self._requested:
                self.request.label = "All seasons requested"
            elif remaining <= self._processing:
                self.request.label = "All seasons processing"
            else:
                self.request.label = "All seasons handled"
        else:
            self.request.disabled = not missing
            if not selected:
                self.request.label = "Request"
            elif not missing:
                if selected <= self._available:
                    self.request.label = "Available on Plex"
                elif selected <= self._requested:
                    self.request.label = "Already requested"
                elif selected <= processing:
                    self.request.label = "Already processing"
                else:
                    self.request.label = "Already handled"
            else:
                self.request.label = "Request"

        self.notify.disabled = not (selected & self._requested)
        self.notify.label = "Notify me"
        self.notify.style = (
            discord.ButtonStyle.primary
            if not self.notify.disabled
            else discord.ButtonStyle.secondary
        )

    @discord.ui.button(label="Request", style=discord.ButtonStyle.success, row=1)
    async def request(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._cog.handle_request(
            interaction, "tv", self._result, self.selected, anime=self._anime
        )

    @discord.ui.button(label="Notify me", style=discord.ButtonStyle.secondary, row=1)
    async def notify(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._cog.handle_notify(
            interaction, "tv", self._result, self.selected
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class SeasonSelect(discord.ui.Select):
    def __init__(self, details: TvDetails, *, allow_all: bool = True) -> None:
        options = (
            [discord.SelectOption(
                label="All seasons",
                value="all",
                description="Request every season in one go",
            )]
            if allow_all
            else []
        )
        seen: set[int] = set()
        for season in details.seasons:
            if season.season_number in seen:
                continue
            seen.add(season.season_number)
            if len(options) >= MAX_SELECT_OPTIONS:
                break
            emoji, status_text = _season_emoji_text(season)
            options.append(
                discord.SelectOption(
                    label=_truncate(season.name or f"Season {season.season_number}", 100),
                    value=str(season.season_number),
                    description=_season_option_description(season, status_text),
                    emoji=emoji,
                )
            )
        super().__init__(
            placeholder=(
                "Choose season(s) (default: all)…"
                if allow_all
                else "Pick exactly one season…"
            ),
            options=options,
            min_values=1,
            max_values=len(options) if allow_all else 1,
        )
        # Mirror SeasonSelectView's default state: "All seasons" when offered,
        # otherwise an empty selection the user has to fill in.
        self._sync_defaults("all" if allow_all else [])

    def _sync_defaults(self, selected: list[int] | str) -> None:
        """Keep each option's ``default`` flag in step with the current selection.

        Discord renders the dropdown from these flags on every re-render, so
        without this the picker snaps back to whatever was marked default at
        build time (i.e. "All seasons").
        """
        for opt in self.options:
            if selected == "all":
                opt.default = opt.value == "all"
            else:
                opt.default = opt.value != "all" and int(opt.value) in selected

    async def callback(self, interaction: discord.Interaction) -> None:
        view: SeasonSelectView = self.view  # type: ignore[assignment]
        if view.allow_all and ("all" in self.values or not self.values):
            view.selected = "all"
        else:
            view.selected = [int(v) for v in self.values if v != "all"]
        self._sync_defaults(view.selected)
        view.update_request_state()
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class ConfirmView(discord.ui.View):
    def __init__(
        self,
        cog: RequestCog,
        media_type: str,
        result: SearchResult,
        seasons: list[int] | str | None,
        *,
        anime: bool = False,
        summary: MediaSummary | None = None,
        has_active_request: bool | None = None,
    ) -> None:
        super().__init__(timeout=INTERACTION_TIMEOUT)
        self._cog = cog
        self._media_type = media_type
        self._result = result
        self._seasons = seasons
        self._anime = anime
        self._summary = summary
        self._has_active_request = has_active_request

        # Nothing to request if it's already fully available or has a real
        # pending/approved request. Media status alone isn't enough — Seerr says
        # PROCESSING for anything monitored in Radarr/Sonarr without a file.
        if result.available:
            self.request.disabled = True
            self.request.label = "Already available"
            self.notify.disabled = True
            self.notify.label = "Already available"
        elif has_active_request:
            self.request.disabled = True
            self.request.label = "Already requested"
            self.notify.disabled = False
            self.notify.label = "Notify me"
            self.notify.style = discord.ButtonStyle.primary
        elif has_active_request is None and result.requested:
            # Callers that didn't perform the request lookup keep the old
            # status-based behavior.
            self.request.disabled = True
            self.request.label = "Already requested"
            self.notify.disabled = False
            self.notify.label = "Notify me"
            self.notify.style = discord.ButtonStyle.primary
        else:
            self.notify.disabled = True

    def embed(self) -> discord.Embed:
        if self._result.available:
            note = (
                "Already available",
                "This title is already available on Plex.",
            )
        elif self._has_active_request:
            note = (
                "Already requested",
                "The Request button is disabled because this title is already "
                "requested on Seerr. Press **Notify me** to get a DM when it "
                "becomes available.",
            )
        elif self._has_active_request is False and self._result.status in (
            STATUS_PENDING,
            STATUS_PROCESSING,
        ):
            service = "Radarr" if self._media_type == "movie" else "Sonarr"
            note = (
                "Already processing",
                f"{service} is already monitoring this title without a Seerr "
                "request. Press **Request** to create one.",
            )
        elif self._has_active_request is None and self._result.requested:
            note = (
                "Already requested",
                "The Request button is disabled because this title is already "
                "requested on Seerr. Press **Notify me** to get a DM when it "
                "becomes available.",
            )
        else:
            note = None
        return _media_embed(
            self._result,
            note=note,
            summary=self._summary,
            has_active_request=self._has_active_request,
        )

    @discord.ui.button(label="Request", style=discord.ButtonStyle.success)
    async def request(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._cog.handle_request(
            interaction, self._media_type, self._result, self._seasons, anime=self._anime
        )

    @discord.ui.button(label="Notify me", style=discord.ButtonStyle.secondary)
    async def notify(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._cog.handle_notify(
            interaction, self._media_type, self._result, self._seasons
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class PlexLinkModal(discord.ui.Modal, title="Link your Plex account"):
    identity = discord.ui.TextInput(
        label="Plex username or email",
        placeholder="e.g. yourname or you@example.com",
        required=True,
        max_length=200,
    )

    def __init__(
        self,
        cog: RequestCog,
        *,
        continue_search: tuple[str, str, bool] | None = None,
        continue_request: tuple[str, SearchResult, list[int] | str | None, bool] | None = None,
    ) -> None:
        super().__init__()
        self._cog = cog
        # Exactly one continuation is set: resume the search, or submit the request.
        self._continue_search = continue_search
        self._continue_request = continue_request

    async def on_submit(self, interaction: discord.Interaction) -> None:
        discord_id = str(interaction.user.id)
        result = await self._cog.bot.linker.link(discord_id, str(self.identity.value))

        if result.status is LinkStatus.LINKED:
            if self._continue_search is not None:
                media_type, title, anime = self._continue_search
                await self._cog._run_search(interaction, media_type, title, anime=anime)
            else:
                media_type, search_result, seasons, anime = self._continue_request
                # Deferred *update* so _submit can edit the picker message in place.
                await interaction.response.defer()
                await self._cog._submit(
                    interaction, media_type, search_result, seasons, result.user.id,
                    anime=anime,
                )
            return

        if result.status is LinkStatus.NOT_FOUND:
            seerr_url = _seerr_url(self._cog.bot)
            await interaction.response.send_message(
                "❌ No matching Seerr account was found for that Plex username/email.\n"
                f"Please log into Seerr once at {seerr_url} (so you get imported from Plex), "
                "then run the request again.",
                ephemeral=True,
            )
        else:  # ERROR
            await interaction.response.send_message(
                f"⚠️ Couldn't reach Seerr to link your account: {result.message}",
                ephemeral=True,
            )


# ---------------------------------------------------------------------------
# Embed / formatting helpers
# ---------------------------------------------------------------------------


def _result_preview_embeds(
    results: list[SearchResult],
    *,
    start: int = 0,
    summaries: dict[tuple[str, int], MediaSummary] | None = None,
) -> list[discord.Embed]:
    """Poster-rich previews for one page of search results.

    Discord select options cannot carry images, so each result also gets a
    compact embed with its poster, type, Seerr status, rating and (when full
    details are available) runtime, studio/network, director/creator and cast.
    """
    embeds: list[discord.Embed] = []
    for number, result in enumerate(results, start=start + 1):
        summary = (summaries or {}).get((result.media_type, result.tmdb_id))
        emoji, status_text = _status_emoji_text(result.status)
        if result.requested and not result.available:
            status_text = f"{status_text} — Notify me available"
        kind = "📺 TV show" if result.media_type == "tv" else "🎬 Movie"
        rating = rating_text(
            summary.vote_average if summary is not None else result.vote_average,
            summary.vote_count if summary is not None else result.vote_count,
        )
        lines = [
            " · ".join(
                part for part in (kind, rating, status_text) if part
            )
        ]
        detail_line = _preview_detail_line(result, summary)
        if detail_line:
            lines.append(detail_line)
        overview = (summary.overview if summary is not None else None) or result.overview
        if overview:
            lines.append(_truncate(overview, 180))
        title = _truncate(
            f"{number}. {result.title}" + (f" ({result.year})" if result.year else ""),
            256,
        )
        embed = discord.Embed(
            title=title,
            url=tmdb_url(result.media_type, result.tmdb_id),
            description="\n".join(lines),
            color=_status_color(result.status),
        )
        poster = result.poster_url or (
            summary.poster_url if summary is not None else None
        )
        if poster:
            embed.set_thumbnail(url=poster)
        embeds.append(embed)
    return embeds


def _preview_detail_line(
    result: SearchResult, summary: MediaSummary | None
) -> str | None:
    """One compact metadata line for a search preview (empty without details)."""
    if summary is None:
        return None
    bits: list[str] = []
    runtime = runtime_text(summary.runtime)
    if runtime:
        bits.append(runtime)
    if summary.networks:
        bits.append(_truncate(", ".join(summary.networks[:2]), 80))
    if result.media_type == "movie" and summary.director:
        bits.append(f"Directed by {summary.director}")
    elif result.media_type == "tv" and summary.creators:
        bits.append("Created by " + ", ".join(summary.creators[:2]))
    if summary.top_cast:
        bits.append("Starring " + ", ".join(summary.top_cast[:3]))
    return " · ".join(bits) if bits else None


def _media_embed(
    result: SearchResult,
    *,
    note: tuple[str, str] | None = None,
    summary: MediaSummary | None = None,
    has_active_request: bool | None = None,
) -> discord.Embed:
    overview = (summary.overview if summary is not None else None) or result.overview
    title = result.title + (f" ({result.year})" if result.year else "")
    embed = discord.Embed(
        title=title,
        url=tmdb_url(result.media_type, result.tmdb_id),
        description=_truncate(overview or "", 400) or None,
    )
    poster = result.poster_url or (
        summary.poster_url if summary is not None else None
    )
    if poster:
        embed.set_thumbnail(url=poster)

    if summary is None:
        embed.add_field(name="Type", value=_media_kind(result.media_type), inline=True)
        rating = rating_text(result.vote_average, result.vote_count)
        if rating:
            embed.add_field(name="Rating", value=rating, inline=True)
    else:
        # Full Seerr details: runtime, director/creator, cast, genres, etc.
        _add_media_metadata(embed, result, summary)
    _emoji, status_text = _status_emoji_text(result.status)
    if status_text:
        embed.add_field(name="Seerr status", value=status_text, inline=True)
    if note is not None:
        embed.add_field(name=note[0], value=note[1], inline=False)
    if result.available:
        embed.set_footer(text="Already available on Plex")
    elif has_active_request or (
        has_active_request is None and result.requested
    ):
        embed.set_footer(text="Already requested")
    elif has_active_request is False and result.status in (
        STATUS_PENDING,
        STATUS_PROCESSING,
    ):
        embed.set_footer(
            text=(
                "Already processing in Radarr"
                if result.media_type == "movie"
                else "Already processing"
            )
        )
    return embed


def _season_option_description(
    season: SeasonInfo, status_text: str | None
) -> str | None:
    """Compact season metadata for the dropdown option description."""
    parts: list[str] = []
    if season.episode_count:
        parts.append(
            f"{season.episode_count} episode"
            + ("" if season.episode_count == 1 else "s")
        )
    if season.air_date:
        parts.append(season.air_date[:10])
    if status_text:
        parts.append(status_text)
    return _truncate(" · ".join(parts), 100) or None


def _season_picker_embed(
    result: SearchResult,
    details: TvDetails,
    *,
    allow_all: bool,
    note: tuple[str, str] | None = None,
) -> discord.Embed:
    """TV detail view used above the season dropdown."""
    title = result.title + (f" ({result.year})" if result.year else "")
    overview = details.overview or result.overview
    embed = discord.Embed(
        title=title,
        url=tmdb_url(result.media_type, result.tmdb_id),
        description=_truncate(overview or "", 500) or None,
    )
    poster = details.poster_url or result.poster_url
    if poster:
        embed.set_thumbnail(url=poster)

    embed.add_field(name="Type", value="📺 TV show", inline=True)
    rating = rating_text(details.vote_average, details.vote_count)
    if rating:
        embed.add_field(name="Rating", value=rating, inline=True)
    _emoji, status_text = _status_emoji_text(result.status)
    if status_text:
        embed.add_field(name="Seerr status", value=status_text, inline=True)
    if details.networks:
        embed.add_field(
            name="Network",
            value=_truncate(", ".join(details.networks[:3]), 1024),
            inline=True,
        )
    if details.status:
        embed.add_field(name="Show status", value=details.status, inline=True)
    if details.first_air_date:
        embed.add_field(name="First aired", value=details.first_air_date[:10], inline=True)
    if details.genres:
        embed.add_field(
            name="Genres",
            value=_truncate(", ".join(details.genres[:5]), 1024),
            inline=True,
        )
    if details.creators:
        embed.add_field(
            name="Created by",
            value=_truncate(", ".join(details.creators[:2]), 1024),
            inline=True,
        )
    if details.top_cast:
        embed.add_field(
            name="Starring",
            value=_truncate(", ".join(details.top_cast[:3]), 1024),
            inline=True,
        )

    season_count = details.number_of_seasons or len(details.seasons)
    series_bits = [
        f"{season_count} season" + ("" if season_count == 1 else "s")
    ]
    if details.number_of_episodes:
        series_bits.append(f"{details.number_of_episodes} episodes")
    embed.add_field(name="Series", value=" · ".join(series_bits), inline=True)
    if details.last_air_date:
        embed.add_field(
            name="Last aired", value=details.last_air_date[:10], inline=True
        )

    _add_season_guide(embed, details)
    if note is not None:
        embed.add_field(name=note[0], value=note[1], inline=False)

    if allow_all:
        embed.set_footer(text="Pick one or more seasons, or leave it on All seasons.")
    else:
        embed.set_footer(text="Pick exactly one season per request.")
    return embed


def _add_season_guide(embed: discord.Embed, details: TvDetails) -> None:
    """Render the seasons as three inline columns (a Discord-sized table).

    Each season name links to its TMDB season page, while the Details/Status
    columns keep episode counts, air dates and availability aligned per row.
    Starting with a full-width heading also forces the three columns onto a
    fresh row instead of sharing one with the metadata above.
    """
    if not details.seasons:
        return

    shown = details.seasons[:12]
    season_cells: list[str] = []
    detail_cells: list[str] = []
    status_cells: list[str] = []
    for season in shown:
        name = season.name or f"Season {season.season_number}"
        season_cells.append(
            season_link(season.season_number, details.tmdb_id, name=name)
        )
        bits: list[str] = []
        if season.episode_count:
            bits.append(
                f"{season.episode_count} ep"
                + ("" if season.episode_count == 1 else "s")
            )
        if season.air_date:
            bits.append(season.air_date[:10])
        detail_cells.append(" · ".join(bits) or "—")
        emoji, status_text = _season_emoji_text(season)
        status_cells.append(
            f"{emoji} {status_text}" if emoji and status_text else "—"
        )

    hidden = len(details.seasons) - len(shown)
    if hidden:
        season_cells.append(f"…and {hidden} more")
        detail_cells.append("…")
        status_cells.append("…")

    embed.add_field(
        name="Season guide",
        value=(
            "Tap a season to open it on TMDB."
            if details.tmdb_id
            else "Seasons on Seerr / Plex."
        ),
        inline=False,
    )
    embed.add_field(
        name="Season",
        value=_truncate("\n".join(season_cells), 1024),
        inline=True,
    )
    embed.add_field(
        name="Details",
        value=_truncate("\n".join(detail_cells), 1024),
        inline=True,
    )
    embed.add_field(
        name="Status",
        value=_truncate("\n".join(status_cells), 1024),
        inline=True,
    )


def _season_numbers_from_created(
    created: dict | None, seasons: list[int] | str | None
) -> list[int]:
    """Season numbers Seerr actually created, falling back to the picker value."""
    if isinstance(seasons, list):
        return [int(s) for s in seasons]
    numbers: list[int] = []
    for season in (created or {}).get("seasons") or []:
        if not isinstance(season, dict):
            continue
        number = season.get("seasonNumber")
        if isinstance(number, int):
            numbers.append(number)
    return numbers


def _public_request_embeds(
    user,
    result: SearchResult,
    seasons: list[int] | str | None,
    *,
    routed_anime: bool,
    summary: MediaSummary | None = None,
    request_id: int | None = None,
    seerr_url: str | None = None,
    timezone_name: str | None = None,
) -> list[discord.Embed]:
    """A public “someone requested this” card, independent of the ephemeral flow."""
    title = result.title + (f" ({result.year})" if result.year else "")
    status, color = request_status_display(REQUEST_PENDING, None)
    overview = (summary.overview if summary is not None else None) or result.overview
    poster = result.poster_url or (
        summary.poster_url if summary is not None else None
    )

    body = discord.Embed(
        title=title,
        url=tmdb_url(result.media_type, result.tmdb_id),
        description=_truncate(overview or "", 500) or None,
        color=color,
    )
    if poster:
        body.set_thumbnail(url=poster)

    body.add_field(
        name="Requested by",
        value=getattr(user, "display_name", None) or getattr(user, "name", "Someone"),
        inline=True,
    )
    body.add_field(name="Status", value=status, inline=False)
    _add_media_metadata(body, result, summary)
    season_text = seasons_label(seasons, result.media_type, result.tmdb_id)
    if season_text:
        body.add_field(name="Seasons", value=season_text, inline=True)
    if routed_anime:
        body.add_field(name="Library", value="🎌 Anime", inline=False)
    _add_links(body, result, summary, seerr_url)
    body.set_footer(
        text=_request_footer(request_id, timezone_name=timezone_name)
    )
    return [body]


def _success_embeds(
    result: SearchResult,
    seasons: list[int] | str | None,
    *,
    summary: MediaSummary | None = None,
    request_id: int | None = None,
    seerr_url: str | None = None,
    status_value: str | None = None,
    status_color: discord.Color | None = None,
    routed_anime: bool = False,
    timezone_name: str | None = None,
) -> list[discord.Embed]:
    title = result.title + (f" ({result.year})" if result.year else "")
    if status_value is None or status_color is None:
        status_value, status_color = request_status_display(REQUEST_PENDING, None)
    color = status_color
    overview = (summary.overview if summary is not None else None) or result.overview
    poster = result.poster_url or (
        summary.poster_url if summary is not None else None
    )

    body = discord.Embed(
        title=title,
        url=tmdb_url(result.media_type, result.tmdb_id),
        description=_truncate(overview or "", 500) or None,
        color=color,
    )
    if poster:
        body.set_thumbnail(url=poster)

    body.add_field(name="Status", value=status_value, inline=False)
    _add_media_metadata(body, result, summary)
    season_text = seasons_label(seasons, result.media_type, result.tmdb_id)
    if season_text:
        body.add_field(name="Seasons", value=season_text, inline=True)
    if routed_anime:
        body.add_field(name="Library", value="🎌 Anime", inline=False)
    _add_links(body, result, summary, seerr_url)
    body.set_footer(
        text=_request_footer(request_id, timezone_name=timezone_name)
    )
    return [body]


def _add_media_metadata(
    embed: discord.Embed,
    result: SearchResult,
    summary: MediaSummary | None,
) -> None:
    """Append TMDB-derived facts shared by request/announcement cards."""
    embed.add_field(name="Type", value=_media_kind(result.media_type), inline=True)
    if summary is None:
        return

    rating = rating_text(summary.vote_average, summary.vote_count)
    if rating:
        embed.add_field(name="Rating", value=rating, inline=True)
    if summary.tagline:
        embed.add_field(
            name="Tagline",
            value=f"*{_truncate(summary.tagline, 256)}*",
            inline=False,
        )
    if summary.networks:
        label = "Network" if result.media_type == "tv" else "Studio"
        embed.add_field(
            name=label,
            value=_truncate(", ".join(summary.networks[:3]), 1024),
            inline=True,
        )
    if summary.status:
        label = "Show status" if result.media_type == "tv" else "Release status"
        embed.add_field(name=label, value=summary.status, inline=True)
    if summary.release_date:
        label = "First aired" if result.media_type == "tv" else "Released"
        embed.add_field(name=label, value=summary.release_date[:10], inline=True)
    runtime = runtime_text(summary.runtime)
    if runtime:
        label = "Episode runtime" if result.media_type == "tv" else "Runtime"
        embed.add_field(name=label, value=runtime, inline=True)
    if summary.genres:
        embed.add_field(
            name="Genres",
            value=_truncate(", ".join(summary.genres[:5]), 1024),
            inline=True,
        )
    if result.media_type == "tv" and summary.number_of_seasons:
        series = f"{summary.number_of_seasons} seasons"
        if summary.number_of_episodes:
            series += f" · {summary.number_of_episodes} episodes"
        embed.add_field(name="Series", value=series, inline=True)
    if result.media_type == "tv":
        if summary.creators:
            embed.add_field(
                name="Created by",
                value=_truncate(", ".join(summary.creators[:2]), 1024),
                inline=True,
            )
        if summary.last_air_date:
            embed.add_field(
                name="Last aired", value=summary.last_air_date[:10], inline=True
            )
    elif summary.director:
        embed.add_field(name="Director", value=summary.director, inline=True)
    if summary.top_cast:
        embed.add_field(
            name="Starring",
            value=_truncate(", ".join(summary.top_cast[:3]), 1024),
            inline=True,
        )


def _add_links(
    embed: discord.Embed,
    result: SearchResult,
    summary: MediaSummary | None,
    seerr_url: str | None,
) -> None:
    kind = "tv" if result.media_type == "tv" else "movie"
    links: list[str] = []
    if seerr_url:
        links.append(
            f"[View on Seerr]({seerr_url.rstrip('/')}/{kind}/{result.tmdb_id})"
        )
    if summary is not None and summary.tvdb_id and result.media_type == "tv":
        links.append(
            f"[TheTVDB](https://thetvdb.com/?tab=series&id={summary.tvdb_id})"
        )
    if summary is not None and summary.imdb_id:
        links.append(f"[IMDb](https://www.imdb.com/title/{summary.imdb_id}/)")
    links.append(f"[TMDB]({tmdb_url(result.media_type, result.tmdb_id)})")
    embed.add_field(name="Links", value=" · ".join(links), inline=False)


def _request_footer(
    request_id: int | None,
    *,
    now: datetime | None = None,
    timezone_name: str | None = None,
) -> str:
    """Footer text. Embed footers don't render Discord <t:…> timestamps, so
    format a plain local date/time instead."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    tz = timezone.utc
    if timezone_name:
        try:
            tz = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            tz = timezone.utc
    parts = [brand_label()]
    if request_id is not None:
        parts.append(f"Seerr request #{request_id}")
    parts.append(now.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z"))
    return " · ".join(parts)


def _media_kind(media_type: str) -> str:
    return "📺 TV show" if media_type == "tv" else "🎬 Movie"


def _seerr_url(bot) -> str | None:  # type: ignore[no-untyped-def]
    """Seerr URL for user-facing links, preferring the public URL."""
    url = getattr(bot, "seerr_public_url", None)
    if isinstance(url, str) and url.strip():
        return url.rstrip("/")
    url = getattr(bot, "seerr_url", None)
    if isinstance(url, str) and url.strip():
        return url.rstrip("/")
    config = getattr(bot, "config", None)
    if config is not None:
        for attr in ("seerr_public_url", "seerr_url"):
            url = getattr(config, attr, None)
            if isinstance(url, str) and url.strip():
                return url.rstrip("/")
    return None


def _status_color(status: int | None) -> discord.Color:
    if status == STATUS_AVAILABLE:
        return discord.Color.green()
    if status == STATUS_PARTIALLY_AVAILABLE:
        return discord.Color.gold()
    if status in (STATUS_PENDING, STATUS_PROCESSING):
        return discord.Color.blurple()
    return discord.Color.dark_grey()


def _status_emoji_text(status: int | None) -> tuple[str | None, str | None]:
    if status == STATUS_AVAILABLE:
        return "✅", "Available on Plex"
    if status == STATUS_PARTIALLY_AVAILABLE:
        return "🟡", "Partially available on Plex"
    if status == STATUS_PROCESSING:
        return "⏳", "Processing"
    if status == STATUS_PENDING:
        return "🕒", "Already requested"
    return None, None


def _season_emoji_text(season: SeasonInfo) -> tuple[str | None, str | None]:
    if season.available:
        return "✅", "Available on Plex"
    if season.requested:
        return "🕒", "Already requested"
    if season.processing:
        return "⏳", "Processing"
    return None, None


def _tracked_status_line(tracked) -> str:  # type: ignore[no-untyped-def]
    """Content lifecycle status for one of a user's tracked requests."""
    state = getattr(tracked, "download_state", None)
    return request_status_display(
        tracked.request_status,
        tracked.media_status,
        available=tracked.notified_available,
        downloading=state == "downloading",
        download_finished=state == "finished",
    )[0]


def _my_requests_embed(rows) -> discord.Embed:  # type: ignore[no-untyped-def]
    embed = discord.Embed(title="Your recent requests", color=discord.Color.blurple())
    lines = []
    for tracked in rows:
        title = title_link(
            tracked.title or f"Request #{tracked.request_id}",
            tracked.media_type,
            tracked.tmdb_id,
        )
        if tracked.media_type == "tv" and tracked.seasons:
            season_text = seasons_label(
                tracked.seasons, tracked.media_type, tracked.tmdb_id
            )
            if season_text:
                title = f"{title} ({season_text})"
        kind = "📺" if tracked.media_type == "tv" else "🎬"
        lines.append(f"{kind} **{title}** — {_tracked_status_line(tracked)}")
    embed.description = "\n".join(lines)
    return embed


def _quota_embed(quota: UserQuota) -> discord.Embed:
    embed = discord.Embed(title="Your Seerr request quota", color=discord.Color.blurple())
    embed.add_field(name="🎬 Movies", value=format_quota_line(quota.movie), inline=False)
    embed.add_field(name="📺 TV", value=format_quota_line(quota.tv), inline=False)
    return embed


def _seasons_to_str(seasons: list[int] | str | None) -> str | None:
    if seasons is None:
        return None
    if isinstance(seasons, str):
        return seasons
    return ",".join(str(s) for s in seasons)


def _truncate(text: str, length: int) -> str:
    text = (text or "").strip()
    if len(text) <= length:
        return text
    return text[: length - 1].rstrip() + "…"
