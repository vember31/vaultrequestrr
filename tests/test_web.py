from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from vaultrequestrr.arr import ArrManager
from vaultrequestrr.linking import AccountLinker
from vaultrequestrr.seerr import SeerrUser
from vaultrequestrr.store import LinkStore
from vaultrequestrr.web import WebDashboard


class FakeSeerr:
    def __init__(self):
        self.status_updates = []
        self.approved = []
        self.declined = []
        self.pending = []
        self.server_version = None
        self.supports_issue_attribution = False
        self.users = []
        self.notification_settings = {}
        self.writebacks = []

    async def test_connection(self):
        return None

    async def list_users(self):
        return self.users

    async def get_notification_settings(self, user_id):
        return self.notification_settings.get(user_id, {})

    async def add_discord_id(self, user_id, discord_id):
        self.writebacks.append((user_id, discord_id))

    async def list_pending_requests(self, *, take=100):
        return self.pending

    async def approve_request(self, request_id):
        self.approved.append(request_id)

    async def decline_request(self, request_id):
        self.declined.append(request_id)

    async def get_title(self, media_type, tmdb_id):
        return f"Title {tmdb_id}"

    async def get_media_summary(self, media_type, tmdb_id):
        from vaultrequestrr.seerr import MediaSummary

        return MediaSummary(
            media_type=media_type, tmdb_id=tmdb_id, title="The Matrix",
            release_date="1999-03-30", runtime=136, genres=["Action", "Sci-Fi"],
            overview="A hacker discovers reality is a simulation.",
            poster_url="https://image.tmdb.org/t/p/w300/x.jpg",
        )

    async def list_service_instances(self, kind):
        from vaultrequestrr.seerr import ServiceInstance

        if kind == "sonarr":
            return [
                ServiceInstance(
                    kind="sonarr", id=2, name="Anime Sonarr", hostname="anime",
                    port=8989, use_ssl=False, is_default=False, is_4k=False, profile="HD",
                )
            ]
        return []

    async def list_issues(self, *, take=100):
        return []

    async def update_issue_status(self, issue_id, *, resolved):
        self.status_updates.append((issue_id, resolved))

    async def get_media_service(self, media_type, tmdb_id):
        return 0, 110


class FakePlex:
    async def list_libraries(self):
        from vaultrequestrr.plex import PlexLibrary

        return [PlexLibrary(1, "Movies", "movie"), PlexLibrary(2, "TV", "show")]

    async def aclose(self):
        pass


class FakeNotifications:
    def __init__(self):
        self.requests = []
        self.issues = []
        self.arr_events = []
        self.watched = []

    async def check_request(self, request_id):
        self.requests.append(request_id)

    async def check_issue(self, issue_id):
        self.issues.append(issue_id)

    async def arr_event(self, **kwargs):
        self.arr_events.append(kwargs)

    def watch_download(self, request_id):
        self.watched.append(request_id)


class FakeBot:
    def __init__(self, store):
        self.store = store
        self.seerr = FakeSeerr()
        self.linker = AccountLinker(self.seerr, store)
        self.arr = ArrManager(self)
        self.config = SimpleNamespace(
            web_password="secret",
            web_auth_disabled=False,
            web_port=5056,
            seerr_url="http://seerr:5055",
            seerr_public_url=None,
            seerr_api_key="envkey",
            qbittorrent_url=None,
            qbittorrent_username=None,
            qbittorrent_password=None,
            webhook_secret="hook-secret",
            admin_discord_ids=(),
            approvals_channel_id=None,
            issue_notify_discord_ids=(),
            issues_channel_id=None,
            public_requests=None,
            public_request_flow=None,
            requests_channel_id=None,
            allow_all_seasons=None,
            display_timezone=None,
            show_quota_in_notifications=None,
            invite_admins_only=None,
            plex_token=None,
            plex_machine_id=None,
            plex_server_name=None,
            plex_invites_enabled=None,
            plex_invite_limit=None,
            plex_shared_libraries=None,
            bot_status_text=None,
            bot_status_type=None,
            bot_status_url=None,
            anime_sonarr_server_id=None,
            anime_sonarr_profile_id=None,
            anime_sonarr_root_folder=None,
            anime_radarr_server_id=None,
            anime_radarr_profile_id=None,
            anime_radarr_root_folder=None,
        )
        self.notifications = FakeNotifications()
        self.runtime = SimpleNamespace(
            require_linking=True,
            notify_on_available=True,
            notify_on_declined=True,
            notify_on_issue_resolved=True,
            log_level="INFO",
            show_quota_in_notifications=False,
            display_timezone="UTC",
            allow_all_seasons=True,
            track_external_requests=True,
            public_requests=True,
            public_request_flow=True,
            bot_status_text="",
            bot_status_type="watching",
            bot_status_url="",
        )
        self.applied = None
        self.public_applied = None
        self.plex = None
        self.plex_applied = None

    @property
    def seerr_url(self):
        return self.config.seerr_url

    @property
    def seerr_public_url(self):
        return self.public_applied or self.config.seerr_public_url or self.seerr_url

    async def apply_seerr_connection(self, url, key):
        self.applied = (url, key)

    def apply_seerr_public_url(self, url):
        self.public_applied = url

    async def qbittorrent_settings(self):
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

    async def apply_qbittorrent_connection(self, url, username, password):
        self.qbittorrent_applied = (url, username, password)

    async def apply_effective_qbittorrent(self):
        settings = await self.qbittorrent_settings()
        if settings is None:
            await self.apply_qbittorrent_connection("", "", "")
        else:
            await self.apply_qbittorrent_connection(*settings)

    async def effective_webhook_secret(self):
        stored = await self.store.get_setting("webhook_secret")
        if stored is not None:
            return stored
        return self.config.webhook_secret

    async def admin_ids(self):
        stored = await self.store.get_setting("admin_discord_ids")
        if stored is not None:
            return {int(p) for p in stored.split(",") if p.strip().isdigit()}
        return set(getattr(self.config, "admin_discord_ids", ()))

    async def approvals_channel_id(self):
        stored = await self.store.get_setting("approvals_channel_id")
        if stored is not None:
            return int(stored) if stored.strip().isdigit() else None
        return getattr(self.config, "approvals_channel_id", None)

    async def requests_channel_id(self):
        if self.config.requests_channel_id is not None:
            return self.config.requests_channel_id
        stored = await self.store.get_setting("requests_channel_id")
        if stored is not None:
            return int(stored) if stored.strip().isdigit() else None
        return None

    async def plex_token(self):
        return self.config.plex_token or await self.store.get_setting("plex_token")

    async def plex_machine_id(self):
        return self.config.plex_machine_id or await self.store.get_setting(
            "plex_machine_id"
        )

    async def plex_server_name(self):
        return self.config.plex_server_name or await self.store.get_setting(
            "plex_server_name"
        )

    async def plex_invites_enabled(self):
        if self.config.plex_invites_enabled is not None:
            return self.config.plex_invites_enabled
        return (await self.store.get_setting("plex_invites_enabled")) == "1"

    async def plex_invite_limit(self):
        if self.config.plex_invite_limit is not None:
            return self.config.plex_invite_limit
        raw = await self.store.get_setting("plex_invite_limit")
        try:
            return int(raw) if raw is not None else 3
        except ValueError:
            return 3

    async def plex_shared_libraries(self):
        if self.config.plex_shared_libraries is not None:
            return self.config.plex_shared_libraries
        return await self.store.get_setting("plex_shared_libraries") or ""

    async def invite_admins_only(self):
        if self.config.invite_admins_only is not None:
            return self.config.invite_admins_only
        stored = await self.store.get_setting("invite_admins_only")
        if stored is None:
            return True
        return stored == "1"

    async def _anime_setting(self, key, env_default):
        stored = await self.store.get_setting(key)
        if stored is not None:
            stored = stored.strip()
            if not stored:
                return None
            if key.endswith(("_server_id", "_profile_id")):
                return int(stored) if stored.isdigit() else None
            return stored
        return env_default

    async def plex_client_id(self):
        return "cid"

    async def apply_plex_connection(self, token, machine_id):
        self.plex_applied = (token, machine_id)
        self.plex = FakePlex()

    async def apply_bot_status(self):
        self.status_applied = (
            self.runtime.bot_status_text,
            self.runtime.bot_status_type,
            self.runtime.bot_status_url,
        )

    def is_ready(self):
        return True


