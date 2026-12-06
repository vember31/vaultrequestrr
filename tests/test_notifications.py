from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from vaultrequestrr.arr import ArrDownload
from vaultrequestrr.notifications import NotificationService
from vaultrequestrr.qbittorrent import QBittorrentError
from vaultrequestrr.seerr import (
    ISSUE_OPEN,
    ISSUE_RESOLVED,
    ISSUE_VIDEO,
    REQUEST_APPROVED,
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
    STATUS_PARTIALLY_AVAILABLE,
    STATUS_PENDING,
    STATUS_PROCESSING,
    IssueInfo,
    MediaRequestRef,
    PendingRequest,
    QuotaStatus,
    RequestInfo,
    SeerrError,
    UserQuota,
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


class FakeUser:
    def __init__(self, user_id, sink, embeds):
        self.id = user_id
        self._sink = sink
        self._embeds = embeds

    async def send(self, embed=None, embeds=None, view=None):
        items = embeds if embeds is not None else ([embed] if embed else [])
        title = next((e.title for e in items if e.title), None)
        self._sink.append((self.id, title))
        self._embeds.extend(items)


class FakeSeerr:
    def __init__(self, info=None, exc=None, issues=None, listed=None):
        self.info = info
        self.exc = exc
        self.issues = issues or []
        self.listed = listed or []  # PendingRequest rows for list_requests
        self.media_requests = []  # MediaRequestRef rows for get_media_requests
        self.status_updates = []
        self.calls = 0

    async def get_media_requests(self, media_type, tmdb_id):
        return self.media_requests

    async def get_request(self, request_id):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.info

    async def list_requests(self, *, filter="all", sort="added", take=100, skip=0):
        return self.listed[skip : skip + take]

    async def get_title(self, media_type, tmdb_id):
        return f"Title {tmdb_id}"

    async def list_issues(self, *, take=100):
        return self.issues

    async def update_issue_status(self, issue_id, *, resolved):
        self.status_updates.append((issue_id, resolved))

    async def get_poster_url(self, media_type, tmdb_id):
        return f"https://image.tmdb.org/t/p/w500/{tmdb_id}.jpg"

    async def get_quota(self, user_id):
        q = QuotaStatus(limit=5, used=2, remaining=3, restricted=False, days=7)
        return UserQuota(movie=q, tv=q)


class FakeArr:
    """media_detail/download_progress stub for the re-grab + live-download paths."""

    def __init__(self, *, queue=(), has_file=False, download=None):
        self.queue = list(queue)
        self.has_file = has_file
        self.download = download
        self.calls = []
        self.download_calls = []

    async def media_detail(self, media_type, tmdb_id, *, season=None, episode=None):
        self.calls.append((media_type, tmdb_id, season, episode))
        return {"queue": self.queue, "has_file": self.has_file}

    async def download_progress(self, media_type, tmdb_id, *, seasons=None):
        self.download_calls.append((media_type, tmdb_id, tuple(seasons or ())))
        return self.download


class FakeQBittorrent:
    def __init__(self, torrents=None, *, exc=None):
        self.torrents_data = list(torrents or [])
        self.exc = exc
        self.calls = []

    async def torrents(self, hashes):
        self.calls.append(tuple(hashes))
        if self.exc:
            raise self.exc
        return self.torrents_data


class FakeCardChannel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.messages = {}

    async def fetch_message(self, message_id):
        return self.messages[message_id]


class FakeCardMessage:
    def __init__(self, embeds):
        self.embeds = embeds
        self.edits = []

    async def edit(self, *, embeds=None):
        self.edits.append(embeds)
        self.embeds = embeds


class FakeBot:
    def __init__(
        self,
        store,
        seerr,
        *,
        notify_available=True,
        notify_declined=True,
        notify_issue_resolved=True,
        track_external=True,
        show_quota_in_notifications=False,
    ):
        self.store = store
        self.seerr = seerr
        self.config = SimpleNamespace(poll_interval_seconds=60)
        self.runtime = SimpleNamespace(
            notify_on_available=notify_available,
            notify_on_declined=notify_declined,
            notify_on_issue_resolved=notify_issue_resolved,
            track_external_requests=track_external,
            show_quota_in_notifications=show_quota_in_notifications,
        )
        self.arr = FakeArr()
        self.qbittorrent = None
        self.sent = []
        self.embeds = []
        self.channels = {}

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_user(self, user_id):
        return FakeUser(user_id, self.sent, self.embeds)

    async def effective_webhook_secret(self):
        return getattr(self, "webhook_secret", "")

    async def issue_notify_ids(self):
        return {1}

    async def issues_channel_id(self):
        return None


async def _track(store, request_id=10, media_type="movie", title="The Matrix", seasons=None):
    await store.add_tracked_request(request_id, "42", media_type, 603, title, seasons)


@pytest.mark.asyncio
async def test_notifies_on_available(store):
    await _track(store)
    await store.save("42", 7, "neo", "neo@example.com")
    info = RequestInfo(id=10, request_status=REQUEST_PENDING, media_status=STATUS_AVAILABLE, media_type="movie", tmdb_id=603)
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == [(42, "✅ Now available")]
    assert await store.pending_tracked() == []  # finalised

    # Richer DM: one card with cover art as a thumbnail. Quota is hidden by
    # default unless the admin opts in.
    body = bot.embeds[0]
    assert body.thumbnail.url == "https://image.tmdb.org/t/p/w500/603.jpg"
    assert body.image.url is None
    assert body.description.startswith(
        "**[The Matrix](https://www.themoviedb.org/movie/603)**"
    )
    quota_fields = [f for f in body.fields if "quota" in f.name.lower()]
    assert quota_fields == []


@pytest.mark.asyncio
async def test_shows_quota_in_dm_when_enabled(store):
    await _track(store)
    await store.save("42", 7, "neo", "neo@example.com")
    info = RequestInfo(
        id=10,
        request_status=REQUEST_PENDING,
        media_status=STATUS_AVAILABLE,
        media_type="movie",
        tmdb_id=603,
    )
    bot = FakeBot(store, FakeSeerr(info), show_quota_in_notifications=True)
    svc = NotificationService(bot)

    await svc._poll()

    body = bot.embeds[0]
    quota_fields = [f for f in body.fields if "quota" in f.name.lower()]
    assert quota_fields and "3" in quota_fields[0].value


@pytest.mark.asyncio
async def test_poll_updates_original_card_when_request_is_approved(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PENDING,
        media_type="movie",
        tmdb_id=603,
    )
    bot = FakeBot(store, FakeSeerr(info))
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Status", value="⏳ Pending admin approval", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)

    await NotificationService(bot)._poll()

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert status.value == "⏳ Pending"
    assert message.edits


@pytest.mark.asyncio
async def test_poll_updates_original_card_with_download_percent_and_eta(store):
    await _track(store)
    eta = datetime(2030, 1, 2, 12, 30, tzinfo=timezone.utc)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        downloading=True,
        download_percent=42,
        download_eta=eta,
    )
    bot = FakeBot(store, FakeSeerr(info))
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Status", value="⏳ Pending", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)

    await NotificationService(bot)._poll()

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert status.value == (
        "📥 Downloading — **42%**\n"
        "`▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱▱▱▱▱`\n"
        f"ETA <t:{int(eta.timestamp())}:R>"
    )

    # The next poll refreshes the same field as the percentage advances.
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        downloading=True,
        download_percent=60,
        download_eta=eta,
    )
    bot.seerr.info = info

    await NotificationService(bot)._poll()

    status = next(
        field for field in message.embeds[-1].fields if field.name == "Status"
    )
    assert "60%" in status.value


