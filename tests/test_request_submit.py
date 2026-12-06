from types import SimpleNamespace

import pytest

from vaultrequestrr.cogs.requests import RequestCog
from vaultrequestrr.seerr import (
    REQUEST_APPROVED,
    REQUEST_DECLINED,
    REQUEST_PENDING,
    MediaRequestRef,
    MediaSummary,
    QuotaStatus,
    SearchResult,
    SeerrError,
    UserQuota,
)


def _quota(remaining):
    q = QuotaStatus(limit=5, used=5 - remaining, remaining=remaining, restricted=remaining <= 0, days=7)
    return UserQuota(movie=q, tv=q)


class FakeSeerr:
    def __init__(self, quota=None, quota_exc=None, created_status=None, summary=None):
        self._quota = quota
        self._quota_exc = quota_exc
        self._created_status = created_status
        self._summary = summary
        self.created = []
        self.overrides = []
        self.updates = []
        self.media_requests = []

    async def get_quota(self, user_id):
        if self._quota_exc:
            raise self._quota_exc
        return self._quota

    async def get_media_requests(self, media_type, tmdb_id):
        return self.media_requests

    async def get_media_summary(self, media_type, tmdb_id):
        return self._summary

    async def search(self, title, media_type):
        return [SearchResult(media_type, 603, title, "1999", "x", None, None)]

    async def create_request(self, media_type, tmdb_id, *, user_id, seasons, **overrides):
        self.created.append((media_type, tmdb_id, user_id, seasons))
        self.overrides.append(overrides)
        out = {"id": 77}
        if self._created_status is not None:
            out["status"] = self._created_status
        if seasons == "all":
            out["seasons"] = [{"seasonNumber": 1}, {"seasonNumber": 2}]
        return out

    async def update_request(self, request_id, **fields):
        self.updates.append((request_id, fields))
        return {"id": request_id}


class FakeStore:
    def __init__(self):
        self.tracked = []
        self.request_messages = []

    async def add_tracked_request(self, **kw):
        self.tracked.append(kw)

    async def add_request_message(self, request_id, channel_id, message_id):
        self.request_messages.append((request_id, channel_id, message_id))


class FakeNotifications:
    def __init__(self):
        self.pending = []
        self.watched = []

    async def notify_pending_approval(self, request_id, **kw):
        self.pending.append((request_id, kw))

    def watch_download(self, request_id):
        self.watched.append(request_id)


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)


class FakeInteraction:
    def __init__(self):
        self.edits = []
        self.followups = []
        self.channel = FakeChannel()
        self.channel_id = 999
        self.user = SimpleNamespace(id=42, display_name="Neo")
        self.response = SimpleNamespace(defer=self._defer)
        self.defer_kwargs = []

    async def _defer(self, **kw):
        self.defer_kwargs.append(kw)

    async def edit_original_response(self, **kw):
        self.edits.append(kw)

    async def original_response(self):
        return SimpleNamespace(
            id=555,
            channel=SimpleNamespace(id=self.channel_id),
            flags=SimpleNamespace(ephemeral=False),
        )

    @property
    def followup(self):
        interaction = self

        class _F:
            async def send(self, *a, **k):
                interaction.followups.append((a, k))

        return _F()


def _cog(seerr, store, notifications=None, anime_routing=None):
    async def _routing(media_type):
        return anime_routing.get(media_type) if anime_routing else None

    bot = SimpleNamespace(
        seerr=seerr, store=store, notifications=notifications, anime_routing=_routing
    )
    return RequestCog(bot)


def _public_cog(
    seerr,
    store,
    notifications=None,
    *,
    public=True,
    public_flow=True,
    requests_channel=None,
    approvals_channel=None,
    anime_routing=None,
):
    async def _routing(media_type):
        return anime_routing.get(media_type) if anime_routing else None

    async def _requests_channel():
        return requests_channel

    async def _approvals_channel():
        return approvals_channel

    bot = SimpleNamespace(
        seerr=seerr,
        store=store,
        notifications=notifications or FakeNotifications(),
        anime_routing=_routing,
        runtime=SimpleNamespace(
            public_requests=public, public_request_flow=public_flow
        ),
        requests_channel_id=_requests_channel,
        approvals_channel_id=_approvals_channel,
    )
    return RequestCog(bot)


def _result():
    return SearchResult("movie", 603, "The Matrix", "1999", "x", None, None)


@pytest.mark.asyncio
async def test_submit_blocks_when_out_of_quota():
    seerr = FakeSeerr(quota=_quota(0))
    cog = _cog(seerr, FakeStore())
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    assert seerr.created == []  # never hit the API
    assert inter.edits and inter.edits[0]["embed"].title == "⚠️ Out of quota"