@pytest.fixture
async def client(tmp_path):
    store = LinkStore(str(tmp_path / "links.sqlite3"))
    await store.connect()
    dash = WebDashboard(FakeBot(store))
    server = TestServer(dash.build_app())
    cli = TestClient(server)
    await cli.start_server()
    try:
        yield cli, store, dash
    finally:
        await cli.close()
        await store.close()


@pytest.mark.asyncio
async def test_requires_auth_redirects_to_login(client):
    cli, _store, _dash = client
    resp = await cli.get("/", allow_redirects=False)
    assert resp.status == 302
    assert resp.headers["Location"] == "/login"


@pytest.mark.asyncio
async def test_wrong_password_rejected(client):
    cli, _store, _dash = client
    resp = await cli.post("/login", data={"password": "nope"}, allow_redirects=False)
    assert resp.status == 302
    assert "error" in resp.headers["Location"]


@pytest.mark.asyncio
async def test_login_then_dashboard_and_links(client):
    cli, store, _dash = client
    await store.save("999", 7, "alice", "alice@example.com")

    # correct password sets a session cookie
    resp = await cli.post("/login", data={"password": "secret"}, allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"] == "/"

    home = await cli.get("/")
    assert home.status == 200
    text = await home.text()
    assert "Linked users" in text
    # The two request tiles are distinct: Seerr's approval queue vs bot-tracked
    # in-flight requests (conflating them made the count never match the list).
    assert "Awaiting approval" in text and "Requests in flight" in text

    links = await cli.get("/links")
    body = await links.text()
    assert "alice" in body and "999" in body


@pytest.mark.asyncio
async def test_settings_toggle_updates_runtime(client):
    cli, _store, dash = client
    await cli.post("/login", data={"password": "secret"})

    # submit with only notify_on_available checked
    await cli.post(
        "/settings",
        data={"notify_on_available": "on", "log_level": "DEBUG"},
        allow_redirects=False,
    )
    rt = dash.bot.runtime
    assert rt.notify_on_available is True
    assert rt.require_linking is False  # unchecked => off
    assert rt.notify_on_declined is False
    assert rt.log_level == "DEBUG"
    # "All seasons" unchecked => disabled, and persisted for restarts.
    assert rt.allow_all_seasons is False
    assert await _store.get_setting("allow_all_seasons") == "0"

    # Web-UI request tracking unchecked => disabled, and persisted for restarts.
    assert rt.track_external_requests is False
    assert await _store.get_setting("track_external_requests") == "0"

    # Quota visibility unchecked => hidden (the default), and persisted.
    assert rt.show_quota_in_notifications is False
    assert await _store.get_setting("show_quota_in_notifications") == "0"

    await cli.post(
        "/settings",
        data={
            "allow_all_seasons": "on",
            "track_external_requests": "on",
            "show_quota_in_notifications": "on",
            "log_level": "DEBUG",
        },
        allow_redirects=False,
    )
    assert rt.allow_all_seasons is True
    assert await _store.get_setting("allow_all_seasons") == "1"
    assert rt.track_external_requests is True
    assert await _store.get_setting("track_external_requests") == "1"
    assert rt.show_quota_in_notifications is True
    assert await _store.get_setting("show_quota_in_notifications") == "1"


@pytest.mark.asyncio
async def test_activity_shows_seerr_id_with_discord_hover(client):
    cli, store, _dash = client
    await store.save("999", 7, "alice", "alice@example.com")
    await store.add_tracked_request(
        request_id=1, discord_id="999", media_type="movie", tmdb_id=603,
        title="The Matrix", seasons=None,
    )
    await cli.post("/login", data={"password": "secret"})

    body = await (await cli.get("/activity")).text()
    assert ">alice<" in body                   # Seerr account name shown, not the raw id
    assert "Discord ID: 999 · Seerr #7" in body  # ids revealed on hover
    assert 'class="detailtoggle" data-id="1"' in body  # per-row details control
    assert (
        '<a href="https://www.themoviedb.org/movie/603"' in body
        and "The Matrix</a>" in body
    )  # title links to TMDB


@pytest.mark.asyncio
async def test_activity_detail_fragment(client):
    cli, store, _dash = client
    await store.add_tracked_request(
        request_id=2, discord_id="999", media_type="movie", tmdb_id=603,
        title="The Matrix", seasons=None,
    )
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.get("/activity/detail?id=2")
    assert resp.status == 200
    frag = await resp.text()
    assert "1999-03-30" in frag               # release date from Seerr
    assert "Action, Sci-Fi" in frag           # genres
    assert "simulation" in frag               # overview
    assert "themoviedb.org/movie/603" in frag # TMDB link

    # Unknown request id degrades gracefully rather than erroring.
    missing = await cli.get("/activity/detail?id=999999")
    assert missing.status == 200
    assert "No details available" in await missing.text()


@pytest.mark.asyncio
async def test_logo_served_and_referenced(client):
    cli, _store, _dash = client
    # Public (no login needed) so it loads on the sign-in page too.
    resp = await cli.get("/icon.png")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/png"

    await cli.post("/login", data={"password": "secret"})
    body = await (await cli.get("/settings")).text()
    assert 'href="/icon.png"' in body  # favicon
    assert 'src="/icon.png"' in body   # sidebar brand


@pytest.mark.asyncio
async def test_anime_routing_saves_and_renders(client):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})

    await cli.post(
        "/settings/anime",
        data={
            "anime_sonarr_server_id": "2",
            "anime_sonarr_profile_id": "7",
            "anime_sonarr_root_folder": "/tv/anime",
            "anime_radarr_server_id": "",
        },
        allow_redirects=False,
    )

    assert await store.get_setting("anime_sonarr_server_id") == "2"
    assert await store.get_setting("anime_sonarr_profile_id") == "7"
    assert await store.get_setting("anime_sonarr_root_folder") == "/tv/anime"
    assert await store.get_setting("anime_radarr_server_id") == ""

    page = await (await cli.get("/settings")).text()
    assert "Anime routing" in page
    assert 'value="/tv/anime"' in page
    # Server is chosen from a dropdown of Seerr's instances, not a free-text id.
    assert "<select name=\"anime_sonarr_server_id\">" in page
    assert "Anime Sonarr (id 2)" in page
    assert "— Disabled —" in page