@pytest.mark.asyncio
async def test_qbittorrent_progress_overrides_stale_seerr_snapshot(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        download_ids=("abc123",),
        downloading=False,  # Seerr's snapshot hasn't noticed the grab yet
        download_percent=0,
    )
    bot = FakeBot(store, FakeSeerr(info))
    bot.qbittorrent = FakeQBittorrent(
        [
            {
                "hash": "abc123",
                "progress": 0.62,
                "state": "downloading",
                "size": 22 * 1024**3 + 900 * 1024**2,
                "amount_left": 8 * 1024**3 + 700 * 1024**2,
                "dlspeed": int(24.8 * 1024**2),
                "eta": 120,
            }
        ]
    )
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Status", value="⏳ Pending", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)
    svc = NotificationService(bot)

    await svc._poll()

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert "📥 Downloading" in status.value and "62%" in status.value
    assert "14.2 GB / 22.9 GB" in status.value
    assert "24.8 MB/s" in status.value
    assert bot.qbittorrent.calls == [("abc123",)]
    assert (await store.get_tracked(10)).download_state == "downloading"


@pytest.mark.asyncio
async def test_qbittorrent_finished_overrides_seerr_still_downloading(store):
    await _track(store)
    await store.mark_tracked(
        10, request_status=REQUEST_APPROVED, media_status=STATUS_PROCESSING,
        download_state="downloading",
    )
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        download_ids=("abc123",),
        downloading=True,
        download_percent=90,
    )
    bot = FakeBot(store, FakeSeerr(info))
    bot.qbittorrent = FakeQBittorrent(
        [{"hash": "abc123", "progress": 1.0, "state": "uploading",
          "size": 1000, "amount_left": 0, "eta": 0}]
    )
    svc = NotificationService(bot)

    await svc._check_one(await store.get_tracked(10))

    assert (await store.get_tracked(10)).download_state == "finished"


