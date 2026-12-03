from types import SimpleNamespace

from vaultrequestrr.cogs.requests import (
    _season_emoji_text,
    _seerr_url,
    _status_emoji_text,
)
from vaultrequestrr.seerr import (
    STATUS_AVAILABLE,
    STATUS_PENDING,
    STATUS_PROCESSING,
    QuotaStatus,
    SeasonInfo,
    format_quota_line as _quota_line,
)


def test_status_emoji_text():
    assert _status_emoji_text(STATUS_AVAILABLE) == ("✅", "Available on Plex")
    assert _status_emoji_text(STATUS_PROCESSING)[1] == "Processing"
    assert _status_emoji_text(STATUS_PENDING)[1] == "Already requested"
    assert _status_emoji_text(None) == (None, None)


def test_season_emoji_text():
    assert _season_emoji_text(SeasonInfo(1, available=True))[1] == "Available on Plex"
    assert _season_emoji_text(SeasonInfo(2, requested=True))[1] == "Already requested"
    assert _season_emoji_text(SeasonInfo(3)) == (None, None)


def test_seerr_links_prefer_public_url():
    bot = SimpleNamespace(
        seerr_public_url="https://requests.example.com/",
        seerr_url="http://seerr:5055",
    )
    assert _seerr_url(bot) == "https://requests.example.com"

    bot.seerr_public_url = None
    assert _seerr_url(bot) == "http://seerr:5055"


def test_quota_line_unlimited():
    q = QuotaStatus(limit=0, used=4, remaining=None, restricted=False, days=7)
    assert _quota_line(q) == "Unlimited"


def test_quota_line_limited_shows_total():
    q = QuotaStatus(limit=5, used=2, remaining=3, restricted=False, days=30)
    line = _quota_line(q)
    assert "**3**" in line and "**5**" in line  # remaining of total
    assert "2 used in the last 30 days" in line
    assert "opens" not in line  # no reset when reset_at is None


def test_quota_line_includes_reset_timestamp():
    from datetime import datetime, timezone

    reset = datetime(2026, 1, 1, tzinfo=timezone.utc)
    q = QuotaStatus(limit=5, used=5, remaining=0, restricted=True, days=7, reset_at=reset)
    line = _quota_line(q)
    assert f"<t:{int(reset.timestamp())}:R>" in line
