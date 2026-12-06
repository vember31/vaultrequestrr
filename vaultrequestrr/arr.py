"""Minimal Radarr/Sonarr (v3) client for replacing a bad release.

VaultRequestrr normally uses its own stored Radarr/Sonarr connections. When
none are configured, live download-queue checks read the connection details
out of Seerr's own settings at call time (see ``SeerrClient.list_arr_settings``).

Re-searching a reported file (``research_media``) runs an *interactive* indexer
search so the result is known synchronously, which lets the caller act only
when a release is actually grabbed:

1. Make sure the item is **monitored** — Radarr/Sonarr won't grab for an
   unmonitored movie/episode, so an automatic search would silently do nothing.
2. Look up the grab history so the release that produced the bad file can be
   excluded — re-downloading the identical release would "fix" nothing.
3. Interactive search for candidate releases (season packs are skipped for
   single-episode fixes). If there are none, stop and leave the existing file
   in place (don't delete something we can't replace).
4. Delete the current file and grab the best candidate, forcing a replacement.
5. Mark the old grab as failed so the arr blocklists that release. This happens
   *after* our grab on purpose: mark-as-failed can trigger the arr's own
   redownload search, and with our replacement already in the queue that search
   rejects further candidates instead of double-grabbing.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from .store import ArrInstance

logger = logging.getLogger(__name__)


class ArrError(RuntimeError):
    """Raised when a Radarr/Sonarr request fails or the target can't be found."""


@dataclass(frozen=True)
class ResearchResult:
    """Outcome of a delete-and-re-search: whether a release was actually grabbed."""
    grabbed: bool
    message: str
    release: str | None = None  # title of the grabbed release, when grabbed


@dataclass(frozen=True)
class ArrDownload:
    """A request's live download as seen directly in the arr queue.

    Seerr only refreshes its ``downloadStatus`` snapshot once a minute. The arr
    queue updates as soon as Radarr/Sonarr hands a release to the download
    client, so polling it lets a card switch to "Downloading" before Seerr has
    caught up (and before a fast download is already finished).
    """

    download_ids: tuple[str, ...] = ()
    percent: int | None = None
    eta: datetime | None = None
    downloading: bool = False
    finished: bool = False
    total_bytes: int | None = None
    left_bytes: int | None = None
    torrent_count: int = 0


@dataclass(frozen=True)
class _ArrServer:
    """Connection details for one arr instance (our own or Seerr's)."""

    base_url: str
    api_key: str = field(repr=False)
    label: str | None = None
    seerr_id: int | None = None
    is_4k: bool = False
    is_default: bool = False




