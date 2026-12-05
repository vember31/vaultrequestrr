from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from vaultrequestrr.request_cards import (
    remember_interaction_message,
    request_status_display,
    sync_request_status,
)
from vaultrequestrr.seerr import (
    REQUEST_APPROVED,
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
    STATUS_PARTIALLY_AVAILABLE,
    STATUS_PENDING,
    STATUS_PROCESSING,
)
from vaultrequestrr.store import LinkStore


@pytest.fixture
async def store(tmp_path):
    s = LinkStore(str(tmp_path / "links.sqlite3"))
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


class FakeChannel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.messages = {}
        self.fetches = 0

    async def fetch_message(self, message_id):
        self.fetches += 1
        return self.messages[message_id]


class FakeMessage:
    def __init__(self, message_id, channel, embeds, *, ephemeral=False):
        self.id = message_id
        self.channel = channel
        self.embeds = embeds
        self.flags = SimpleNamespace(ephemeral=ephemeral)
        self.edits = []

    async def edit(self, *, embeds=None):
        self.edits.append(embeds)
        self.embeds = embeds


class FakeBot:
    def __init__(self, store, channels=None):
        self.store = store
        self.channels = channels or {}

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


def _card_embeds(status="⏳ Pending"):
    banner = discord.Embed(title="🆕 New request", color=discord.Color.gold())
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Type", value="🎬 Movie", inline=True)
    body.add_field(name="Status", value=status, inline=False)
    return [banner, body]


def _status_field(message):
    return next(
        field
        for embed in message.embeds
        for field in embed.fields
        if field.name == "Status"
    )


@pytest.mark.parametrize(
    ("request_status", "media_status", "expected"),
    [
        (REQUEST_PENDING, None, "⏳ Pending"),
        (REQUEST_PENDING, STATUS_PROCESSING, "⏳ Pending"),
        (REQUEST_PENDING, STATUS_PARTIALLY_AVAILABLE, "⏳ Pending"),
        (REQUEST_APPROVED, None, "⏳ Pending"),
        (REQUEST_APPROVED, STATUS_PENDING, "⏳ Pending"),
        (REQUEST_APPROVED, STATUS_PROCESSING, "⏳ Pending"),
        (REQUEST_DECLINED, None, "🚫 Not available"),
        (REQUEST_APPROVED, STATUS_PARTIALLY_AVAILABLE, "⏳ Pending"),
        (REQUEST_APPROVED, STATUS_AVAILABLE, "✅ Now available"),
    ],
)
def test_request_status_display(request_status, media_status, expected):
    assert request_status_display(request_status, media_status)[0] == expected


def test_processing_media_status_is_not_a_download():
    """Seerr marks a monitored title PROCESSING before anything is grabbed."""
    assert request_status_display(REQUEST_APPROVED, STATUS_PROCESSING)[0] == "⏳ Pending"


def test_active_queue_item_shows_downloading():
    value, _color = request_status_display(
        REQUEST_APPROVED, STATUS_PROCESSING, downloading=True
    )
    assert value == "📥 Downloading"


def test_finished_download_waits_for_plex():
    value, color = request_status_display(
        REQUEST_APPROVED, STATUS_PROCESSING, download_finished=True
    )
    assert value == "📦 Download complete — pending import to Plex"
    assert color == discord.Color.teal()


def test_landed_partial_season_request_shows_now_available():
    value, _color = request_status_display(
        REQUEST_APPROVED, STATUS_PARTIALLY_AVAILABLE, available=True
    )
    assert value == "✅ Now available"


def test_downloading_status_includes_percent_and_eta():
    eta = datetime(2030, 1, 2, 12, 30, tzinfo=timezone.utc)
    value, _color = request_status_display(
        REQUEST_APPROVED,
        STATUS_PROCESSING,
        downloading=True,
        download_percent=42,
        download_eta=eta,
    )
    assert value == (
        "📥 Downloading — **42%**\n"
        "`▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱▱▱▱▱`\n"
        f"ETA <t:{int(eta.timestamp())}:R>"
    )


