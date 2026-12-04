import os
import uuid
from urllib.parse import quote

import pytest

from vaultrequestrr.store import LinkStore, _SCHEMA, _postgres_schema


@pytest.fixture
async def store(tmp_path):
    s = LinkStore(str(tmp_path / "links.sqlite3"))
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_get_missing_returns_none(store):
    assert await store.get("123") is None


@pytest.mark.asyncio
async def test_save_and_get(store):
    saved = await store.save("123", 7, "plexuser", "p@example.com")
    assert saved.seerr_user_id == 7

    link = await store.get("123")
    assert link is not None
    assert link.discord_id == "123"
    assert link.seerr_user_id == 7
    assert link.plex_username == "plexuser"
    assert link.email == "p@example.com"
    assert link.linked_at


@pytest.mark.asyncio
async def test_get_by_seerr_user_reverse_lookup(store):
    await store.save("123", 7, "neo", "neo@example.com")
    link = await store.get_by_seerr_user(7)
    assert link is not None and link.discord_id == "123"
    assert await store.get_by_seerr_user(999) is None

    await store.save("456", 7, "neo2", "neo2@example.com")
    links = await store.list_by_seerr_user(7)
    assert [link.discord_id for link in links] == ["123", "456"]


@pytest.mark.asyncio
async def test_save_upserts(store):
    await store.save("123", 7, "old", "old@example.com")
    await store.save("123", 9, "new", "new@example.com")
    link = await store.get("123")
    assert link.seerr_user_id == 9
    assert link.plex_username == "new"


@pytest.mark.asyncio
async def test_remove(store):
    await store.save("123", 7, "u", "e")
    await store.remove("123")
    assert await store.get("123") is None


# -- app settings ----------------------------------------------------------


@pytest.mark.asyncio
async def test_app_setting_get_set_upsert(store):
    assert await store.get_setting("seerr_url") is None
    await store.set_setting("seerr_url", "http://a:5055")
    assert await store.get_setting("seerr_url") == "http://a:5055"
    await store.set_setting("seerr_url", "http://b:5055")
    assert await store.get_setting("seerr_url") == "http://b:5055"


# -- tracked requests ------------------------------------------------------