class ArrClient:
    """Thin async client for a single Radarr/Sonarr v3 instance."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/api/v3/",
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    @classmethod
    def from_instance(
        cls,
        instance: "ArrInstance",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "ArrClient":
        """Build a client from a stored connection (our own credentials)."""
        return cls(instance.base_url, instance.api_key, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def system_status(self) -> dict[str, Any]:
        """Probe the instance; raises ArrError if it can't be reached/authorised."""
        return await self._request("GET", "system/status") or {}

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ArrError(f"Could not reach the download manager: {exc}") from exc
        if response.is_success:
            return response.json() if response.content else None
        raise ArrError(f"Download manager returned {response.status_code}")

    # -- movies (Radarr) ---------------------------------------------------

    async def movie_by_tmdb(self, tmdb_id: int) -> dict[str, Any] | None:
        """Find a movie in this Radarr by its TMDB id (Radarr indexes by tmdbId)."""
        data = await self._request("GET", "movie", params={"tmdbId": tmdb_id})
        return data[0] if data else None

    async def movie(self, movie_id: int) -> dict[str, Any]:
        return await self._request("GET", f"movie/{movie_id}") or {}

    async def set_movie_monitored(self, movie_id: int, monitored: bool = True) -> None:
        """Toggle a movie's monitored flag (so a search will actually grab)."""
        await self._request(
            "PUT", "movie/editor", json={"movieIds": [movie_id], "monitored": monitored}
        )

    async def delete_movie_file(self, file_id: int) -> None:
        await self._request("DELETE", f"moviefile/{file_id}")

    # -- episodes (Sonarr) -------------------------------------------------

    async def series(self, series_id: int) -> dict[str, Any]:
        return await self._request("GET", f"series/{series_id}") or {}

    async def episode_file(self, file_id: int) -> dict[str, Any]:
        return await self._request("GET", f"episodefile/{file_id}") or {}

    async def queue_details(
        self, *, movie_id: int | None = None, series_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Active download-queue items for a movie or series (empty if idle)."""
        params: dict[str, Any] = {}
        if movie_id is not None:
            params["movieId"] = movie_id
        if series_id is not None:
            params["seriesId"] = series_id
        return await self._request("GET", "queue/details", params=params) or []

    async def find_episode(
        self, series_id: int, season: int, episode: int
    ) -> dict[str, Any]:
        """Return Sonarr's episode record for a SxxExx, or raise ArrError."""
        episodes = await self._request("GET", "episode", params={"seriesId": series_id})
        match = next(
            (
                e
                for e in (episodes or [])
                if e.get("seasonNumber") == season and e.get("episodeNumber") == episode
            ),
            None,
        )
        if match is None:
            raise ArrError(f"Sonarr has no S{season:02d}E{episode:02d} for that series.")
        return match

    async def set_episode_monitored(self, episode_id: int, monitored: bool = True) -> None:
        """Toggle an episode's monitored flag (so a search will actually grab)."""
        await self._request(
            "PUT", "episode/monitor",
            json={"episodeIds": [episode_id], "monitored": monitored},
        )

    async def delete_episode_file(self, file_id: int) -> None:
        await self._request("DELETE", f"episodefile/{file_id}")

    # -- manual search -----------------------------------------------------

    async def releases(
        self, *, movie_id: int | None = None, episode_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Run an interactive indexer search and return the candidate releases."""
        params: dict[str, Any] = {}
        if movie_id is not None:
            params["movieId"] = movie_id
        if episode_id is not None:
            params["episodeId"] = episode_id
        return await self._request("GET", "release", params=params) or []

    async def grab(self, guid: str, indexer_id: int) -> None:
        """Push a specific release to the download client."""
        await self._request("POST", "release", json={"guid": guid, "indexerId": indexer_id})

    # -- history / blocklist ----------------------------------------------

    async def movie_history(self, movie_id: int) -> list[dict[str, Any]]:
        """Radarr grab/import history for one movie."""
        data = await self._request("GET", "history/movie", params={"movieId": movie_id})
        return data if isinstance(data, list) else []

    async def episode_history(self, episode_id: int) -> list[dict[str, Any]]:
        """Sonarr history for one episode (paged endpoint; first page, newest first)."""
        data = await self._request(
            "GET", "history",
            params={
                "episodeId": episode_id, "pageSize": 100,
                "sortKey": "date", "sortDirection": "descending",
            },
        )
        if isinstance(data, dict):
            records = data.get("records")
            return records if isinstance(records, list) else []
        return data if isinstance(data, list) else []

    async def mark_history_failed(self, history_id: int) -> None:
        """Mark a past grab as failed, adding its release to the arr's blocklist."""
        await self._request("POST", f"history/failed/{history_id}")


async def research_media(
    instance: "ArrInstance",
    media_type: str,
    external_id: int | None,
    *,
    season: int | None = None,
    episode: int | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ResearchResult:
    """Monitor, interactive-search and grab a replacement on a resolved instance.

    ``external_id`` is the movieId/seriesId inside the arr (resolved upstream by
    :class:`ArrManager`). The existing file is only deleted once a release has
    been found to grab, so a failed search never leaves the title empty.
    Raises ArrError on failure; returns a :class:`ResearchResult` otherwise.
    """
    if external_id is None:
        raise ArrError("This title isn't managed by Radarr/Sonarr, so it can't be re-searched.")

    client = ArrClient.from_instance(instance, transport=transport)
    try:
        if media_type == "tv":
            if season is None or episode is None:
                raise ArrError(
                    "This issue has no episode recorded — re-file it against a specific episode."
                )
            label = f"S{season:02d}E{episode:02d}"
            ep = await client.find_episode(external_id, season, episode)
            episode_id = ep["id"]
            file_id = ep.get("episodeFileId")
            await client.set_episode_monitored(episode_id, True)
            prev_grab = _last_grab(await client.episode_history(episode_id))
            best = _best_release(
                await client.releases(episode_id=episode_id),
                exclude_titles=_grab_titles(prev_grab),
                episode_search=True,
            )
            if best is None:
                return ResearchResult(
                    False,
                    f"No new releases found for {label} (the release already on disk doesn't "
                    "count) — nothing was changed, so the issue stays open.",
                )
            if file_id:
                await client.delete_episode_file(file_id)
            await client.grab(best["guid"], best["indexer_id"])
            await _blocklist_grab(client, prev_grab)
            return ResearchResult(
                True,
                f"Grabbed “{best['title']}” from {best['indexer'] or 'the indexer'} for {label}.",
                release=best["title"],
            )

        movie = await client.movie(external_id)
        file_id = (movie.get("movieFile") or {}).get("id")
        await client.set_movie_monitored(external_id, True)
        prev_grab = _last_grab(await client.movie_history(external_id))
        best = _best_release(
            await client.releases(movie_id=external_id),
            exclude_titles=_grab_titles(prev_grab),
        )
        if best is None:
            return ResearchResult(
                False,
                "No new releases found (the release already on disk doesn't count) — "
                "nothing was changed, so the issue stays open.",
            )
        if file_id:
            await client.delete_movie_file(file_id)
        await client.grab(best["guid"], best["indexer_id"])
        await _blocklist_grab(client, prev_grab)
        return ResearchResult(
            True,
            f"Grabbed “{best['title']}” from {best['indexer'] or 'the indexer'}.",
            release=best["title"],
        )
    finally:
        await client.aclose()


def _last_grab(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The most recent 'grabbed' history record — i.e. the release now on disk."""
    grabs = [r for r in records if r.get("eventType") == "grabbed"]
    if not grabs:
        return None
    return max(grabs, key=lambda r: str(r.get("date") or ""))


def _grab_titles(grab: dict[str, Any] | None) -> set[str]:
    """Release title(s) of a history grab, for excluding it from a re-search."""
    return {grab["sourceTitle"]} if grab and grab.get("sourceTitle") else set()


async def _blocklist_grab(client: ArrClient, grab: dict[str, Any] | None) -> None:
    """Best-effort: mark the old grab failed so the arr blocklists that release.

    Called after the replacement is grabbed (see module docstring for why the
    ordering matters). A failure here never fails the re-grab itself.
    """
    if grab is None or grab.get("id") is None:
        return
    try:
        await client.mark_history_failed(grab["id"])
    except ArrError as exc:
        logger.debug("Could not blocklist previous grab %s: %s", grab.get("id"), exc)


def _best_release(
    raw_releases: list[dict[str, Any]],
    *,
    exclude_titles: set[str] | frozenset[str] = frozenset(),
    episode_search: bool = False,
) -> dict[str, Any] | None:
    """Pick the best grabbable release: prefer non-rejected, then by score/seeders.

    ``exclude_titles`` drops the release that produced the file being replaced
    (re-grabbing the identical release fixes nothing). ``episode_search`` drops
    season packs — grabbing a whole season to fix one episode re-downloads
    everything and leaves same-quality duplicates unimported.
    """
    excluded = {t.lower() for t in exclude_titles if t}
    candidates = [
        r for r in raw_releases
        if r.get("guid") and r.get("indexerId") is not None
        and (r.get("title") or "").lower() not in excluded
        and not (episode_search and r.get("fullSeason"))
    ]
    if not candidates:
        return None

    def score(r: dict[str, Any]) -> tuple[int, int, int, int]:
        return (
            0 if r.get("rejected") else 1,
            r.get("customFormatScore") or 0,
            r.get("qualityWeight") or 0,
            r.get("seeders") or 0,
        )

    return _release_fields(max(candidates, key=score))


def _host_of(base_url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(base_url).hostname or "").lower()


def _file_fields(f: dict[str, Any]) -> tuple[str | None, int | None, list[str]]:
    """Pull (quality name, size bytes, languages) from a movie/episode file dict."""
    quality = ((f.get("quality") or {}).get("quality") or {}).get("name")
    languages = [lang.get("name") for lang in (f.get("languages") or []) if lang.get("name")]
    return quality, f.get("size"), languages


def _release_fields(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "guid": r.get("guid"),
        "indexer_id": r.get("indexerId"),
        "title": r.get("title"),
        "quality": ((r.get("quality") or {}).get("quality") or {}).get("name"),
        "size": r.get("size"),
        "seeders": r.get("seeders"),
        "indexer": r.get("indexer"),
        "protocol": r.get("protocol"),
    }


def _queue_items(
    items: list[dict[str, Any]], *, episode_id: int | None = None
) -> list[dict[str, Any]]:
    """Normalise arr queue/details items (and filter to one episode for TV)."""
    out: list[dict[str, Any]] = []
    for it in items:
        if episode_id is not None and it.get("episodeId") not in (None, episode_id):
            continue
        size = it.get("size") or 0
        left = it.get("sizeleft")
        progress = round((size - left) / size * 100) if size and left is not None else None
        out.append(
            {
                "title": it.get("title"),
                "status": it.get("trackedDownloadState") or it.get("status"),
                "progress": progress,
                "timeleft": it.get("timeleft"),
            }
        )
    return out


_ARR_FINISHED_STATES = {
    "imported",
    "importing",
    "importpending",
    "importblocked",
}
_ARR_DOWNLOADING_STATES = {"downloading"}
_ARR_FINISHED_STATUSES = {"completed"}


def _parse_arr_datetime(value: object) -> datetime | None:
    """Parse Radarr/Sonarr's ISO ``estimatedCompletionTime`` field."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _queue_seasons(item: dict[str, Any]) -> set[int]:
    """Season numbers a Sonarr queue item covers (season packs list episodes)."""
    seasons: set[int] = set()
    season = item.get("seasonNumber")
    if isinstance(season, int):
        seasons.add(season)
    for season_number in item.get("seasonNumbers") or []:
        if isinstance(season_number, int):
            seasons.add(season_number)
    for episode in item.get("episodes") or []:
        if not isinstance(episode, dict):
            continue
        number = episode.get("seasonNumber")
        if isinstance(number, int):
            seasons.add(number)
    return seasons


def filter_arr_queue_seasons(
    items: list[dict[str, Any]], seasons: list[int] | None
) -> list[dict[str, Any]]:
    """Keep only queue items that overlap the requested TV seasons.

    Sonarr returns a season pack once per episode and may also have unrelated
    downloads for the same series. Items with no season metadata are kept so a
    format we can't filter never hides a real download.
    """
    wanted = set(seasons or [])
    if not wanted:
        return items
    kept = []
    for item in items:
        numbers = _queue_seasons(item)
        if not numbers or numbers.intersection(wanted):
            kept.append(item)
    return kept


def aggregate_arr_download(
    items: list[dict[str, Any]],
) -> "ArrDownload | None":
    """Combine arr queue items for one request into live download progress.

    A Sonarr season pack appears once per episode with the same ``downloadId``,
    so rows are de-duplicated before summing. Returns ``None`` when the queue
    has no item for the request.
    """
    unique: dict[object, dict[str, Any]] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        key = item.get("downloadId") or item.get("id") or index
        existing = unique.get(key)
        if existing is None:
            unique[key] = dict(item)
            continue
        # Sonarr emits one row per episode for a season pack; merge the first
        # occurrence's fields rather than letting a sparse duplicate erase them.
        for field, value in item.items():
            existing.setdefault(field, value)
    if not unique:
        return None

    total_size = 0
    total_left = 0
    sizes_ok = True
    percents: list[float] = []
    etas: list[datetime] = []
    download_ids: list[str] = []
    any_finished = False
    all_finished = True
    downloading = False

    for item in unique.values():
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        raw_left = item.get("sizeleft", item.get("sizeLeft"))
        try:
            left = None if raw_left is None else int(raw_left or 0)
        except (TypeError, ValueError):
            left = None

        if size > 0 and left is not None:
            total_size += size
            total_left += max(0, min(size, left))
            percents.append(max(0.0, min(1.0, (size - left) / size)))
        else:
            sizes_ok = False

        download_id = item.get("downloadId")
        if download_id:
            text = str(download_id).strip()
            if text and text not in download_ids:
                download_ids.append(text)

        state = str(item.get("trackedDownloadState") or "").strip().lower()
        status = str(item.get("status") or "").strip().lower()
        finished = (
            state in _ARR_FINISHED_STATES
            or status in _ARR_FINISHED_STATUSES
            or (size > 0 and left == 0)
        )
        if finished:
            any_finished = True
        else:
            all_finished = False
        if not finished and (
            state in _ARR_DOWNLOADING_STATES
            or status in _ARR_DOWNLOADING_STATES
            or (size > 0 and left is not None and left < size)
        ):
            downloading = True

        eta = _parse_arr_datetime(item.get("estimatedCompletionTime"))
        if eta is not None and not finished:
            etas.append(eta)

    if all_finished:
        percent: int | None = 100
    elif sizes_ok and total_size > 0:
        percent = max(
            0, min(100, round((total_size - total_left) / total_size * 100))
        )
    elif percents:
        percent = max(0, min(100, round(sum(percents) / len(percents) * 100)))
    else:
        percent = None

    total_bytes = total_size if sizes_ok and total_size > 0 else None
    left_bytes = total_left if total_bytes is not None else None

    return ArrDownload(
        download_ids=tuple(download_ids),
        percent=percent,
        eta=max(etas) if etas else None,
        # Match Seerr's behaviour: a queued/stalled item stays "Pending" until
        # the client reports active downloading (or bytes have moved).
        downloading=downloading and not all_finished,
        finished=all_finished and any_finished,
        total_bytes=total_bytes,
        left_bytes=left_bytes,
        torrent_count=len(unique),
    )


def _arr_base_url(raw: dict[str, Any], *, kind: str = "radarr") -> str | None:
    """Build an arr base URL from one of Seerr's Radarr/Sonarr settings rows."""
    hostname = str(raw.get("hostname") or "").strip()
    if not hostname:
        return None
    scheme = "https" if raw.get("useSsl") else "http"
    default_port = 8989 if kind == "sonarr" else 7878
    try:
        port = int(
            raw.get("port") or (443 if raw.get("useSsl") else default_port)
        )
    except (TypeError, ValueError):
        port = 443 if raw.get("useSsl") else default_port
    base_url = f"{scheme}://{hostname}:{port}"
    path = str(raw.get("baseUrl") or "").strip().strip("/")
    if path:
        base_url += f"/{path}"
    return base_url


class ArrManager:
    """Resolves media to an arr instance and acts on it.

    Seerr remains the *id resolver* (it knows which serviceId holds a title and
    the item's internal movieId/seriesId), but re-grab operations run against
    our own stored credentials — see ``store.list_arr_instances``. Live queue
    polling falls back to Seerr's configured arr servers when we have none.
    """

    def __init__(  # type: ignore[no-untyped-def] - bot is VaultRequestrr
        self, bot, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.bot = bot
        self._transport = transport
        # (media_type, tmdb_id) -> (expiry, server, external_id). Seerr is only
        # asked for the arr id on a miss; the queue itself is polled live.
        self._download_targets: dict[
            tuple[str, int], tuple[float, _ArrServer | None, int | None]
        ] = {}

    def _client(self, instance) -> ArrClient:  # type: ignore[no-untyped-def]
        return ArrClient(
            instance.base_url, instance.api_key, transport=self._transport
        )

    async def _download_target(
        self, media_type: str, tmdb_id: int
    ) -> tuple[_ArrServer | None, int | None]:
        """Resolve (arr connection, movieId/seriesId) for live queue polling.

        Uses VaultRequestrr's own connections when configured and falls back to
        the Radarr/Sonarr servers configured in Seerr (same machines Seerr
        itself polls). Negative lookups are cached briefly so a title that isn't
        in an arr yet doesn't add a Seerr call to every 2s poll.
        """
        key = (media_type, int(tmdb_id))
        now = time.monotonic()
        cached = self._download_targets.get(key)
        if cached is not None and cached[0] > now:
            return cached[1], cached[2]

        kind = "sonarr" if media_type == "tv" else "radarr"
        own = await self.bot.store.list_arr_instances(kind)
        raw: list[dict[str, Any]] = []
        if not own:
            try:
                raw = await self.bot.seerr.list_arr_settings(kind)
            except Exception:  # noqa: BLE001 - older Seerr may not expose these
                raw = []
            if not raw:
                # No arr connection anywhere: skip the Seerr id lookup too.
                self._download_targets[key] = (now + 30, None, None)
                return None, None

        try:
            service_id, external_id = await self.bot.seerr.get_media_service(
                media_type, tmdb_id
            )
        except Exception:  # noqa: BLE001 - live progress is best-effort
            self._download_targets[key] = (now + 5, None, None)
            return None, None

        server: _ArrServer | None = None
        if own:
            if external_id is None and media_type != "tv":
                candidate = self._pick(own, None)
                client = self._client(candidate)
                try:
                    movie = await client.movie_by_tmdb(tmdb_id)
                except ArrError:
                    movie = None
                finally:
                    await client.aclose()
                external_id = (movie or {}).get("id")
            if external_id is not None:
                seerr_match = None
                try:
                    for inst in await self.bot.seerr.list_service_instances(kind):
                        if inst.id == service_id:
                            seerr_match = inst
                            break
                except Exception:  # noqa: BLE001 - host matching is best-effort
                    pass
                instance = self._pick(own, seerr_match)
                server = _ArrServer(
                    instance.base_url,
                    instance.api_key,
                    instance.label,
                    is_4k=instance.is_4k,
                    is_default=instance.is_default,
                )
        else:
            candidates = []
            for item in raw:
                if not isinstance(item, dict) or not item.get("apiKey"):
                    continue
                base_url = _arr_base_url(item, kind=kind)
                if base_url is None:
                    continue
                candidates.append(
                    _ArrServer(
                        base_url,
                        str(item["apiKey"]),
                        str(item.get("name") or kind.title()),
                        seerr_id=item.get("id"),
                        is_4k=bool(item.get("is4k")),
                        is_default=bool(item.get("isDefault")),
                    )
                )
            if candidates:
                server = next(
                    (
                        candidate
                        for candidate in candidates
                        if service_id is not None
                        and candidate.seerr_id == service_id
                    ),
                    None,
                )
                server = server or next(
                    (candidate for candidate in candidates if candidate.is_default),
                    candidates[0],
                )
                if external_id is None and media_type != "tv":
                    client = self._client(server)
                    try:
                        movie = await client.movie_by_tmdb(tmdb_id)
                    except ArrError:
                        movie = None
                    finally:
                        await client.aclose()
                    external_id = (movie or {}).get("id")

        if server is None or external_id is None:
            self._download_targets[key] = (now + 5, None, None)
            return None, None
        self._download_targets[key] = (now + 600, server, int(external_id))
        return server, int(external_id)

    async def download_progress(
        self,
        media_type: str,
        tmdb_id: int | None,
        *,
        seasons: list[int] | None = None,
    ) -> "ArrDownload | None":
        """Read a request's live download straight from the arr queue.

        This bypasses Seerr's once-a-minute Download Sync snapshot, which is too
        slow to show a card changing to "Downloading" for a fast grab. Returns
        ``None`` when no matching queue item exists or the arr can't be reached.
        """
        if tmdb_id is None:
            return None
        server, external_id = await self._download_target(media_type, int(tmdb_id))
        if server is None or external_id is None:
            return None

        client = self._client(server)
        try:
            if media_type == "tv":
                items = await client.queue_details(series_id=external_id)
            else:
                items = await client.queue_details(movie_id=external_id)
        except ArrError:
            return None
        finally:
            await client.aclose()

        if not isinstance(items, list):
            return None
        if media_type == "tv":
            items = filter_arr_queue_seasons(items, seasons)
        return aggregate_arr_download(items)

    async def resolve(self, media_type: str, tmdb_id: int) -> tuple["ArrInstance", int]:
        """Return (our instance, external_id) for a title, or raise ArrError."""
        kind = "sonarr" if media_type == "tv" else "radarr"
        instances = await self.bot.store.list_arr_instances(kind)
        if not instances:
            raise ArrError(
                f"No {kind.title()} connection is configured in VaultRequestrr — "
                "add one on the Settings page."
            )

        service_id, external_id = await self.bot.seerr.get_media_service(media_type, tmdb_id)

        # Map Seerr's serviceId to one of our instances by hostname.
        seerr_match = None
        try:
            for inst in await self.bot.seerr.list_service_instances(kind):
                if inst.id == service_id:
                    seerr_match = inst
                    break
        except Exception:  # noqa: BLE001 - Seerr mapping is best-effort
            logger.debug("Could not list Seerr %s instances for mapping", kind, exc_info=True)

        instance = self._pick(instances, seerr_match)

        # Movies: if Seerr didn't know the id, ask our Radarr directly by tmdbId.
        if external_id is None and media_type != "tv":
            client = self._client(instance)
            try:
                movie = await client.movie_by_tmdb(tmdb_id)
            finally:
                await client.aclose()
            if movie:
                external_id = movie.get("id")

        if external_id is None:
            raise ArrError(
                "This title isn't managed by Radarr/Sonarr, so it can't be actioned."
            )
        return instance, external_id

    def _pick(self, instances: list["ArrInstance"], seerr_match) -> "ArrInstance":  # type: ignore[no-untyped-def]
        """Choose the best of our instances for a Seerr instance (host > 4k > default)."""
        if seerr_match is not None and seerr_match.hostname:
            host = seerr_match.hostname.lower()
            by_host = next((i for i in instances if _host_of(i.base_url) == host), None)
            if by_host is not None:
                return by_host
        if seerr_match is not None:
            by_4k = next((i for i in instances if i.is_4k == seerr_match.is_4k), None)
            if by_4k is not None:
                return by_4k
        return next((i for i in instances if i.is_default), instances[0])

    async def research(
        self,
        media_type: str,
        tmdb_id: int,
        *,
        season: int | None = None,
        episode: int | None = None,
    ) -> ResearchResult:
        """Resolve then monitor/search/grab a replacement on our own credentials."""
        instance, external_id = await self.resolve(media_type, tmdb_id)
        return await research_media(
            instance, media_type, external_id,
            season=season, episode=episode, transport=self._transport,
        )

    async def media_detail(
        self,
        media_type: str,
        tmdb_id: int,
        *,
        season: int | None = None,
        episode: int | None = None,
    ) -> dict[str, Any]:
        """Direct-from-arr view of a title: file quality/size, monitored, queue."""
        instance, external_id = await self.resolve(media_type, tmdb_id)
        client = self._client(instance)
        episode_id: int | None = None
        quality: str | None = None
        size: int | None = None
        languages: list[str] = []
        path: str | None = None
        try:
            if media_type == "tv":
                series = await client.series(external_id)
                title = series.get("title")
                monitored = bool(series.get("monitored"))
                path = series.get("path")
                has_file = False
                if season is not None and episode is not None:
                    ep = await client.find_episode(external_id, season, episode)
                    episode_id = ep.get("id")
                    monitored = bool(ep.get("monitored"))
                    file_id = ep.get("episodeFileId")
                    if file_id:
                        quality, size, languages = _file_fields(
                            await client.episode_file(file_id)
                        )
                        has_file = True
                # Without a specific episode, fall back to the whole-series size.
                if size is None:
                    size = (series.get("statistics") or {}).get("sizeOnDisk")
                queue = _queue_items(
                    await client.queue_details(series_id=external_id), episode_id=episode_id
                )
            else:
                movie = await client.movie(external_id)
                title = movie.get("title")
                monitored = bool(movie.get("monitored"))
                has_file = bool(movie.get("hasFile"))
                path = movie.get("path")
                movie_file = movie.get("movieFile") or {}
                if movie_file:
                    quality, size, languages = _file_fields(movie_file)
                else:
                    size = movie.get("sizeOnDisk")
                queue = _queue_items(await client.queue_details(movie_id=external_id))
        finally:
            await client.aclose()

        return {
            "instance": instance,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "external_id": external_id,
            "episode_id": episode_id,
            "season": season,
            "episode": episode,
            "title": title,
            "monitored": monitored,
            "has_file": has_file,
            "quality": quality,
            "size": size,
            "languages": languages,
            "path": path,
            "queue": queue,
        }

    async def releases(
        self,
        media_type: str,
        tmdb_id: int,
        *,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[dict[str, Any]]:
        """Interactive indexer search for a title (or a specific TV episode)."""
        instance, external_id = await self.resolve(media_type, tmdb_id)
        client = self._client(instance)
        try:
            if media_type == "tv":
                if season is None or episode is None:
                    raise ArrError("Manual search needs a specific episode.")
                ep = await client.find_episode(external_id, season, episode)
                raw = await client.releases(episode_id=ep["id"])
            else:
                raw = await client.releases(movie_id=external_id)
        finally:
            await client.aclose()
        return [_release_fields(r) for r in raw]

    async def grab(
        self, media_type: str, tmdb_id: int, guid: str, indexer_id: int
    ) -> None:
        """Grab a chosen release on the instance that holds the title."""
        instance, _ = await self.resolve(media_type, tmdb_id)
        client = self._client(instance)
        try:
            await client.grab(guid, indexer_id)
        finally:
            await client.aclose()
