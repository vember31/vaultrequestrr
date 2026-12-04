"""Persistent Discord<->Seerr storage, backed by SQLite or PostgreSQL."""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_links (
    discord_id     TEXT PRIMARY KEY,
    seerr_user_id  INTEGER NOT NULL,
    plex_username  TEXT,
    email          TEXT,
    linked_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracked_requests (
    request_id          INTEGER PRIMARY KEY,
    discord_id          TEXT NOT NULL,
    media_type          TEXT NOT NULL,
    tmdb_id             INTEGER,
    title               TEXT,
    seasons             TEXT,
    request_status      INTEGER,
    media_status        INTEGER,
    download_state      TEXT,
    notified_available  INTEGER NOT NULL DEFAULT 0,
    notified_declined   INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT,
    source              TEXT NOT NULL DEFAULT 'bot'
);

CREATE TABLE IF NOT EXISTS tracked_request_recipients (
    request_id  INTEGER NOT NULL,
    discord_id  TEXT NOT NULL,
    PRIMARY KEY (request_id, discord_id)
);

CREATE TABLE IF NOT EXISTS request_subscribers (
    request_id  INTEGER NOT NULL,
    discord_id  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (request_id, discord_id)
);

CREATE TABLE IF NOT EXISTS app_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE TABLE IF NOT EXISTS tracked_issues (
    issue_id            INTEGER PRIMARY KEY,
    discord_id          TEXT NOT NULL,
    media_type          TEXT,
    tmdb_id             INTEGER,
    title               TEXT,
    issue_type          INTEGER,
    message             TEXT,
    status              INTEGER,
    problem_season      INTEGER,
    problem_episode     INTEGER,
    notified_resolved   INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS invites (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    inviter_discord_id  TEXT NOT NULL,
    invited_email       TEXT NOT NULL,
    status              TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_messages (
    issue_id    INTEGER NOT NULL,
    channel_id  BIGINT NOT NULL,
    message_id  BIGINT NOT NULL,
    PRIMARY KEY (issue_id, message_id)
);

CREATE TABLE IF NOT EXISTS request_messages (
    request_id  INTEGER NOT NULL,
    channel_id  BIGINT NOT NULL,
    message_id  BIGINT NOT NULL,
    PRIMARY KEY (request_id, message_id)
);

CREATE TABLE IF NOT EXISTS arr_instances (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,            -- 'radarr' | 'sonarr'
    label       TEXT NOT NULL,
    base_url    TEXT NOT NULL,
    api_key     TEXT NOT NULL,
    is_4k       INTEGER NOT NULL DEFAULT 0,
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
"""

# Columns added after the table first shipped; applied idempotently on connect.
_MIGRATIONS = {
    "tracked_issues": {
        "problem_season": "INTEGER",
        "problem_episode": "INTEGER",
        # Re-grab lifecycle: 'grabbed' (waiting for import), 'imported', 'failed'.
        "regrab_state": "TEXT",
        "regrab_release": "TEXT",
        "regrab_by": "TEXT",
        "regrab_at": "TEXT",
    },
    "account_links": {
        # Per-user Plex invite cap; NULL means "use the global default".
        "invite_limit": "INTEGER",
    },
    "tracked_requests": {
        # Where the request came from: 'bot' (submitted via Discord) or
        # 'seerr' (made in the Seerr web UI and adopted by the notifier).
        "source": "TEXT NOT NULL DEFAULT 'bot'",
        # 'downloading' while a queue item is active, 'finished' after the
        # queue item disappears but before Seerr/Plex reports availability.
        "download_state": "TEXT",
    },
}

# Discord channel/message IDs are snowflakes: they exceed PostgreSQL's 32-bit
# INTEGER range. SQLite's INTEGER is already 64-bit, but existing PostgreSQL
# installs need these columns widened or every card-tracking insert fails with
# "integer out of range".
_POSTGRES_BIGINT_COLUMNS = {
    "issue_messages": ("channel_id", "message_id"),
    "request_messages": ("channel_id", "message_id"),
}


@dataclass(frozen=True)
class AccountLink:
    discord_id: str
    seerr_user_id: int
    plex_username: str | None
    email: str | None
    linked_at: str
    invite_limit: int | None = None


@dataclass(frozen=True)
class TrackedRequest:
    request_id: int
    discord_id: str
    media_type: str
    tmdb_id: int | None
    title: str | None
    seasons: str | None
    request_status: int | None
    media_status: int | None
    notified_available: bool
    notified_declined: bool
    created_at: str
    updated_at: str | None
    source: str = "bot"  # 'bot' or 'seerr' (adopted web-UI request)
    download_state: str | None = None  # 'downloading' | 'finished' | None


@dataclass(frozen=True)
class TrackedIssue:
    issue_id: int
    discord_id: str
    media_type: str | None
    tmdb_id: int | None
    title: str | None
    issue_type: int | None
    message: str | None
    status: int | None
    problem_season: int | None
    problem_episode: int | None
    notified_resolved: bool
    created_at: str
    updated_at: str | None
    regrab_state: str | None = None
    regrab_release: str | None = None
    regrab_by: str | None = None
    regrab_at: str | None = None


@dataclass(frozen=True)
class IssueMessage:
    """One broadcast copy of an issue card (admin DM or channel post)."""
    issue_id: int
    channel_id: int
    message_id: int


@dataclass(frozen=True)
class RequestMessage:
    """One request confirmation/announcement card, kept in sync on status changes."""
    request_id: int
    channel_id: int
    message_id: int


@dataclass(frozen=True)
class InviteRecord:
    id: int
    inviter_discord_id: str
    invited_email: str
    status: str
    created_at: str


@dataclass(frozen=True)
class ArrInstance:
    """A VaultRequestrr-owned Radarr/Sonarr connection (creds we manage)."""
    id: str
    kind: str  # "radarr" or "sonarr"
    label: str
    base_url: str
    api_key: str
    is_4k: bool
    is_default: bool
    created_at: str

class _SQLiteBackend:
    """Thin async adapter around aiosqlite using the same query placeholders."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._db: aiosqlite.Connection | None = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("SQLite backend is not connected")
        return self._db

    async def connect(self) -> None:
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row

    async def executescript(self, script: str) -> None:
        await self.db.executescript(script)
        await self.db.commit()

    async def execute(self, sql: str, params: Sequence[object] = ()) -> int:
        cursor = await self.db.execute(sql, params)
        try:
            return cursor.rowcount or 0
        finally:
            await cursor.close()

    async def fetchone(
        self, sql: str, params: Sequence[object] = ()
    ) -> Any | None:
        cursor = await self.db.execute(sql, params)
        try:
            return await cursor.fetchone()
        finally:
            await cursor.close()

    async def fetchall(
        self, sql: str, params: Sequence[object] = ()
    ) -> list[Any]:
        cursor = await self.db.execute(sql, params)
        try:
            return list(await cursor.fetchall())
        finally:
            await cursor.close()

    async def table_columns(self, table: str) -> set[str]:
        cursor = await self.db.execute(f"PRAGMA table_info({table})")
        try:
            rows = await cursor.fetchall()
        finally:
            await cursor.close()
        return {row["name"] for row in rows}

    async def commit(self) -> None:
        await self.db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None


class _PostgresBackend:
    """Async psycopg adapter. Queries are written with ``?`` placeholders.

    A single connection is used and serialized with a lock: this bot issues
    short, infrequent queries, so a pool would add moving parts without a
    practical benefit. ``autocommit`` keeps the adapter close to the SQLite
    behaviour (each write is durable) and avoids holding transactions open
    across Discord API calls.
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._db: Any | None = None
        self._lock = asyncio.Lock()

    @property
    def db(self) -> Any:
        if self._db is None:
            raise RuntimeError("PostgreSQL backend is not connected")
        return self._db

    async def connect(self) -> None:
        # Imported lazily so SQLite-only installs don't need psycopg present.
        from psycopg import AsyncConnection
        from psycopg.rows import dict_row

        self._db = await AsyncConnection.connect(
            self._dsn, autocommit=True, row_factory=dict_row
        )

    async def executescript(self, script: str) -> None:
        for statement in _split_statements(script):
            await self.execute(statement)

    async def execute(self, sql: str, params: Sequence[object] = ()) -> int:
        async with self._lock:
            async with self.db.cursor() as cursor:
                await cursor.execute(_translate_sql(sql), params)
                return cursor.rowcount or 0

    async def fetchone(
        self, sql: str, params: Sequence[object] = ()
    ) -> Any | None:
        async with self._lock:
            async with self.db.cursor() as cursor:
                await cursor.execute(_translate_sql(sql), params)
                return await cursor.fetchone()

    async def fetchall(
        self, sql: str, params: Sequence[object] = ()
    ) -> list[Any]:
        async with self._lock:
            async with self.db.cursor() as cursor:
                await cursor.execute(_translate_sql(sql), params)
                return list(await cursor.fetchall())

    async def table_columns(self, table: str) -> set[str]:
        rows = await self.fetchall(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ? AND table_schema = current_schema()",
            (table,),
        )
        return {row["column_name"] for row in rows}

    async def commit(self) -> None:
        # autocommit=True: every statement is already committed.
        return None

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None


class LinkStore:
    def __init__(
        self, database_path: str, database_url: str | None = None
    ) -> None:
        self._path = database_path
        self._database_url = _normalise_database_url(database_url)
        self._db: _SQLiteBackend | _PostgresBackend | None = None

    @property
    def is_postgres(self) -> bool:
        return bool(
            self._database_url
            and self._database_url.startswith("postgresql://")
        )

    @property
    def backend_name(self) -> str:
        return "postgresql" if self.is_postgres else "sqlite"

    async def connect(self) -> None:
        if self._db is not None:
            await self.close()
        if self.is_postgres:
            backend: _SQLiteBackend | _PostgresBackend = _PostgresBackend(
                self._database_url or ""
            )
            await backend.connect()
            await backend.executescript(_postgres_schema(_SCHEMA))
        else:
            path = self._path
            if self._database_url and self._database_url.startswith("sqlite://"):
                path = _sqlite_path(self._database_url)
            backend = _SQLiteBackend(path)
            await backend.connect()
            await backend.executescript(_SCHEMA)
        self._db = backend
        await self._apply_migrations()
        await backend.commit()

    async def _apply_migrations(self) -> None:
        """Add columns introduced after a table first shipped (idempotent)."""
        for table, columns in _MIGRATIONS.items():
            existing = await self._backend.table_columns(table)
            for name, decl in columns.items():
                if name not in existing:
                    await self._backend.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {decl}"
                    )
        if self.is_postgres:
            await self._widen_discord_id_columns()

    async def _widen_discord_id_columns(self) -> None:
        """Widen message/channel IDs on PostgreSQL installs created before BIGINT."""
        for table, columns in _POSTGRES_BIGINT_COLUMNS.items():
            rows = await self._backend.fetchall(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = ? AND table_schema = current_schema()",
                (table,),
            )
            types = {row["column_name"]: row["data_type"] for row in rows}
            for column in columns:
                if types.get(column) == "bigint":
                    continue
                await self._backend.execute(
                    f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT"
                )

    @property
    def _backend(self) -> _SQLiteBackend | _PostgresBackend:
        if self._db is None:
            raise RuntimeError("LinkStore.connect() must be called before use")
        return self._db

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def get(self, discord_id: str) -> AccountLink | None:
        row = await self._backend.fetchone(
            "SELECT * FROM account_links WHERE discord_id = ?", (discord_id,)
        )
        return _row_to_link(row) if row else None

    async def save(
        self,
        discord_id: str,
        seerr_user_id: int,
        plex_username: str | None,
        email: str | None,
    ) -> AccountLink:
        linked_at = datetime.now(timezone.utc).isoformat()
        await self._backend.execute(
            """
            INSERT INTO account_links (discord_id, seerr_user_id, plex_username, email, linked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(discord_id) DO UPDATE SET
                seerr_user_id = excluded.seerr_user_id,
                plex_username = excluded.plex_username,
                email = excluded.email,
                linked_at = excluded.linked_at
            """,
            (discord_id, seerr_user_id, plex_username, email, linked_at),
        )
        await self._backend.commit()
        return AccountLink(discord_id, seerr_user_id, plex_username, email, linked_at)

    async def get_by_seerr_user(self, seerr_user_id: int) -> AccountLink | None:
        """Reverse lookup: find the primary Discord link for a Seerr user id."""
        row = await self._backend.fetchone(
            "SELECT * FROM account_links WHERE seerr_user_id = ? "
            "ORDER BY linked_at ASC LIMIT 1",
            (seerr_user_id,),
        )
        return _row_to_link(row) if row else None

    async def list_by_seerr_user(self, seerr_user_id: int) -> list[AccountLink]:
        """All Discord links for one Seerr user (a user can have several)."""
        rows = await self._backend.fetchall(
            "SELECT * FROM account_links WHERE seerr_user_id = ? "
            "ORDER BY linked_at ASC",
            (seerr_user_id,),
        )
        return [_row_to_link(row) for row in rows]

    async def remove(self, discord_id: str) -> None:
        await self._backend.execute(
            "DELETE FROM account_links WHERE discord_id = ?", (discord_id,)
        )
        await self._backend.commit()

    async def list_links(self) -> list[AccountLink]:
        rows = await self._backend.fetchall(
            "SELECT * FROM account_links ORDER BY linked_at DESC"
        )
        return [_row_to_link(row) for row in rows]

    # -- tracked requests (notifications + activity log) -------------------

    async def add_tracked_request(
        self,
        request_id: int,
        discord_id: str,
        media_type: str,
        tmdb_id: int | None,
        title: str | None,
        seasons: str | None,
        *,
        source: str = "bot",
        notified_available: bool = False,
        notified_declined: bool = False,
        discord_ids: Sequence[str] | None = None,
    ) -> None:
        """Track a request for availability DMs.

        The notified flags let the external-request backfill adopt requests
        that are already in a terminal state without triggering a DM for them.
        ``discord_ids`` lets an adopted Seerr request fan out DMs to every
        Discord account linked to the requesting Seerr user.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self._backend.execute(
            """
            INSERT INTO tracked_requests
                (request_id, discord_id, media_type, tmdb_id, title, seasons,
                 notified_available, notified_declined, created_at, updated_at, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(request_id) DO UPDATE SET
                discord_id = excluded.discord_id,
                title = excluded.title,
                seasons = excluded.seasons
            """,
            (request_id, discord_id, media_type, tmdb_id, title, seasons,
             1 if notified_available else 0, 1 if notified_declined else 0,
             now, now, source),
        )
        if discord_ids is not None:
            await self._backend.execute(
                "DELETE FROM tracked_request_recipients WHERE request_id = ?",
                (request_id,),
            )
        recipients = [
            str(recipient)
            for recipient in (discord_ids if discord_ids is not None else (discord_id,))
            if str(recipient)
        ]
        for recipient in dict.fromkeys(recipients):
            await self._backend.execute(
                "INSERT INTO tracked_request_recipients (request_id, discord_id) "
                "VALUES (?, ?) ON CONFLICT(request_id, discord_id) DO NOTHING",
                (request_id, recipient),
            )
        await self._backend.commit()

    async def list_tracked_request_recipients(self, request_id: int) -> list[str]:
        rows = await self._backend.fetchall(
            "SELECT discord_id FROM tracked_request_recipients "
            "WHERE request_id = ? ORDER BY discord_id",
            (request_id,),
        )
        return [row["discord_id"] for row in rows]

    async def remove_tracked_request_recipients(self, request_id: int) -> None:
        await self._backend.execute(
            "DELETE FROM tracked_request_recipients WHERE request_id = ?",
            (request_id,),
        )
        await self._backend.commit()

    async def add_request_subscriber(
        self, request_id: int, discord_id: str
    ) -> bool:
        """Subscribe a Discord user to updates for an existing request."""
        inserted = await self._backend.execute(
            "INSERT INTO request_subscribers (request_id, discord_id, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT(request_id, discord_id) DO NOTHING",
            (request_id, discord_id, datetime.now(timezone.utc).isoformat()),
        )
        await self._backend.commit()
        return inserted > 0

    async def list_request_subscribers(self, request_id: int) -> list[str]:
        rows = await self._backend.fetchall(
            "SELECT discord_id FROM request_subscribers WHERE request_id = ? "
            "ORDER BY created_at ASC",
            (request_id,),
        )
        return [row["discord_id"] for row in rows]

    async def remove_request_subscriber(
        self, request_id: int, discord_id: str
    ) -> None:
        await self._backend.execute(
            "DELETE FROM request_subscribers "
            "WHERE request_id = ? AND discord_id = ?",
            (request_id, discord_id),
        )
        await self._backend.commit()

    async def pending_tracked(self) -> list[TrackedRequest]:
        rows = await self._backend.fetchall(
            """
            SELECT * FROM tracked_requests
            WHERE notified_available = 0 AND notified_declined = 0
            ORDER BY created_at ASC
            """
        )
        return [_row_to_tracked(row) for row in rows]

    async def recent_tracked(self, limit: int = 50) -> list[TrackedRequest]:
        rows = await self._backend.fetchall(
            "SELECT * FROM tracked_requests ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [_row_to_tracked(row) for row in rows]

    async def get_tracked(self, request_id: int) -> TrackedRequest | None:
        row = await self._backend.fetchone(
            "SELECT * FROM tracked_requests WHERE request_id = ?", (request_id,)
        )
        return _row_to_tracked(row) if row else None

    async def list_tracked_for(
        self, discord_id: str, limit: int = 25
    ) -> list[TrackedRequest]:
        """A user's own recent requests and subscriptions (newest first)."""
        rows = await self._backend.fetchall(
            "SELECT DISTINCT tr.* FROM tracked_requests tr "
            "LEFT JOIN request_subscribers rs ON rs.request_id = tr.request_id "
            "WHERE tr.discord_id = ? OR rs.discord_id = ? "
            "ORDER BY tr.created_at DESC, tr.request_id DESC LIMIT ?",
            (discord_id, discord_id, limit),
        )
        return [_row_to_tracked(row) for row in rows]

    async def mark_tracked(
        self,
        request_id: int,
        *,
        request_status: int | None = None,
        media_status: int | None = None,
        download_state: str | None = None,
        notified_available: bool | None = None,
        notified_declined: bool | None = None,
    ) -> None:
        sets = ["updated_at = ?"]
        params: list[object] = [datetime.now(timezone.utc).isoformat()]
        if request_status is not None:
            sets.append("request_status = ?")
            params.append(request_status)
        if media_status is not None:
            sets.append("media_status = ?")
            params.append(media_status)
        if download_state is not None:
            sets.append("download_state = ?")
            params.append(download_state)
        if notified_available is not None:
            sets.append("notified_available = ?")
            params.append(1 if notified_available else 0)
        if notified_declined is not None:
            sets.append("notified_declined = ?")
            params.append(1 if notified_declined else 0)
        params.append(request_id)
        await self._backend.execute(
            f"UPDATE tracked_requests SET {', '.join(sets)} WHERE request_id = ?",
            params,
        )
        await self._backend.commit()

    async def remove_tracked(self, request_id: int) -> None:
        await self._backend.execute(
            "DELETE FROM tracked_requests WHERE request_id = ?", (request_id,)
        )
        await self._backend.execute(
            "DELETE FROM tracked_request_recipients WHERE request_id = ?",
            (request_id,),
        )
        await self._backend.execute(
            "DELETE FROM request_subscribers WHERE request_id = ?", (request_id,)
        )
        await self._backend.execute(
            "DELETE FROM request_messages WHERE request_id = ?", (request_id,)
        )
        await self._backend.commit()

    # -- request card copies (for syncing approval/availability status) -----

    async def add_request_message(
        self, request_id: int, channel_id: int, message_id: int
    ) -> None:
        await self._backend.execute(
            """
            INSERT INTO request_messages (request_id, channel_id, message_id)
            VALUES (?, ?, ?)
            ON CONFLICT(request_id, message_id) DO NOTHING
            """,
            (request_id, channel_id, message_id),
        )
        await self._backend.commit()

    async def list_request_messages(self, request_id: int) -> list[RequestMessage]:
        rows = await self._backend.fetchall(
            "SELECT * FROM request_messages WHERE request_id = ?", (request_id,)
        )
        return [
            RequestMessage(
                row["request_id"], row["channel_id"], row["message_id"]
            )
            for row in rows
        ]

    async def remove_request_message(self, request_id: int, message_id: int) -> None:
        await self._backend.execute(
            "DELETE FROM request_messages WHERE request_id = ? AND message_id = ?",
            (request_id, message_id),
        )
        await self._backend.commit()

    # -- app settings (web-editable overrides, persisted across restarts) --

    async def get_setting(self, key: str) -> str | None:
        row = await self._backend.fetchone(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        )
        return row["value"] if row else None

    async def set_setting(self, key: str, value: str) -> None:
        await self._backend.execute(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await self._backend.commit()

    # -- tracked issues (resolution notifications + dashboard) -------------

    async def add_tracked_issue(
        self,
        issue_id: int,
        discord_id: str,
        media_type: str | None,
        tmdb_id: int | None,
        title: str | None,
        issue_type: int | None,
        message: str | None,
        status: int | None,
        problem_season: int | None = None,
        problem_episode: int | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self._backend.execute(
            """
            INSERT INTO tracked_issues
                (issue_id, discord_id, media_type, tmdb_id, title, issue_type,
                 message, status, problem_season, problem_episode, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(issue_id) DO UPDATE SET
                discord_id = excluded.discord_id,
                title = excluded.title,
                issue_type = excluded.issue_type,
                message = excluded.message,
                status = excluded.status,
                problem_season = excluded.problem_season,
                problem_episode = excluded.problem_episode
            """,
            (issue_id, discord_id, media_type, tmdb_id, title, issue_type,
             message, status, problem_season, problem_episode, now, now),
        )
        await self._backend.commit()

    async def pending_issues(self) -> list[TrackedIssue]:
        rows = await self._backend.fetchall(
            """
            SELECT * FROM tracked_issues
            WHERE notified_resolved = 0
            ORDER BY created_at ASC
            """
        )
        return [_row_to_tracked_issue(row) for row in rows]

    async def recent_issues(self, limit: int = 100) -> list[TrackedIssue]:
        rows = await self._backend.fetchall(
            "SELECT * FROM tracked_issues ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [_row_to_tracked_issue(row) for row in rows]

    async def get_tracked_issue(self, issue_id: int) -> TrackedIssue | None:
        row = await self._backend.fetchone(
            "SELECT * FROM tracked_issues WHERE issue_id = ?", (issue_id,)
        )
        return _row_to_tracked_issue(row) if row else None

    async def mark_issue(
        self,
        issue_id: int,
        *,
        status: int | None = None,
        notified_resolved: bool | None = None,
        regrab_state: str | None = None,
        regrab_release: str | None = None,
        regrab_by: str | None = None,
        regrab_at: str | None = None,
    ) -> None:
        sets = ["updated_at = ?"]
        params: list[object] = [datetime.now(timezone.utc).isoformat()]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if notified_resolved is not None:
            sets.append("notified_resolved = ?")
            params.append(1 if notified_resolved else 0)
        for column, value in (
            ("regrab_state", regrab_state),
            ("regrab_release", regrab_release),
            ("regrab_by", regrab_by),
            ("regrab_at", regrab_at),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        params.append(issue_id)
        await self._backend.execute(
            f"UPDATE tracked_issues SET {', '.join(sets)} WHERE issue_id = ?",
            params,
        )
        await self._backend.commit()

    async def issues_awaiting_import(self) -> list[TrackedIssue]:
        """Issues whose re-grab was pushed to the download client but hasn't imported."""
        rows = await self._backend.fetchall(
            """
            SELECT * FROM tracked_issues
            WHERE regrab_state = 'grabbed' AND notified_resolved = 0
            ORDER BY created_at ASC
            """
        )
        return [_row_to_tracked_issue(row) for row in rows]

    # -- issue card copies (for syncing outcomes across every admin's card) --

    async def add_issue_message(
        self, issue_id: int, channel_id: int, message_id: int
    ) -> None:
        await self._backend.execute(
            """
            INSERT INTO issue_messages (issue_id, channel_id, message_id)
            VALUES (?, ?, ?)
            ON CONFLICT(issue_id, message_id) DO NOTHING
            """,
            (issue_id, channel_id, message_id),
        )
        await self._backend.commit()

    async def list_issue_messages(self, issue_id: int) -> list[IssueMessage]:
        rows = await self._backend.fetchall(
            "SELECT * FROM issue_messages WHERE issue_id = ?", (issue_id,)
        )
        return [
            IssueMessage(row["issue_id"], row["channel_id"], row["message_id"])
            for row in rows
        ]

    async def delete_issue_messages(self, issue_id: int) -> None:
        await self._backend.execute(
            "DELETE FROM issue_messages WHERE issue_id = ?", (issue_id,)
        )
        await self._backend.commit()

    async def remove_issue(self, issue_id: int) -> None:
        await self._backend.execute(
            "DELETE FROM tracked_issues WHERE issue_id = ?", (issue_id,)
        )
        await self._backend.execute(
            "DELETE FROM issue_messages WHERE issue_id = ?", (issue_id,)
        )
        await self._backend.commit()

    async def remove_resolved_issues(self) -> int:
        """Delete every resolved issue (and its card records); returns the count."""
        await self._backend.execute(
            """
            DELETE FROM issue_messages WHERE issue_id IN
                (SELECT issue_id FROM tracked_issues WHERE status = 2)
            """
        )
        deleted = await self._backend.execute(
            "DELETE FROM tracked_issues WHERE status = 2"  # ISSUE_RESOLVED
        )
        await self._backend.commit()
        return deleted

    # -- Plex invites (per-user quota + audit) -----------------------------

    async def add_invite(
        self, inviter_discord_id: str, invited_email: str, status: str
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self._backend.execute(
            """
            INSERT INTO invites (inviter_discord_id, invited_email, status, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (inviter_discord_id, invited_email, status, now),
        )
        await self._backend.commit()

    async def count_invites(self, inviter_discord_id: str) -> int:
        """Count successful invites a user has sent (failures don't burn quota)."""
        row = await self._backend.fetchone(
            "SELECT COUNT(*) AS n FROM invites WHERE inviter_discord_id = ? AND status = 'sent'",
            (inviter_discord_id,),
        )
        return int(row["n"]) if row else 0

    async def recent_invites(self, limit: int = 100) -> list[InviteRecord]:
        rows = await self._backend.fetchall(
            "SELECT * FROM invites ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        return [_row_to_invite(row) for row in rows]

    async def invites_sent_total(self) -> int:
        row = await self._backend.fetchone(
            "SELECT COUNT(*) AS n FROM invites WHERE status = 'sent'"
        )
        return int(row["n"]) if row else 0

    async def set_invite_limit(self, discord_id: str, limit: int | None) -> None:
        """Set (or clear, with None) a per-user invite cap override."""
        await self._backend.execute(
            "UPDATE account_links SET invite_limit = ? WHERE discord_id = ?",
            (limit, discord_id),
        )
        await self._backend.commit()

    # -- Radarr/Sonarr instances (VaultRequestrr-owned connections) --------

    async def list_arr_instances(self, kind: str | None = None) -> list[ArrInstance]:
        if kind:
            sql = "SELECT * FROM arr_instances WHERE kind = ? ORDER BY label"
            args: tuple[object, ...] = (kind,)
        else:
            sql = "SELECT * FROM arr_instances ORDER BY kind, label"
            args = ()
        rows = await self._backend.fetchall(sql, args)
        return [_row_to_arr(row) for row in rows]

    async def get_arr_instance(self, instance_id: str) -> ArrInstance | None:
        row = await self._backend.fetchone(
            "SELECT * FROM arr_instances WHERE id = ?", (instance_id,)
        )
        return _row_to_arr(row) if row else None

    async def add_arr_instance(
        self,
        *,
        kind: str,
        label: str,
        base_url: str,
        api_key: str,
        is_4k: bool = False,
        is_default: bool = False,
    ) -> ArrInstance:
        import uuid

        instance_id = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc).isoformat()
        if is_default:
            await self._clear_default(kind)
        await self._backend.execute(
            """
            INSERT INTO arr_instances
                (id, kind, label, base_url, api_key, is_4k, is_default, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (instance_id, kind, label, base_url, api_key,
             1 if is_4k else 0, 1 if is_default else 0, created_at),
        )
        await self._backend.commit()
        return ArrInstance(
            instance_id, kind, label, base_url, api_key, is_4k, is_default, created_at
        )

    async def upsert_arr_instance(
        self,
        instance_id: str,
        *,
        kind: str,
        label: str,
        base_url: str,
        api_key: str,
        is_4k: bool = False,
        is_default: bool = False,
    ) -> ArrInstance:
        """Insert or refresh an instance with a caller-supplied stable id.

        Used for env-defined connections so every restart updates the same row
        instead of creating duplicates. ``created_at`` is preserved on update.
        """
        created_at = datetime.now(timezone.utc).isoformat()
        if is_default:
            await self._clear_default(kind)
        await self._backend.execute(
            """
            INSERT INTO arr_instances
                (id, kind, label, base_url, api_key, is_4k, is_default, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                kind = excluded.kind,
                label = excluded.label,
                base_url = excluded.base_url,
                api_key = excluded.api_key,
                is_4k = excluded.is_4k,
                is_default = excluded.is_default
            """,
            (instance_id, kind, label, base_url, api_key,
             1 if is_4k else 0, 1 if is_default else 0, created_at),
        )
        await self._backend.commit()
        saved = await self.get_arr_instance(instance_id)
        return saved or ArrInstance(
            instance_id, kind, label, base_url, api_key, is_4k, is_default, created_at
        )

    async def update_arr_instance(
        self,
        instance_id: str,
        *,
        label: str,
        base_url: str,
        api_key: str,
        is_4k: bool = False,
        is_default: bool = False,
    ) -> None:
        existing = await self.get_arr_instance(instance_id)
        if existing is None:
            return
        if is_default:
            await self._clear_default(existing.kind)
        await self._backend.execute(
            """
            UPDATE arr_instances
            SET label = ?, base_url = ?, api_key = ?, is_4k = ?, is_default = ?
            WHERE id = ?
            """,
            (label, base_url, api_key, 1 if is_4k else 0,
             1 if is_default else 0, instance_id),
        )
        await self._backend.commit()

    async def delete_arr_instance(self, instance_id: str) -> None:
        await self._backend.execute(
            "DELETE FROM arr_instances WHERE id = ?", (instance_id,)
        )
        await self._backend.commit()

    async def _clear_default(self, kind: str) -> None:
        await self._backend.execute(
            "UPDATE arr_instances SET is_default = 0 WHERE kind = ?", (kind,)
        )


def _normalise_database_url(url: str | None) -> str | None:
    """Normalise common PostgreSQL URL forms; reject anything unsupported."""
    if url is None:
        return None
    url = url.strip()
    if not url:
        return None
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    elif url.startswith("postgresql+psycopg://"):
        url = "postgresql://" + url[len("postgresql+psycopg://"):]
    if not url.startswith(("postgresql://", "sqlite://")):
        raise ValueError(
            "DATABASE_URL must start with postgresql:// (or sqlite:// for SQLite)"
        )
    return url


def _sqlite_path(url: str) -> str:
    """Turn a sqlite:// URL into a filesystem path (or :memory:)."""
    path = url[len("sqlite://"):]
    if path in (":memory:", "/:memory:"):
        return ":memory:"
    return path or "data/vaultrequestrr.sqlite3"


def _translate_sql(sql: str) -> str:
    """Translate ``?`` placeholders to psycopg's ``%s`` form.

    Seerr's own SQL doesn't contain question marks, but this scans outside
    single-quoted strings so future literals don't get mangled.
    """
    out: list[str] = []
    in_string = False
    i = 0
    while i < len(sql):
        char = sql[i]
        if char == "'":
            if in_string and i + 1 < len(sql) and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_string = not in_string
            out.append(char)
        elif char == "?" and not in_string:
            out.append("%s")
        else:
            out.append(char)
        i += 1
    return "".join(out)


def _split_statements(script: str) -> list[str]:
    """Split a SQL script on semicolons (our schema has no quoted semicolons)."""
    return [part.strip() for part in script.split(";") if part.strip()]


def _postgres_schema(schema: str) -> str:
    """Adapt the SQLite schema for PostgreSQL.

    Only the invites auto-increment column differs; integer flags and TEXT
    timestamps are deliberately kept as-is so both backends behave identically.
    """
    return schema.replace(
        "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY"
    )


def _row_to_tracked(row: Any) -> TrackedRequest:
    keys = row.keys()
    return TrackedRequest(
        request_id=row["request_id"],
        discord_id=row["discord_id"],
        media_type=row["media_type"],
        tmdb_id=row["tmdb_id"],
        title=row["title"],
        seasons=row["seasons"],
        request_status=row["request_status"],
        media_status=row["media_status"],
        notified_available=bool(row["notified_available"]),
        notified_declined=bool(row["notified_declined"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        source=(row["source"] if "source" in keys else None) or "bot",
        download_state=(
            row["download_state"] if "download_state" in keys else None
        ),
    )


def _row_to_tracked_issue(row: Any) -> TrackedIssue:
    return TrackedIssue(
        issue_id=row["issue_id"],
        discord_id=row["discord_id"],
        media_type=row["media_type"],
        tmdb_id=row["tmdb_id"],
        title=row["title"],
        issue_type=row["issue_type"],
        message=row["message"],
        status=row["status"],
        problem_season=row["problem_season"],
        problem_episode=row["problem_episode"],
        notified_resolved=bool(row["notified_resolved"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        regrab_state=row["regrab_state"],
        regrab_release=row["regrab_release"],
        regrab_by=row["regrab_by"],
        regrab_at=row["regrab_at"],
    )


def _row_to_invite(row: Any) -> InviteRecord:
    return InviteRecord(
        id=row["id"],
        inviter_discord_id=row["inviter_discord_id"],
        invited_email=row["invited_email"],
        status=row["status"],
        created_at=row["created_at"],
    )


def _row_to_arr(row: Any) -> ArrInstance:
    return ArrInstance(
        id=row["id"],
        kind=row["kind"],
        label=row["label"],
        base_url=row["base_url"],
        api_key=row["api_key"],
        is_4k=bool(row["is_4k"]),
        is_default=bool(row["is_default"]),
        created_at=row["created_at"],
    )


def _row_to_link(row: Any) -> AccountLink:
    keys = row.keys()
    return AccountLink(
        discord_id=row["discord_id"],
        seerr_user_id=row["seerr_user_id"],
        plex_username=row["plex_username"],
        email=row["email"],
        linked_at=row["linked_at"],
        invite_limit=row["invite_limit"] if "invite_limit" in keys else None,
    )