@pytest.mark.asyncio
async def test_qbittorrent_failure_falls_back_to_seerr_progress(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        download_ids=("abc123",),
        downloading=True,
        download_percent=33,
    )
    bot = FakeBot(store, FakeSeerr(info))
    bot.qbittorrent = FakeQBittorrent(exc=QBittorrentError("connection refused"))
    svc = NotificationService(bot)

    await svc._check_one(await store.get_tracked(10))

    assert (await store.get_tracked(10)).download_state == "downloading"


@pytest.mark.asyncio
async def test_qbittorrent_configured_refreshes_seerr_less_often(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        download_ids=("abc123",),
        downloading=True,
        download_percent=10,
    )
    seerr = FakeSeerr(info)
    bot = FakeBot(store, seerr)
    bot.qbittorrent = FakeQBittorrent(
        [{"hash": "abc123", "progress": 0.2, "state": "downloading",
          "size": 1000, "amount_left": 800, "eta": 60}]
    )
    svc = NotificationService(bot)

    await svc._check_one(await store.get_tracked(10))
    assert seerr.calls == 1

    # Ten seconds later only qBittorrent is queried; Seerr's cached status is
    # reused until SEERR_REFRESH_SECONDS elapses.
    bot.qbittorrent.torrents_data = [
        {"hash": "abc123", "progress": 0.3, "state": "downloading",
         "size": 1000, "amount_left": 700, "eta": 50}
    ]
    await svc._check_one(await store.get_tracked(10))
    assert seerr.calls == 1
    assert len(bot.qbittorrent.calls) == 2

    # Webhook-triggered checks bypass the cache for instant status updates.
    await svc._check_one(await store.get_tracked(10), force=True)
    assert seerr.calls == 2



    await _track(store)
    await store.mark_tracked(
        10, request_status=REQUEST_APPROVED, media_status=STATUS_PROCESSING,
        download_state="downloading",
    )
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,  # Plex/Seerr haven't caught up yet
        media_type="movie",
        tmdb_id=603,
        downloading=False,
        download_finished=False,
    )
    bot = FakeBot(store, FakeSeerr(info))
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.blurple())
    body.add_field(name="Status", value="📥 Downloading", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)

    await NotificationService(bot)._poll()

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert status.value == "📦 Download complete — pending import to Plex"
    assert (await store.get_tracked(10)).download_state == "finished"


@pytest.mark.asyncio
async def test_arr_queue_progress_starts_card_before_seerr(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        downloading=False,  # Seerr still hasn't noticed the grab
    )
    bot = FakeBot(store, FakeSeerr(info))
    bot.arr = FakeArr(
        download=ArrDownload(
            download_ids=("abc123",),
            percent=5,
            downloading=True,
            total_bytes=1000,
            left_bytes=950,
        )
    )
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Status", value="⏳ Pending", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)
    svc = NotificationService(bot)

    await svc._check_one(await store.get_tracked(10))

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert "📥 Downloading" in status.value and "5%" in status.value
    assert bot.arr.download_calls == [("movie", 603, ())]
    assert (await store.get_tracked(10)).download_state == "downloading"


@pytest.mark.asyncio
async def test_arr_grab_webhook_seeds_qbittorrent_hash(store):
    await _track(store, media_type="movie")
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        downloading=False,
        download_ids=(),  # Seerr hasn't reported the grab yet
    )
    bot = FakeBot(store, FakeSeerr(info))
    bot.qbittorrent = FakeQBittorrent(
        [{"hash": "abc123", "progress": 0.2, "state": "downloading",
          "size": 1000, "amount_left": 800, "eta": 60}]
    )
    svc = NotificationService(bot)

    await svc.arr_event(
        media_type="movie",
        tmdb_id=603,
        download_id="abc123",
        event_type="Grab",
    )

    assert bot.qbittorrent.calls == [("abc123",)]
    assert (await store.get_tracked(10)).download_state == "downloading"
    assert svc._watching(10)


@pytest.mark.asyncio
async def test_arr_grab_webhook_respects_requested_seasons(store):
    await _track(store, media_type="tv", seasons="1")
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="tv",
        tmdb_id=603,
        downloading=False,
    )
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc.arr_event(
        media_type="tv",
        tmdb_id=603,
        seasons=[2],
        download_id="abc123",
        event_type="Grab",
    )
    assert bot.seerr.calls == 0  # different season: no request was checked

    await svc.arr_event(
        media_type="tv",
        tmdb_id=603,
        seasons=[1],
        download_id="abc123",
        event_type="Grab",
    )
    assert bot.seerr.calls == 1


