from datetime import datetime, timezone
from types import SimpleNamespace

import discord

from vaultrequestrr.cogs.requests import (
    RESULTS_PER_PAGE,
    ConfirmView,
    ResultSelect,
    ResultSelectView,
    SeasonSelect,
    SeasonSelectView,
    _media_embed,
    _my_requests_embed,
    _PageButton,
    _request_footer,
    _result_preview_embeds,
    _success_embeds,
)
from vaultrequestrr.seerr import (
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
    STATUS_PROCESSING,
    MediaSummary,
    SearchResult,
    SeasonInfo,
    TvDetails,
)


def _results(n):
    return [SearchResult("movie", i, f"M{i}", "2020", "x", None, None) for i in range(n)]


def test_result_view_single_page_has_no_page_buttons():
    v = ResultSelectView(None, "movie", _results(RESULTS_PER_PAGE))
    assert not [c for c in v.children if isinstance(c, _PageButton)]


def test_result_select_dedupes_duplicate_ids():
    # Two results with the same tmdb id must collapse to one option value
    # (Discord rejects duplicate select option values).
    dupes = [
        SearchResult("movie", 5, "A", "2020", "x", None, None),
        SearchResult("movie", 5, "A again", "2020", "x", None, None),
        SearchResult("movie", 6, "B", "2020", "x", None, None),
    ]
    v = ResultSelectView(None, "movie", dupes)
    sel = next(c for c in v.children if isinstance(c, ResultSelect))
    values = [o.value for o in sel.options]
    assert values == ["5", "6"]
    assert len(values) == len(set(values))


def test_result_view_paginates():
    v = ResultSelectView(None, "movie", _results(57))
    assert v._max_page == (57 - 1) // RESULTS_PER_PAGE
    sel = next(c for c in v.children if isinstance(c, ResultSelect))
    assert len(sel.options) == RESULTS_PER_PAGE
    prev, nxt = [c for c in v.children if isinstance(c, _PageButton)]
    assert prev.disabled and not nxt.disabled  # first page

    v._page = v._max_page
    v._render()
    sel = next(c for c in v.children if isinstance(c, ResultSelect))
    assert len(sel.options) == 57 - RESULTS_PER_PAGE * v._max_page  # remainder
    prev, nxt = [c for c in v.children if isinstance(c, _PageButton)]
    assert nxt.disabled and not prev.disabled
    assert v.preview_embeds()[0].title.startswith("57. ")


def test_result_select_labels_match_embedded_numbers():
    v = ResultSelectView(None, "movie", _results(10))
    sel = next(c for c in v.children if isinstance(c, ResultSelect))
    assert [o.label for o in sel.options][:2] == ["1. M0 (2020)", "2. M1 (2020)"]

    v._page = 1
    v._render()
    sel = next(c for c in v.children if isinstance(c, ResultSelect))
    # Page two continues the numbering the preview embeds use.
    assert sel.options[0].label == "9. M8 (2020)"
    assert sel.options[-1].label == "10. M9 (2020)"


def test_result_preview_links_title_and_shows_rating():
    result = SearchResult(
        "movie", 603, "The Matrix", "1999", "A hacker discovers reality.",
        None, None, vote_average=8.2, vote_count=24500,
    )

    embed = _result_preview_embeds([result])[0]

    assert embed.url == "https://www.themoviedb.org/movie/603"
    assert "⭐ 8.2/10 (24,500 votes)" in embed.description


def _movie_summary():
    return MediaSummary(
        media_type="movie",
        tmdb_id=603,
        title="The Matrix",
        release_date="1999-03-30",
        runtime=136,
        genres=["Action", "Sci-Fi"],
        overview="A hacker discovers reality is a simulation.",
        poster_url="https://image.tmdb.org/t/p/w300/poster.jpg",
        status="Released",
        networks=["Warner Bros."],
        vote_average=8.2,
        vote_count=24500,
        director="Lana Wachowski",
        top_cast=["Keanu Reeves", "Laurence Fishburne", "Carrie-Anne Moss"],
    )


