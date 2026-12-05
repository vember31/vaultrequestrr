from vaultrequestrr.presentation import (
    format_bytes,
    format_speed,
    progress_bar,
    rating_text,
    runtime_text,
    season_link,
    seasons_label,
    title_link,
    tmdb_season_url,
    tmdb_url,
)


def test_tmdb_links():
    assert tmdb_url("movie", 603) == "https://www.themoviedb.org/movie/603"
    assert tmdb_url("tv", 94605) == "https://www.themoviedb.org/tv/94605"
    assert tmdb_url(None, 603) is None
    assert tmdb_url("movie", None) is None
    assert (
        tmdb_season_url(94605, 2)
        == "https://www.themoviedb.org/tv/94605/season/2"
    )


def test_title_and_season_links_escape_markdown():
    assert title_link("Show", "tv", 1) == (
        "[Show](https://www.themoviedb.org/tv/1)"
    )
    assert title_link("Show", "tv", None) == "Show"
    assert season_link(1, 1) == (
        "[Season 1](https://www.themoviedb.org/tv/1/season/1)"
    )
    assert title_link("What? [Really]", "movie", 2) == (
        "[What? \\[Really\\]](https://www.themoviedb.org/movie/2)"
    )


def test_seasons_label_links_each_season():
    assert seasons_label([2], "tv", 94605) == (
        "[Season 2](https://www.themoviedb.org/tv/94605/season/2)"
    )
    assert seasons_label("1,2", "tv", 94605) == (
        "[Season 1](https://www.themoviedb.org/tv/94605/season/1), "
        "[Season 2](https://www.themoviedb.org/tv/94605/season/2)"
    )
    assert seasons_label("all", "tv", 94605) == (
        "[All seasons](https://www.themoviedb.org/tv/94605)"
    )
    assert seasons_label(None, "tv", 94605) is None


def test_rating_and_runtime_text():
    assert rating_text(8.2, 24500) == "⭐ 8.2/10 (24,500 votes)"
    assert rating_text(8.2) == "⭐ 8.2/10"
    assert rating_text(0, 0) is None
    assert rating_text(None, 10) is None
    assert runtime_text(136) == "2h 16m"
    assert runtime_text(120) == "2h"
    assert runtime_text(45) == "45m"
    assert runtime_text(None) is None


def test_progress_bar():
    assert progress_bar(None) is None
    assert progress_bar(0) == "▱" * 20
    assert progress_bar(42) == "▰" * 8 + "▱" * 12
    assert progress_bar(99) == "▰" * 19 + "▱"
    assert progress_bar(100) == "▰" * 20
    assert progress_bar(150) == "▰" * 20


def test_byte_and_speed_formatting():
    assert format_bytes(None) is None
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024) == "1.0 KB"
    assert format_bytes(14 * 1024**3 + 200 * 1024**2) == "14.2 GB"
    assert format_speed(None) is None
    assert format_speed(0) == "0 B/s"
    assert format_speed(int(24.8 * 1024**2)) == "24.8 MB/s"
