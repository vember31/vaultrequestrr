"""Runtime configuration loaded from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _optional_bool(value: str | None) -> bool | None:
    """Tri-state env flag: unset/blank means "leave it to the dashboard"."""
    if value is None or not value.strip():
        return None
    return value.strip().lower() in {"1", "true", "yes", "on"}


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    discord_token: str
    discord_guild_id: int | None
    seerr_url: str
    # Public Seerr URL used for user-facing links (Discord embeds, link prompts).
    # API calls still use seerr_url. Blank means "same as seerr_url".
    seerr_public_url: str | None
    seerr_api_key: str
    # Optional qBittorrent Web API connection used for live download progress.
    # Env values win over the dashboard when QBITTORRENT_URL is set.
    qbittorrent_url: str | None
    qbittorrent_username: str | None
    qbittorrent_password: str | None
    require_linking: bool
    default_seerr_user_id: int | None
    database_path: str
    # PostgreSQL DSN (postgresql://...). When set, DATABASE_PATH is ignored.
    database_url: str | None
    log_level: str
    # Notifications
    poll_interval_seconds: int
    notify_on_available: bool
    notify_on_declined: bool
    notify_on_issue_resolved: bool
    # Show remaining quota in request confirmations and notification DMs.
    # None means "use the dashboard value" (hidden by default).
    show_quota_in_notifications: bool | None
    # Also DM for requests made outside the bot (e.g. the Seerr web UI),
    # for users who have linked their account. Overridable via the dashboard.
    track_external_requests: bool
    # Web dashboard
    web_port: int
    web_password: str
    # Start the dashboard without a login gate. Only for private networks or
    # when authentication is handled by a reverse proxy / SSO in front.
    web_auth_disabled: bool
    # Shared secret for the inbound Seerr webhook; empty disables the endpoint.
    webhook_secret: str
    # Approval workflow: admins who can approve/decline + get notified, and an
    # optional channel to post pending requests to. Both overridable via the dashboard.
    admin_discord_ids: tuple[int, ...]
    approvals_channel_id: int | None
    # Public request announcements. A channel id makes them go to that channel;
    # leave blank to post in the channel where the command was used.
    public_requests: bool | None
    public_request_flow: bool | None
    requests_channel_id: int | None
    # Issue notifications (dashboard-only until now).
    issue_notify_discord_ids: tuple[int, ...]
    issues_channel_id: int | None
    # Behaviour that used to be dashboard-only.
    allow_all_seasons: bool | None
    display_timezone: str | None
    # Slash-command availability / permissions. None means "use the dashboard".
    enable_anime_command: bool
    invite_admins_only: bool | None
    # Discord presence/status. None means "use the dashboard value".
    bot_status_text: str | None
    bot_status_type: str | None
    bot_status_url: str | None
    # Plex invites (dashboard-only until now). None means "use the dashboard".
    plex_token: str | None
    plex_machine_id: str | None
    plex_server_name: str | None
    plex_invites_enabled: bool | None
    plex_invite_limit: int | None
    plex_shared_libraries: str | None
    # Radarr/Sonarr connections (dashboard-only until now). Env-defined
    # instances are upserted at startup with stable ids (env-radarr, etc.).
    radarr_url: str | None
    radarr_api_key: str | None
    radarr_label: str | None
    radarr_4k_url: str | None
    radarr_4k_api_key: str | None
    radarr_4k_label: str | None
    sonarr_url: str | None
    sonarr_api_key: str | None
    sonarr_label: str | None
    sonarr_4k_url: str | None
    sonarr_4k_api_key: str | None
    sonarr_4k_label: str | None
    # Anime routing: the Seerr Sonarr/Radarr instance ids /anime requests target,
    # plus optional profile/root-folder overrides. All overridable via the dashboard.
    # A server id being set is what enables the /anime command for that media type.
    anime_sonarr_server_id: int | None
    anime_sonarr_profile_id: int | None
    anime_sonarr_root_folder: str | None
    anime_radarr_server_id: int | None
    anime_radarr_profile_id: int | None
    anime_radarr_root_folder: str | None

    @classmethod
    def from_env(cls) -> "Config":
        discord_token = os.getenv("DISCORD_TOKEN", "").strip()
        seerr_url = os.getenv("SEERR_URL", "").strip().rstrip("/")
        seerr_public_url = (
            os.getenv("SEERR_PUBLIC_URL", "").strip().rstrip("/") or None
        )
        seerr_api_key = os.getenv("SEERR_API_KEY", "").strip()

        missing = [
            name
            for name, value in (
                ("DISCORD_TOKEN", discord_token),
                ("SEERR_URL", seerr_url),
                ("SEERR_API_KEY", seerr_api_key),
            )
            if not value
        ]
        if missing:
            raise ConfigError(
                "Missing required environment variables: " + ", ".join(missing)
            )

        database_url = os.getenv("DATABASE_URL", "").strip() or None
        if database_url and not database_url.startswith(
            ("postgres://", "postgresql://", "postgresql+psycopg://", "sqlite://")
        ):
            raise ConfigError(
                "DATABASE_URL must start with postgresql:// (or sqlite:// for SQLite)"
            )

        display_timezone = _optional_str(os.getenv("DISPLAY_TIMEZONE"))
        if display_timezone is not None:
            try:
                ZoneInfo(display_timezone)
            except (ZoneInfoNotFoundError, KeyError) as exc:
                raise ConfigError(
                    f"Unknown DISPLAY_TIMEZONE {display_timezone!r}"
                ) from exc

        return cls(
            discord_token=discord_token,
            discord_guild_id=_optional_int(os.getenv("DISCORD_GUILD_ID")),
            seerr_url=seerr_url,
            seerr_public_url=seerr_public_url,
            seerr_api_key=seerr_api_key,
            qbittorrent_url=(
                (_optional_str(os.getenv("QBITTORRENT_URL")) or "").rstrip("/")
                or None
            ),
            qbittorrent_username=_optional_str(os.getenv("QBITTORRENT_USERNAME")),
            qbittorrent_password=_optional_str(os.getenv("QBITTORRENT_PASSWORD")),
            require_linking=_bool(os.getenv("REQUIRE_LINKING"), default=True),
            default_seerr_user_id=_optional_int(os.getenv("DEFAULT_SEERR_USER_ID")),
            database_path=os.getenv("DATABASE_PATH", "data/vaultrequestrr.sqlite3").strip(),
            database_url=database_url,
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            poll_interval_seconds=_optional_int(os.getenv("POLL_INTERVAL_SECONDS")) or 600,
            notify_on_available=_bool(os.getenv("NOTIFY_ON_AVAILABLE"), default=True),
            notify_on_declined=_bool(os.getenv("NOTIFY_ON_DECLINED"), default=True),
            notify_on_issue_resolved=_bool(
                os.getenv("NOTIFY_ON_ISSUE_RESOLVED"), default=True
            ),
            show_quota_in_notifications=_optional_bool(
                os.getenv("SHOW_QUOTA_IN_NOTIFICATIONS")
            ),
            track_external_requests=_bool(
                os.getenv("TRACK_EXTERNAL_REQUESTS"), default=True
            ),
            web_port=_optional_int(os.getenv("WEB_PORT")) or 5056,
            web_password=os.getenv("WEB_PASSWORD", "").strip(),
            web_auth_disabled=_bool(os.getenv("WEB_AUTH_DISABLED"), default=False),
            webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
            admin_discord_ids=_int_list(os.getenv("ADMIN_DISCORD_IDS")),
            approvals_channel_id=_optional_int(os.getenv("APPROVALS_CHANNEL_ID")),
            public_requests=_optional_bool(os.getenv("PUBLIC_REQUESTS")),
            public_request_flow=_optional_bool(os.getenv("PUBLIC_REQUEST_FLOW")),
            requests_channel_id=_optional_int(os.getenv("REQUESTS_CHANNEL_ID")),
            issue_notify_discord_ids=_int_list(
                os.getenv("ISSUE_NOTIFY_DISCORD_IDS")
            ),
            issues_channel_id=_optional_int(os.getenv("ISSUES_CHANNEL_ID")),
            allow_all_seasons=_optional_bool(os.getenv("ALLOW_ALL_SEASONS")),
            display_timezone=display_timezone,
            # This fork defaults /anime off; set ENABLE_ANIME_COMMAND=true to
            # restore it.
            enable_anime_command=_bool(
                os.getenv("ENABLE_ANIME_COMMAND"), default=False
            ),
            invite_admins_only=_optional_bool(
                os.getenv("INVITE_ADMINS_ONLY")
            ),
            bot_status_text=_optional_str(os.getenv("BOT_STATUS_TEXT")),
            bot_status_type=_optional_str(os.getenv("BOT_STATUS_TYPE")),
            bot_status_url=_optional_str(os.getenv("BOT_STATUS_URL")),
            plex_token=_optional_str(os.getenv("PLEX_TOKEN")),
            plex_machine_id=_optional_str(os.getenv("PLEX_MACHINE_ID")),
            plex_server_name=_optional_str(os.getenv("PLEX_SERVER_NAME")),
            plex_invites_enabled=_optional_bool(os.getenv("PLEX_INVITES_ENABLED")),
            plex_invite_limit=_optional_int(os.getenv("PLEX_INVITE_LIMIT")),
            plex_shared_libraries=_optional_str(os.getenv("PLEX_SHARED_LIBRARIES")),
            radarr_url=_optional_str(os.getenv("RADARR_URL")),
            radarr_api_key=_optional_str(os.getenv("RADARR_API_KEY")),
            radarr_label=_optional_str(os.getenv("RADARR_LABEL")),
            radarr_4k_url=_optional_str(os.getenv("RADARR_4K_URL")),
            radarr_4k_api_key=_optional_str(os.getenv("RADARR_4K_API_KEY")),
            radarr_4k_label=_optional_str(os.getenv("RADARR_4K_LABEL")),
            sonarr_url=_optional_str(os.getenv("SONARR_URL")),
            sonarr_api_key=_optional_str(os.getenv("SONARR_API_KEY")),
            sonarr_label=_optional_str(os.getenv("SONARR_LABEL")),
            sonarr_4k_url=_optional_str(os.getenv("SONARR_4K_URL")),
            sonarr_4k_api_key=_optional_str(os.getenv("SONARR_4K_API_KEY")),
            sonarr_4k_label=_optional_str(os.getenv("SONARR_4K_LABEL")),
            anime_sonarr_server_id=_optional_int(os.getenv("ANIME_SONARR_SERVER_ID")),
            anime_sonarr_profile_id=_optional_int(os.getenv("ANIME_SONARR_PROFILE_ID")),
            anime_sonarr_root_folder=_optional_str(os.getenv("ANIME_SONARR_ROOT_FOLDER")),
            anime_radarr_server_id=_optional_int(os.getenv("ANIME_RADARR_SERVER_ID")),
            anime_radarr_profile_id=_optional_int(os.getenv("ANIME_RADARR_PROFILE_ID")),
            anime_radarr_root_folder=_optional_str(os.getenv("ANIME_RADARR_ROOT_FOLDER")),
        )


def _int_list(value: str | None) -> tuple[int, ...]:
    """Parse a comma-separated list of integer ids (ignoring blanks/garbage)."""
    if not value:
        return ()
    ids = []
    for part in value.split(","):
        part = part.strip()
        if part:
            try:
                ids.append(int(part))
            except ValueError as exc:
                raise ConfigError(f"Expected integer ids but got {part!r}") from exc
    return tuple(ids)


def _optional_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Expected an integer but got {value!r}") from exc


def _optional_str(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return value.strip()
