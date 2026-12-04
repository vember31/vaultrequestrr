"""Mutable runtime settings the admin dashboard can toggle without a restart.

Seeded from the immutable env Config at startup. The bot, cogs and notifier
read from this so changes take effect immediately.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Config


@dataclass
class RuntimeSettings:
    require_linking: bool
    notify_on_available: bool
    notify_on_declined: bool
    notify_on_issue_resolved: bool
    log_level: str
    # Show the user's remaining Seerr quota in request confirmations and
    # availability/decline DMs (persisted, off by default).
    show_quota_in_notifications: bool = False
    display_timezone: str = "UTC"
    # Whether the TV season picker offers "All seasons" and multi-select
    # (persisted; servers with strict season quotas can force one season per
    # request).
    allow_all_seasons: bool = True
    # Also DM for requests made in the Seerr web UI (persisted). Only linked
    # users can be matched back to a Discord account.
    track_external_requests: bool = True
    # Post a public announcement for every request (persisted). The message
    # goes to REQUESTS_CHANNEL_ID when set, otherwise to the channel where the
    # slash command was used.
    public_requests: bool = True
    # Make the slash-command search/picker/confirmation public instead of
    # ephemeral (persisted). This is the literal "requests are public" flow.
    public_request_flow: bool = True
    # Discord presence (persisted). Empty text clears the custom activity.
    bot_status_text: str = ""
    bot_status_type: str = "watching"
    bot_status_url: str = ""

    @classmethod
    def from_config(cls, config: Config) -> "RuntimeSettings":
        return cls(
            require_linking=config.require_linking,
            notify_on_available=config.notify_on_available,
            notify_on_declined=config.notify_on_declined,
            notify_on_issue_resolved=config.notify_on_issue_resolved,
            log_level=config.log_level,
            show_quota_in_notifications=(
                config.show_quota_in_notifications
                if config.show_quota_in_notifications is not None
                else False
            ),
            display_timezone=config.display_timezone or "UTC",
            allow_all_seasons=(
                config.allow_all_seasons
                if config.allow_all_seasons is not None
                else True
            ),
            track_external_requests=config.track_external_requests,
            public_requests=(
                config.public_requests
                if config.public_requests is not None
                else True
            ),
            public_request_flow=(
                config.public_request_flow
                if config.public_request_flow is not None
                else True
            ),
            bot_status_text=config.bot_status_text or "",
            bot_status_type=config.bot_status_type or "watching",
            bot_status_url=config.bot_status_url or "",
        )
