"""Small presentation helpers shared by Discord cards and the web dashboard.

Seerr already gives us TMDB ids on search results, media details and requests,
so links never need an extra API round-trip: a title's TMDB URL is just
``https://www.themoviedb.org/{movie|tv}/{tmdb_id}`` and a season adds
``/season/{number}``.
"""
from __future__ import annotations

from typing import Iterable

TMDB_BASE = "https://www.themoviedb.org"


def _tmdb_kind(media_type: str | None) -> str | None:
    if media_type == "tv":
        return "tv"
    if media_type == "movie":
        return "movie"
    return None


def tmdb_url(media_type: str | None, tmdb_id: int | None) -> str | None:
    """TMDB page for a movie/show, or None when the media type/id is unknown."""
    kind = _tmdb_kind(media_type)
    if kind is None or tmdb_id is None:
        return None
    return f"{TMDB_BASE}/{kind}/{tmdb_id}"


def tmdb_season_url(tmdb_id: int | None, season_number: int | None) -> str | None:
    """TMDB page for a specific TV season, or None when it can't be built."""
    if tmdb_id is None or season_number is None:
        return None
    return f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}"


def _md_label(text: str) -> str:
    """Escape characters that would break a Discord markdown link label."""
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def title_link(title: str, media_type: str | None, tmdb_id: int | None) -> str:
    """Title as a Discord markdown link to its TMDB page (plain text on miss)."""
    url = tmdb_url(media_type, tmdb_id)
    return f"[{_md_label(title)}]({url})" if url else title


def season_link(
    season_number: int, tmdb_id: int | None, *, name: str | None = None
) -> str:
    """Season name as a Discord markdown link to its TMDB season page."""
    label = name or f"Season {season_number}"
    url = tmdb_season_url(tmdb_id, season_number)
    return f"[{_md_label(label)}]({url})" if url else label


def seasons_label(
    seasons: Iterable[int] | str | None,
    media_type: str | None,
    tmdb_id: int | None,
) -> str | None:
    """Human season summary with each season linked to its TMDB page."""
    if isinstance(seasons, str):
        if seasons == "all":
            url = tmdb_url(media_type, tmdb_id)
            return f"[All seasons]({url})" if url else "All seasons"
        numbers = [int(part) for part in seasons.split(",") if part.strip().isdigit()]
    elif seasons is not None:
        numbers = list(seasons)
    else:
        return None

    if not numbers:
        return None
    return ", ".join(season_link(number, tmdb_id) for number in numbers)


def rating_text(average: float | None, count: int | None = None) -> str | None:
    """TMDB rating with vote count, or None when there aren't any votes yet."""
    if average is None or average <= 0:
        return None
    text = f"⭐ {average:.1f}/10"
    if count:
        text += f" ({count:,} votes)"
    return text


def runtime_text(minutes: int | None) -> str | None:
    """Compact runtime: 136 -> "2h 16m", 45 -> "45m"."""
    if not minutes or minutes <= 0:
        return None
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


def progress_bar(percent: int | None, width: int = 20) -> str | None:
    """Unicode progress bar, or None when the percentage isn't known.

    ``▰``/``▱`` render as a softer bar than full blocks and stay legible in
    Discord's proportional font. The bar is only ever completely full at 100%.
    """
    if percent is None:
        return None
    percent = max(0, min(100, int(percent)))
    if percent >= 100:
        filled = width
    else:
        filled = min(width - 1, int(percent * width / 100))
    return "▰" * filled + "▱" * (width - filled)


def format_bytes(value: int | None) -> str | None:
    """Human-readable byte count using binary units (e.g. "14.2 GB")."""
    if value is None:
        return None
    if value <= 0:
        return "0 B"
    size = float(value)
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TB"


def format_speed(value: int | None) -> str | None:
    """Human-readable transfer speed (e.g. "24.8 MB/s")."""
    text = format_bytes(value)
    return f"{text}/s" if text is not None else None
