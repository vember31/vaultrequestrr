from vaultrequestrr.presentation import (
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