def test_downloading_status_shows_size_speed_and_torrent_count():
    eta = datetime(2030, 1, 2, 12, 30, tzinfo=timezone.utc)
    value, _color = request_status_display(
        REQUEST_APPROVED,
        STATUS_PROCESSING,
        downloading=True,
        download_percent=62,
        download_eta=eta,
        download_size=22 * 1024**3 + 900 * 1024**2,
        download_left=8 * 1024**3 + 700 * 1024**2,
        download_speed=int(24.8 * 1024**2),
        download_torrents=2,
    )
    assert value == (
        "📥 Downloading — **62%** · 2 torrents\n"
        "`▰▰▰▰▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱`\n"
        f"**14.2 GB / 22.9 GB** · **24.8 MB/s** · ETA <t:{int(eta.timestamp())}:R>"
    )


def test_downloading_status_seerr_fallback_omits_speed():
    eta = datetime(2030, 1, 2, 12, 30, tzinfo=timezone.utc)
    value, _color = request_status_display(
        REQUEST_APPROVED,
        STATUS_PROCESSING,
        downloading=True,
        download_percent=62,
        download_eta=eta,
        download_size=22 * 1024**3 + 900 * 1024**2,
        download_left=8 * 1024**3 + 700 * 1024**2,
    )
    assert value == (
        "📥 Downloading — **62%**\n"
        "`▰▰▰▰▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱`\n"
        f"**14.2 GB / 22.9 GB** · ETA <t:{int(eta.timestamp())}:R>"
    )


@pytest.mark.asyncio
async def test_sync_updates_status_field_and_colour(store):
    channel = FakeChannel(99)
    message = FakeMessage(5, channel, _card_embeds())
    channel.messages[5] = message
    await store.add_request_message(10, 99, 5)
    bot = FakeBot(store, {99: channel})
    eta = datetime(2030, 1, 2, 12, 30, tzinfo=timezone.utc)

    await sync_request_status(
        bot,
        10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        downloading=True,
        download_percent=42,
        download_eta=eta,
    )

    assert _status_field(message).value == (
        "📥 Downloading — **42%**\n"
        "`▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱▱▱▱▱`\n"
        f"ETA <t:{int(eta.timestamp())}:R>"
    )
    assert message.edits and all(
        e.color == discord.Color.blurple() for e in message.embeds
    )

    # A second sync with no state change must not hit the Discord API again.
    await sync_request_status(
        bot,
        10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        downloading=True,
        download_percent=42,
        download_eta=eta,
    )
    assert len(message.edits) == 1
    assert channel.fetches == 1  # unchanged cards are skipped before fetching


@pytest.mark.asyncio
async def test_sync_adds_status_field_when_card_has_none(store):
    channel = FakeChannel(99)
    banner = discord.Embed(title="🆕 New request", color=discord.Color.green())
    body = discord.Embed(title="The Matrix", color=discord.Color.green())
    body.add_field(name="Type", value="🎬 Movie", inline=True)
    message = FakeMessage(5, channel, [banner, body])
    channel.messages[5] = message
    await store.add_request_message(10, 99, 5)
    bot = FakeBot(store, {99: channel})

    await sync_request_status(
        bot, 10, request_status=REQUEST_APPROVED, media_status=STATUS_AVAILABLE
    )

    assert _status_field(message).value == "✅ Now available"


@pytest.mark.asyncio
async def test_remember_interaction_message_skips_ephemeral(store):
    channel = FakeChannel(99)
    message = FakeMessage(5, channel, _card_embeds(), ephemeral=True)

    class Interaction:
        channel_id = 99

        async def original_response(self):
            return message

    await remember_interaction_message(FakeBot(store), 10, Interaction())

    assert await store.list_request_messages(10) == []


@pytest.mark.asyncio
async def test_remember_interaction_message_persists_public_card(store):
    channel = FakeChannel(99)
    message = FakeMessage(5, channel, _card_embeds())

    class Interaction:
        channel_id = 99

        async def original_response(self):
            return message

    await remember_interaction_message(FakeBot(store), 10, Interaction())

    records = await store.list_request_messages(10)
    assert [(r.request_id, r.channel_id, r.message_id) for r in records] == [
        (10, 99, 5)
    ]