def test_result_preview_includes_full_movie_details():
    result = SearchResult("movie", 603, "The Matrix", "1999", "Short overview.", None, None)

    embed = _result_preview_embeds(
        [result], summaries={("movie", 603): _movie_summary()}
    )[0]

    assert "⭐ 8.2/10 (24,500 votes)" in embed.description
    assert "2h 16m" in embed.description
    assert "Warner Bros." in embed.description
    assert "Directed by Lana Wachowski" in embed.description
    assert "Starring Keanu Reeves, Laurence Fishburne, Carrie-Anne Moss" in embed.description


def test_media_embed_uses_full_summary_metadata():
    result = SearchResult("movie", 603, "The Matrix", "1999", "x", None, None)

    embed = _media_embed(result, summary=_movie_summary())
    fields = {field.name: field.value for field in embed.fields}

    assert fields["Rating"] == "⭐ 8.2/10 (24,500 votes)"
    assert fields["Runtime"] == "2h 16m"
    assert fields["Director"] == "Lana Wachowski"
    assert fields["Starring"] == (
        "Keanu Reeves, Laurence Fishburne, Carrie-Anne Moss"
    )


def test_result_previews_include_poster_status_and_overview():
    results = [
        SearchResult(
            "tv", 1, "Invincible", "2021", "A teenager becomes a hero.",
            "https://image.tmdb.org/t/p/w500/poster.jpg", STATUS_PROCESSING,
        ),
        SearchResult("movie", 2, "The Matrix", "1999", None, None, None),
    ]

    embeds = _result_preview_embeds(results)

    assert len(embeds) == 2
    assert embeds[0].title == "1. Invincible (2021)"
    assert embeds[0].thumbnail.url.endswith("poster.jpg")
    assert "TV show" in embeds[0].description
    assert "Processing — Notify me available" in embeds[0].description
    assert "A teenager becomes a hero." in embeds[0].description
    assert embeds[1].title == "2. The Matrix (1999)"
    assert embeds[1].thumbnail.url is None


def _movie(status=None):
    return SearchResult("movie", 1, "M", "2020", "x", None, status)


def test_confirm_view_disables_when_available():
    v = ConfirmView(None, "movie", _movie(STATUS_AVAILABLE), None)
    assert v.request.disabled
    assert v.request.label == "Already available"
    assert v.notify.disabled


def test_confirm_view_offers_notify_when_requested():
    v = ConfirmView(
        None, "movie", _movie(STATUS_PROCESSING), None, has_active_request=True
    )
    assert v.request.disabled
    assert v.request.label == "Already requested"
    assert not v.notify.disabled
    assert v.notify.label == "Notify me"
    assert v.notify.style == discord.ButtonStyle.primary
    embed = v.embed()
    assert any(
        field.name == "Already requested" and "Notify me" in field.value
        for field in embed.fields
    )


def test_confirm_view_movie_processing_without_request_allows_request():
    """Radarr can report a monitored movie as PROCESSING with no Seerr request.
    That must not disable Request or offer a dead Notify button."""
    v = ConfirmView(
        None, "movie", _movie(STATUS_PROCESSING), None, has_active_request=False
    )
    assert not v.request.disabled
    assert v.notify.disabled

    embed = v.embed()
    assert embed.footer.text == "Already processing in Radarr"
    assert any(
        field.name == "Already processing" and "Press **Request**" in field.value
        for field in embed.fields
    )


def test_confirm_view_enabled_when_not_available():
    v = ConfirmView(
        None, "movie", _movie(None), None, has_active_request=False
    )
    assert not v.request.disabled
    assert v.notify.disabled


def _tv():
    return SearchResult("tv", 3, "Show", "2020", "x", None, None)


def test_season_view_disabled_when_all_available():
    details = TvDetails(3, "Show", [SeasonInfo(1, available=True), SeasonInfo(2, available=True)])
    v = SeasonSelectView(None, _tv(), details)
    assert v.request.disabled
    assert v.request.label == "All seasons on Plex"