@pytest.mark.asyncio
async def test_submit_proceeds_when_quota_lookup_fails():
    seerr = FakeSeerr(quota_exc=SeerrError("boom"))
    store = FakeStore()
    cog = _cog(seerr, store)
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    # A quota hiccup must not block a legitimate request.
    assert seerr.created == [("movie", 603, 7, None)]
    assert store.tracked and store.tracked[0]["request_id"] == 77
    # The public confirmation card is remembered so its Status can be updated.
    assert store.request_messages == [(77, 999, 555)]


@pytest.mark.asyncio
async def test_submit_confirmation_uses_rich_metadata():
    summary = MediaSummary(
        media_type="tv",
        tmdb_id=94605,
        title="Invincible",
        release_date="2021-03-26",
        runtime=45,
        genres=["Animation", "Drama"],
        overview="A teenager becomes a hero.",
        poster_url="https://image.tmdb.org/t/p/w300/poster.jpg",
        status="Returning Series",
        networks=["Prime Video"],
        tvdb_id=12345,
        number_of_seasons=3,
        number_of_episodes=24,
        vote_average=8.7,
        vote_count=1234,
        creators=["Robert Kirkman"],
        top_cast=["Steven Yeun", "J.K. Simmons"],
        last_air_date="2025-03-13",
    )
    seerr = FakeSeerr(quota=_quota(3), summary=summary)
    cog = _cog(seerr, FakeStore())
    inter = FakeInteraction()
    result = SearchResult("tv", 94605, "Invincible", "2021", "x", None, None)

    await cog._submit(inter, "tv", result, [2], user_id=7)

    embeds = inter.edits[-1]["embeds"]
    assert len(embeds) == 1
    body = embeds[0]
    assert body.thumbnail.url.endswith("poster.jpg")
    assert body.image.url is None
    fields = {field.name: field.value for field in body.fields}
    assert body.title == "Invincible (2021)"
    assert body.url == "https://www.themoviedb.org/tv/94605"
    assert fields["Network"] == "Prime Video"
    assert fields["Show status"] == "Returning Series"
    assert fields["Rating"] == "⭐ 8.7/10 (1,234 votes)"
    assert fields["Created by"] == "Robert Kirkman"
    assert fields["Starring"] == "Steven Yeun, J.K. Simmons"
    assert fields["Seasons"] == (
        "[Season 2](https://www.themoviedb.org/tv/94605/season/2)"
    )
    assert "thetvdb.com" in fields["Links"]
    assert "Seerr request #77" in body.footer.text


@pytest.mark.asyncio
async def test_submit_confirmation_hides_quota_by_default():
    seerr = FakeSeerr(quota=_quota(3))
    cog = _cog(seerr, FakeStore())
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    body = inter.edits[-1]["embeds"][-1]
    assert not [f for f in body.fields if "quota" in f.name.lower()]


@pytest.mark.asyncio
async def test_submit_confirmation_shows_quota_when_enabled():
    seerr = FakeSeerr(quota=_quota(3))
    cog = _cog(seerr, FakeStore())
    cog.bot.runtime = SimpleNamespace(show_quota_in_notifications=True)
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    body = inter.edits[-1]["embeds"][-1]
    quota_fields = [f for f in body.fields if "quota" in f.name.lower()]
    assert quota_fields and "3" in quota_fields[0].value


@pytest.mark.asyncio
async def test_submit_pending_notifies_admins():
    seerr = FakeSeerr(quota=_quota(3), created_status=1)  # REQUEST_PENDING
    notif = FakeNotifications()
    cog = _cog(seerr, FakeStore(), notif)
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    assert notif.pending and notif.pending[0][0] == 77
    assert notif.pending[0][1]["requester_label"] == "Neo"


@pytest.mark.asyncio
async def test_submit_auto_approved_does_not_notify():
    seerr = FakeSeerr(quota=_quota(3), created_status=2)  # REQUEST_APPROVED
    notif = FakeNotifications()
    cog = _cog(seerr, FakeStore(), notif)
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    assert notif.pending == []


@pytest.mark.asyncio
async def test_submit_non_anime_sends_no_routing_overrides():
    seerr = FakeSeerr(quota=_quota(3))
    cog = _cog(seerr, FakeStore(), anime_routing={"tv": {"server_id": 2}})
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    assert seerr.overrides == [{}]  # anime_routing never consulted for a normal request


@pytest.mark.asyncio
async def test_submit_anime_forwards_routing_overrides():
    seerr = FakeSeerr(quota=_quota(3))
    routing = {"tv": {"server_id": 2, "profile_id": 7}}
    cog = _cog(seerr, FakeStore(), anime_routing=routing)
    inter = FakeInteraction()
    result = SearchResult("tv", 1399, "Naruto", "2002", "x", None, None)

    await cog._submit(inter, "tv", result, "all", user_id=7, anime=True)

    assert seerr.overrides == [{"server_id": 2, "profile_id": 7}]