@pytest.mark.asyncio
async def test_poll_keeps_card_pending_until_download_starts(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,  # monitored in Radarr, nothing grabbed yet
        media_type="movie",
        tmdb_id=603,
        downloading=False,
    )
    bot = FakeBot(store, FakeSeerr(info))
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Status", value="⏳ Pending", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)

    await NotificationService(bot)._poll()

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert status.value == "⏳ Pending"
    assert message.edits == []


@pytest.mark.asyncio
async def test_active_requests_use_pending_then_downloading_cadence(store):
    await _track(store)
    bot = FakeBot(store, FakeSeerr())
    bot.webhook_secret = "secret"
    bot.config.poll_interval_seconds = 600
    svc = NotificationService(bot)

    # Waiting for approval / not downloading yet: check Seerr every 30s.
    assert await svc._target_interval() == 30

    # A PROCESSING media status alone must not tighten the cadence; approved
    # requests get a slower watch than an actual queue item.
    await store.mark_tracked(
        10, request_status=REQUEST_APPROVED, media_status=STATUS_PROCESSING
    )
    assert await svc._target_interval() == 30
    await store.mark_tracked(10, download_state="downloading")
    assert await svc._target_interval() == 2

    # Finalised: relax to the configured backstop.
    await store.mark_tracked(10, notified_declined=True)
    assert await svc._target_interval() == 600


@pytest.mark.asyncio
async def test_recently_approved_request_watches_at_two_seconds(store):
    await _track(store)
    bot = FakeBot(store, FakeSeerr())
    bot.config.poll_interval_seconds = 600
    svc = NotificationService(bot)

    # Pending approval stays on the slow cadence even if a watch was armed.
    await store.mark_tracked(10, request_status=REQUEST_PENDING)
    svc.watch_download(10)
    assert await svc._target_interval() == 30

    await store.mark_tracked(10, request_status=REQUEST_APPROVED)
    assert await svc._target_interval() == 2

    # Once the download finishes, the watch is dropped and the cadence relaxes.
    await store.mark_tracked(10, download_state="finished")
    assert await svc._target_interval() == 30


@pytest.mark.asyncio
async def test_check_one_detects_only_an_active_download(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        download_percent=0,
        downloading=False,
    )
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._check_one(await store.get_tracked(10))
    assert await svc._target_interval() == 2  # approved -> 2s grab watch
    assert (await store.get_tracked(10)).download_state is None

    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
        download_percent=1,
        downloading=True,
    )
    bot.seerr.info = info
    await svc._check_one(await store.get_tracked(10))
    assert await svc._target_interval() == 2
    assert (await store.get_tracked(10)).download_state == "downloading"

    # Queue item disappeared after downloading; Seerr hasn't flipped the media
    # to AVAILABLE yet, so the card should say the download finished.
    bot.seerr.info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_PROCESSING,
        media_type="movie",
        tmdb_id=603,
    )
    await svc._check_one(await store.get_tracked(10))
    assert (await store.get_tracked(10)).download_state == "finished"
    assert await svc._target_interval() == 30


@pytest.mark.asyncio
async def test_poll_updates_original_card_when_request_becomes_available(store):
    await _track(store)
    info = RequestInfo(
        id=10,
        request_status=REQUEST_APPROVED,
        media_status=STATUS_AVAILABLE,
        media_type="movie",
        tmdb_id=603,
    )
    bot = FakeBot(store, FakeSeerr(info))
    channel = FakeCardChannel(99)
    body = discord.Embed(title="The Matrix", color=discord.Color.gold())
    body.add_field(name="Status", value="⏳ Pending", inline=False)
    message = FakeCardMessage([body])
    channel.messages[500] = message
    bot.channels[99] = channel
    await store.add_request_message(10, 99, 500)

    await NotificationService(bot)._poll()

    status = next(field for field in message.embeds[-1].fields if field.name == "Status")
    assert status.value == "✅ Now available"


@pytest.mark.asyncio
async def test_notifies_on_declined(store):
    await _track(store)
    info = RequestInfo(id=10, request_status=REQUEST_DECLINED, media_status=None, media_type="movie", tmdb_id=603)
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == [(42, "❌ Request declined")]
    assert await store.pending_tracked() == []


@pytest.mark.asyncio
async def test_no_dm_while_in_flight(store):
    await _track(store)
    info = RequestInfo(id=10, request_status=REQUEST_PENDING, media_status=STATUS_PROCESSING, media_type="movie", tmdb_id=603)
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == []
    pending = await store.pending_tracked()
    assert len(pending) == 1 and pending[0].media_status == STATUS_PROCESSING


