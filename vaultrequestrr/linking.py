"""Self-service account linking: resolve a Discord user to a Seerr user."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum, auto

from .seerr import SeerrClient, SeerrError, SeerrUser
from .store import AccountLink, LinkStore

logger = logging.getLogger(__name__)


class LinkStatus(Enum):
    LINKED = auto()
    NOT_FOUND = auto()  # no Seerr user matched the provided Plex identity
    ERROR = auto()  # Seerr could not be reached


@dataclass(frozen=True)
class LinkResult:
    status: LinkStatus
    user: SeerrUser | None = None
    message: str | None = None


@dataclass(frozen=True)
class LinkImportCandidate:
    """One Seerr user and the Discord ID(s) already configured in Seerr."""

    user: SeerrUser
    discord_ids: tuple[str, ...]
    existing_link: AccountLink | None = None
    error: str | None = None
    existing_discord_ids: tuple[str, ...] = ()

    @property
    def new_discord_ids(self) -> tuple[str, ...]:
        """Discord IDs found in Seerr that aren't linked locally yet."""
        linked = set(self.existing_discord_ids)
        return tuple(discord_id for discord_id in self.discord_ids if discord_id not in linked)


@dataclass(frozen=True)
class LinkImportResult:
    linked: list[tuple[str, SeerrUser]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = [f"Imported {len(self.linked)} link(s)"]
        if self.skipped:
            parts.append(f"{len(self.skipped)} skipped")
        if self.errors:
            parts.append(f"{len(self.errors)} error(s)")
        if self.warnings:
            parts.append(f"{len(self.warnings)} warning(s)")
        return "; ".join(parts) + "."


class AccountLinker:
    def __init__(self, seerr: SeerrClient, store: LinkStore) -> None:
        self._seerr = seerr
        self._store = store

    async def get_link(self, discord_id: str) -> AccountLink | None:
        return await self._store.get(discord_id)

    async def is_linked(self, discord_id: str) -> bool:
        return await self._store.get(discord_id) is not None

    async def link(self, discord_id: str, plex_identity: str) -> LinkResult:
        """Resolve `plex_identity` to a Seerr user and persist the link.

        On success the link is saved locally and the Discord ID is also
        written back into the Seerr user's notification settings (best
        effort — a write-back failure does not fail the link).
        """
        try:
            user = await self._seerr.find_user_by_plex_identity(plex_identity)
        except SeerrError as exc:
            logger.warning("Seerr lookup failed during linking: %s", exc)
            return LinkResult(LinkStatus.ERROR, message=str(exc))

        if user is None:
            return LinkResult(LinkStatus.NOT_FOUND)

        await self._store.save(
            discord_id=discord_id,
            seerr_user_id=user.id,
            plex_username=user.plex_username,
            email=user.email,
        )

        try:
            await self._seerr.add_discord_id(user.id, discord_id)
        except SeerrError as exc:
            logger.warning(
                "Linked Discord %s -> Seerr user %s locally, but write-back failed: %s",
                discord_id,
                user.id,
                exc,
            )

        return LinkResult(LinkStatus.LINKED, user=user)

    async def unlink(self, discord_id: str) -> None:
        await self._store.remove(discord_id)

    # -- admin bulk import -------------------------------------------------

    async def scan_seerr_discord_ids(
        self, seerr_user_ids: set[int] | None = None
    ) -> list[LinkImportCandidate]:
        """List Seerr users plus the Discord IDs already in their notification settings.

        This is the read-only preview for the dashboard's bulk-link workflow.
        Seerr is queried with a small concurrency cap so a large Plex friend
        list doesn't hammer the server.
        """
        users = await self._seerr.list_users()
        if seerr_user_ids is not None:
            users = [user for user in users if user.id in seerr_user_ids]
        links = await self._store.list_links()
        by_seerr: dict[int, list[AccountLink]] = {}
        for link in links:
            by_seerr.setdefault(link.seerr_user_id, []).append(link)
        semaphore = asyncio.Semaphore(8)

        async def scan_one(user: SeerrUser) -> LinkImportCandidate:
            existing = by_seerr.get(user.id, [])
            existing_ids = tuple(link.discord_id for link in existing)
            async with semaphore:
                try:
                    settings = await self._seerr.get_notification_settings(user.id)
                except SeerrError as exc:
                    return LinkImportCandidate(
                        user,
                        (),
                        existing[0] if existing else None,
                        error=str(exc),
                        existing_discord_ids=existing_ids,
                    )
            return LinkImportCandidate(
                user,
                _discord_ids_from_settings(settings),
                existing[0] if existing else None,
                existing_discord_ids=existing_ids,
            )

        return list(await asyncio.gather(*(scan_one(user) for user in users)))

    async def import_candidates(
        self, seerr_user_ids: set[int] | None = None
    ) -> LinkImportResult:
        """Link Seerr users using every Discord ID stored in Seerr.

        Existing links and conflicts are skipped rather than overwritten, but
        a Seerr user can have multiple Discord IDs and all non-conflicting ones
        are imported.
        """
        candidates = await self.scan_seerr_discord_ids(seerr_user_ids)

        result = LinkImportResult()
        links = await self._store.list_links()
        discord_to_seerr = {link.discord_id: link.seerr_user_id for link in links}

        for candidate in candidates:
            user = candidate.user
            label = _user_label(user)
            if candidate.error:
                result.errors.append(f"{label}: {candidate.error}")
                continue
            if not candidate.discord_ids:
                result.skipped.append(f"{label} has no Discord ID in Seerr.")
                continue

            for discord_id in candidate.discord_ids:
                existing_seerr = discord_to_seerr.get(discord_id)
                if existing_seerr is not None:
                    if existing_seerr == user.id:
                        result.skipped.append(
                            f"Discord {discord_id} is already linked to {label}."
                        )
                    else:
                        result.skipped.append(
                            f"Discord {discord_id} is already linked to Seerr user "
                            f"{existing_seerr}; not overwriting."
                        )
                    continue

                await self._store.save(
                    discord_id=discord_id,
                    seerr_user_id=user.id,
                    plex_username=user.plex_username,
                    email=user.email,
                )
                discord_to_seerr[discord_id] = user.id
                result.linked.append((discord_id, user))

        return result

    async def import_manual(self, lines: list[str]) -> LinkImportResult:
        """Link users from ``discord_id,seerr_user_id`` or identity lines.

        The identity can be a numeric Seerr user id, or a Plex username/email.
        Successful mappings are written back to Seerr's notification settings
        (best effort) so a future scan sees them too.
        """
        result = LinkImportResult()
        try:
            users = await self._seerr.list_users()
        except SeerrError as exc:
            result.errors.append(f"Could not list Seerr users: {exc}")
            return result

        links = await self._store.list_links()
        discord_to_seerr = {link.discord_id: link.seerr_user_id for link in links}
        users_by_id = {user.id: user for user in users}

        for line_number, raw_line in enumerate(lines, 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [part.strip() for part in line.replace("\t", ",").split(",", 1)]
            if len(parts) != 2:
                result.errors.append(
                    f"Line {line_number}: expected "
                    "discord_id,seerr_user_id_or_plex_identity."
                )
                continue
            discord_id, identity = parts
            if not discord_id.isdigit():
                result.errors.append(
                    f"Line {line_number}: Discord ID must be numeric."
                )
                continue
            user = _resolve_import_user(identity, users_by_id, users)
            if user is None:
                result.errors.append(
                    f"Line {line_number}: no Seerr user matches {identity!r}."
                )
                continue

            label = _user_label(user)
            existing_seerr = discord_to_seerr.get(discord_id)
            if existing_seerr is not None:
                if existing_seerr == user.id:
                    result.skipped.append(
                        f"Discord {discord_id} is already linked to {label}."
                    )
                else:
                    result.skipped.append(
                        f"Discord {discord_id} is already linked to Seerr user "
                        f"{existing_seerr}."
                    )
                continue

            await self._store.save(
                discord_id=discord_id,
                seerr_user_id=user.id,
                plex_username=user.plex_username,
                email=user.email,
            )
            discord_to_seerr[discord_id] = user.id
            result.linked.append((discord_id, user))

            try:
                await self._seerr.add_discord_id(user.id, discord_id)
            except SeerrError as exc:
                result.warnings.append(
                    f"{label}: linked locally, but Seerr write-back failed: {exc}"
                )

        return result


def _discord_ids_from_settings(settings: dict) -> tuple[str, ...]:
    """Extract numeric Discord IDs from Seerr's legacy/new notification fields."""
    raw = settings.get("discordIds") or []
    if isinstance(raw, str):
        raw = [raw]
    legacy = settings.get("discordId")
    if legacy:
        raw = [*raw, legacy]

    ids: list[str] = []
    for value in raw:
        value = str(value).strip()
        if value.isdigit() and value not in ids:
            ids.append(value)
    return tuple(ids)


def _resolve_import_user(
    identity: str,
    users_by_id: dict[int, SeerrUser],
    users: list[SeerrUser],
) -> SeerrUser | None:
    if identity.isdigit():
        return users_by_id.get(int(identity))

    needle = identity.strip().lower()
    # Same priority order as find_user_by_plex_identity.
    for field_name in ("email", "plex_username", "username", "display_name"):
        for user in users:
            value = getattr(user, field_name, None)
            if value and value.strip().lower() == needle:
                return user
    return None


def _user_label(user: SeerrUser) -> str:
    who = user.plex_username or user.email or user.display_name or user.username
    return f"Seerr user {user.id}" + (f" ({who})" if who else "")
