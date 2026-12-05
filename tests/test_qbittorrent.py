from datetime import datetime, timezone

import httpx
import pytest

from vaultrequestrr.qbittorrent import (
    QBittorrentClient,
    QBittorrentError,
    aggregate_progress,
)


def _client(handler):
    return QBittorrentClient(
        "http://qbt:8080", "user", "pass", transport=httpx.MockTransport(handler)
    )


@pytest.mark.asyncio
async def test_login_and_torrent_query():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/auth/login":
            assert request.content == b"username=user&password=pass"
            assert request.headers["Referer"] == "http://qbt:8080/"
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=abc; Path=/"}
            )
        if request.url.path == "/api/v2/torrents/info":
            assert request.url.params["hashes"] == "aaa|bbb"
            assert request.headers["Cookie"] == "SID=abc"
            return httpx.Response(
                200,
                json=[
                    {"hash": "aaa", "progress": 0.5, "state": "downloading"},
                    {"hash": "bbb", "progress": 1.0, "state": "uploading"},
                ],
            )
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.0.0")
        return httpx.Response(404)

    client = _client(handler)
    try:
        torrents = await client.torrents(["aaa", "bbb", "aaa"])
        version = await client.version()
    finally:
        await client.aclose()

    assert [item["hash"] for item in torrents] == ["aaa", "bbb"]
    assert version == "v5.0.0"
    assert len(requests) == 3  # one login, then the two API calls


@pytest.mark.asyncio
async def test_login_rejects_bad_credentials():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Fails.")

    client = _client(handler)
    try:
        with pytest.raises(QBittorrentError, match="invalid username or password"):
            await client.login()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_reauthenticates_once_when_session_expires():
    logins = 0
    torrent_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal logins, torrent_calls
        if request.url.path == "/api/v2/auth/login":
            logins += 1
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=new; Path=/"}
            )
        torrent_calls += 1
        if torrent_calls == 1:
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, json=[{"hash": "aaa", "progress": 0.2}])

    client = _client(handler)
    try:
        torrents = await client.torrents(["aaa"])
    finally:
        await client.aclose()

    assert [item["hash"] for item in torrents] == ["aaa"]
    assert logins == 2
    assert torrent_calls == 2


def test_aggregate_progress_uses_total_size_and_latest_eta():
    now = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
    progress = aggregate_progress(
        [
            {
                "progress": 0.5,
                "state": "downloading",
                "size": 1000,
                "amount_left": 100,
                "dlspeed": 1000,
                "eta": 60,
            },
            {
                "progress": 0.0,
                "state": "queuedDL",
                "size": 1000,
                "amount_left": 1000,
                "dlspeed": 500,
                "eta": 8640000,  # qBittorrent's "infinite"
            },
        ],
        now=now,
    )

    assert progress is not None
    assert progress.percent == 45  # (2000 - 1100) / 2000
    assert progress.downloading is True
    assert progress.finished is False
    assert progress.downloaded_bytes == 900
    assert progress.total_bytes == 2000
    assert progress.left_bytes == 1100
    assert progress.speed_bps == 1500
    assert progress.torrent_count == 2
    assert progress.eta is not None
    assert (progress.eta - now).total_seconds() == 60


def test_aggregate_progress_marks_complete_torrent_finished():
    progress = aggregate_progress(
        [
            {
                "progress": 1.0,
                "state": "uploading",
                "size": 1000,
                "amount_left": 0,
                "eta": 0,
            }
        ]
    )

    assert progress is not None
    assert progress.percent == 100
    assert progress.downloading is False
    assert progress.finished is True
    assert progress.downloaded_bytes == 1000
    assert progress.total_bytes == 1000
    assert progress.left_bytes == 0
    assert progress.speed_bps == 0
    assert progress.torrent_count == 1
    assert progress.eta is None


def test_aggregate_progress_keeps_queued_zero_byte_torrent_pending():
    progress = aggregate_progress(
        [{"progress": 0.0, "state": "queuedDL", "size": 1000, "amount_left": 1000}]
    )

    assert progress is not None
    assert progress.percent == 0
    assert progress.downloading is False
    assert progress.finished is False


def test_aggregate_progress_does_not_finish_at_99_percent():
    progress = aggregate_progress(
        [{"progress": 0.999, "state": "downloading", "size": 1000, "amount_left": 1}]
    )

    assert progress is not None
    assert progress.downloading is True
    assert progress.finished is False


def test_aggregate_progress_ignores_empty_list():
    assert aggregate_progress([]) is None