@pytest.mark.asyncio
async def test_no_dm_when_only_other_season_available(store):
    """A pre-existing season making the show PARTIALLY_AVAILABLE must not falsely
    mark a different requested season as landed (the S1-requested / S4-on-server bug)."""
    await _track(store, media_type="tv", seasons="1")
    info = RequestInfo(
        id=10,
        request_status=REQUEST_PENDING,
        media_status=STATUS_PARTIALLY_AVAILABLE,  # show rollup: S4 is already present
        media_type="tv",
        tmdb_id=603,
        season_status={1: STATUS_PROCESSING, 4: STATUS_AVAILABLE},
    )
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == []  # requested S1 hasn't landed — no DM
    pending = await store.pending_tracked()
    assert len(pending) == 1  # still in flight


@pytest.mark.asyncio
async def test_notifies_when_requested_season_lands(store):
    await _track(store, media_type="tv", seasons="1")
    info = RequestInfo(
        id=10,
        request_status=REQUEST_PENDING,
        media_status=STATUS_PARTIALLY_AVAILABLE,
        media_type="tv",
        tmdb_id=603,
        season_status={1: STATUS_AVAILABLE, 4: STATUS_AVAILABLE},
    )
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == [(42, "✅ Now available")]
    assert await store.pending_tracked() == []  # finalised
    body = bot.embeds[-1]
    assert (
        "[Season 1](https://www.themoviedb.org/tv/603/season/1)"
        in body.description
    )


@pytest.mark.asyncio
async def test_all_seasons_request_falls_back_to_show_rollup(store):
    """An "all seasons" request has no specific target, so partial availability
    (content has started landing) still triggers the DM."""
    await _track(store, media_type="tv", seasons="all")
    info = RequestInfo(
        id=10,
        request_status=REQUEST_PENDING,
        media_status=STATUS_PARTIALLY_AVAILABLE,
        media_type="tv",
        tmdb_id=603,
        season_status={1: STATUS_AVAILABLE, 2: STATUS_PROCESSING},
    )
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == [(42, "✅ Now available")]
    assert await store.pending_tracked() == []


@pytest.mark.asyncio
async def test_finalises_without_dm_when_notifications_off(store):
    await _track(store)
    info = RequestInfo(id=10, request_status=REQUEST_PENDING, media_status=STATUS_AVAILABLE, media_type="movie", tmdb_id=603)
    bot = FakeBot(store, FakeSeerr(info), notify_available=False)
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == []  # no DM
    assert await store.pending_tracked() == []  # but still finalised so we stop polling


def _issue(issue_id=5, status=ISSUE_RESOLVED):
    return IssueInfo(
        id=issue_id,
        issue_type=ISSUE_VIDEO,
        status=status,
        media_type="movie",
        tmdb_id=603,
        created_by_name="Admin",
        created_at="2026-06-15T00:00:00Z",
    )


@pytest.mark.asyncio
async def test_notifies_when_issue_resolved(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "The Matrix", ISSUE_VIDEO, "no subs", ISSUE_OPEN)
    bot = FakeBot(store, FakeSeerr(issues=[_issue(status=ISSUE_RESOLVED)]))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == [(42, "🛠️ Issue resolved")]
    assert await store.pending_issues() == []  # finalised, no repeat DMs
    one = await store.get_tracked_issue(5)
    assert one.status == ISSUE_RESOLVED and one.notified_resolved


@pytest.mark.asyncio
async def test_open_issue_stays_pending(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "X", ISSUE_VIDEO, "m", ISSUE_OPEN)
    bot = FakeBot(store, FakeSeerr(issues=[_issue(status=ISSUE_OPEN)]))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == []
    assert len(await store.pending_issues()) == 1


@pytest.mark.asyncio
async def test_resolved_issue_finalised_without_dm_when_off(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "X", ISSUE_VIDEO, "m", ISSUE_OPEN)
    bot = FakeBot(store, FakeSeerr(issues=[_issue()]), notify_issue_resolved=False)
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == []
    assert await store.pending_issues() == []  # still finalised


# -- re-grab import watching -------------------------------------------------


def _ago(seconds):
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


async def _regrab_issue(store, *, at, release="New.Release", by="1"):
    await store.add_tracked_issue(
        5, "42", "movie", 603, "The Matrix", ISSUE_VIDEO, "broken", ISSUE_OPEN
    )
    await store.mark_issue(
        5, regrab_state="grabbed", regrab_release=release, regrab_by=by, regrab_at=at
    )