@pytest.mark.asyncio
async def test_issues_page_lists_and_resolves(client):
    cli, store, dash = client
    await store.save("42", 7, "neo", "neo@example.com")
    await store.add_tracked_issue(5, "42", "movie", 603, "The Matrix", 1, "no subs", 1)
    await cli.post("/login", data={"password": "secret"})

    page = await cli.get("/issues")
    body = await page.text()
    assert "The Matrix" in body and "neo" in body and "Video" in body and "Resolve" in body
    assert "Re-grab" in body

    resp = await cli.post(
        "/issues/resolve", data={"issue_id": "5"}, allow_redirects=False
    )
    assert resp.status == 302 and resp.headers["Location"].startswith("/issues")
    assert dash.bot.seerr.status_updates == [(5, True)]
    one = await store.get_tracked_issue(5)
    assert one.status == 2  # ISSUE_RESOLVED


@pytest.mark.asyncio
async def test_issue_remove_requires_resolved(client):
    cli, store, _dash = client
    await store.add_tracked_issue(5, "42", "movie", 603, "The Matrix", 1, "bad", 1)
    await cli.post("/login", data={"password": "secret"})

    # Open issue: removal refused.
    resp = await cli.post("/issues/remove", data={"issue_id": "5"}, allow_redirects=False)
    assert resp.status == 302 and "Resolve" in resp.headers["Location"]
    assert await store.get_tracked_issue(5) is not None

    # Resolved issue: removed, along with its card records.
    await store.mark_issue(5, status=2)
    await store.add_issue_message(5, 100, 1)
    resp = await cli.post("/issues/remove", data={"issue_id": "5"}, allow_redirects=False)
    assert resp.status == 302 and "removed" in resp.headers["Location"]
    assert await store.get_tracked_issue(5) is None
    assert await store.list_issue_messages(5) == []


@pytest.mark.asyncio
async def test_issues_clear_removes_only_resolved(client):
    cli, store, _dash = client
    await store.add_tracked_issue(5, "42", "movie", 603, "Fixed", 1, "m", 2)
    await store.add_tracked_issue(6, "42", "movie", 604, "Broken", 1, "m", 1)
    await cli.post("/login", data={"password": "secret"})

    page = await cli.get("/issues")
    assert "Clear resolved" in await page.text()

    resp = await cli.post("/issues/clear", allow_redirects=False)
    assert resp.status == 302 and "Removed%201" in resp.headers["Location"]
    assert await store.get_tracked_issue(5) is None
    assert (await store.get_tracked_issue(6)).title == "Broken"  # open one survives


@pytest.mark.asyncio
async def test_issue_research_action_invokes_arr(client, monkeypatch):
    cli, store, _dash = client
    await store.add_tracked_issue(5, "42", "movie", 603, "The Matrix", 1, "bad", 1)
    await cli.post("/login", data={"password": "secret"})

    from vaultrequestrr.arr import ResearchResult

    calls = []

    async def fake_research(media_type, tmdb_id, *, season=None, episode=None):
        calls.append((media_type, tmdb_id, season, episode))
        return ResearchResult(True, "Grabbed “Good Release”.", release="Good Release")

    monkeypatch.setattr(_dash.bot.arr, "research", fake_research)

    resp = await cli.post(
        "/issues/research", data={"issue_id": "5"}, allow_redirects=False
    )
    assert resp.status == 302 and resp.headers["Location"].startswith("/issues")
    assert calls == [("movie", 603, None, None)]
    # A grab does NOT resolve the issue — the poller resolves it on import.
    assert _dash.bot.seerr.status_updates == []
    tracked = await store.get_tracked_issue(5)
    assert tracked.status == 1  # still ISSUE_OPEN
    assert tracked.regrab_state == "grabbed"
    assert tracked.regrab_release == "Good Release" and tracked.regrab_by == "dashboard"

    # A second re-grab while the first is in flight is refused.
    resp = await cli.post(
        "/issues/research", data={"issue_id": "5"}, allow_redirects=False
    )
    assert resp.status == 302 and "flight" in resp.headers["Location"]
    assert calls == [("movie", 603, None, None)]  # not fired again


