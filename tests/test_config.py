import pytest

from vaultrequestrr.config import Config, ConfigError, _int_list


def _set_required(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    monkeypatch.setenv("SEERR_URL", "http://seerr:5055")
    monkeypatch.setenv("SEERR_API_KEY", "k")


def test_int_list_parses_and_trims():
    assert _int_list("111, 222 ,333") == (111, 222, 333)


def test_int_list_handles_blank_and_none():
    assert _int_list("") == ()
    assert _int_list(None) == ()
    assert _int_list(" , ,") == ()


def test_int_list_rejects_garbage():
    with pytest.raises(ConfigError):
        _int_list("111,notanid")


def test_anime_routing_unset_defaults_to_none(monkeypatch):
    _set_required(monkeypatch)
    for var in (
        "ANIME_SONARR_SERVER_ID", "ANIME_SONARR_PROFILE_ID", "ANIME_SONARR_ROOT_FOLDER",
        "ANIME_RADARR_SERVER_ID", "ANIME_RADARR_PROFILE_ID", "ANIME_RADARR_ROOT_FOLDER",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = Config.from_env()

    assert cfg.anime_sonarr_server_id is None
    assert cfg.anime_radarr_server_id is None
    assert cfg.anime_sonarr_root_folder is None


def test_anime_routing_parses_env(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.setenv("ANIME_SONARR_SERVER_ID", "2")
    monkeypatch.setenv("ANIME_SONARR_PROFILE_ID", "7")
    monkeypatch.setenv("ANIME_SONARR_ROOT_FOLDER", "/tv/anime")
    monkeypatch.setenv("ANIME_RADARR_SERVER_ID", "3")

    cfg = Config.from_env()

    assert cfg.anime_sonarr_server_id == 2
    assert cfg.anime_sonarr_profile_id == 7
    assert cfg.anime_sonarr_root_folder == "/tv/anime"
    assert cfg.anime_radarr_server_id == 3


def test_seerr_public_url_is_optional_and_normalized(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.delenv("SEERR_PUBLIC_URL", raising=False)

    assert Config.from_env().seerr_public_url is None

    monkeypatch.setenv("SEERR_PUBLIC_URL", " https://requests.example.com/ ")
    assert Config.from_env().seerr_public_url == "https://requests.example.com"


def test_database_url_and_web_auth_env(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/vaultrequestrr")
    monkeypatch.setenv("WEB_AUTH_DISABLED", "true")

    cfg = Config.from_env()

    assert cfg.database_url == "postgresql://u:p@db:5432/vaultrequestrr"
    assert cfg.web_auth_disabled is True


def test_invalid_database_url_rejected(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "mysql://nope")

    with pytest.raises(ConfigError):
        Config.from_env()


def test_web_only_settings_have_env_fallbacks(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.setenv("PUBLIC_REQUESTS", "true")
    monkeypatch.setenv("PUBLIC_REQUEST_FLOW", "false")
    monkeypatch.setenv("REQUESTS_CHANNEL_ID", "123")
    monkeypatch.setenv("ISSUE_NOTIFY_DISCORD_IDS", "9,10")
    monkeypatch.setenv("ISSUES_CHANNEL_ID", "456")
    monkeypatch.setenv("ALLOW_ALL_SEASONS", "false")
    monkeypatch.setenv("SHOW_QUOTA_IN_NOTIFICATIONS", "true")
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Europe/London")
    monkeypatch.setenv("ENABLE_ANIME_COMMAND", "false")
    monkeypatch.setenv("INVITE_ADMINS_ONLY", "false")
    monkeypatch.setenv("BOT_STATUS_TEXT", "Request movies")
    monkeypatch.setenv("BOT_STATUS_TYPE", "playing")
    monkeypatch.setenv("PLEX_TOKEN", "plex-token")
    monkeypatch.setenv("PLEX_MACHINE_ID", "machine")
    monkeypatch.setenv("PLEX_INVITES_ENABLED", "true")
    monkeypatch.setenv("PLEX_INVITE_LIMIT", "5")
    monkeypatch.setenv("PLEX_SHARED_LIBRARIES", "1,2")
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878")
    monkeypatch.setenv("RADARR_API_KEY", "rk")
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "sk")

    cfg = Config.from_env()

    assert cfg.public_requests is True
    assert cfg.public_request_flow is False
    assert cfg.requests_channel_id == 123
    assert cfg.issue_notify_discord_ids == (9, 10)
    assert cfg.issues_channel_id == 456
    assert cfg.allow_all_seasons is False
    assert cfg.show_quota_in_notifications is True
    assert cfg.display_timezone == "Europe/London"
    assert cfg.enable_anime_command is False
    assert cfg.invite_admins_only is False
    assert cfg.bot_status_text == "Request movies"
    assert cfg.bot_status_type == "playing"
    assert cfg.plex_token == "plex-token"
    assert cfg.plex_machine_id == "machine"
    assert cfg.plex_invites_enabled is True
    assert cfg.plex_invite_limit == 5
    assert cfg.plex_shared_libraries == "1,2"
    assert cfg.radarr_url == "http://radarr:7878"
    assert cfg.sonarr_api_key == "sk"


def test_qbittorrent_settings_are_optional(monkeypatch):
    _set_required(monkeypatch)
    for var in (
        "QBITTORRENT_URL",
        "QBITTORRENT_USERNAME",
        "QBITTORRENT_PASSWORD",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = Config.from_env()
    assert cfg.qbittorrent_url is None
    assert cfg.qbittorrent_username is None
    assert cfg.qbittorrent_password is None

    monkeypatch.setenv("QBITTORRENT_URL", "http://qbt:8080/")
    monkeypatch.setenv("QBITTORRENT_USERNAME", "admin")
    monkeypatch.setenv("QBITTORRENT_PASSWORD", "secret")

    cfg = Config.from_env()
    assert cfg.qbittorrent_url == "http://qbt:8080"  # trailing slash trimmed
    assert cfg.qbittorrent_username == "admin"
    assert cfg.qbittorrent_password == "secret"


def test_command_defaults(monkeypatch):
    _set_required(monkeypatch)

    cfg = Config.from_env()
    assert cfg.enable_anime_command is False  # fork default
    # Unset means the dashboard value wins; the effective default is True.
    assert cfg.invite_admins_only is None
    # Quota visibility is dashboard-first and hidden by default when unset.
    assert cfg.show_quota_in_notifications is None

    monkeypatch.setenv("ENABLE_ANIME_COMMAND", "true")
    monkeypatch.setenv("INVITE_ADMINS_ONLY", "true")
    cfg = Config.from_env()
    assert cfg.enable_anime_command is True
    assert cfg.invite_admins_only is True


def test_unknown_timezone_rejected(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Mars/Olympus_Mons")

    with pytest.raises(ConfigError):
        Config.from_env()