@pytest.mark.asyncio
async def test_regrab_resolves_only_after_import(store):
    await _regrab_issue(store, at=_ago(300))
    seerr = FakeSeerr(issues=[_issue(status=ISSUE_OPEN)])
    bot = FakeBot(store, seerr)
    bot.arr = FakeArr(queue=[], has_file=True)  # download finished & imported
    svc = NotificationService(bot)

    await svc._poll()

    assert seerr.status_updates == [(5, True)]
    tracked = await store.get_tracked_issue(5)
    assert tracked.regrab_state == "imported"
    assert tracked.status == ISSUE_RESOLVED and tracked.notified_resolved
    assert (42, "🛠️ Issue resolved") in bot.sent  # reporter DM'd on import


@pytest.mark.asyncio
async def test_regrab_waits_while_still_downloading(store):
    await _regrab_issue(store, at=_ago(300))
    seerr = FakeSeerr(issues=[_issue(status=ISSUE_OPEN)])
    bot = FakeBot(store, seerr)
    bot.arr = FakeArr(queue=[{"title": "x", "progress": 40}], has_file=False)
    svc = NotificationService(bot)

    await svc._poll()

    assert seerr.status_updates == []
    tracked = await store.get_tracked_issue(5)
    assert tracked.regrab_state == "grabbed" and tracked.status == ISSUE_OPEN


@pytest.mark.asyncio
async def test_regrab_grace_period_before_first_check(store):
    """Right after the grab the queue may be empty — don't judge yet."""
    await _regrab_issue(store, at=_ago(10))
    bot = FakeBot(store, FakeSeerr(issues=[_issue(status=ISSUE_OPEN)]))
    bot.arr = FakeArr(queue=[], has_file=False)
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.arr.calls == []  # not even inspected yet
    assert (await store.get_tracked_issue(5)).regrab_state == "grabbed"


@pytest.mark.asyncio
async def test_regrab_failure_reopens_and_renotifies(store):
    """Queue empty + no file long after the grab: the download died. Flag it."""
    await _regrab_issue(store, at=_ago(30 * 60))
    seerr = FakeSeerr(issues=[_issue(status=ISSUE_OPEN)])
    bot = FakeBot(store, seerr)
    bot.arr = FakeArr(queue=[], has_file=False)
    svc = NotificationService(bot)

    await svc._poll()

    assert seerr.status_updates == []             # issue stays open
    tracked = await store.get_tracked_issue(5)
    assert tracked.regrab_state == "failed" and tracked.status == ISSUE_OPEN
    assert (1, "⚠️ Re-grab failed") in bot.sent   # admins get actionable cards back


@pytest.mark.asyncio
async def test_poll_cadence_adapts_to_webhook(store):
    bot = FakeBot(store, FakeSeerr())
    bot.config = SimpleNamespace(poll_interval_seconds=600)
    svc = NotificationService(bot)

    # No webhook configured -> tight cadence so polling stays near-real-time.
    bot.webhook_secret = ""
    await svc._poll()
    assert round(svc._loop.seconds) == 120

    # Webhook configured -> relax to the configured backstop.
    bot.webhook_secret = "abc"
    await svc._poll()
    assert round(svc._loop.seconds) == 600


@pytest.mark.asyncio
async def test_check_request_triggers_dm(store):
    """The webhook entry point re-checks one request and notifies, like the poller."""
    await _track(store)
    info = RequestInfo(id=10, request_status=REQUEST_PENDING, media_status=STATUS_AVAILABLE, media_type="movie", tmdb_id=603)
    bot = FakeBot(store, FakeSeerr(info))
    svc = NotificationService(bot)

    await svc.check_request(10)

    assert bot.sent == [(42, "✅ Now available")]
    assert await store.pending_tracked() == []  # finalised


@pytest.mark.asyncio
async def test_check_request_unknown_is_noop(store):
    bot = FakeBot(store, FakeSeerr())
    svc = NotificationService(bot)

    await svc.check_request(999)  # not tracked

    assert bot.sent == []


@pytest.mark.asyncio
async def test_check_issue_triggers_dm(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "The Matrix", ISSUE_VIDEO, "no subs", ISSUE_OPEN)
    bot = FakeBot(store, FakeSeerr(issues=[_issue(status=ISSUE_RESOLVED)]))
    svc = NotificationService(bot)

    await svc.check_issue(5)

    assert bot.sent == [(42, "🛠️ Issue resolved")]
    one = await store.get_tracked_issue(5)
    assert one.notified_resolved


@pytest.mark.asyncio
async def test_404_stops_tracking(store):
    await _track(store)
    bot = FakeBot(store, FakeSeerr(exc=SeerrError("Seerr returned 404: not found")))
    svc = NotificationService(bot)

    await svc._poll()

    assert bot.sent == []
    # request removed entirely
    assert await store.recent_tracked() == []