@pytest.mark.asyncio
async def test_issue_research_no_grab_leaves_issue_open(client, monkeypatch):
    cli, store, _dash = client
    await store.add_tracked_issue(6, "42", "movie", 603, "The Matrix", 1, "bad", 1)
    await cli.post("/login", data={"password": "secret"})

    from vaultrequestrr.arr import ResearchResult

    async def fake_research(media_type, tmdb_id, *, season=None, episode=None):
        return ResearchResult(False, "No releases found — nothing was changed.")

    monkeypatch.setattr(_dash.bot.arr, "research", fake_research)

    resp = await cli.post(
        "/issues/research", data={"issue_id": "6"}, allow_redirects=False
    )
    assert resp.status == 302
    assert _dash.bot.seerr.status_updates == []  # not resolved without a grab


@pytest.mark.asyncio
async def test_settings_page_renders(client):
    cli, _store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    page = await cli.get("/settings")
    body = await page.text()
    assert page.status == 200
    assert "Seerr connection" in body and "Bot behaviour" in body
    assert "Radarr / Sonarr connections" in body  # editable arr manager
    assert "qBittorrent progress" in body  # live download-progress source
    assert "http://seerr:5055" in body  # current URL pre-filled
    assert "Public Seerr URL" in body  # optional user-facing link base
    # Grouped into tabbed sections rather than one flat stack of cards.
    assert 'class="subnav"' in body
    assert 'data-tab="approvals"' in body and 'data-panel="services"' in body