@pytest.mark.asyncio
async def test_tracked_request_recipients(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    assert await store.list_tracked_request_recipients(1) == ["42"]

    await store.add_tracked_request(
        2,
        "42",
        "movie",
        603,
        "The Matrix",
        None,
        source="seerr",
        discord_ids=["42", "43", "44"],
    )
    assert await store.list_tracked_request_recipients(2) == ["42", "43", "44"]

    await store.remove_tracked(2)
    assert await store.list_tracked_request_recipients(2) == []


@pytest.mark.asyncio
async def test_tracked_download_state_roundtrip(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    assert (await store.get_tracked(1)).download_state is None

    await store.mark_tracked(1, download_state="downloading")
    assert (await store.get_tracked(1)).download_state == "downloading"

    await store.mark_tracked(1, download_state="finished")
    assert (await store.get_tracked(1)).download_state == "finished"


@pytest.mark.asyncio
async def test_request_subscribers_and_myrequests(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    assert await store.add_request_subscriber(1, "43") is True
    assert await store.add_request_subscriber(1, "43") is False
    assert await store.list_request_subscribers(1) == ["43"]

    # A subscriber sees the request in /myrequests even though they aren't the owner.
    assert [row.request_id for row in await store.list_tracked_for("43")] == [1]

    await store.remove_tracked(1)
    assert await store.list_request_subscribers(1) == []


@pytest.mark.asyncio
async def test_get_tracked_and_list_for_user(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    await store.add_tracked_request(2, "42", "tv", 1396, "Breaking Bad", "all")
    await store.add_tracked_request(3, "99", "movie", 27205, "Inception", None)

    one = await store.get_tracked(2)
    assert one is not None and one.title == "Breaking Bad" and one.seasons == "all"
    assert await store.get_tracked(404) is None

    mine = await store.list_tracked_for("42")
    assert {t.request_id for t in mine} == {1, 2}  # filtered by discord_id
    assert mine[0].request_id == 2  # newest first (created_at DESC, id 2 after id 1)


# -- tracked issues --------------------------------------------------------


@pytest.mark.asyncio
async def test_tracked_issue_roundtrip_and_pending(store):
    await store.add_tracked_issue(
        issue_id=5,
        discord_id="123",
        media_type="movie",
        tmdb_id=603,
        title="The Matrix",
        issue_type=1,
        message="no subs",
        status=1,
    )

    pending = await store.pending_issues()
    assert [i.issue_id for i in pending] == [5]
    recent = await store.recent_issues()
    assert recent[0].title == "The Matrix" and recent[0].message == "no subs"

    one = await store.get_tracked_issue(5)
    assert one is not None and one.discord_id == "123" and not one.notified_resolved


@pytest.mark.asyncio
async def test_tracked_issue_stores_season_and_episode(store):
    await store.add_tracked_issue(
        issue_id=8, discord_id="1", media_type="tv", tmdb_id=95396, title="Severance",
        issue_type=1, message="bad ep", status=1, problem_season=1, problem_episode=2,
    )
    one = await store.get_tracked_issue(8)
    assert one.problem_season == 1 and one.problem_episode == 2


@pytest.mark.asyncio
async def test_mark_issue_resolved_drops_from_pending(store):
    await store.add_tracked_issue(5, "123", "movie", 603, "X", 1, "m", 1)
    await store.mark_issue(5, status=2, notified_resolved=True)

    assert await store.pending_issues() == []
    one = await store.get_tracked_issue(5)
    assert one.status == 2 and one.notified_resolved


@pytest.mark.asyncio
async def test_migration_adds_episode_columns_to_old_db(tmp_path):
    import aiosqlite

    path = str(tmp_path / "old.sqlite3")
    # Simulate a DB created before problem_season/episode existed.
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_issues (
                issue_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL, media_type TEXT,
                tmdb_id INTEGER, title TEXT, issue_type INTEGER, message TEXT, status INTEGER,
                notified_resolved INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT
            )
            """
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()  # should ALTER in the new columns without error
    try:
        await s.add_tracked_issue(
            1, "1", "tv", 1, "X", 1, "m", 1, problem_season=2, problem_episode=3
        )
        one = await s.get_tracked_issue(1)
        assert one.problem_season == 2 and one.problem_episode == 3
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_persists_across_reconnect(tmp_path):
    path = str(tmp_path / "links.sqlite3")
    s1 = LinkStore(path)
    await s1.connect()
    await s1.save("123", 42, "u", "e")
    await s1.close()

    s2 = LinkStore(path)
    await s2.connect()
    link = await s2.get("123")
    await s2.close()
    assert link is not None and link.seerr_user_id == 42


@pytest.mark.asyncio
async def test_arr_instance_crud(store):
    inst = await store.add_arr_instance(
        kind="radarr", label="Radarr", base_url="http://r:7878", api_key="k",
    )
    assert inst.id and inst.is_default is False
    fetched = await store.get_arr_instance(inst.id)
    assert fetched is not None and fetched.base_url == "http://r:7878"

    await store.update_arr_instance(
        inst.id, label="Radarr HD", base_url="http://r:7878", api_key="k2", is_4k=True,
    )
    updated = await store.get_arr_instance(inst.id)
    assert updated.label == "Radarr HD" and updated.api_key == "k2" and updated.is_4k

    await store.delete_arr_instance(inst.id)
    assert await store.get_arr_instance(inst.id) is None


@pytest.mark.asyncio
async def test_arr_default_is_unique_per_kind(store):
    a = await store.add_arr_instance(
        kind="radarr", label="HD", base_url="http://a", api_key="k", is_default=True,
    )
    b = await store.add_arr_instance(
        kind="radarr", label="4K", base_url="http://b", api_key="k", is_4k=True, is_default=True,
    )
    # Sonarr default is independent of Radarr's.
    s = await store.add_arr_instance(
        kind="sonarr", label="Sonarr", base_url="http://s", api_key="k", is_default=True,
    )
    radarrs = {i.label: i.is_default for i in await store.list_arr_instances("radarr")}
    assert radarrs == {"HD": False, "4K": True}  # newest default wins
    assert (await store.get_arr_instance(s.id)).is_default is True
    assert len(await store.list_arr_instances()) == 3
    assert len(await store.list_arr_instances("sonarr")) == 1


# -- re-grab lifecycle + issue card copies ----------------------------------


@pytest.mark.asyncio
async def test_regrab_lifecycle_fields(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "M", 1, "m", 1)
    await store.mark_issue(
        5, regrab_state="grabbed", regrab_release="Some.Release",
        regrab_by="99", regrab_at="2026-07-29T00:00:00+00:00",
    )
    one = await store.get_tracked_issue(5)
    assert one.regrab_state == "grabbed"
    assert one.regrab_release == "Some.Release"
    assert one.regrab_by == "99" and one.regrab_at

    waiting = await store.issues_awaiting_import()
    assert [i.issue_id for i in waiting] == [5]

    await store.mark_issue(5, regrab_state="imported")
    assert await store.issues_awaiting_import() == []


@pytest.mark.asyncio
async def test_awaiting_import_excludes_finalised_issues(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "M", 1, "m", 1)
    await store.mark_issue(5, regrab_state="grabbed", notified_resolved=True)
    assert await store.issues_awaiting_import() == []


@pytest.mark.asyncio
async def test_issue_messages_roundtrip(store):
    await store.add_issue_message(5, 100, 1)
    await store.add_issue_message(5, 200, 2)
    await store.add_issue_message(5, 200, 2)  # duplicate is a no-op
    await store.add_issue_message(6, 300, 3)

    records = await store.list_issue_messages(5)
    assert {(r.channel_id, r.message_id) for r in records} == {(100, 1), (200, 2)}

    await store.delete_issue_messages(5)
    assert await store.list_issue_messages(5) == []
    assert len(await store.list_issue_messages(6)) == 1


def test_discord_snowflake_columns_are_bigint():
    """Discord IDs exceed 32-bit INTEGER; PostgreSQL must store them as BIGINT."""
    schema = _postgres_schema(_SCHEMA)
    assert schema.count("channel_id  BIGINT NOT NULL") == 2
    assert schema.count("message_id  BIGINT NOT NULL") == 2


@pytest.mark.asyncio
async def test_regrab_columns_added_on_migration(tmp_path):
    """A DB created before the re-grab columns shipped gets them on connect."""
    import aiosqlite

    path = str(tmp_path / "old.sqlite3")
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_issues (
                issue_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL,
                media_type TEXT, tmdb_id INTEGER, title TEXT, issue_type INTEGER,
                message TEXT, status INTEGER, notified_resolved INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT
            )
            """
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()
    try:
        await s.add_tracked_issue(1, "42", "movie", 603, "M", 1, "m", 1)
        await s.mark_issue(1, regrab_state="grabbed")
        assert (await s.get_tracked_issue(1)).regrab_state == "grabbed"
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_remove_resolved_issues_bulk(store):
    await store.add_tracked_issue(1, "42", "movie", 1, "A", 1, "m", 2)  # resolved
    await store.add_tracked_issue(2, "42", "movie", 2, "B", 1, "m", 1)  # open
    await store.add_tracked_issue(3, "42", "movie", 3, "C", 1, "m", 2)  # resolved
    await store.add_issue_message(1, 100, 10)
    await store.add_issue_message(2, 100, 20)

    removed = await store.remove_resolved_issues()

    assert removed == 2
    assert await store.get_tracked_issue(1) is None
    assert await store.get_tracked_issue(3) is None
    assert (await store.get_tracked_issue(2)).title == "B"
    assert await store.list_issue_messages(1) == []      # cards cleaned up too
    assert len(await store.list_issue_messages(2)) == 1  # open issue's kept


@pytest.mark.asyncio
async def test_remove_issue_cleans_card_records(store):
    await store.add_tracked_issue(1, "42", "movie", 1, "A", 1, "m", 2)
    await store.add_issue_message(1, 100, 10)
    await store.remove_issue(1)
    assert await store.get_tracked_issue(1) is None
    assert await store.list_issue_messages(1) == []


@pytest.mark.asyncio
async def test_tracked_request_source_and_prenotified(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    await store.add_tracked_request(
        2, "42", "tv", 1399, "GoT", "1,2",
        source="seerr", notified_available=True,
    )
    await store.add_tracked_request(
        3, "42", "movie", 604, "Reloaded", None,
        source="seerr", notified_declined=True,
    )

    assert (await store.get_tracked(1)).source == "bot"
    web_row = await store.get_tracked(2)
    assert web_row.source == "seerr" and web_row.notified_available

    # Pre-notified adoptions never enter the pending poll set.
    pending = await store.pending_tracked()
    assert [t.request_id for t in pending] == [1]


@pytest.mark.asyncio
async def test_migration_adds_source_column_to_old_db(tmp_path):
    import aiosqlite

    path = str(tmp_path / "old.sqlite3")
    # Simulate a DB created before the source column existed.
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_requests (
                request_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL,
                media_type TEXT NOT NULL, tmdb_id INTEGER, title TEXT, seasons TEXT,
                request_status INTEGER, media_status INTEGER,
                notified_available INTEGER NOT NULL DEFAULT 0,
                notified_declined INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT
            )
            """
        )
        await db.execute(
            "INSERT INTO tracked_requests (request_id, discord_id, media_type, created_at) "
            "VALUES (9, '42', 'movie', 't')"
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()  # should ALTER in the source column without error
    try:
        assert (await s.get_tracked(9)).source == "bot"  # legacy rows read as bot
        await s.add_tracked_request(10, "42", "movie", 603, "X", None, source="seerr")
        assert (await s.get_tracked(10)).source == "seerr"
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_download_state_column_added_on_migration(tmp_path):
    """A DB created before download_state shipped gets it on connect."""
    import aiosqlite

    path = str(tmp_path / "old-downloads.sqlite3")
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_requests (
                request_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL,
                media_type TEXT NOT NULL, tmdb_id INTEGER, title TEXT,
                seasons TEXT, request_status INTEGER, media_status INTEGER,
                notified_available INTEGER NOT NULL DEFAULT 0,
                notified_declined INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT,
                source TEXT NOT NULL DEFAULT 'bot'
            )
            """
        )
        await db.execute(
            "INSERT INTO tracked_requests (request_id, discord_id, media_type, created_at) "
            "VALUES (9, '42', 'movie', 't')"
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()
    try:
        assert (await s.get_tracked(9)).download_state is None
        await s.mark_tracked(9, download_state="finished")
        assert (await s.get_tracked(9)).download_state == "finished"
    finally:
        await s.close()


@pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to run the PostgreSQL integration test",
)
@pytest.mark.asyncio
async def test_postgres_backend_roundtrip():
    psycopg = pytest.importorskip("psycopg")

    base = os.environ["TEST_POSTGRES_URL"]
    schema = f"vr_test_{uuid.uuid4().hex}"
    admin = await psycopg.AsyncConnection.connect(base, autocommit=True)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in base else "?"
    dsn = f"{base}{sep}options={quote(f'-csearch_path={schema}', safe='')}"

    store = LinkStore("ignored.sqlite3", database_url=dsn)
    try:
        await store.connect()
        assert store.is_postgres

        await store.save("123", 7, "plexuser", "p@example.com")
        link = await store.get("123")
        assert link is not None and link.seerr_user_id == 7
        assert (await store.get_by_seerr_user(7)).discord_id == "123"

        await store.set_setting("seerr_url", "http://seerr:5055")
        assert await store.get_setting("seerr_url") == "http://seerr:5055"

        await store.add_tracked_request(1, "123", "movie", 603, "Matrix", None)
        tracked = await store.get_tracked(1)
        assert tracked is not None and tracked.title == "Matrix"
        await store.mark_tracked(1, notified_available=True)
        assert await store.pending_tracked() == []

        await store.add_tracked_issue(5, "123", "movie", 603, "Matrix", 1, "bad", 1, 2, 3)
        issue = await store.get_tracked_issue(5)
        assert issue is not None and issue.problem_season == 2

        # Discord snowflakes must survive the PostgreSQL round-trip; 32-bit
        # INTEGER columns raised "integer out of range" and silently disabled
        # request/issue card tracking.
        channel_id = 713741568749731890
        message_id = 1578207228207562874
        await store.add_request_message(1, channel_id, message_id)
        request_cards = await store.list_request_messages(1)
        assert (request_cards[0].channel_id, request_cards[0].message_id) == (
            channel_id,
            message_id,
        )
        await store.add_issue_message(5, channel_id, message_id)
        issue_cards = await store.list_issue_messages(5)
        assert (issue_cards[0].channel_id, issue_cards[0].message_id) == (
            channel_id,
            message_id,
        )

        await store.upsert_arr_instance(
            "env-radarr",
            kind="radarr",
            label="Radarr",
            base_url="http://radarr:7878",
            api_key="key",
            is_default=True,
        )
        instance = await store.get_arr_instance("env-radarr")
        assert instance is not None and instance.is_default

        await store.add_invite("123", "friend@example.com", "sent")
        assert await store.count_invites("123") == 1
    finally:
        await store.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
