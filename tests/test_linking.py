import httpx
import pytest

from vaultrequestrr.linking import AccountLinker, LinkStatus
from vaultrequestrr.seerr import SeerrClient
from vaultrequestrr.store import LinkStore

USERS_PAYLOAD = {
    "results": [
        {"id": 1, "displayName": "Alice", "username": "alice", "plexUsername": "alice_plex", "email": "alice@example.com"},
        {"id": 2, "displayName": "Bob", "username": "bob", "plexUsername": "bob_plex", "email": "bob@example.com"},
    ]
}


@pytest.fixture
async def store(tmp_path):
    s = LinkStore(str(tmp_path / "links.sqlite3"))
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


def seerr_with(handler) -> SeerrClient:
    return SeerrClient("http://seerr:5055", "key", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_link_success_saves_and_writes_back(store):
    writeback = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/user":
            return httpx.Response(200, json=USERS_PAYLOAD)
        if path.endswith("/settings/notifications"):
            if request.method == "GET":
                return httpx.Response(200, json={})
            writeback["body"] = request.content
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": "nope"})

    seerr = seerr_with(handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.link("discord-1", "alice_plex")
    finally:
        await seerr.aclose()

    assert result.status is LinkStatus.LINKED
    assert result.user.id == 1
    assert await linker.is_linked("discord-1")
    link = await store.get("discord-1")
    assert link.seerr_user_id == 1
    assert writeback, "expected a write-back POST to Seerr notification settings"


@pytest.mark.asyncio
async def test_link_not_found(store):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=USERS_PAYLOAD)

    seerr = seerr_with(handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.link("discord-2", "does-not-exist")
    finally:
        await seerr.aclose()

    assert result.status is LinkStatus.NOT_FOUND
    assert not await linker.is_linked("discord-2")


def import_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/v1/user":
        return httpx.Response(200, json=USERS_PAYLOAD)
    if path == "/api/v1/user/1/settings/notifications":
        if request.method == "GET":
            return httpx.Response(200, json={"discordIds": ["111", "222"]})
        return httpx.Response(200, json={})
    if path == "/api/v1/user/2/settings/notifications":
        if request.method == "GET":
            return httpx.Response(200, json={"discordId": "333"})
        return httpx.Response(200, json={})
    return httpx.Response(404, json={"message": "nope"})


@pytest.mark.asyncio
async def test_scan_seerr_discord_ids(store):
    seerr = seerr_with(import_handler)
    linker = AccountLinker(seerr, store)
    try:
        candidates = await linker.scan_seerr_discord_ids()
    finally:
        await seerr.aclose()

    by_id = {c.user.id: c for c in candidates}
    assert by_id[1].discord_ids == ("111", "222")
    assert by_id[2].discord_ids == ("333",)
    assert by_id[1].existing_link is None


@pytest.mark.asyncio
async def test_import_candidates_links_all_discord_ids(store):
    seerr = seerr_with(import_handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.import_candidates({1, 2})
    finally:
        await seerr.aclose()

    assert {discord for discord, _ in result.linked} == {"111", "222", "333"}
    assert (await store.get("111")).seerr_user_id == 1
    assert (await store.get("222")).seerr_user_id == 1
    assert (await store.get("333")).seerr_user_id == 2

    # Re-running is idempotent and skips all existing links.
    seerr = seerr_with(import_handler)
    linker = AccountLinker(seerr, store)
    try:
        again = await linker.import_candidates({1, 2})
    finally:
        await seerr.aclose()
    assert again.linked == []
    assert len(again.skipped) == 3


@pytest.mark.asyncio
async def test_import_candidates_does_not_overwrite_conflicts(store):
    await store.save("111", 99, "other", "other@example.com")
    seerr = seerr_with(import_handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.import_candidates({1})
    finally:
        await seerr.aclose()

    # 111 conflicts with Seerr user 99, but 222 is still imported for user 1.
    assert {discord for discord, _ in result.linked} == {"222"}
    assert result.skipped and "already linked to Seerr user 99" in result.skipped[0]
    assert (await store.get("111")).seerr_user_id == 99
    assert (await store.get("222")).seerr_user_id == 1


@pytest.mark.asyncio
async def test_import_candidates_adds_new_ids_when_some_are_already_linked(store):
    await store.save("111", 1, "alice_plex", "alice@example.com")
    seerr = seerr_with(import_handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.import_candidates({1})
    finally:
        await seerr.aclose()

    assert {discord for discord, _ in result.linked} == {"222"}
    assert (await store.get("111")).seerr_user_id == 1
    assert (await store.get("222")).seerr_user_id == 1


@pytest.mark.asyncio
async def test_import_manual_by_identity_and_seerr_id(store):
    seerr = seerr_with(import_handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.import_manual(
            [
                "444,alice@example.com",
                "445,alice_plex",
                "555,2",
                "not-a-line",
            ]
        )
    finally:
        await seerr.aclose()

    assert {discord for discord, _ in result.linked} == {"444", "445", "555"}
    assert (await store.get("444")).seerr_user_id == 1
    assert (await store.get("445")).seerr_user_id == 1
    assert (await store.get("555")).seerr_user_id == 2
    assert result.errors  # malformed line reported


@pytest.mark.asyncio
async def test_link_survives_writeback_failure(store):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/user":
            return httpx.Response(200, json=USERS_PAYLOAD)
        # notification settings calls fail
        return httpx.Response(500, json={"message": "boom"})

    seerr = seerr_with(handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.link("discord-3", "alice@example.com")
    finally:
        await seerr.aclose()

    # Local link must still succeed even though write-back failed.
    assert result.status is LinkStatus.LINKED
    assert await linker.is_linked("discord-3")
