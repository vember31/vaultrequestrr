from types import SimpleNamespace

import pytest

from vaultrequestrr.bot import VaultRequestrr
from vaultrequestrr.cogs.invites import InviteCog


class FakeResponse:
    def __init__(self):
        self.messages = []
        self.modals = []

    async def send_message(self, content=None, **kw):
        self.messages.append((content, kw))

    async def send_modal(self, modal):
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self):
        self.messages = []

    async def send(self, content=None, **kw):
        self.messages.append((content, kw))


class FakeInteraction:
    def __init__(self, user_id=42):
        self.user = SimpleNamespace(id=user_id, display_name="Neo")
        self.response = FakeResponse()
        self.followup = FakeFollowup()


class FakeLinker:
    def __init__(self, link=True):
        self._link = link

    async def get_link(self, discord_id):
        return SimpleNamespace(seerr_user_id=7, invite_limit=None) if self._link else None


class FakeStore:
    async def count_invites(self, discord_id):
        return 0


class FakeBot:
    def __init__(self, *, admin=False, admins_only=True, link=True):
        self._admins_only = admins_only
        self._admin = admin
        self.linker = FakeLinker(link)
        self.store = FakeStore()
        self.plex = object()

    async def is_admin(self, discord_id):
        return self._admin

    async def invite_admins_only(self):
        return self._admins_only

    async def plex_invites_enabled(self):
        return True

    async def plex_invite_limit(self):
        return 3

    async def plex_shared_libraries(self):
        return ""


@pytest.mark.asyncio
async def test_invite_rejects_non_admin_by_default():
    cog = InviteCog(FakeBot(admin=False, admins_only=True))
    interaction = FakeInteraction()

    await cog.invite.callback(cog, interaction)

    assert interaction.response.modals == []
    assert interaction.response.messages
    assert "Only admins" in interaction.response.messages[0][0]


@pytest.mark.asyncio
async def test_invite_allows_admin():
    cog = InviteCog(FakeBot(admin=True, admins_only=True))
    interaction = FakeInteraction()

    await cog.invite.callback(cog, interaction)

    assert len(interaction.response.modals) == 1


@pytest.mark.asyncio
async def test_invite_allows_discord_server_admin():
    cog = InviteCog(FakeBot(admin=False, admins_only=True))
    interaction = FakeInteraction()
    interaction.user.guild_permissions = SimpleNamespace(administrator=True)

    await cog.invite.callback(cog, interaction)

    assert len(interaction.response.modals) == 1


@pytest.mark.asyncio
async def test_invite_can_be_opened_to_all_linked_users():
    cog = InviteCog(FakeBot(admin=False, admins_only=False))
    interaction = FakeInteraction()

    await cog.invite.callback(cog, interaction)

    assert len(interaction.response.modals) == 1


@pytest.mark.asyncio
async def test_send_invite_rechecks_admin_after_modal():
    bot = FakeBot(admin=False, admins_only=True)
    cog = InviteCog(bot)
    interaction = FakeInteraction()

    await cog.send_invite(interaction, "friend@example.com")

    assert interaction.followup.messages
    assert "Only admins" in interaction.followup.messages[0][0]


class SettingStore:
    def __init__(self, value):
        self.value = value

    async def get_setting(self, key):
        return self.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_value", "stored", "expected"),
    [
        (None, None, True),  # dashboard default is admin-only
        (None, "0", False),  # dashboard opt-out
        (None, "1", True),
        (False, "1", False),  # explicit env overrides the dashboard
        (True, "0", True),
    ],
)
async def test_invite_admins_only_precedence(env_value, stored, expected):
    bot = SimpleNamespace(
        config=SimpleNamespace(invite_admins_only=env_value),
        store=SettingStore(stored),
    )

    assert await VaultRequestrr.invite_admins_only(bot) is expected