# -- external (web-UI) request adoption ------------------------------------


def _listed_request(
    req_id,
    *,
    created_at,
    media_status=STATUS_PROCESSING,
    request_status=REQUEST_PENDING,
    requested_by=7,
):
    return PendingRequest(
        id=req_id,
        media_type="movie",
        tmdb_id=600 + req_id,
        requested_by_id=requested_by,
        requested_by_name="Alice",
        seasons=[],
        created_at=created_at,
        request_status=request_status,
        media_status=media_status,
    )


@pytest.mark.asyncio
async def test_subscribe_creates_tracking_and_notifies_when_available(store):
    await store.save("42", 7, "alice", "alice@example.com")
    ref = MediaRequestRef(id=600, status=REQUEST_APPROVED, requested_by_id=99)
    seerr = FakeSeerr()
    seerr.media_requests = [ref]
    bot = FakeBot(store, seerr)
    svc = NotificationService(bot)

    outcome = await svc.subscribe("42", "movie", 603, "The Matrix", None)
    assert outcome.subscribed == 1
    tracked = await store.get_tracked(600)
    assert tracked is not None and tracked.source == "seerr"
    assert await store.list_request_subscribers(600) == ["42"]

    seerr.info = RequestInfo(
        id=600, request_status=REQUEST_APPROVED, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=99,
    )
    await svc.check_request(600)
    assert [uid for uid, _ in bot.sent] == [42]


@pytest.mark.asyncio
async def test_subscribe_adds_second_recipient_to_existing_tracked_request(store):
    await store.save("41", 8, "owner", "owner@example.com")
    await store.save("42", 7, "alice", "alice@example.com")
    await store.add_tracked_request(601, "41", "movie", 603, "The Matrix", None)
    seerr = FakeSeerr()
    seerr.media_requests = [MediaRequestRef(id=601, status=REQUEST_APPROVED, requested_by_id=8)]
    bot = FakeBot(store, seerr)
    svc = NotificationService(bot)

    outcome = await svc.subscribe("42", "movie", 603, "The Matrix", None)
    assert outcome.subscribed == 1
    seerr.info = RequestInfo(
        id=601, request_status=REQUEST_APPROVED, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=8,
    )
    await svc.check_request(601)
    assert {uid for uid, _ in bot.sent} == {41, 42}


@pytest.mark.asyncio
async def test_subscribe_reports_no_active_request(store):
    seerr = FakeSeerr()
    seerr.media_requests = []
    bot = FakeBot(store, seerr)
    svc = NotificationService(bot)

    outcome = await svc.subscribe("42", "movie", 603, "The Matrix", None)
    assert outcome.subscribed == 0
    assert not outcome.already_available and not outcome.declined


@pytest.mark.asyncio
async def test_webhook_adopts_external_request_and_dms(store):
    await store.save("42", 7, "alice", "alice@example.com")
    info = RequestInfo(
        id=555, request_status=2, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=7,
    )
    bot = FakeBot(store, FakeSeerr(info=info))
    svc = NotificationService(bot)

    await svc.check_request(555)  # webhook path: not tracked yet -> adopt

    tracked = await store.get_tracked(555)
    assert tracked is not None
    assert tracked.source == "seerr"
    assert tracked.discord_id == "42"
    assert tracked.title == "Title 603"
    assert tracked.notified_available
    assert [uid for uid, _ in bot.sent] == [42]


@pytest.mark.asyncio
async def test_webhook_adopts_external_request_and_dms_all_linked_ids(store):
    await store.save("42", 7, "alice", "alice@example.com")
    await store.save("43", 7, "alice2", "alice2@example.com")
    info = RequestInfo(
        id=556, request_status=2, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=7,
    )
    bot = FakeBot(store, FakeSeerr(info=info))
    svc = NotificationService(bot)

    await svc.check_request(556)

    assert {uid for uid, _ in bot.sent} == {42, 43}
    assert await store.list_tracked_request_recipients(556) == ["42", "43"]


@pytest.mark.asyncio
async def test_external_request_dms_ids_linked_after_adoption(store):
    await store.save("42", 7, "alice", "alice@example.com")
    processing = RequestInfo(
        id=560, request_status=2, media_status=STATUS_PROCESSING,
        media_type="movie", tmdb_id=603, requested_by_id=7,
    )
    bot = FakeBot(store, FakeSeerr(info=processing))
    svc = NotificationService(bot)

    await svc.check_request(560)  # adopt while still processing
    assert bot.sent == []
    await store.save("43", 7, "alice2", "alice2@example.com")

    bot.seerr.info = RequestInfo(
        id=560, request_status=2, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=7,
    )
    await svc.check_request(560)

    assert {uid for uid, _ in bot.sent} == {42, 43}


