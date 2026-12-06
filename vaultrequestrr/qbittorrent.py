"""Minimal qBittorrent Web API v2 client for live download progress.

Seerr only refreshes its Radarr/Sonarr queue snapshot once a minute, so polling
Seerr every 2 seconds cannot produce fresher percentages. When qBittorrent is
configured, Seerr (or the Radarr/Sonarr queue/webhook) is still used to learn
*which* torrent (``downloadId``) belongs to a request, then the poller reads
progress/ETA straight from qBittorrent on every tick.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

# qBittorrent's "infinite" ETA sentinel.
_INFINITE_ETA = 8640000

# States in which the download itself is complete (the torrent may still be
# seeding, checking or moving, but no more bytes need to arrive).
_FINISHED_STATES = {
    "uploading",
    "pausedup",
    "queuedup",
    "stalledup",
    "forcedup",
    "checkingup",
    "moving",
}


class QBittorrentError(RuntimeError):
    """Raised when qBittorrent cannot be reached or authentication fails."""


@dataclass(frozen=True)
class TorrentProgress:
    """Aggregated live progress for the torrents belonging to one request."""

    percent: int | None = None
    eta: datetime | None = None
    downloading: bool = False
    finished: bool = False
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    left_bytes: int | None = None
    speed_bps: int | None = None
    torrent_count: int = 0


class QBittorrentClient:
    """Thin async client for the qBittorrent Web API (``/api/v2``)."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        # qBittorrent's CSRF protection rejects API calls without a matching
        # Referer/Origin. Use the WebUI root for both (Origin excludes any
        # reverse-proxy path prefix).
        parts = urlsplit(self._base_url)
        origin = f"{parts.scheme}://{parts.netloc}"
        self._client = httpx.AsyncClient(
            base_url=self._base_url + "/api/v2/",
            headers={
                "Accept": "application/json",
                "Referer": self._base_url + "/",
                "Origin": origin,
            },
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
        )
        self._logged_in = False

    async def aclose(self) -> None:
        await self._client.aclose()

    async def login(self, *, force: bool = False) -> None:
        """Authenticate and keep the SID cookie in the client's cookie jar.

        qBittorrent can be configured to bypass authentication for local
        clients, so an empty username/password skips the login call and lets
        the first API request decide.
        """
        if self._logged_in and not force:
            return
        if not self._username and not self._password:
            self._logged_in = True
            return

        try:
            response = await self._client.post(
                "auth/login",
                data={"username": self._username, "password": self._password},
            )
        except httpx.HTTPError as exc:
            raise QBittorrentError(
                f"Could not reach qBittorrent: {exc}"
            ) from exc

        body = response.text.strip()
        if response.status_code == 403:
            raise QBittorrentError(
                "qBittorrent refused the login (403): "
                + (body or "check the credentials or an IP ban")
            )
        if not response.is_success:
            raise QBittorrentError(
                f"qBittorrent login failed (HTTP {response.status_code})"
            )
        if body.lower() == "fails.":
            raise QBittorrentError(
                "qBittorrent login failed: invalid username or password"
            )
        self._logged_in = True

    async def version(self) -> str:
        """Return the qBittorrent version; also validates authentication."""
        response = await self._request("GET", "app/version")
        if not response.is_success:
            raise QBittorrentError(
                f"qBittorrent returned {response.status_code} for app/version"
            )
        return response.text.strip()

    async def torrents(self, hashes: Iterable[str]) -> list[dict[str, Any]]:
        """Current ``torrents/info`` rows for the given info hashes."""
        wanted = [value for value in dict.fromkeys(hashes) if value]
        if not wanted:
            return []
        data = await self._get("torrents/info", hashes="|".join(wanted))
        if not isinstance(data, list):
            raise QBittorrentError("qBittorrent returned an unexpected torrent list")
        return [item for item in data if isinstance(item, dict)]

    async def _get(self, path: str, **params: Any) -> Any:
        response = await self._request("GET", path, params=params)
        if not response.is_success:
            raise QBittorrentError(
                f"qBittorrent returned {response.status_code} for {path}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise QBittorrentError(
                f"qBittorrent returned invalid JSON for {path}"
            ) from exc

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        await self.login()
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise QBittorrentError(
                f"Could not reach qBittorrent: {exc}"
            ) from exc

        # The SID cookie expires after a while (or qBittorrent restarted).
        # Re-authenticate once before giving up.
        if response.status_code in (401, 403):
            self._logged_in = False
            await self.login(force=True)
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise QBittorrentError(
                    f"Could not reach qBittorrent: {exc}"
                ) from exc
        if (
            response.status_code == 403
            and not self._username
            and not self._password
        ):
            raise QBittorrentError(
                "qBittorrent requires a username and password"
            )
        return response


def aggregate_progress(
    torrents: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> TorrentProgress | None:
    """Combine qBittorrent torrent rows into one request-level progress.

    Returns ``None`` when none of the hashes were found (for example the
    request's queue item was already removed), which tells the caller to keep
    using Seerr's snapshot instead.
    """
    items = [item for item in torrents if isinstance(item, dict)]
    if not items:
        return None

    now = now or datetime.now(timezone.utc)
    total_size = 0
    total_left = 0
    total_speed = 0
    sizes_ok = True
    percents: list[float] = []
    etas: list[datetime] = []
    all_finished = True
    started = False

    for item in items:
        try:
            progress = float(item.get("progress") or 0)
        except (TypeError, ValueError):
            progress = 0.0
        progress = max(0.0, min(1.0, progress))
        percents.append(progress)
        if progress > 0:
            started = True

        state = str(item.get("state") or "").strip().lower()
        finished = progress >= 0.9999 or state in _FINISHED_STATES
        if not finished:
            all_finished = False

        try:
            size = int(item.get("size") or 0)
            left = int(item.get("amount_left") or 0)
        except (TypeError, ValueError):
            size = left = 0
        if size > 0:
            total_size += size
            total_left += max(0, min(size, left))
        else:
            sizes_ok = False

        try:
            total_speed += int(item.get("dlspeed") or 0)
        except (TypeError, ValueError):
            pass

        try:
            eta_seconds = int(item.get("eta"))
        except (TypeError, ValueError):
            eta_seconds = None
        if (
            eta_seconds is not None
            and 0 < eta_seconds < _INFINITE_ETA
            and not finished
        ):
            etas.append(now + timedelta(seconds=eta_seconds))

    if all_finished:
        percent = 100
    elif sizes_ok and total_size > 0:
        percent = max(0, min(100, round((total_size - total_left) / total_size * 100)))
    elif percents:
        percent = max(0, min(100, round(sum(percents) / len(percents) * 100)))
    else:
        percent = None

    total_bytes = total_size if sizes_ok and total_size > 0 else None
    left_bytes = total_left if total_bytes is not None else None
    downloaded_bytes = (
        max(0, total_bytes - left_bytes)
        if total_bytes is not None and left_bytes is not None
        else None
    )

    return TorrentProgress(
        percent=percent,
        eta=max(etas) if etas else None,
        # Match Seerr's behaviour: a queued/stalled torrent that hasn't moved
        # any bytes yet stays "Pending" rather than "Downloading". Once one
        # item has started, a still-queued sibling keeps the request in the
        # Downloading state.
        downloading=started and not all_finished,
        finished=all_finished,
        downloaded_bytes=downloaded_bytes,
        total_bytes=total_bytes,
        left_bytes=left_bytes,
        speed_bps=total_speed,
        torrent_count=len(items),
    )
