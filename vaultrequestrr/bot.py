"""Discord bot bootstrap for VaultRequestrr."""
from __future__ import annotations

import logging
import uuid

import discord
from discord.ext import commands

from .arr import ArrManager
from .config import Config
from .linking import AccountLinker
from .notifications import NotificationService
from .plex import PlexClient
from .qbittorrent import QBittorrentClient
from .runtime import RuntimeSettings
from .seerr import SeerrClient, SeerrError
from .store import LinkStore
from .web import WebDashboard

logger = logging.getLogger(__name__)


class VaultRequestrr(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.runtime = RuntimeSettings.from_config(config)
        self._seerr_url = config.seerr_url
        self._seerr_public_url = config.seerr_public_url
        self.seerr = SeerrClient(config.seerr_url, config.seerr_api_key)
        self.store = LinkStore(
            config.database_path, database_url=config.database_url
        )
        self.linker = AccountLinker(self.seerr, self.store)
        self.arr = ArrManager(self)
        self.notifications = NotificationService(self)
        self.web = WebDashboard(self)
        self.plex: PlexClient | None = None
        # Optional live download-progress source. Seerr still supplies request
        # status; qBittorrent supplies the 2s percentage/ETA updates.
        self.qbittorrent: QBittorrentClient | None = None

    @property
    def seerr_url(self) -> str:
        """The Seerr base URL the live client is currently using (API calls)."""
        return self._seerr_url

    @property
    def seerr_public_url(self) -> str:
        """Seerr URL for user-facing links; falls back to the internal URL."""
        return self._seerr_public_url or self._seerr_url

    def apply_seerr_public_url(self, url: str | None) -> None:
        """Set the public Seerr URL used in embeds; blank falls back internally."""
        self._seerr_public_url = url.rstrip("/") if url else None

    async def effective_webhook_secret(self) -> str:
        """The active webhook secret: dashboard-set wins, env is the first-run default.

        An empty string stored via the dashboard means "explicitly disabled" and
        overrides the env var.
        """
        stored = await self.store.get_setting("webhook_secret")
        if stored is not None:
            return stored
        return self.config.webhook_secret

    async def admin_ids(self) -> set[int]:
        """Discord ids that can approve requests and get notified of pending ones.

        Dashboard-set list wins; the ADMIN_DISCORD_IDS env var is the default.
        """
        stored = await self.store.get_setting("admin_discord_ids")
        if stored is not None:
            return {int(p) for p in stored.split(",") if p.strip().isdigit()}
        return set(self.config.admin_discord_ids)

    async def is_admin(self, discord_id: int | str) -> bool:
        return int(discord_id) in await self.admin_ids()

    async def approvals_channel_id(self) -> int | None:
        """Channel to post pending-approval cards to (dashboard-set wins over env)."""
        stored = await self.store.get_setting("approvals_channel_id")
        if stored is not None:
            return int(stored) if stored.strip().isdigit() else None
        return self.config.approvals_channel_id

    async def requests_channel_id(self) -> int | None:
        """Channel for public request announcements.

        An explicitly-set env var wins; otherwise the dashboard value is used.
        ``None`` means "post in the channel where the command was used".
        """
        if self.config.requests_channel_id is not None:
            return self.config.requests_channel_id
        stored = await self.store.get_setting("requests_channel_id")
        if stored is not None:
            return int(stored) if stored.strip().isdigit() else None
        return None

    async def issue_notify_ids(self) -> set[int]:
        """Discord ids that are DM'd about new issues and may act on them.

        Env-defined ids win; otherwise the dashboard value is used, falling
        back to the approval admins.
        """
        if self.config.issue_notify_discord_ids:
            return set(self.config.issue_notify_discord_ids)
        stored = await self.store.get_setting("issue_notify_discord_ids")
        if stored and stored.strip():
            return {int(p) for p in stored.split(",") if p.strip().isdigit()}
        return await self.admin_ids()

    async def is_issue_handler(self, discord_id: int | str) -> bool:
        return int(discord_id) in await self.issue_notify_ids()

    async def issues_channel_id(self) -> int | None:
        """Channel to post issue cards to.

        An explicitly-set env var wins; otherwise the dashboard value is used,
        falling back to the approvals channel.
        """
        if self.config.issues_channel_id is not None:
            return self.config.issues_channel_id
        stored = await self.store.get_setting("issues_channel_id")
        if stored and stored.strip().isdigit():
            return int(stored)
        return await self.approvals_channel_id()

    # -- Plex settings (env wins when explicitly set) -----------------------

    async def plex_token(self) -> str | None:
        return self.config.plex_token or await self.store.get_setting("plex_token")

    async def plex_machine_id(self) -> str | None:
        return self.config.plex_machine_id or await self.store.get_setting(
            "plex_machine_id"
        )

    async def plex_server_name(self) -> str | None:
        return self.config.plex_server_name or await self.store.get_setting(
            "plex_server_name"
        )

    async def plex_invites_enabled(self) -> bool:
        if self.config.plex_invites_enabled is not None:
            return self.config.plex_invites_enabled
        return (await self.store.get_setting("plex_invites_enabled")) == "1"

    async def plex_invite_limit(self) -> int:
        if self.config.plex_invite_limit is not None:
            return self.config.plex_invite_limit
        raw = await self.store.get_setting("plex_invite_limit")
        try:
            return int(raw) if raw is not None else 3
        except ValueError:
            return 3

    async def plex_shared_libraries(self) -> str:
        if self.config.plex_shared_libraries is not None:
            return self.config.plex_shared_libraries
        return await self.store.get_setting("plex_shared_libraries") or ""

    # -- invite permission (env wins when explicitly set) -------------------

    async def invite_admins_only(self) -> bool:
        if self.config.invite_admins_only is not None:
            return self.config.invite_admins_only
        stored = await self.store.get_setting("invite_admins_only")
        if stored is None:
            return True
        return stored == "1"

    # -- env-defined Radarr/Sonarr connections -----------------------------

    async def seed_env_arr_instances(self) -> None:
        """Upsert env-defined arr connections with stable ids.

        Dashboard-added instances are kept; env-defined ones are refreshed on
        every start so a GitOps/Helm deployment doesn't depend on the UI.
        """
        configs = [
            (
                "env-radarr",
                "radarr",
                self.config.radarr_label or "Radarr",
                self.config.radarr_url,
                self.config.radarr_api_key,
                False,
                True,
            ),
            (
                "env-radarr-4k",
                "radarr",
                self.config.radarr_4k_label or "Radarr 4K",
                self.config.radarr_4k_url,
                self.config.radarr_4k_api_key,
                True,
                not (self.config.radarr_url and self.config.radarr_api_key),
            ),
            (
                "env-sonarr",
                "sonarr",
                self.config.sonarr_label or "Sonarr",
                self.config.sonarr_url,
                self.config.sonarr_api_key,
                False,
                True,
            ),
            (
                "env-sonarr-4k",
                "sonarr",
                self.config.sonarr_4k_label or "Sonarr 4K",
                self.config.sonarr_4k_url,
                self.config.sonarr_4k_api_key,
                True,
                not (self.config.sonarr_url and self.config.sonarr_api_key),
            ),
        ]
        for instance_id, kind, label, url, api_key, is_4k, is_default in configs:
            if not url and not api_key:
                continue
            if not url or not api_key:
                logger.warning(
                    "Ignoring incomplete %s env connection (both URL and API key required)",
                    label,
                )
                continue
            await self.store.upsert_arr_instance(
                instance_id,
                kind=kind,
                label=label,
                base_url=url,
                api_key=api_key,
                is_4k=is_4k,
                is_default=is_default,
            )

    async def _anime_setting(self, key: str, env_default: int | str | None) -> int | str | None:
        """Resolve one anime-routing value: dashboard-set wins, env is the default.

        A stored empty string means "explicitly cleared" and overrides the env var.
        """
        stored = await self.store.get_setting(key)
        if stored is not None:
            stored = stored.strip()
            if not stored:
                return None
            if key.endswith(("_server_id", "_profile_id")):
                return int(stored) if stored.isdigit() else None
            return stored
        return env_default

    async def anime_routing(self, media_type: str) -> dict[str, object] | None:
        """`create_request` override kwargs for an anime request, or None if unconfigured.

        Returns only the keys that are set, with `server_id` being mandatory — without
        a target instance there's nothing to route, so the /anime flow treats None as
        "anime not set up for this media type" and falls back to normal routing.
        """
        kind = "sonarr" if media_type == "tv" else "radarr"
        server_id = await self._anime_setting(
            f"anime_{kind}_server_id", getattr(self.config, f"anime_{kind}_server_id")
        )
        if server_id is None:
            return None
        override: dict[str, object] = {"server_id": server_id}
        profile_id = await self._anime_setting(
            f"anime_{kind}_profile_id", getattr(self.config, f"anime_{kind}_profile_id")
        )
        if profile_id is not None:
            override["profile_id"] = profile_id
        root_folder = await self._anime_setting(
            f"anime_{kind}_root_folder", getattr(self.config, f"anime_{kind}_root_folder")
        )
        if root_folder is not None:
            override["root_folder"] = root_folder
        return override

    async def plex_client_id(self) -> str:
        """Stable Plex client identifier, generated once and persisted."""
        client_id = await self.store.get_setting("plex_client_id")
        if not client_id:
            client_id = str(uuid.uuid4())
            await self.store.set_setting("plex_client_id", client_id)
        return client_id

    async def apply_plex_connection(self, token: str, machine_id: str) -> None:
        """Build/swap the live Plex client for the chosen server + owner token."""
        client_id = await self.plex_client_id()
        old = self.plex
        self.plex = PlexClient(token, client_id, machine_id)
        if old is not None:
            try:
                await old.aclose()
            except Exception:  # noqa: BLE001 - best effort closing the old client
                logger.debug("Failed to close previous Plex client", exc_info=True)

    async def apply_seerr_connection(self, url: str, api_key: str) -> None:
        """Swap the live Seerr client (and the linker that holds it) to new creds."""
        old = self.seerr
        self._seerr_url = url
        self.seerr = SeerrClient(url, api_key)
        self.linker = AccountLinker(self.seerr, self.store)
        try:
            await old.aclose()
        except Exception:  # noqa: BLE001 - best effort closing the old client
            logger.debug("Failed to close previous Seerr client", exc_info=True)

    async def qbittorrent_settings(self) -> tuple[str, str, str] | None:
        """Effective qBittorrent connection: env when set, else the dashboard."""
        if self.config.qbittorrent_url:
            return (
                self.config.qbittorrent_url,
                self.config.qbittorrent_username or "",
                self.config.qbittorrent_password or "",
            )
        url = await self.store.get_setting("qbittorrent_url")
        if not url or not url.strip():
            return None
        return (
            url.strip(),
            await self.store.get_setting("qbittorrent_username") or "",
            await self.store.get_setting("qbittorrent_password") or "",
        )

    async def apply_qbittorrent_connection(
        self, url: str, username: str, password: str
    ) -> None:
        """Swap (or clear) the live qBittorrent progress client."""
        old = self.qbittorrent
        self.qbittorrent = (
            QBittorrentClient(url, username, password) if url else None
        )
        if old is not None:
            try:
                await old.aclose()
            except Exception:  # noqa: BLE001 - best effort closing the old client
                logger.debug(
                    "Failed to close previous qBittorrent client", exc_info=True
                )

    async def apply_effective_qbittorrent(self) -> None:
        """Build the client from env/dashboard settings, or clear it when unset."""
        settings = await self.qbittorrent_settings()
        if settings is None:
            await self.apply_qbittorrent_connection("", "", "")
        else:
            await self.apply_qbittorrent_connection(*settings)

    async def setup_hook(self) -> None:
        await self.store.connect()
        logger.info("Storage backend: %s", self.store.backend_name)
        await self.seed_env_arr_instances()

        # Register persistent admin buttons so they keep working across restarts
        # (an admin may act on a pending request or issue hours later).
        from .approvals import ApproveButton, DeclineButton
        from .issue_actions import RegrabButton, ResolveButton

        self.add_dynamic_items(ApproveButton, DeclineButton, RegrabButton, ResolveButton)

        # Persisted web-edited connection overrides env (env is the first-run default).
        url = await self.store.get_setting("seerr_url")
        key = await self.store.get_setting("seerr_api_key")
        if url or key:
            await self.apply_seerr_connection(
                url or self.config.seerr_url, key or self.config.seerr_api_key
            )
        public_url = await self.store.get_setting("seerr_public_url")
        if public_url is not None:
            self.apply_seerr_public_url(public_url)

        try:
            await self.seerr.test_connection()
            logger.info("Connected to Seerr at %s", self.seerr_url)
        except SeerrError as exc:
            logger.warning("Could not verify Seerr connection: %s", exc)

        # Optional live download progress. No startup probe: qBittorrent may
        # start after the bot, and the poller already falls back to Seerr when
        # the client is unreachable.
        await self.apply_effective_qbittorrent()
        if self.qbittorrent is not None:
            settings = await self.qbittorrent_settings()
            logger.info(
                "Live download progress from qBittorrent at %s",
                settings[0] if settings else "?",
            )

        # Restore dashboard-persisted settings. An explicitly-set env var wins
        # for the settings that used to be dashboard-only.
        if self.config.display_timezone is None:
            tz = await self.store.get_setting("display_timezone")
            if tz:
                self.runtime.display_timezone = tz

        if self.config.allow_all_seasons is None:
            allow_all = await self.store.get_setting("allow_all_seasons")
            if allow_all is not None:
                self.runtime.allow_all_seasons = allow_all != "0"

        if self.config.public_requests is None:
            public = await self.store.get_setting("public_requests")
            if public is not None:
                self.runtime.public_requests = public != "0"

        if self.config.public_request_flow is None:
            flow = await self.store.get_setting("public_request_flow")
            if flow is not None:
                self.runtime.public_request_flow = flow != "0"

        if self.config.bot_status_text is None:
            status_text = await self.store.get_setting("bot_status_text")
            if status_text is not None:
                self.runtime.bot_status_text = status_text
        if self.config.bot_status_type is None:
            status_type = await self.store.get_setting("bot_status_type")
            if status_type is not None:
                self.runtime.bot_status_type = status_type
        if self.config.bot_status_url is None:
            status_url = await self.store.get_setting("bot_status_url")
            if status_url is not None:
                self.runtime.bot_status_url = status_url

        # Restore the web-UI request tracking toggle.
        track_external = await self.store.get_setting("track_external_requests")
        if track_external is not None:
            self.runtime.track_external_requests = track_external != "0"

        # Restore the quota-visibility toggle (hidden unless the admin opts in).
        if self.config.show_quota_in_notifications is None:
            show_quota = await self.store.get_setting("show_quota_in_notifications")
            if show_quota is not None:
                self.runtime.show_quota_in_notifications = show_quota != "0"

        # Plex connection: env credentials win when provided; otherwise use
        # the dashboard-stored connection.
        plex_token = await self.plex_token()
        plex_machine_id = await self.plex_machine_id()
        if plex_token and plex_machine_id:
            await self.apply_plex_connection(plex_token, plex_machine_id)
            logger.info("Plex invites enabled (server %s)", plex_machine_id)
        elif plex_token or plex_machine_id:
            logger.warning(
                "Plex is partially configured: set both PLEX_TOKEN and "
                "PLEX_MACHINE_ID (or connect it in the dashboard)"
            )

        # Import here to avoid a circular import at module load.
        from .cogs.invites import InviteCog
        from .cogs.issues import IssueCog
        from .cogs.requests import RequestCog

        await self.add_cog(RequestCog(self))
        await self.add_cog(IssueCog(self))
        await self.add_cog(InviteCog(self))

        if not self.config.enable_anime_command:
            # Remove it before the tree is copied/synced so Discord drops the
            # command for clients that had it from a previous deployment.
            if self.tree.get_command("anime") is not None:
                self.tree.remove_command("anime")
            logger.info("/anime disabled (ENABLE_ANIME_COMMAND=false)")

        if self.config.discord_guild_id:
            guild = discord.Object(id=self.config.discord_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info("Synced %d commands to guild %s", len(synced), self.config.discord_guild_id)
        else:
            synced = await self.tree.sync()
            logger.info("Synced %d global commands (may take up to ~1h to appear)", len(synced))

        if self.config.poll_interval_seconds > 0:
            self.notifications.start()
            logger.info(
                "Notification poller started (adaptive: 30s pending, 2s "
                "watch/downloading, %ds idle backstop)",
                self.config.poll_interval_seconds,
            )

        if self.config.web_password or self.config.web_auth_disabled:
            await self.web.start()
            logger.info(
                "Admin dashboard listening on port %d%s",
                self.config.web_port,
                " (authentication disabled)" if self.config.web_auth_disabled else "",
            )
            if self.config.web_auth_disabled and not self.config.web_password:
                logger.warning(
                    "WEB_AUTH_DISABLED is set: anyone who can reach port %d can "
                    "control the bot. Use a trusted network or an authenticating proxy.",
                    self.config.web_port,
                )
        else:
            logger.info(
                "Admin dashboard disabled (set WEB_PASSWORD or WEB_AUTH_DISABLED to enable)"
            )

    async def apply_bot_status(self) -> None:
        """Apply the configured Discord presence/activity."""
        text = (self.runtime.bot_status_text or "").strip()
        if not text:
            await self.change_presence(activity=None)
            return

        kinds = {
            "playing": discord.ActivityType.playing,
            "watching": discord.ActivityType.watching,
            "listening": discord.ActivityType.listening,
            "competing": discord.ActivityType.competing,
            "streaming": discord.ActivityType.streaming,
        }
        kind = (self.runtime.bot_status_type or "watching").strip().lower()
        activity_type = kinds.get(kind, discord.ActivityType.watching)
        url = (self.runtime.bot_status_url or "").strip()
        if activity_type is discord.ActivityType.streaming:
            if not url.startswith(("http://", "https://")):
                logger.warning(
                    "BOT_STATUS_TYPE=streaming requires a valid BOT_STATUS_URL; "
                    "falling back to watching"
                )
                activity_type = discord.ActivityType.watching
            else:
                await self.change_presence(
                    activity=discord.Activity(type=activity_type, name=text, url=url)
                )
                return
        await self.change_presence(
            activity=discord.Activity(type=activity_type, name=text)
        )

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (id=%s)", self.user, getattr(self.user, "id", "?"))
        try:
            await self.apply_bot_status()
        except (discord.HTTPException, ValueError) as exc:
            logger.warning("Could not set bot status: %s", exc)

    async def close(self) -> None:
        self.notifications.stop()
        await self.web.stop()
        await self.seerr.aclose()
        if self.qbittorrent is not None:
            await self.qbittorrent.aclose()
        if self.plex is not None:
            await self.plex.aclose()
        await self.store.close()
        await super().close()