@pytest.mark.asyncio
async def test_arr_add_and_delete(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    async def ok_probe(base_url, api_key):
        return None

    monkeypatch.setattr(dash, "_probe_arr", staticmethod(ok_probe))

    resp = await cli.post(
        "/settings/arr/add",
        data={"kind": "radarr", "label": "Radarr 4K", "base_url": "http://r:7878/",
              "api_key": "abc", "is_4k": "on", "is_default": "on"},
        allow_redirects=False,
    )
    assert resp.status == 302
    instances = await store.list_arr_instances()
    assert len(instances) == 1
    inst = instances[0]
    assert inst.label == "Radarr 4K" and inst.is_4k and inst.is_default
    assert inst.base_url == "http://r:7878"  # trailing slash trimmed

    resp = await cli.post(
        "/settings/arr/delete", data={"id": inst.id}, allow_redirects=False
    )
    assert resp.status == 302
    assert await store.list_arr_instances() == []


@pytest.mark.asyncio
async def test_arr_add_rejects_unreachable(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    from vaultrequestrr.arr import ArrError

    async def bad_probe(base_url, api_key):
        raise ArrError("connection refused")

    monkeypatch.setattr(dash, "_probe_arr", staticmethod(bad_probe))

    resp = await cli.post(
        "/settings/arr/add",
        data={"kind": "radarr", "label": "Bad", "base_url": "http://x", "api_key": "k"},
        allow_redirects=False,
    )
    assert resp.status == 302 and "couldn" in resp.headers["Location"].lower()
    assert await store.list_arr_instances() == []  # not persisted


class _FakeProbe:
    """Stand-in for SeerrClient used to validate a connection edit."""

    ok = True

    def __init__(self, url, key):
        _FakeProbe.last = (url, key)

    async def test_connection(self):
        if not _FakeProbe.ok:
            from vaultrequestrr.seerr import SeerrError

            raise SeerrError("bad host")

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_connection_action_validates_and_persists(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    monkeypatch.setattr("vaultrequestrr.web.SeerrClient", _FakeProbe)
    _FakeProbe.ok = True

    resp = await cli.post(
        "/settings/connection",
        data={
            "seerr_url": "http://new:5055/",
            "seerr_public_url": "https://requests.example.com/",
            "seerr_api_key": "newkey",
        },
        allow_redirects=False,
    )
    assert resp.status == 302
    assert await store.get_setting("seerr_url") == "http://new:5055"  # trailing slash trimmed
    assert (
        await store.get_setting("seerr_public_url")
        == "https://requests.example.com"
    )
    assert await store.get_setting("seerr_api_key") == "newkey"
    assert dash.bot.applied == ("http://new:5055", "newkey")
    assert dash.bot.public_applied == "https://requests.example.com"


@pytest.mark.asyncio
async def test_connection_action_rejects_bad_connection(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    monkeypatch.setattr("vaultrequestrr.web.SeerrClient", _FakeProbe)
    _FakeProbe.ok = False

    resp = await cli.post(
        "/settings/connection",
        data={"seerr_url": "http://bad:5055", "seerr_api_key": "x"},
        allow_redirects=False,
    )
    assert resp.status == 302 and "connect" in resp.headers["Location"].lower()
    assert await store.get_setting("seerr_url") is None  # not persisted
    assert dash.bot.applied is None  # live client untouched


@pytest.mark.asyncio
async def test_connection_action_keeps_existing_key_when_blank(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    await store.set_setting("seerr_api_key", "saved")
    monkeypatch.setattr("vaultrequestrr.web.SeerrClient", _FakeProbe)
    _FakeProbe.ok = True

    await cli.post(
        "/settings/connection",
        data={"seerr_url": "http://new:5055", "seerr_api_key": ""},
        allow_redirects=False,
    )
    # blank key field keeps the stored key, and that's what gets applied
    assert await store.get_setting("seerr_api_key") == "saved"
    assert dash.bot.applied == ("http://new:5055", "saved")


class _FakeQbtProbe:
    """Stand-in for QBittorrentClient used to validate a connection edit."""

    ok = True
    last = None

    def __init__(self, url, username="", password="", **kwargs):
        _FakeQbtProbe.last = (url, username, password)

    async def login(self):
        if not _FakeQbtProbe.ok:
            from vaultrequestrr.qbittorrent import QBittorrentError

            raise QBittorrentError("bad credentials")

    async def version(self):
        return "v5.0.0"

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_qbittorrent_settings_save_and_apply(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    monkeypatch.setattr("vaultrequestrr.web.QBittorrentClient", _FakeQbtProbe)
    _FakeQbtProbe.ok = True

    resp = await cli.post(
        "/settings/qbittorrent",
        data={
            "qbittorrent_url": "http://qbt:8080/",
            "qbittorrent_username": "admin",
            "qbittorrent_password": "secret",
        },
        allow_redirects=False,
    )
    assert resp.status == 302
    assert await store.get_setting("qbittorrent_url") == "http://qbt:8080"
    assert await store.get_setting("qbittorrent_username") == "admin"
    assert await store.get_setting("qbittorrent_password") == "secret"
    assert dash.bot.qbittorrent_applied == ("http://qbt:8080", "admin", "secret")
    assert _FakeQbtProbe.last == ("http://qbt:8080", "admin", "secret")

    page = await (await cli.get("/settings")).text()
    assert "http://qbt:8080" in page and "admin" in page
    assert 'name="qbittorrent_password" value="secret"' not in page


@pytest.mark.asyncio
async def test_qbittorrent_settings_reject_bad_connection(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    monkeypatch.setattr("vaultrequestrr.web.QBittorrentClient", _FakeQbtProbe)
    _FakeQbtProbe.ok = False

    resp = await cli.post(
        "/settings/qbittorrent",
        data={
            "qbittorrent_url": "http://bad:8080",
            "qbittorrent_username": "admin",
            "qbittorrent_password": "nope",
        },
        allow_redirects=False,
    )
    assert resp.status == 302 and "connect" in resp.headers["Location"].lower()
    assert await store.get_setting("qbittorrent_url") is None  # not persisted


@pytest.mark.asyncio
async def test_qbittorrent_settings_clear_disables_progress(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    await store.set_setting("qbittorrent_url", "http://qbt:8080")
    await store.set_setting("qbittorrent_username", "admin")
    await store.set_setting("qbittorrent_password", "secret")

    resp = await cli.post(
        "/settings/qbittorrent", data={"clear": "on"}, allow_redirects=False
    )
    assert resp.status == 302
    assert await store.get_setting("qbittorrent_url") == ""
    assert dash.bot.qbittorrent_applied == ("", "", "")


@pytest.mark.asyncio
async def test_logs_page_shows_records(client):
    import logging

    from vaultrequestrr import logbuffer

    cli, _store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    logbuffer.install()
    logging.getLogger("vaultrequestrr.webtest").warning("LOGS-PAGE-MARKER")

    resp = await cli.get("/logs")
    assert resp.status == 200
    text = await resp.text()
    assert "LOGS-PAGE-MARKER" in text


@pytest.mark.asyncio
async def test_unlink_action(client):
    cli, store, _dash = client
    await store.save("999", 7, "alice", "a@e.com")
    await cli.post("/login", data={"password": "secret"})

    await cli.post("/links/unlink", data={"discord_id": "999"}, allow_redirects=False)
    assert await store.get("999") is None


# -- Plex invites ----------------------------------------------------------


class _FakePlexAuth:
    """Stand-in for PlexAuth in the web login/server flow."""

    token = "owner-token"
    servers = None

    def __init__(self, *, transport=None):
        pass

    async def create_pin(self, client_id):
        return 42, "ABCD", "https://app.plex.tv/auth#?clientID=cid&code=ABCD"

    async def check_pin(self, pin_id, client_id, code=None):
        return _FakePlexAuth.token

    async def list_servers(self, token, client_id):
        from vaultrequestrr.plex import PlexServer

        if _FakePlexAuth.servers is not None:
            return _FakePlexAuth.servers
        return [PlexServer("Home", "machine123")]

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_settings_page_shows_login_when_no_plex(client):
    cli, _store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    body = await (await cli.get("/settings")).text()
    assert "Plex Invites" in body and "Login with Plex" in body


@pytest.mark.asyncio
async def test_plex_login_and_poll_persists_token(client, monkeypatch):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    monkeypatch.setattr("vaultrequestrr.web.PlexAuth", _FakePlexAuth)
    _FakePlexAuth.token = "owner-token"

    r = await cli.post("/settings/plex/login")
    d = await r.json()
    assert d["pin_id"] == 42 and "auth_url" in d

    poll = await (await cli.get(f"/settings/plex/poll?pin_id={d['pin_id']}")).json()
    assert poll["authenticated"] is True
    assert await store.get_setting("plex_token") == "owner-token"


@pytest.mark.asyncio
async def test_plex_poll_not_yet_authorised(client, monkeypatch):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    monkeypatch.setattr("vaultrequestrr.web.PlexAuth", _FakePlexAuth)
    _FakePlexAuth.token = None
    try:
        poll = await (await cli.get("/settings/plex/poll?pin_id=42")).json()
        assert poll["authenticated"] is False
        assert await store.get_setting("plex_token") is None
    finally:
        _FakePlexAuth.token = "owner-token"


@pytest.mark.asyncio
async def test_plex_server_action_connects(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    await store.set_setting("plex_token", "owner-token")

    resp = await cli.post(
        "/settings/plex/server",
        data={"server": "machine123|Home"},
        allow_redirects=False,
    )
    assert resp.status == 302
    assert await store.get_setting("plex_machine_id") == "machine123"
    assert await store.get_setting("plex_server_name") == "Home"
    assert dash.bot.plex_applied == ("owner-token", "machine123")


@pytest.mark.asyncio
async def test_plex_invite_settings_saved(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    # Pretend Plex is connected so the controls render and save.
    await store.set_setting("plex_token", "owner-token")
    await store.set_setting("plex_machine_id", "machine123")
    await store.set_setting("plex_server_name", "Home")
    dash.bot.plex = FakePlex()

    page = await (await cli.get("/settings")).text()
    assert "Enable" in page and "Movies" in page  # library list rendered
    # Admin-only invites default to on when neither env nor a saved value exists.
    assert 'name="invite_admins_only" checked' in page

    resp = await cli.post(
        "/settings/plex",
        data=[("enabled", "on"), ("limit", "5"), ("library", "1"), ("library", "2")],
        allow_redirects=False,
    )
    assert resp.status == 302
    assert await store.get_setting("plex_invites_enabled") == "1"
    assert await store.get_setting("invite_admins_only") == "0"
    assert await store.get_setting("plex_invite_limit") == "5"
    assert await store.get_setting("plex_shared_libraries") == "1,2"

    # Re-checking the box allows admins-only again.
    await cli.post(
        "/settings/plex",
        data=[("enabled", "on"), ("invite_admins_only", "on"), ("limit", "5")],
        allow_redirects=False,
    )
    assert await store.get_setting("invite_admins_only") == "1"


@pytest.mark.asyncio
async def test_plex_admin_only_invites_reflects_env(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    await store.set_setting("plex_token", "owner-token")
    await store.set_setting("plex_machine_id", "machine123")
    await store.set_setting("plex_server_name", "Home")
    dash.bot.plex = FakePlex()

    dash.bot.config.invite_admins_only = False
    page = await (await cli.get("/settings")).text()
    assert 'name="invite_admins_only" checked' not in page
    assert "INVITE_ADMINS_ONLY" in page
    assert await dash.bot.invite_admins_only() is False


@pytest.mark.asyncio
async def test_plex_disconnect_clears(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    await store.set_setting("plex_token", "owner-token")
    await store.set_setting("plex_machine_id", "machine123")
    dash.bot.plex = FakePlex()

    resp = await cli.post("/settings/plex/disconnect", allow_redirects=False)
    assert resp.status == 302
    assert not await store.get_setting("plex_token")
    assert not await store.get_setting("plex_machine_id")
    assert dash.bot.plex is None


@pytest.mark.asyncio
async def test_per_user_invite_limit_override(client):
    cli, store, _dash = client
    await store.save("999", 7, "alice", "a@e.com")
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/links/limit", data={"discord_id": "999", "limit": "10"}, allow_redirects=False
    )
    assert resp.status == 302 and resp.headers["Location"].startswith("/links")
    assert (await store.get("999")).invite_limit == 10

    # blank clears the override
    await cli.post("/links/limit", data={"discord_id": "999", "limit": ""})
    assert (await store.get("999")).invite_limit is None


@pytest.mark.asyncio
async def test_links_page_shows_invite_column(client):
    cli, store, _dash = client
    await store.save("999", 7, "alice", "a@e.com")
    await store.add_invite("999", "friend@e.com", status="sent")
    await cli.post("/login", data={"password": "secret"})
    body = await (await cli.get("/links")).text()
    assert "Invites (used / limit)" in body


@pytest.mark.asyncio
async def test_invites_page_lists_sent(client):
    cli, store, _dash = client
    await store.save("999", 7, "alice", "a@e.com")
    await store.add_invite("999", "friend@e.com", status="sent")
    await store.add_invite("999", "dupe@e.com", status="failed")
    await cli.post("/login", data={"password": "secret"})
    body = await (await cli.get("/invites")).text()
    assert "friend@e.com" in body and "dupe@e.com" in body
    assert "alice" in body and "Sent" in body and "Failed" in body


@pytest.mark.asyncio
async def test_dashboard_shows_plex_status(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})
    body = await (await cli.get("/")).text()
    assert "Plex" in body and "Not connected" in body
    assert "Invites sent" in body


@pytest.mark.asyncio
async def test_media_page_renders_detail(client, monkeypatch):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    from vaultrequestrr.store import ArrInstance

    inst = ArrInstance("a", "radarr", "Radarr 4K", "http://r", "k", True, True, "now")

    async def fake_detail(media_type, tmdb_id, *, season=None, episode=None):
        return {
            "instance": inst, "media_type": media_type, "tmdb_id": tmdb_id,
            "external_id": 110, "episode_id": None, "season": season, "episode": episode,
            "title": "The Matrix", "monitored": True, "has_file": True,
            "quality": "Bluray-1080p", "size": 8_000_000_000, "languages": ["English"],
            "queue": [{"title": "rel", "status": "downloading", "progress": 42, "timeleft": "1h"}],
        }

    monkeypatch.setattr(dash.bot.arr, "media_detail", fake_detail)

    page = await cli.get("/media?type=movie&tmdb=603")
    body = await page.text()
    assert page.status == 200
    assert "The Matrix" in body and "Bluray-1080p" in body
    assert "Radarr 4K" in body and "7.5 GB" in body  # size formatted
    assert "42%" in body  # queue progress


@pytest.mark.asyncio
async def test_media_page_handles_no_instance(client):
    # The real ArrManager runs: with no configured instances it raises ArrError,
    # which the page renders as a friendly message instead of 500ing.
    cli, _store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    page = await cli.get("/media?type=movie&tmdb=603")
    assert page.status == 200
    assert "Radarr" in await page.text()


@pytest.mark.asyncio
async def test_media_research_action(client, monkeypatch):
    cli, _store, dash = client
    await cli.post("/login", data={"password": "secret"})

    from vaultrequestrr.arr import ResearchResult

    calls = []

    async def fake_research(media_type, tmdb_id, *, season=None, episode=None):
        calls.append((media_type, tmdb_id, season, episode))
        return ResearchResult(True, "Grabbed “Ep”.")

    monkeypatch.setattr(dash.bot.arr, "research", fake_research)
    resp = await cli.post(
        "/media/research",
        data={"type": "tv", "tmdb": "95396", "season": "1", "episode": "2"},
        allow_redirects=False,
    )
    assert resp.status == 302
    loc = resp.headers["Location"]
    assert loc.startswith("/media?") and "tmdb=95396" in loc
    assert calls == [("tv", 95396, 1, 2)]


@pytest.mark.asyncio
async def test_media_search_and_grab(client, monkeypatch):
    cli, _store, dash = client
    await cli.post("/login", data={"password": "secret"})

    async def fake_releases(media_type, tmdb_id, *, season=None, episode=None):
        return [
            {"guid": "g1", "indexer_id": 7, "title": "Matrix.2160p.BluRay",
             "quality": "Bluray-2160p", "size": 50_000_000_000, "seeders": 42,
             "indexer": "MyTracker", "protocol": "torrent"},
        ]

    monkeypatch.setattr(dash.bot.arr, "releases", fake_releases)

    page = await cli.get("/media/search?type=movie&tmdb=603")
    body = await page.text()
    assert page.status == 200
    assert "Matrix.2160p.BluRay" in body and "MyTracker" in body and "42" in body
    assert 'name="guid" value="g1"' in body  # grab form wired

    grabbed = []

    async def fake_grab(media_type, tmdb_id, guid, indexer_id):
        grabbed.append((media_type, tmdb_id, guid, indexer_id))

    monkeypatch.setattr(dash.bot.arr, "grab", fake_grab)
    resp = await cli.post(
        "/media/grab",
        data={"type": "movie", "tmdb": "603", "guid": "g1", "indexer_id": "7"},
        allow_redirects=False,
    )
    assert resp.status == 302 and resp.headers["Location"].startswith("/media?")
    assert grabbed == [("movie", 603, "g1", 7)]


# -- inbound Seerr webhook -------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_rejects_bad_token(client):
    cli, _store, _dash = client
    resp = await cli.post(
        "/webhook/seerr?token=wrong",
        json={"notification_type": "MEDIA_AVAILABLE", "request": {"request_id": "10"}},
    )
    assert resp.status == 401
    assert _dash.bot.notifications.requests == []


@pytest.mark.asyncio
async def test_webhook_media_triggers_request_check(client):
    cli, _store, dash = client
    resp = await cli.post(
        "/webhook/seerr?token=hook-secret",
        json={"notification_type": "MEDIA_AVAILABLE", "request": {"request_id": "10"}},
    )
    assert resp.status == 200
    assert dash.bot.notifications.requests == [10]
    assert dash.bot.notifications.issues == []


@pytest.mark.asyncio
async def test_webhook_issue_triggers_issue_check(client):
    cli, _store, dash = client
    # header auth also works
    resp = await cli.post(
        "/webhook/seerr",
        headers={"X-Webhook-Token": "hook-secret"},
        json={"notification_type": "ISSUE_RESOLVED", "issue": {"issue_id": "5"}},
    )
    assert resp.status == 200
    assert dash.bot.notifications.issues == [5]
    assert dash.bot.notifications.requests == []


@pytest.mark.asyncio
async def test_webhook_test_notification_is_noop(client):
    cli, _store, dash = client
    resp = await cli.post(
        "/webhook/seerr?token=hook-secret",
        json={"notification_type": "TEST_NOTIFICATION"},
    )
    assert resp.status == 200
    assert dash.bot.notifications.requests == [] and dash.bot.notifications.issues == []


@pytest.mark.asyncio
async def test_webhook_secret_set_via_dashboard(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/settings/webhook", data={"webhook_secret": "dash-secret"}, allow_redirects=False
    )
    assert resp.status == 302
    assert await store.get_setting("webhook_secret") == "dash-secret"

    # The new secret authenticates the webhook (the env default no longer works).
    ok = await cli.post(
        "/webhook/seerr?token=dash-secret",
        json={"notification_type": "MEDIA_AVAILABLE", "request": {"request_id": "10"}},
    )
    assert ok.status == 200 and dash.bot.notifications.requests == [10]

    old = await cli.post(
        "/webhook/seerr?token=hook-secret",
        json={"notification_type": "MEDIA_AVAILABLE", "request": {"request_id": "11"}},
    )
    assert old.status == 401


@pytest.mark.asyncio
async def test_webhook_clear_disables_even_with_env_secret(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/settings/webhook", data={"clear": "on"}, allow_redirects=False
    )
    assert resp.status == 302
    assert await store.get_setting("webhook_secret") == ""

    # Stored empty string overrides the env default -> endpoint is disabled.
    blocked = await cli.post(
        "/webhook/seerr?token=hook-secret",
        json={"notification_type": "MEDIA_AVAILABLE", "request": {"request_id": "10"}},
    )
    assert blocked.status == 401 and dash.bot.notifications.requests == []


@pytest.mark.asyncio
async def test_webhook_blank_keeps_existing_secret(client):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})
    await store.set_setting("webhook_secret", "keep-me")

    await cli.post("/settings/webhook", data={"webhook_secret": ""}, allow_redirects=False)
    assert await store.get_setting("webhook_secret") == "keep-me"


# -- inbound Radarr/Sonarr webhook ----------------------------------------


@pytest.mark.asyncio
async def test_arr_webhook_rejects_bad_token(client):
    cli, _store, dash = client
    resp = await cli.post(
        "/webhook/arr?token=wrong",
        json={"eventType": "Grab", "movie": {"tmdbId": 603}, "downloadId": "abc"},
    )
    assert resp.status == 401
    assert dash.bot.notifications.arr_events == []


@pytest.mark.asyncio
async def test_arr_webhook_grab_passes_hash_and_tmdb_id(client):
    cli, _store, dash = client
    resp = await cli.post(
        "/webhook/arr?token=hook-secret",
        json={
            "eventType": "Grab",
            "movie": {"tmdbId": 603},
            "downloadId": "ABC123",
        },
    )
    assert resp.status == 200
    assert dash.bot.notifications.arr_events == [
        {
            "media_type": "movie",
            "tmdb_id": 603,
            "seasons": [],
            "download_id": "ABC123",
            "event_type": "Grab",
        }
    ]


@pytest.mark.asyncio
async def test_arr_webhook_sonarr_grab_reports_seasons(client):
    cli, _store, dash = client
    resp = await cli.post(
        "/webhook/arr?token=hook-secret",
        json={
            "eventType": "Grab",
            "series": {"tmdbId": 1396},
            "episodes": [
                {"seasonNumber": 2},
                {"seasonNumber": 2},
                {"seasonNumber": 3},
            ],
            "downloadId": "DEF456",
        },
    )
    assert resp.status == 200
    assert dash.bot.notifications.arr_events == [
        {
            "media_type": "tv",
            "tmdb_id": 1396,
            "seasons": [2, 3],
            "download_id": "DEF456",
            "event_type": "Grab",
        }
    ]


@pytest.mark.asyncio
async def test_arr_webhook_test_event_is_noop(client):
    cli, _store, dash = client
    resp = await cli.post(
        "/webhook/arr?token=hook-secret",
        json={"eventType": "Test", "series": {"tmdbId": 1}},
    )
    assert resp.status == 200
    assert dash.bot.notifications.arr_events == []


@pytest.mark.asyncio
async def test_settings_page_shows_webhook_card(client):
    cli, store, _dash = client
    await store.set_setting("webhook_secret", "shown-secret")
    await cli.post("/login", data={"password": "secret"})

    page = await cli.get("/settings")
    body = await page.text()
    assert "Seerr &amp; Radarr/Sonarr webhooks" in body
    assert "/webhook/seerr?token=shown-secret" in body  # ready-to-paste URL


@pytest.mark.asyncio
async def test_webhook_generate_creates_secret(client):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/settings/webhook", data={"action": "generate"}, allow_redirects=False
    )
    assert resp.status == 302
    generated = await store.get_setting("webhook_secret")
    assert generated and len(generated) >= 32  # strong random token

    # The generated secret authenticates the webhook end-to-end.
    ok = await cli.post(
        f"/webhook/seerr?token={generated}",
        json={"notification_type": "MEDIA_AVAILABLE", "request": {"request_id": "10"}},
    )
    assert ok.status == 200


# -- approvals -------------------------------------------------------------


from vaultrequestrr.seerr import PendingRequest  # noqa: E402


@pytest.mark.asyncio
async def test_approvals_page_lists_pending(client):
    cli, _store, dash = client
    dash.bot.seerr.pending = [
        PendingRequest(
            id=11, media_type="tv", tmdb_id=1396, requested_by_id=5,
            requested_by_name="Neo", seasons=[1, 2], created_at="2026-06-18T10:00:00Z",
        )
    ]
    await cli.post("/login", data={"password": "secret"})

    page = await cli.get("/approvals")
    body = await page.text()
    assert "Pending approvals (1)" in body
    assert "Title 1396" in body and "Neo" in body and "Approve" in body and "Decline" in body


@pytest.mark.asyncio
async def test_approval_approve_and_decline_actions(client):
    cli, store, dash = client
    await store.add_tracked_request(11, "42", "tv", 1396, "Breaking Bad", "all")
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post("/approvals/approve", data={"request_id": "11"}, allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"].startswith("/approvals")
    assert dash.bot.seerr.approved == [11]

    resp = await cli.post("/approvals/decline", data={"request_id": "11"}, allow_redirects=False)
    assert dash.bot.seerr.declined == [11]
    # Declining marks it notified so the poller won't also DM "declined".
    tracked = await store.get_tracked(11)
    assert tracked.notified_declined and tracked.request_status == 3


@pytest.mark.asyncio
async def test_admins_card_persists_ids_and_channel(client):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/settings/admins",
        data={"admin_discord_ids": "111, 222 garbage 333", "approvals_channel_id": "9090"},
        allow_redirects=False,
    )
    assert resp.status == 302
    assert await store.get_setting("admin_discord_ids") == "111,222,333"
    assert await store.get_setting("approvals_channel_id") == "9090"


@pytest.mark.asyncio
async def test_settings_page_shows_admins_card(client):
    cli, store, _dash = client
    await store.set_setting("admin_discord_ids", "111,222")
    await cli.post("/login", data={"password": "secret"})
    page = await cli.get("/settings")
    body = await page.text()
    assert "Request approvals" in body
    assert "111, 222" in body  # pre-filled


@pytest.mark.asyncio
async def test_issue_notification_settings_save_and_render(client):
    cli, store, _dash = client
    await cli.post("/login", data={"password": "secret"})

    await cli.post(
        "/settings/issues",
        data={"issue_notify_discord_ids": "111, 222", "issues_channel_id": "999"},
        allow_redirects=False,
    )
    assert await store.get_setting("issue_notify_discord_ids") == "111,222"
    assert await store.get_setting("issues_channel_id") == "999"

    body = await (await cli.get("/settings")).text()
    assert "Issue notifications" in body
    assert 'value="111,222"' in body  # pre-filled from the raw stored value


@pytest.mark.asyncio
async def test_web_auth_disabled_skips_login(client):
    cli, _store, dash = client
    dash.bot.config.web_auth_disabled = True
    resp = await cli.get("/", allow_redirects=False)
    assert resp.status == 200


@pytest.mark.asyncio
async def test_bot_status_settings_save_and_apply(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/settings/status",
        data={
            "bot_status_text": "Request movies with /movie",
            "bot_status_type": "playing",
            "bot_status_url": "",
        },
        allow_redirects=False,
    )
    assert resp.status == 302
    assert dash.bot.runtime.bot_status_text == "Request movies with /movie"
    assert await store.get_setting("bot_status_text") == "Request movies with /movie"
    assert dash.bot.status_applied == ("Request movies with /movie", "playing", "")

    body = await (await cli.get("/settings")).text()
    assert "Bot status" in body
    assert "Request movies with /movie" in body


@pytest.mark.asyncio
async def test_public_request_settings_save_and_render(client):
    cli, store, dash = client
    await cli.post("/login", data={"password": "secret"})

    await cli.post(
        "/settings",
        data={
            "public_requests": "on",
            "public_request_flow": "on",
            "requests_channel_id": "777",
            "log_level": "INFO",
            "display_timezone": "UTC",
        },
        allow_redirects=False,
    )
    assert await store.get_setting("public_requests") == "1"
    assert await store.get_setting("public_request_flow") == "1"
    assert await store.get_setting("requests_channel_id") == "777"
    assert dash.bot.runtime.public_requests is True
    assert dash.bot.runtime.public_request_flow is True

    body = await (await cli.get("/settings")).text()
    assert "Public requests channel ID" in body
    assert 'value="777"' in body


@pytest.mark.asyncio
async def test_import_page_lists_seerr_discord_ids(client):
    cli, _store, dash = client
    dash.bot.seerr.users = [
        SeerrUser(1, "Alice", "alice", "alice_plex", "alice@example.com"),
    ]
    dash.bot.seerr.notification_settings = {1: {"discordIds": ["111"]}}
    await cli.post("/login", data={"password": "secret"})

    body = await (await cli.get("/import")).text()
    assert "Import links from Seerr" in body
    assert "alice@example.com" in body
    assert "111" in body
    assert "1 ready" in body


@pytest.mark.asyncio
async def test_import_page_shows_new_ids_when_some_are_already_linked(client):
    cli, store, dash = client
    await store.save("111", 1, "alice_plex", "alice@example.com")
    dash.bot.seerr.users = [
        SeerrUser(1, "Alice", "alice", "alice_plex", "alice@example.com"),
    ]
    dash.bot.seerr.notification_settings = {1: {"discordIds": ["111", "222"]}}
    await cli.post("/login", data={"password": "secret"})

    body = await (await cli.get("/import")).text()
    assert "linked" in body and "111" in body
    assert "1 new" in body
    assert 'name="seerr_user_id" value="1"' in body


@pytest.mark.asyncio
async def test_import_seerr_action_links_selected_user(client):
    cli, store, dash = client
    dash.bot.seerr.users = [
        SeerrUser(1, "Alice", "alice", "alice_plex", "alice@example.com"),
    ]
    dash.bot.seerr.notification_settings = {
        1: {"discordIds": ["111", "222"]}
    }
    await cli.post("/login", data={"password": "secret"})

    resp = await cli.post(
        "/import/seerr",
        data=[("seerr_user_id", "1")],
        allow_redirects=False,
    )
    assert resp.status == 302
    assert (await store.get("111")).seerr_user_id == 1
    assert (await store.get("222")).seerr_user_id == 1


@pytest.mark.asyncio
async def test_import_page_no_longer_offers_manual_mapping(client):
    cli, _store, _dash = client
    await cli.post("/login", data={"password": "secret"})

    body = await (await cli.get("/import")).text()
    assert "Manual bulk mapping" not in body
    assert "/import/manual" not in body
