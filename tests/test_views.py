from types import SimpleNamespace

import discord

from vaultrequestrr.cogs.requests import (
    RESULTS_PER_PAGE,
    ConfirmView,
    ResultSelect,
    ResultSelectView,
    SeasonSelect,
    SeasonSelectView,
    _my_requests_embed,
    _PageButton,
    _result_preview_embeds,
    _success_embeds,
)
from vaultrequestrr.seerr import (
    REQUEST_DECLINED,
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
    v = ConfirmView(None, "movie", _movie(STATUS_PROCESSING), None)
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


def test_confirm_view_enabled_when_not_available():
    v = ConfirmView(None, "movie", _movie(None), None)
    assert not v.request.disabled
    assert v.notify.disabled


def _tv():
    return SearchResult("tv", 3, "Show", "2020", "x", None, None)


def test_season_view_disabled_when_all_available():
    details = TvDetails(3, "Show", [SeasonInfo(1, available=True), SeasonInfo(2, available=True)])
    v = SeasonSelectView(None, _tv(), details)
    assert v.request.disabled
    assert v.request.label == "All seasons available"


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
            SeasonInfo(1, "Season 1", episode_count=8, air_date="2021-03-26"),
            SeasonInfo(2, "Season 2", requested=True, episode_count=8, air_date="2023-11-03"),
        ],
        overview="A teenager becomes a hero.",
        poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        status="Returning Series",
        networks=["Prime Video"],
        genres=["Animation", "Drama"],
        number_of_seasons=2,
        number_of_episodes=16,
    )
    v = SeasonSelectView(None, _tv(), details)
    embed = v.build_embed()

    assert embed.thumbnail.url.endswith("poster.jpg")
    assert "A teenager becomes a hero." in embed.description
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Network"] == "Prime Video"
    assert fields["Show status"] == "Returning Series"
    assert "8 episodes" in fields["Season guide"]
    assert "2021-03-26" in fields["Season guide"]
    assert "Requested" in fields["Season guide"]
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

    assert embeds[0].image.url.endswith("poster.jpg")
    body = embeds[-1]
    assert body.title == "Invincible (2021)"
    assert "Mark Grayson" in body.description
    fields = {field.name: field.value for field in body.fields}
    assert fields["Type"] == "📺 TV show"
    assert fields["Network"] == "Prime Video"
    assert fields["Show status"] == "Returning Series"
    assert fields["Seasons"] == "Season 2"
    assert fields["Status"] == "⏳ Pending"
    assert "thetvdb.com" in fields["Links"]
    assert "http://seerr:5055/tv/94605" in fields["Links"]
    assert "Seerr request #1293" in body.footer.text


def _tracked(**kw):
    base = dict(
        request_id=1, discord_id="42", media_type="movie", tmdb_id=1, title="M",
        seasons=None, request_status=None, media_status=None,
        notified_available=False, notified_declined=False,
        created_at="2026-06-18T00:00:00Z", updated_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_my_requests_embed_renders_statuses():
    rows = [
        _tracked(request_id=1, title="Avail", media_status=STATUS_AVAILABLE),
        _tracked(request_id=2, title="Working", media_status=STATUS_PROCESSING),
        _tracked(request_id=3, title="Nope", request_status=REQUEST_DECLINED),
        _tracked(request_id=4, title="Show", media_type="tv", seasons="all"),
    ]
    desc = _my_requests_embed(rows).description
    assert "✅ Now available" in desc and "Avail" in desc
    assert "📥 Downloading" in desc
    assert "🚫 Not available" in desc
    assert "Show (all seasons)" in desc
    assert "⏳ Pending" in desc  # the pending TV show
