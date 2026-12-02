from types import SimpleNamespace

import discord
import pytest

from vaultrequestrr.bot import VaultRequestrr


class FakeBot:
    def __init__(self, text, kind="watching", url=""):
        self.runtime = SimpleNamespace(
            bot_status_text=text,
            bot_status_type=kind,
            bot_status_url=url,
        )
        self.activity = "unset"

    async def change_presence(self, *, activity=None):
        self.activity = activity


@pytest.mark.asyncio
async def test_status_cleared_when_text_blank():
    bot = FakeBot("")
    await VaultRequestrr.apply_bot_status(bot)
    assert bot.activity is None


@pytest.mark.asyncio
async def test_status_uses_configured_activity_type():
    bot = FakeBot("Request movies with /movie", "playing")
    await VaultRequestrr.apply_bot_status(bot)
    assert bot.activity.type is discord.ActivityType.playing
    assert bot.activity.name == "Request movies with /movie"


@pytest.mark.asyncio
async def test_streaming_status_uses_url():
    bot = FakeBot("Live requests", "streaming", "https://twitch.tv/example")
    await VaultRequestrr.apply_bot_status(bot)
    assert bot.activity.type is discord.ActivityType.streaming
    assert bot.activity.url == "https://twitch.tv/example"


@pytest.mark.asyncio
async def test_streaming_without_url_falls_back_to_watching():
    bot = FakeBot("Live requests", "streaming", "")
    await VaultRequestrr.apply_bot_status(bot)
    assert bot.activity.type is discord.ActivityType.watching
