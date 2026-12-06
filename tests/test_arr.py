import json

import httpx
import pytest

from vaultrequestrr.arr import (
    ArrClient,
    ArrError,
    aggregate_arr_download,
    filter_arr_queue_seasons,
    research_media,
)
from vaultrequestrr.store import ArrInstance


def make_client(handler) -> ArrClient:
    return ArrClient("http://radarr:7878", "key", transport=httpx.MockTransport(handler))


def make_instance(kind="radarr") -> ArrInstance:
    return ArrInstance(
        id="i1", kind=kind, label="Radarr", base_url="http://arr:7878",
        api_key="key", is_4k=False, is_default=True, created_at="now",
    )


@pytest.mark.asyncio
async def test_research_media_movie_monitors_then_grabs_best_release():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        calls.append((request.method, p))
        if request.method == "GET" and p == "/api/v3/movie/110":
            return httpx.Response(200, json={"id": 110, "movieFile": {"id": 5}})
        if request.method == "PUT" and p == "/api/v3/movie/editor":
            assert json.loads(request.content) == {"movieIds": [110], "monitored": True}
            return httpx.Response(202, json={})
        if request.method == "GET" and p == "/api/v3/release":
            return httpx.Response(200, json=[
                {"guid": "a", "indexerId": 1, "title": "Bad", "rejected": True,
                 "qualityWeight": 30, "seeders": 5, "indexer": "X"},
                {"guid": "b", "indexerId": 2, "title": "Good", "rejected": False,
                 "qualityWeight": 20, "seeders": 50, "indexer": "NZB"},
            ])
        if request.method == "POST" and p == "/api/v3/release":
            assert json.loads(request.content) == {"guid": "b", "indexerId": 2}
            return httpx.Response(201, json={})
        return httpx.Response(200, json={})

    res = await research_media(
        make_instance(), "movie", 110, transport=httpx.MockTransport(handler)
    )

    assert res.grabbed is True
    assert "Good" in res.message
    # Monitored set, file deleted, and the non-rejected release grabbed.
    assert ("PUT", "/api/v3/movie/editor") in calls
    assert ("DELETE", "/api/v3/moviefile/5") in calls
    assert ("POST", "/api/v3/release") in calls


@pytest.mark.asyncio
async def test_research_media_movie_no_releases_keeps_file_and_does_not_grab():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        calls.append((request.method, p))
        if p == "/api/v3/movie/110":
            return httpx.Response(200, json={"id": 110, "movieFile": {"id": 5}})
        if p == "/api/v3/movie/editor":
            return httpx.Response(202, json={})
        if p == "/api/v3/release":
            return httpx.Response(200, json=[])  # nothing found
        return httpx.Response(200, json={})

    res = await research_media(
        make_instance(), "movie", 110, transport=httpx.MockTransport(handler)
    )

    assert res.grabbed is False
    assert "No new releases" in res.message
    assert not any(m == "DELETE" for m, _ in calls)  # never delete what we can't replace


@pytest.mark.asyncio
async def test_research_media_tv_requires_episode():
    with pytest.raises(ArrError):
        await research_media(make_instance("sonarr"), "tv", 302)  # no season/episode


@pytest.mark.asyncio
async def test_research_media_tv_monitors_and_grabs_episode():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        calls.append((request.method, p))
        if request.method == "GET" and p == "/api/v3/episode":
            return httpx.Response(200, json=[
                {"id": 900, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 7}
            ])
        if p == "/api/v3/episode/monitor":
            assert json.loads(request.content) == {"episodeIds": [900], "monitored": True}
            return httpx.Response(202, json={})
        if request.method == "GET" and p == "/api/v3/release":
            return httpx.Response(200, json=[
                {"guid": "x", "indexerId": 3, "title": "Ep", "rejected": False, "indexer": "NZB"}
            ])
        if request.method == "POST" and p == "/api/v3/release":
            return httpx.Response(201, json={})
        return httpx.Response(200, json={})

    res = await research_media(
        make_instance("sonarr"), "tv", 302, season=1, episode=2,
        transport=httpx.MockTransport(handler),
    )

    assert res.grabbed is True
    assert "S01E02" in res.message
    assert ("PUT", "/api/v3/episode/monitor") in calls
    assert ("DELETE", "/api/v3/episodefile/7") in calls