@pytest.mark.asyncio
async def test_submit_anime_unconfigured_falls_back_to_default_routing():
    seerr = FakeSeerr(quota=_quota(3))
    # Only Sonarr configured; an anime *movie* has no Radarr routing → no overrides.
    cog = _cog(seerr, FakeStore(), anime_routing={"tv": {"server_id": 2}})
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7, anime=True)

    assert seerr.created == [("movie", 603, 7, None)]
    assert seerr.overrides == [{}]


@pytest.mark.asyncio
async def test_submit_posts_public_request_announcement_when_flow_is_ephemeral():
    seerr = FakeSeerr(quota=_quota(3), created_status=2)  # approved
    cog = _public_cog(seerr, FakeStore(), public_flow=False)
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    assert len(inter.channel.sent) == 1
    embeds = inter.channel.sent[0]["embeds"]
    assert len(embeds) == 1
    assert embeds[0].fields  # has requester/type/status fields


@pytest.mark.asyncio
async def test_submit_public_flow_does_not_post_duplicate_announcement():
    seerr = FakeSeerr(quota=_quota(3), created_status=2)  # approved
    cog = _public_cog(seerr, FakeStore(), public_flow=True)
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    # The request confirmation itself is public in this channel.
    assert inter.channel.sent == []


@pytest.mark.asyncio
async def test_submit_does_not_duplicate_pending_card_in_approvals_channel():
    seerr = FakeSeerr(quota=_quota(3), created_status=1)  # pending
    cog = _public_cog(
        seerr,
        FakeStore(),
        public_flow=False,
        approvals_channel=999,
        anime_routing=None,
    )
    inter = FakeInteraction()

    await cog._submit(inter, "movie", _result(), None, user_id=7)

    # The approvals card is already the public announcement in this channel.
    assert inter.channel.sent == []


@pytest.mark.asyncio
async def test_submit_applies_anime_routing_to_pending_request():
    seerr = FakeSeerr(quota=_quota(3), created_status=1)  # pending
    cog = _public_cog(seerr, FakeStore(), anime_routing={"tv": {"server_id": 2}})
    inter = FakeInteraction()
    result = SearchResult("tv", 1399, "Naruto", "2002", "x", None, None)

    await cog._submit(inter, "tv", result, "all", user_id=7, anime=True)

    assert seerr.updates == [(77, {"seasons": [1, 2], "server_id": 2})]


@pytest.mark.asyncio
async def test_search_previews_use_full_media_summary():
    summary = MediaSummary(
        media_type="movie",
        tmdb_id=603,
        title="The Matrix",
        release_date="1999-03-30",
        runtime=136,
        genres=["Action", "Sci-Fi"],
        overview="A hacker discovers reality is a simulation.",
        poster_url=None,
        director="Lana Wachowski",
        top_cast=["Keanu Reeves", "Laurence Fishburne"],
    )
    seerr = FakeSeerr(quota=_quota(3), summary=summary)
    cog = _public_cog(seerr, FakeStore(), public_flow=True)
    inter = FakeInteraction()

    await cog._run_search(inter, "movie", "The Matrix")

    embeds = inter.followups[0][1]["embeds"]
    assert "2h 16m" in embeds[0].description
    assert "Directed by Lana Wachowski" in embeds[0].description
    assert "Starring Keanu Reeves, Laurence Fishburne" in embeds[0].description


@pytest.mark.asyncio
async def test_search_flow_is_public_when_enabled():
    seerr = FakeSeerr(quota=_quota(3))
    cog = _public_cog(seerr, FakeStore(), public_flow=True)
    inter = FakeInteraction()

    await cog._run_search(inter, "movie", "The Matrix")

    assert inter.defer_kwargs == [{"ephemeral": False, "thinking": True}]
    assert inter.followups and inter.followups[0][1]["ephemeral"] is False
    assert inter.followups[0][1]["embeds"]  # poster/metadata previews


@pytest.mark.asyncio
async def test_search_flow_stays_ephemeral_when_public_flow_off():
    seerr = FakeSeerr(quota=_quota(3))
    cog = _public_cog(seerr, FakeStore(), public_flow=False)
    inter = FakeInteraction()

    await cog._run_search(inter, "movie", "The Matrix")

    assert inter.defer_kwargs == [{"ephemeral": True, "thinking": True}]
    assert inter.followups and inter.followups[0][1]["ephemeral"] is True


@pytest.mark.asyncio
async def test_has_active_request_ignores_declined_requests():
    seerr = FakeSeerr()
    cog = _cog(seerr, FakeStore())

    seerr.media_requests = [
        MediaRequestRef(1, REQUEST_DECLINED),
        MediaRequestRef(2, REQUEST_PENDING),
    ]
    assert await cog._has_active_request("movie", 603)

    seerr.media_requests = [
        MediaRequestRef(1, REQUEST_DECLINED),
        MediaRequestRef(3, REQUEST_APPROVED),
    ]
    assert await cog._has_active_request("movie", 603)

    seerr.media_requests = [MediaRequestRef(1, REQUEST_DECLINED)]
    assert not await cog._has_active_request("movie", 603)