def test_season_view_enabled_with_some_missing():
    details = TvDetails(3, "Show", [SeasonInfo(1, available=True), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details)
    assert not v.request.disabled  # default "all" includes the missing S2


def test_season_view_disabled_when_selecting_only_available():
    details = TvDetails(3, "Show", [SeasonInfo(1, available=True), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details)

    v.selected = [1]  # only the already-available season
    v.update_request_state()
    assert v.request.disabled

    v.selected = [2]  # a missing season
    v.update_request_state()
    assert not v.request.disabled


def test_season_view_disabled_when_all_requested():
    details = TvDetails(3, "Show", [SeasonInfo(1, requested=True), SeasonInfo(2, requested=True)])
    v = SeasonSelectView(None, _tv(), details)
    assert v.request.disabled
    assert v.request.label == "All seasons requested"
    assert not v.notify.disabled


def test_season_view_processing_without_request_is_not_notifyable():
    """Seerr reports a Sonarr-monitored season as PROCESSING even with no
    request. It must not look requestable or offer a dead "Notify me" button."""
    details = TvDetails(
        3,
        "Show",
        [SeasonInfo(1, available=True), SeasonInfo(4, processing=True)],
    )
    v = SeasonSelectView(None, _tv(), details)
    assert v.request.disabled
    assert v.request.label == "All seasons processing"
    assert v.notify.disabled
    embed = v.build_embed()
    note = next(field for field in embed.fields if field.name == "Already handled")
    assert "nothing left to request" in note.value

    details = TvDetails(
        3,
        "Show",
        [SeasonInfo(1, available=True), SeasonInfo(4, processing=True), SeasonInfo(5)],
    )
    v = SeasonSelectView(None, _tv(), details)

    v.selected = [4]
    v.update_request_state()
    assert v.request.disabled
    assert v.request.label == "Already processing"
    assert v.notify.disabled

    v.selected = [5]  # genuinely missing -> request it normally
    v.update_request_state()
    assert not v.request.disabled
    assert v.notify.disabled


def test_season_view_skips_already_requested_season():
    details = TvDetails(3, "Show", [SeasonInfo(1, requested=True), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details)

    v.selected = [1]  # already requested -> notify, nothing to request
    v.update_request_state()
    assert v.request.disabled
    assert not v.notify.disabled

    v.selected = [2]  # not yet requested
    v.update_request_state()
    assert not v.request.disabled
    assert v.notify.disabled


def _season_select(view):
    return next(c for c in view.children if isinstance(c, SeasonSelect))


def _defaults(select):
    return {opt.value: opt.default for opt in select.options}


def test_season_select_defaults_track_single_selection():
    details = TvDetails(3, "Show", [SeasonInfo(1, available=True), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details)
    select = _season_select(v)

    # Starts on "All seasons".
    assert _defaults(select) == {"all": True, "1": False, "2": False}

    # Picking a single season moves the default onto it, off "all".
    select._sync_defaults([2])
    assert _defaults(select) == {"all": False, "1": False, "2": True}

    # Selecting "all" again flips back and clears the season defaults.
    select._sync_defaults("all")
    assert _defaults(select) == {"all": True, "1": False, "2": False}


def test_season_select_without_all_seasons_option():
    """With the admin toggle off, "All seasons" is not offered, nothing is
    preselected, and only one season may be chosen per request."""
    details = TvDetails(3, "Show", [SeasonInfo(1), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details, allow_all=False)
    select = _season_select(v)

    assert "all" not in {opt.value for opt in select.options}
    assert select.max_values == 1
    assert v.selected == []
    assert v.request.disabled  # nothing selected yet
    assert _defaults(select) == {"1": False, "2": False}

    # Picking a season enables the request.
    v.selected = [2]
    v.update_request_state()
    assert not v.request.disabled


def test_season_view_allows_all_by_default():
    details = TvDetails(3, "Show", [SeasonInfo(1), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details)
    select = _season_select(v)
    assert v.allow_all and v.selected == "all"
    assert "all" in {opt.value for opt in select.options}
    assert select.max_values == len(select.options)


def test_season_picker_embed_shows_season_metadata():
    details = TvDetails(
        3,
        "Invincible",
        [
            SeasonInfo(1, "Season 1", available=True, episode_count=8, air_date="2021-03-26"),
            SeasonInfo(2, "Season 2", requested=True, episode_count=8, air_date="2023-11-03"),
        ],
        overview="A teenager becomes a hero.",
        poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        status="Returning Series",
        networks=["Prime Video"],
        genres=["Animation", "Drama"],
        number_of_seasons=2,
        number_of_episodes=16,
        vote_average=8.7,
        vote_count=1234,
        last_air_date="2025-03-13",
        creators=["Robert Kirkman"],
        top_cast=["Steven Yeun", "J.K. Simmons"],
    )
    v = SeasonSelectView(None, _tv(), details)
    embed = v.build_embed()

    assert embed.thumbnail.url.endswith("poster.jpg")
    assert embed.url == "https://www.themoviedb.org/tv/3"
    assert "A teenager becomes a hero." in embed.description
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Network"] == "Prime Video"
    assert fields["Show status"] == "Returning Series"
    assert fields["Rating"] == "⭐ 8.7/10 (1,234 votes)"
    assert fields["Last aired"] == "2025-03-13"
    assert fields["Created by"] == "Robert Kirkman"
    assert fields["Starring"] == "Steven Yeun, J.K. Simmons"
    assert "Tap a season" in fields["Season guide"]
    assert fields["Season"] == (
        "[Season 1](https://www.themoviedb.org/tv/3/season/1)\n"
        "[Season 2](https://www.themoviedb.org/tv/3/season/2)"
    )
    assert fields["Details"] == "8 eps · 2021-03-26\n8 eps · 2023-11-03"
    assert fields["Status"] == "✅ Available on Plex\n🕒 Already requested"
    assert "2 seasons · 16 episodes" == fields["Series"]


def test_season_picker_explains_that_request_is_already_in_flight():
    details = TvDetails(3, "Show", [SeasonInfo(1, requested=True), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details)
    v.selected = [1]
    v.update_request_state()

    assert v.request.disabled
    assert v.request.label == "Already requested"
    assert not v.notify.disabled
    embed = v.build_embed()
    note = next(field for field in embed.fields if field.name == "Already requested")
    assert "Notify me" in note.value


def test_season_picker_single_mode_explains_selection_requirement():
    details = TvDetails(3, "Show", [SeasonInfo(1), SeasonInfo(2)])
    v = SeasonSelectView(None, _tv(), details, allow_all=False)
    embed = v.build_embed()

    note = next(field for field in embed.fields if field.name == "Pick a season")
    assert "exactly one" in note.value
    assert embed.footer.text == "Pick exactly one season per request."


def test_success_embeds_show_metadata_and_links():
    result = SearchResult(
        "tv", 94605, "Invincible", "2021", "A teenager becomes a hero.",
        "https://image.tmdb.org/t/p/w500/poster.jpg", STATUS_PROCESSING,
    )
    summary = MediaSummary(
        media_type="tv",
        tmdb_id=94605,
        title="Invincible",
        release_date="2021-03-26",
        runtime=45,
        genres=["Animation", "Drama"],
        overview="Mark Grayson is a normal teenager...",
        poster_url="https://image.tmdb.org/t/p/w300/poster.jpg",
        status="Returning Series",
        networks=["Prime Video"],
        tvdb_id=12345,
        number_of_seasons=3,
        number_of_episodes=24,
        vote_average=8.7,
        vote_count=1234,
        tagline="You can't save the world alone.",
    )

    embeds = _success_embeds(
        result,
        [2],
        summary=summary,
        request_id=1293,
        seerr_url="http://seerr:5055",
        status_value="⏳ Pending",
        status_color=discord.Color.gold(),
    )

    assert len(embeds) == 1
    body = embeds[0]
    assert body.thumbnail.url.endswith("poster.jpg")
    assert body.image.url is None
    assert body.title == "Invincible (2021)"
    assert body.url == "https://www.themoviedb.org/tv/94605"
    assert "Mark Grayson" in body.description
    fields = {field.name: field.value for field in body.fields}
    assert fields["Type"] == "📺 TV show"
    assert fields["Network"] == "Prime Video"
    assert fields["Show status"] == "Returning Series"
    assert fields["Rating"] == "⭐ 8.7/10 (1,234 votes)"
    assert fields["Tagline"] == "*You can't save the world alone.*"
    assert fields["Seasons"] == (
        "[Season 2](https://www.themoviedb.org/tv/94605/season/2)"
    )
    assert fields["Status"] == "⏳ Pending"
    assert "thetvdb.com" in fields["Links"]
    assert "http://seerr:5055/tv/94605" in fields["Links"]
    assert "Seerr request #1293" in body.footer.text


def test_request_footer_uses_plain_formatted_timestamp():
    from datetime import datetime, timezone

    now = datetime(2026, 12, 2, 20, 1, tzinfo=timezone.utc)
    footer = _request_footer(1297, now=now)

    assert footer == "VaultRequestrr · Seerr request #1297 · 2026-12-02 20:01 UTC"
    assert "<t:" not in footer


def _tracked(**kw):
    base = dict(
        request_id=1, discord_id="42", media_type="movie", tmdb_id=1, title="M",
        seasons=None, request_status=None, media_status=None,
        notified_available=False, notified_declined=False,
        created_at="2026-06-18T00:00:00Z", updated_at=None,
        download_state=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_my_requests_embed_renders_statuses():
    rows = [
        _tracked(request_id=1, title="Avail", media_status=STATUS_AVAILABLE),
        _tracked(request_id=2, title="Waiting", media_status=STATUS_PROCESSING),
        _tracked(
            request_id=6,
            title="Working",
            media_status=STATUS_PROCESSING,
            download_state="downloading",
        ),
        _tracked(
            request_id=7,
            title="Finished",
            media_status=STATUS_PROCESSING,
            download_state="finished",
        ),
        _tracked(request_id=3, title="Nope", request_status=REQUEST_DECLINED),
        _tracked(request_id=4, title="Show", media_type="tv", seasons="all"),
        _tracked(
            request_id=5,
            title="PendingShow",
            media_type="tv",
            seasons="all",
            request_status=REQUEST_PENDING,
            media_status=STATUS_PROCESSING,
        ),
    ]
    desc = _my_requests_embed(rows).description
    assert "✅ Now available" in desc and "Avail" in desc
    assert "📥 Downloading" in desc
    assert "📦 Download complete — pending import to Plex" in desc
    assert "🚫 Not available" in desc
    assert "[Show](https://www.themoviedb.org/tv/1)" in desc
    assert "[All seasons](https://www.themoviedb.org/tv/1)" in desc
    assert "⏳ Pending" in desc  # the pending TV show
    assert "[Avail](https://www.themoviedb.org/movie/1)" in desc
    waiting_line = next(line for line in desc.splitlines() if "Waiting" in line)
    assert "⏳ Pending" in waiting_line  # monitored is not a download yet
    assert "Downloading" not in waiting_line
    pending_line = next(line for line in desc.splitlines() if "PendingShow" in line)
    assert "⏳ Pending" in pending_line
    assert "Downloading" not in pending_line


def test_brand_label_includes_version(monkeypatch):
    import vaultrequestrr

    monkeypatch.setattr(vaultrequestrr, "__version__", "2.0.1")
    assert vaultrequestrr.brand_label() == "VaultRequestrr v2.0.1"
    monkeypatch.setattr(vaultrequestrr, "__version__", "dev")
    assert vaultrequestrr.brand_label() == "VaultRequestrr dev"
    monkeypatch.setattr(vaultrequestrr, "__version__", "")
    assert vaultrequestrr.brand_label() == "VaultRequestrr"


def test_request_footer_includes_version(monkeypatch):
    import vaultrequestrr

    monkeypatch.setattr(vaultrequestrr, "__version__", "2.0.1")
    now = datetime(2026, 12, 2, 20, 1, tzinfo=timezone.utc)
    assert _request_footer(5, now=now).startswith("VaultRequestrr v2.0.1 · Seerr request #5")