@pytest.mark.asyncio
async def test_bot_submitted_request_only_dms_original_requester(store):
    await store.save("42", 7, "alice", "alice@example.com")
    await store.save("43", 7, "alice2", "alice2@example.com")
    await _track(store, request_id=557)
    info = RequestInfo(
        id=557, request_status=2, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=7,
    )
    bot = FakeBot(store, FakeSeerr(info=info))
    svc = NotificationService(bot)

    await svc.check_request(557)

    assert [uid for uid, _ in bot.sent] == [42]


@pytest.mark.asyncio
async def test_webhook_adoption_skips_unlinked_requester(store):
    info = RequestInfo(
        id=556, request_status=2, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=99,  # never linked
    )
    bot = FakeBot(store, FakeSeerr(info=info))
    svc = NotificationService(bot)

    await svc.check_request(556)

    assert await store.get_tracked(556) is None
    assert bot.sent == []


@pytest.mark.asyncio
async def test_adoption_respects_toggle(store):
    await store.save("42", 7, "alice", "alice@example.com")
    info = RequestInfo(
        id=557, request_status=2, media_status=STATUS_AVAILABLE,
        media_type="movie", tmdb_id=603, requested_by_id=7,
    )
    bot = FakeBot(store, FakeSeerr(info=info), track_external=False)
    svc = NotificationService(bot)

    await svc.check_request(557)

    assert await store.get_tracked(557) is None
    assert bot.sent == []


@pytest.mark.asyncio
async def test_adopted_tv_request_records_seasons(store):
    await store.save("42", 7, "alice", "alice@example.com")
    info = RequestInfo(
        id=558, request_status=REQUEST_PENDING, media_status=STATUS_PROCESSING,
        media_type="tv", tmdb_id=1399, requested_by_id=7, requested_seasons=[2, 1],
    )
    bot = FakeBot(store, FakeSeerr(info=info))
    svc = NotificationService(bot)

    await svc.check_request(558)

    tracked = await store.get_tracked(558)
    assert tracked is not None and tracked.seasons == "1,2"
    assert bot.sent == []  # still processing — DM comes when it lands


@pytest.mark.asyncio
async def test_first_sweep_backfills_without_dms(store):
    await store.save("42", 7, "alice", "alice@example.com")
    listed = [
        _listed_request(1, created_at="2026-08-02T00:00:00.000Z", media_status=STATUS_AVAILABLE),
        _listed_request(2, created_at="2026-08-01T00:00:00.000Z", request_status=REQUEST_DECLINED),
        _listed_request(3, created_at="2026-07-31T00:00:00.000Z"),  # still processing
        _listed_request(4, created_at="2026-07-30T00:00:00.000Z", requested_by=99),  # unlinked
    ]
    bot = FakeBot(store, FakeSeerr(listed=listed))
    svc = NotificationService(bot)

    await svc._sync_external_requests()

    # Terminal-state requests adopted pre-notified: history without a DM blast.
    assert (await store.get_tracked(1)).notified_available
    assert (await store.get_tracked(2)).notified_declined
    in_flight = await store.get_tracked(3)
    assert not in_flight.notified_available and not in_flight.notified_declined
    assert await store.get_tracked(4) is None  # unlinked requester skipped
    from vaultrequestrr.notifications import EXTERNAL_CURSOR_KEY

    assert await store.get_setting(EXTERNAL_CURSOR_KEY) == "2026-08-02T00:00:00.000Z"
    assert bot.sent == []


@pytest.mark.asyncio
async def test_sweep_adopts_only_newer_than_cursor(store):
    from vaultrequestrr.notifications import EXTERNAL_CURSOR_KEY

    await store.save("42", 7, "alice", "alice@example.com")
    await store.set_setting(EXTERNAL_CURSOR_KEY, "2026-08-01T00:00:00.000Z")
    listed = [
        _listed_request(5, created_at="2026-08-02T00:00:00.000Z", media_status=STATUS_AVAILABLE),
        _listed_request(6, created_at="2026-07-30T00:00:00.000Z", media_status=STATUS_AVAILABLE),
    ]
    bot = FakeBot(store, FakeSeerr(listed=listed))
    svc = NotificationService(bot)

    await svc._sync_external_requests()

    adopted = await store.get_tracked(5)
    # Adopted live (not backfill): stays pending so the next check DMs it.
    assert adopted is not None and not adopted.notified_available
    assert await store.get_tracked(6) is None  # older than the cursor
    assert await store.get_setting(EXTERNAL_CURSOR_KEY) == "2026-08-02T00:00:00.000Z"
