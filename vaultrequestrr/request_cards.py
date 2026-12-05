"""Keep request confirmation and announcement cards in sync with Seerr.

The initial /movie or /tv response and the optional public announcement are
normal Discord messages. Unlike the approval card they don't carry persistent
buttons, so we remember their channel/message ids and edit the Status field as
the content moves through Pending -> Downloading -> Now available. Without that,
a card would keep saying "Pending admin approval" forever.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import discord

from .presentation import format_bytes, format_speed, progress_bar
from .seerr import (
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
)

logger = logging.getLogger(__name__)


def _status_cache(  # type: ignore[no-untyped-def]
    bot,
) -> dict[tuple[int, int], tuple[str, int]]:
    """Per-bot cache of the last status rendered on each card.

    The download poller can run every ten seconds, but Seerr only refreshes its
    queue snapshot once a minute. Remembering the rendered text avoids fetching
    and editing Discord messages whose content hasn't changed.
    """
    cache = getattr(bot, "_request_card_status", None)
    if cache is None:
        cache = {}
        setattr(bot, "_request_card_status", cache)
    return cache


def request_status_display(
    request_status: int | None,
    media_status: int | None,
    *,
    available: bool = False,
    downloading: bool = False,
    download_finished: bool = False,
    download_percent: int | None = None,
    download_eta: datetime | None = None,
    download_size: int | None = None,
    download_left: int | None = None,
    download_speed: int | None = None,
    download_torrents: int = 0,
) -> tuple[str, discord.Color]:
    """Text and colour for the current content lifecycle state.

    Approval is deliberately not a visible state: a request stays "Pending"
    until Seerr reports an active download queue item, then "Downloading", then
    "Download complete, pending import to Plex" while Seerr/Plex catches up,
    then "Now available". The only exception is a declined request, which can
    never progress.
    """
    if request_status == REQUEST_DECLINED:
        return "🚫 Not available", discord.Color.red()
    if available or media_status == STATUS_AVAILABLE:
        return "✅ Now available", discord.Color.green()
    # A request awaiting approval hasn't started downloading, even when the
    # show-level media status says PROCESSING/PARTIALLY_AVAILABLE because of a
    # different season or an older request.
    if request_status == REQUEST_PENDING:
        return "⏳ Pending", discord.Color.gold()
    # media_status PROCESSING only means "monitored in Radarr/Sonarr", not that
    # bytes are moving. Wait for an actual queue item (info.downloading).
    if downloading:
        heading = "📥 Downloading"
        if download_percent is not None:
            heading += f" — **{download_percent}%**"
        if download_torrents > 1:
            heading += f" · {download_torrents} torrents"

        lines = [heading]
        bar = progress_bar(download_percent)
        if bar:
            # Monospace keeps every cell the same width on all clients.
            lines.append(f"`{bar}`")

        metrics: list[str] = []
        if download_size is not None and download_left is not None:
            downloaded = max(0, download_size - download_left)
            downloaded_text = format_bytes(downloaded)
            total_text = format_bytes(download_size)
            if downloaded_text and total_text:
                metrics.append(f"**{downloaded_text} / {total_text}**")
        speed = format_speed(download_speed)
        if speed:
            metrics.append(f"**{speed}**")
        if download_eta is not None:
            eta = download_eta
            if eta.tzinfo is None:
                eta = eta.replace(tzinfo=timezone.utc)
            # Relative timestamps update in each viewer's client and timezone.
            metrics.append(f"ETA <t:{int(eta.timestamp())}:R>")
        if metrics:
            lines.append(" · ".join(metrics))

        return "\n".join(lines), discord.Color.blurple()
    if download_finished:
        return (
            "📦 Download complete — pending import to Plex",
            discord.Color.teal(),
        )
    return "⏳ Pending", discord.Color.gold()


async def remember_request_message(
    bot,  # type: ignore[no-untyped-def]
    request_id: int,
    message,  # type: ignore[no-untyped-def]
    *,
    channel_id: int | None = None,
) -> None:
    """Persist a card copy so later status changes can edit it (best effort)."""
    channel = getattr(message, "channel", None)
    resolved_channel = getattr(channel, "id", None) or channel_id
    message_id = getattr(message, "id", None)
    if not isinstance(resolved_channel, int) or not isinstance(message_id, int):
        return
    try:
        await bot.store.add_request_message(request_id, resolved_channel, message_id)
    except Exception as exc:  # noqa: BLE001 - tracking must never fail a request
        # Warning (not debug): a failure here silently disables all later status
        # edits for this request, which is exactly the bug that made cards stay
        # "Pending" forever on PostgreSQL before channel/message IDs were BIGINT.
        logger.warning(
            "Could not remember request card %s for request %s: %s",
            message_id,
            request_id,
            exc,
        )


async def remember_interaction_message(
    bot,  # type: ignore[no-untyped-def]
    request_id: int,
    interaction,  # type: ignore[no-untyped-def]
) -> None:
    """Remember the message carrying the slash-command confirmation.

    Ephemeral responses can't be fetched later, so they are deliberately
    skipped.
    """
    getter = getattr(interaction, "original_response", None)
    if getter is None:
        return
    try:
        message = await getter()
    except Exception:  # noqa: BLE001 - best effort only
        logger.debug(
            "Could not fetch the original response for request %s",
            request_id,
            exc_info=True,
        )
        return
    if getattr(getattr(message, "flags", None), "ephemeral", False):
        return
    await remember_request_message(
        bot,
        request_id,
        message,
        channel_id=getattr(interaction, "channel_id", None),
    )


async def sync_request_status(
    bot,  # type: ignore[no-untyped-def]
    request_id: int,
    *,
    request_status: int | None,
    media_status: int | None,
    available: bool = False,
    downloading: bool = False,
    download_finished: bool = False,
    download_percent: int | None = None,
    download_eta: datetime | None = None,
    download_size: int | None = None,
    download_left: int | None = None,
    download_speed: int | None = None,
    download_torrents: int = 0,
    skip_message_id: int | None = None,
) -> None:
    """Update the Status field on every remembered card for this request."""
    try:
        records = await bot.store.list_request_messages(request_id)
    except Exception:  # noqa: BLE001 - syncing must never fail a decision
        logger.debug(
            "Could not load request cards for %s", request_id, exc_info=True
        )
        return
    if not records:
        return

    value, color = request_status_display(
        request_status,
        media_status,
        available=available,
        downloading=downloading,
        download_finished=download_finished,
        download_percent=download_percent,
        download_eta=download_eta,
        download_size=download_size,
        download_left=download_left,
        download_speed=download_speed,
        download_torrents=download_torrents,
    )
    cache = _status_cache(bot)
    rendered = (value, color.value)
    for record in records:
        if skip_message_id is not None and record.message_id == skip_message_id:
            continue
        key = (record.channel_id, record.message_id)
        if cache.get(key) == rendered:
            continue  # unchanged since the last successful sync
        try:
            channel = bot.get_channel(record.channel_id)
            if channel is None:
                fetch_channel = getattr(bot, "fetch_channel", None)
                if fetch_channel is None:
                    continue
                channel = await fetch_channel(record.channel_id)
            message = await channel.fetch_message(record.message_id)
        except discord.NotFound:
            # The card was deleted; stop trying to edit it on every poll.
            cache.pop(key, None)
            try:
                await bot.store.remove_request_message(
                    request_id, record.message_id
                )
            except Exception:  # noqa: BLE001
                pass
            continue
        except (discord.HTTPException, AttributeError) as exc:
            logger.debug(
                "Could not fetch request %s card %s: %s",
                request_id,
                record.message_id,
                exc,
            )
            continue

        try:
            embeds = list(getattr(message, "embeds", []) or [])
            if not embeds:
                continue
            if _apply_status(embeds, value, color):
                await message.edit(embeds=embeds)
            cache[key] = rendered
        except discord.HTTPException as exc:
            logger.debug(
                "Could not update request %s card %s: %s",
                request_id,
                record.message_id,
                exc,
            )


def _apply_status(
    embeds: list[discord.Embed], value: str, color: discord.Color
) -> bool:
    """Set the card's Status field and colour; return whether anything changed."""
    changed = False
    found = False
    for embed in embeds:
        if getattr(embed, "color", None) != color:
            embed.color = color
            changed = True
        for index, field in enumerate(embed.fields):
            if field.name != "Status":
                continue
            found = True
            if field.value != value:
                embed.set_field_at(
                    index, name=field.name, value=value, inline=field.inline
                )
                changed = True

    if not found:
        target = next((embed for embed in reversed(embeds) if embed.fields), embeds[-1])
        target.add_field(name="Status", value=value, inline=False)
        changed = True
    return changed