@pytest.mark.asyncio
async def test_research_media_excludes_and_blocklists_previous_grab():
    """The release that produced the bad file must not be re-grabbed, and its
    history record is marked failed (blocklisted) after the replacement grab."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        calls.append((request.method, p))
        if request.method == "GET" and p == "/api/v3/movie/110":
            return httpx.Response(200, json={"id": 110, "movieFile": {"id": 5}})
        if p == "/api/v3/movie/editor":
            return httpx.Response(202, json={})
        if request.method == "GET" and p == "/api/v3/history/movie":
            return httpx.Response(200, json=[
                {"id": 77, "eventType": "grabbed", "sourceTitle": "Bad.Release",
                 "date": "2026-07-01T00:00:00Z"},
                {"id": 78, "eventType": "downloadFolderImported",
                 "sourceTitle": "Bad.Release", "date": "2026-07-01T01:00:00Z"},
            ])
        if request.method == "GET" and p == "/api/v3/release":
            return httpx.Response(200, json=[
                # The bad release scores highest — but must be excluded.
                {"guid": "a", "indexerId": 1, "title": "Bad.Release", "rejected": False,
                 "qualityWeight": 99, "seeders": 99, "indexer": "X"},
                {"guid": "b", "indexerId": 2, "title": "Other.Release", "rejected": False,
                 "qualityWeight": 20, "seeders": 5, "indexer": "NZB"},
            ])
        if request.method == "POST" and p == "/api/v3/release":
            assert json.loads(request.content) == {"guid": "b", "indexerId": 2}
            return httpx.Response(201, json={})
        if request.method == "POST" and p == "/api/v3/history/failed/77":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})

    res = await research_media(
        make_instance(), "movie", 110, transport=httpx.MockTransport(handler)
    )

    assert res.grabbed is True and res.release == "Other.Release"
    assert ("POST", "/api/v3/history/failed/77") in calls
    # Blocklisting happens only after the replacement grab is queued.
    assert calls.index(("POST", "/api/v3/release")) < calls.index(
        ("POST", "/api/v3/history/failed/77")
    )


@pytest.mark.asyncio
async def test_research_media_gives_up_when_only_previous_release_available():
    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if request.method == "GET" and p == "/api/v3/movie/110":
            return httpx.Response(200, json={"id": 110, "movieFile": {"id": 5}})
        if request.method == "GET" and p == "/api/v3/history/movie":
            return httpx.Response(200, json=[
                {"id": 77, "eventType": "grabbed", "sourceTitle": "Bad.Release"},
            ])
        if request.method == "GET" and p == "/api/v3/release":
            return httpx.Response(200, json=[
                {"guid": "a", "indexerId": 1, "title": "Bad.Release", "rejected": False},
            ])
        assert request.method != "DELETE"  # nothing grabbable -> keep the file
        return httpx.Response(200, json={})

    res = await research_media(
        make_instance(), "movie", 110, transport=httpx.MockTransport(handler)
    )
    assert res.grabbed is False


@pytest.mark.asyncio
async def test_research_media_tv_skips_season_packs():
    """A single-episode fix must never grab a whole-season pack, even if it scores best."""

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if request.method == "GET" and p == "/api/v3/episode":
            return httpx.Response(200, json=[
                {"id": 900, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 7}
            ])
        if request.method == "GET" and p == "/api/v3/history":
            return httpx.Response(200, json={"records": [
                {"id": 55, "eventType": "grabbed", "sourceTitle": "Old.Ep"},
            ]})
        if request.method == "GET" and p == "/api/v3/release":
            return httpx.Response(200, json=[
                {"guid": "pack", "indexerId": 1, "title": "Show.S01.Pack",
                 "fullSeason": True, "rejected": False, "qualityWeight": 99, "seeders": 99},
                {"guid": "ep", "indexerId": 2, "title": "Show.S01E02.New",
                 "fullSeason": False, "rejected": False, "qualityWeight": 10, "seeders": 3,
                 "indexer": "NZB"},
            ])
        if request.method == "POST" and p == "/api/v3/release":
            assert json.loads(request.content) == {"guid": "ep", "indexerId": 2}
            return httpx.Response(201, json={})
        return httpx.Response(200, json={})

    res = await research_media(
        make_instance("sonarr"), "tv", 302, season=1, episode=2,
        transport=httpx.MockTransport(handler),
    )
    assert res.grabbed is True and res.release == "Show.S01E02.New"


@pytest.mark.asyncio
async def test_research_media_errors_when_not_in_arr():
    with pytest.raises(ArrError):
        await research_media(make_instance(), "movie", None)


@pytest.mark.asyncio
async def test_system_status_ok_and_error():
    ok = make_client(lambda r: httpx.Response(200, json={"version": "5.0"}))
    try:
        assert (await ok.system_status())["version"] == "5.0"
    finally:
        await ok.aclose()

    bad = make_client(lambda r: httpx.Response(401, json={}))
    try:
        with pytest.raises(ArrError):
            await bad.system_status()
    finally:
        await bad.aclose()


# -- ArrManager.resolve -----------------------------------------------------

class FakeStore:
    def __init__(self, instances):
        self._instances = instances

    async def list_arr_instances(self, kind=None):
        return [i for i in self._instances if kind is None or i.kind == kind]


class FakeSeerrSvc:
    def __init__(self, *, service_id, external, instances):
        self._service_id = service_id
        self._external = external
        self._instances = instances

    async def get_media_service(self, media_type, tmdb_id):
        return self._service_id, self._external

    async def list_service_instances(self, kind):
        return [i for i in self._instances if i.kind == kind]


def seerr_inst(kind, sid, hostname, is_4k=False):
    from vaultrequestrr.seerr import ServiceInstance

    return ServiceInstance(
        kind=kind, id=sid, name=kind, hostname=hostname, port=7878,
        use_ssl=False, is_default=False, is_4k=is_4k, profile="HD",
    )


def make_bot(our, service_id, external, seerr_instances):
    from types import SimpleNamespace
    from vaultrequestrr.arr import ArrManager

    bot = SimpleNamespace(
        store=FakeStore(our),
        seerr=FakeSeerrSvc(service_id=service_id, external=external, instances=seerr_instances),
    )
    bot.arr = ArrManager(bot)
    return bot


@pytest.mark.asyncio
async def test_resolve_matches_by_hostname():
    hd = ArrInstance("a", "radarr", "HD", "http://10.0.0.10:7878", "k", False, True, "now")
    uhd = ArrInstance("b", "radarr", "4K", "http://10.0.0.11:7878", "k", True, False, "now")
    bot = make_bot(
        [hd, uhd], service_id=2, external=110,
        seerr_instances=[seerr_inst("radarr", 2, "10.0.0.11", is_4k=True)],
    )
    instance, external = await bot.arr.resolve("movie", 603)
    assert instance.id == "b" and external == 110  # matched the 4K host


@pytest.mark.asyncio
async def test_resolve_falls_back_to_default_when_unmapped():
    hd = ArrInstance("a", "sonarr", "HD", "http://h1:8989", "k", False, True, "now")
    uhd = ArrInstance("b", "sonarr", "4K", "http://h2:8989", "k", True, False, "now")
    bot = make_bot([hd, uhd], service_id=9, external=302, seerr_instances=[])
    instance, external = await bot.arr.resolve("tv", 95396)
    assert instance.id == "a" and external == 302  # default Sonarr


@pytest.mark.asyncio
async def test_resolve_errors_without_instances():
    bot = make_bot([], service_id=0, external=110, seerr_instances=[])
    with pytest.raises(ArrError):
        await bot.arr.resolve("movie", 603)


@pytest.mark.asyncio
async def test_download_progress_reads_the_arr_queue():
    from vaultrequestrr.arr import ArrManager

    hd = make_instance("radarr")
    bot = make_bot([hd], service_id=0, external=110, seerr_instances=[])
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/api/v3/queue/details":
            return httpx.Response(200, json=[
                {"downloadId": "HASH", "size": 1000, "sizeleft": 250,
                 "status": "downloading", "trackedDownloadState": "downloading"},
            ])
        return httpx.Response(200, json={})

    bot.arr = ArrManager(bot, transport=httpx.MockTransport(handler))
    download = await bot.arr.download_progress("movie", 603)

    assert download is not None
    assert download.download_ids == ("HASH",)
    assert download.percent == 75
    assert download.downloading is True
    assert calls == [
        ("GET", "/api/v3/queue/details", {"movieId": "110"})
    ]


@pytest.mark.asyncio
async def test_download_progress_falls_back_to_seerr_arr_settings():
    from vaultrequestrr.arr import ArrManager

    bot = make_bot([], service_id=7, external=110, seerr_instances=[])

    async def list_arr_settings(kind):
        assert kind == "radarr"
        return [
            {
                "id": 7,
                "name": "Seerr Radarr",
                "hostname": "radarr",
                "port": 7878,
                "useSsl": False,
                "baseUrl": "",
                "apiKey": "seerr-key",
                "is4k": False,
                "isDefault": True,
            }
        ]

    bot.seerr.list_arr_settings = list_arr_settings
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["host"] = request.url.host
        seen["key"] = request.headers.get("X-Api-Key")
        return httpx.Response(200, json=[
            {"downloadId": "HASH", "size": 1000, "sizeleft": 500,
             "status": "downloading", "trackedDownloadState": "downloading"},
        ])

    bot.arr = ArrManager(bot, transport=httpx.MockTransport(handler))
    download = await bot.arr.download_progress("movie", 603)

    assert download is not None and download.percent == 50
    assert seen == {"host": "radarr", "key": "seerr-key"}


@pytest.mark.asyncio
async def test_media_detail_movie():
    from types import SimpleNamespace
    from vaultrequestrr.arr import ArrManager

    hd = ArrInstance("a", "radarr", "HD", "http://h:7878", "k", False, True, "now")

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/api/v3/movie/110":
            return httpx.Response(200, json={
                "title": "The Matrix", "monitored": True, "hasFile": True,
                "movieFile": {"quality": {"quality": {"name": "Bluray-1080p"}},
                              "size": 8_000_000_000, "languages": [{"name": "English"}]},
            })
        if p == "/api/v3/queue/details":
            return httpx.Response(200, json=[
                {"title": "Matrix.1080p", "size": 100, "sizeleft": 25,
                 "status": "downloading", "timeleft": "00:05:00"}
            ])
        return httpx.Response(200, json={})

    bot = SimpleNamespace(
        store=FakeStore([hd]),
        seerr=FakeSeerrSvc(service_id=0, external=110, instances=[]),
    )
    bot.arr = ArrManager(bot, transport=httpx.MockTransport(handler))
    d = await bot.arr.media_detail("movie", 603)
    assert d["title"] == "The Matrix" and d["has_file"]
    assert d["quality"] == "Bluray-1080p" and d["size"] == 8_000_000_000
    assert d["languages"] == ["English"]
    assert len(d["queue"]) == 1 and d["queue"][0]["progress"] == 75


@pytest.mark.asyncio
async def test_media_detail_tv_episode():
    from types import SimpleNamespace
    from vaultrequestrr.arr import ArrManager

    s = ArrInstance("a", "sonarr", "HD", "http://h:8989", "k", False, True, "now")

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/api/v3/series/302":
            return httpx.Response(200, json={"title": "Show", "monitored": True})
        if p == "/api/v3/episode":
            return httpx.Response(200, json=[
                {"id": 900, "seasonNumber": 1, "episodeNumber": 2,
                 "episodeFileId": 7, "monitored": True}
            ])
        if p == "/api/v3/episodefile/7":
            return httpx.Response(200, json={
                "quality": {"quality": {"name": "WEBDL-720p"}},
                "size": 500_000_000, "languages": [{"name": "English"}],
            })
        if p == "/api/v3/queue/details":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={})

    bot = SimpleNamespace(
        store=FakeStore([s]),
        seerr=FakeSeerrSvc(service_id=0, external=302, instances=[]),
    )
    bot.arr = ArrManager(bot, transport=httpx.MockTransport(handler))
    d = await bot.arr.media_detail("tv", 95396, season=1, episode=2)
    assert d["title"] == "Show" and d["episode_id"] == 900
    assert d["quality"] == "WEBDL-720p" and d["has_file"]


@pytest.mark.asyncio
async def test_releases_and_grab_movie():
    from types import SimpleNamespace
    from vaultrequestrr.arr import ArrManager

    hd = ArrInstance("a", "radarr", "HD", "http://h:7878", "k", False, True, "now")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/api/v3/release" and request.method == "GET":
            assert request.url.params["movieId"] == "110"
            return httpx.Response(200, json=[
                {"guid": "abc", "indexerId": 2, "title": "Matrix.2160p",
                 "quality": {"quality": {"name": "Bluray-2160p"}}, "size": 50, "seeders": 30,
                 "indexer": "MyTracker", "protocol": "torrent"},
            ])
        if request.url.path == "/api/v3/release" and request.method == "POST":
            assert json.loads(request.content) == {"guid": "abc", "indexerId": 2}
            return httpx.Response(201, json={})
        return httpx.Response(200, json={})

    bot = SimpleNamespace(
        store=FakeStore([hd]),
        seerr=FakeSeerrSvc(service_id=0, external=110, instances=[]),
    )
    bot.arr = ArrManager(bot, transport=httpx.MockTransport(handler))

    rels = await bot.arr.releases("movie", 603)
    assert len(rels) == 1
    assert rels[0]["quality"] == "Bluray-2160p" and rels[0]["seeders"] == 30
    assert rels[0]["guid"] == "abc" and rels[0]["indexer_id"] == 2

    await bot.arr.grab("movie", 603, "abc", 2)
    assert ("POST", "/api/v3/release", {}) in calls


@pytest.mark.asyncio
async def test_releases_tv_requires_episode():
    from types import SimpleNamespace
    from vaultrequestrr.arr import ArrManager

    s = ArrInstance("a", "sonarr", "HD", "http://h:8989", "k", False, True, "now")
    bot = SimpleNamespace(
        store=FakeStore([s]),
        seerr=FakeSeerrSvc(service_id=0, external=302, instances=[]),
    )
    bot.arr = ArrManager(bot, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ArrError):
        await bot.arr.releases("tv", 95396)


def test_aggregate_arr_download_dedupes_season_pack():
    items = [
        {
            "downloadId": "HASH",
            "size": 1000,
            "sizeleft": 400,
            "status": "downloading",
            "trackedDownloadState": "downloading",
            "estimatedCompletionTime": "2030-01-02T12:30:00Z",
        },
        # Sonarr lists the same season pack once per episode.
        {
            "downloadId": "HASH",
            "size": 1000,
            "sizeleft": 400,
            "status": "downloading",
            "trackedDownloadState": "downloading",
        },
    ]

    download = aggregate_arr_download(items)

    assert download is not None
    assert download.download_ids == ("HASH",)
    assert download.torrent_count == 1
    assert download.percent == 60
    assert download.total_bytes == 1000
    assert download.left_bytes == 400
    assert download.downloading is True
    assert download.finished is False
    assert download.eta is not None


def test_aggregate_arr_download_import_pending_is_finished():
    download = aggregate_arr_download(
        [{"downloadId": "HASH", "size": 1000, "sizeleft": 0,
          "status": "completed", "trackedDownloadState": "importPending"}]
    )

    assert download is not None
    assert download.percent == 100
    assert download.downloading is False
    assert download.finished is True


def test_aggregate_arr_download_queued_versus_downloading():
    download = aggregate_arr_download(
        [{"downloadId": "HASH", "size": 1000, "sizeleft": 1000,
          "status": "queued", "trackedDownloadState": "downloading"}]
    )

    # "downloading" with no bytes moved is still the start of the transfer;
    # but a plain queued state is not.
    assert download is not None and download.downloading is True

    download = aggregate_arr_download(
        [{"downloadId": "HASH", "size": 1000, "sizeleft": 1000,
          "status": "queued", "trackedDownloadState": "queued"}]
    )
    assert download is not None and download.downloading is False


def test_filter_arr_queue_seasons_keeps_matching_and_unknown_items():
    items = [
        {"downloadId": "S1", "seasonNumber": 1},
        {"downloadId": "S2", "episodes": [{"seasonNumber": 2}]},
        {"downloadId": "UNKNOWN"},
        {"downloadId": "S3", "seasonNumber": 3},
    ]

    kept = filter_arr_queue_seasons(items, [2])

    assert [item["downloadId"] for item in kept] == ["S2", "UNKNOWN"]
