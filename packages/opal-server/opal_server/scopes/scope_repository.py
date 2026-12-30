from bisect import bisect_right
from collections import defaultdict
from contextlib import aclosing
from dataclasses import dataclass, field
from itertools import islice
from typing import TYPE_CHECKING, override

from opal_common.async_utils import run_sync
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_validation_error
from opal_common.schemas.scopes import STORED_SCOPE_CONTEXT, Scope
from opal_common.start_refusal import refuse_to_start
from opal_server.git_fetcher import compute_clone_ids
from opal_server.scopes.record_encryption import (
    KEY_SETTING,
    OLD_KEYS_SETTING,
    RecordKeys,
    ScopeRecordError,
    UnknownRecordKeyError,
)
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Sequence

    from opal_server.redis_utils import RedisDB, Replacement

# Whether a start in this process, or in the gunicorn master it was forked
# from, rewrote the stored records (reseal_at_start): the preload does it
# before the fork, and the leader then does not do it again.
_resealed_at_start = False

# How many scope ids a refusal names per key id; it counts the rest.
_LISTED_SCOPE_IDS = 5

_NO_KEY_WARNING = (
    f"{KEY_SETTING} is not set: each scope's record, with its git credentials, "
    "a password in its URL and its data entries' fetch headers, is stored in "
    f"Redis as written. To store the records encrypted, set {KEY_SETTING} once "
    "every OPAL server that uses this Redis runs this release."
)


class ScopeNotFoundError(Exception):
    """No scope is stored under the id asked for."""

    def __init__(self, scope_id: str) -> None:
        self._id = scope_id

    @override
    def __str__(self) -> str:
        return f"Scope {self._id} not found"


def _key_name(key: bytes | str) -> str:
    return key.decode() if isinstance(key, bytes) else key


def _parse_scope(keys: RecordKeys, scope_id: str, value: bytes | str) -> Scope:
    """The scope stored as ``value`` under ``scope_id``, opened when sealed.

    Raises:
        ScopeRecordError: a sealed record that ``keys`` cannot open.
        ValidationError: the record is not a scope.
    """
    return Scope.model_validate_json(keys.open(scope_id, value), context=STORED_SCOPE_CONTEXT)


def _parse_scopes(
    keys: RecordKeys, records: Sequence[tuple[str, bytes]]
) -> tuple[list[Scope], list[ScopeRecordError]]:
    """Every record, keyed by its scope id, parsed as a stored one.

    Also the sealed ones that do not open; a record that does not parse
    raises.
    """
    scopes = []
    unopened = []
    for scope_id, value in records:
        try:
            scopes.append(_parse_scope(keys, scope_id, value))
        except ScopeRecordError as e:
            unopened.append(e)
    return scopes, unopened


def _parse_readable(
    keys: RecordKeys, records: Sequence[tuple[str, bytes]]
) -> tuple[list[Scope], list[ScopeRecordError]]:
    """The scopes in ``records``, and an error for each record that does not open or parse.

    The error names the scope, and says nothing of what the record holds.
    """
    scopes = []
    unread = []
    for scope_id, value in records:
        try:
            scopes.append(_parse_scope(keys, scope_id, value))
        except ScopeRecordError as e:
            unread.append(e)
        except ValidationError as e:
            reason = f"is not a scope: {describe_validation_error(e)}"
            unread.append(ScopeRecordError(scope_id, None, reason))
    return scopes, unread


def _parse_found(keys: RecordKeys, records: Sequence[tuple[str, bytes]]) -> dict[str, Scope]:
    """The scopes ``records`` hold, by scope id.

    A record that does not open or parse raises, as _parse_scope does.
    """
    return {scope_id: _parse_scope(keys, scope_id, value) for scope_id, value in records}


@dataclass(frozen=True)
class ScopePage:
    """Some of the stored scopes, sorted by id."""

    scopes: list[Scope]
    #: The ids between them whose record does not open or is not a scope.
    unreadable: list[str]
    #: The last id looked at, which the next page starts after; None when
    #: there is no next page.
    next: str | None


@dataclass
class ResealPlan:
    """What a start found in the stored records: what to rewrite, and what it leaves as stored."""

    #: Each record not in the form the settings ask for, and what to store
    #: in its place.
    rewrites: list[Replacement] = field(default_factory=list)
    #: The records sealed with a key the settings do not give.
    unknown_keys: list[UnknownRecordKeyError] = field(default_factory=list)
    #: The records that do not open with their key.
    unopened: list[ScopeRecordError] = field(default_factory=list)


def _plan_reseal(keys: RecordKeys, prefix: str, records: dict[bytes | str, bytes]) -> ResealPlan:
    """The rewrites that put ``records``, by Redis key, in the form ``keys`` store.

    Also the records that cannot be rewritten.
    """
    plan = ResealPlan()
    for key, value in records.items():
        scope_id = _key_name(key)[len(prefix) :]
        try:
            rewritten = keys.rewrite(scope_id, value)
        except UnknownRecordKeyError as e:
            plan.unknown_keys.append(e)
        except ScopeRecordError as e:
            plan.unopened.append(e)
        else:
            if rewritten is not None:
                plan.rewrites.append((key, value, rewritten))
    return plan


def _lost_keys(errors: Sequence[UnknownRecordKeyError]) -> str:
    """Which key ids the records of ``errors`` are sealed with, and which scopes they are.

    Never a record's contents.
    """
    by_key: dict[str, list[str]] = defaultdict(list)
    for error in errors:
        by_key[str(error.key_id)].append(error.scope_id)
    listed = []
    for key_id, scope_ids in sorted(by_key.items()):
        shown = ", ".join(repr(scope_id) for scope_id in sorted(scope_ids)[:_LISTED_SCOPE_IDS])
        more = len(scope_ids) - _LISTED_SCOPE_IDS
        listed.append(f"key {key_id!r}: {shown}" + (f" and {more} more" if more > 0 else ""))
    return (
        f"{len(errors)} stored scope record(s) are sealed with keys that neither "
        f"{KEY_SETTING} nor {OLD_KEYS_SETTING} gives ({'; '.join(listed)}). Give "
        f"each of those keys in {OLD_KEYS_SETTING}, or delete those scopes"
    )


# SCAN's COUNT for ids(): how many keys Redis looks at per call. With 1,000,
# tens of thousands of scopes take tens of calls rather than thousands, and
# each call stays short.
_IDS_SCAN_COUNT = 1000


class ScopeRepository:
    """The scopes stored in Redis, one record per scope."""

    def __init__(self, redis_db: RedisDB) -> None:
        """A store of scopes in ``redis_db``.

        Records are sealed and opened with the keys OPAL_SCOPES_SECRETS_KEY
        and OPAL_SCOPES_SECRETS_OLD_KEYS give (record_encryption), read
        from the settings here, so that every process that reads or writes
        the store (each worker, the leader, the preload) seals and opens
        alike.

        Raises:
            ValueError: a key setting cannot work; the message names it.
        """
        self._redis_db = redis_db
        self._prefix = "permit.io/Scope"
        self._keys = RecordKeys.from_settings()

    @property
    def db(self) -> RedisDB:
        """The Redis the scopes are stored in."""
        return self._redis_db

    @property
    def sealing_key_id(self) -> str | None:
        """The id of the key records are sealed with; None when they are stored as their JSON."""
        return self._keys.sealing_key_id

    async def plan_reseal(self) -> ResealPlan:
        """Read every stored record, and work out how to put each in the key settings' form.

        That form is sealed with OPAL_SCOPES_SECRETS_KEY, or, without it, as
        its JSON. A sealed record is opened even when it is in that form
        already. Nothing is written.

        Returns:
            The rewrites, and the records that cannot be rewritten.
        """
        prefix = f"{self._prefix}:"
        # By key: SCAN may return a key more than once.
        records: dict[bytes | str, bytes] = {
            key: value
            async for key, value in self._redis_db.scan(f"{prefix}*")
            if value is not None and value != b""
        }
        # On a thread: thousands of records sealed or opened would hold the
        # loop, which on a leader serves requests meanwhile.
        return await run_sync(_plan_reseal, self._keys, prefix, records)

    async def apply_reseal(self, plan: ResealPlan) -> tuple[int, int]:
        """Store the rewrites of ``plan``, each only while its record holds what was read.

        That is what ``plan_reseal`` read: a PUT or a DELETE since then wins.

        Args:
            plan: What ``plan_reseal`` found.

        Returns:
            How many records were rewritten, and how many were left to a
            write that changed them since they were read.
        """
        stored = await self._redis_db.replace_many(plan.rewrites)
        rewritten = sum(stored)
        return rewritten, len(stored) - rewritten

    async def all(self) -> list[Scope]:
        """Every stored scope.

        A sealed record that does not open is left out with an ERROR that
        names its scope and key id: that scope fails, and every other one is
        read. A record that does not parse raises.
        """
        records: list[tuple[str, bytes]] = []
        prefix = f"{self._prefix}:"

        async for key, value in self._redis_db.scan(f"{prefix}*"):
            if value is None or value == b"":
                # The scan lists keys and then reads each one, so a scope
                # deleted in between comes back as None. Passing that to
                # model_validate_json raises ValidationError and kills the WHOLE scan —
                # one concurrently-deleted scope would abort an entire
                # sync_scopes pass. A key that no longer exists is simply not a
                # scope.
                #
                # Deliberately narrow: a record that IS present but does not
                # parse still raises, because that is corruption and should not
                # be silently skipped.
                continue
            records.append((_key_name(key)[len(prefix) :], value))
        return await self._opened(records)

    async def all_of(self, scope_ids: Sequence[str]) -> list[Scope]:
        """The stored scopes of ``scope_ids``, read as ``all()`` reads every one.

        For a reader that goes over many scopes: get_many() is for one that needs each of them,
        and raises for a sealed record that does not open.

        Args:
            scope_ids: The ids of the scopes.

        Returns:
            The scopes. One that is not stored, or does not open, is left out.
        """
        return await self._opened(await self._records_of(scope_ids))

    async def _records_of(self, scope_ids: Sequence[str]) -> list[tuple[str, bytes]]:
        """The records of ``scope_ids``, each with its id; an id with no record is left out."""
        values = await self._redis_db.get_many([self._redis_key(i) for i in scope_ids])
        return [
            (scope_id, value)
            for scope_id, value in zip(scope_ids, values, strict=True)
            if value is not None and value != b""
        ]

    async def _opened(self, records: list[tuple[str, bytes]]) -> list[Scope]:
        """The scopes in ``records``, without those that do not open (see ``all()``)."""
        # On a thread: a sync pass starts here, and opening and parsing
        # thousands of records on the loop holds it for as long.
        scopes, unopened = await run_sync(_parse_scopes, self._keys, records)
        for error in unopened:
            logger.error(
                "{error}; scope {scope_id} is left out of this read of the scopes",
                error=str(error),
                scope_id=error.scope_id,
            )
        # Every reader computes the scopes' clone ids next (the sync pass, a
        # purge, the preload): their slow part is computed here, off the loop.
        await compute_clone_ids(scope.policy for scope in scopes)
        return scopes

    async def first(self, matches: Callable[[Scope], bool]) -> Scope | None:
        """A stored scope that ``matches`` accepts: the first one read, in no order of ids.

        The records are read a page of up to 1,000 at a time, and no page
        after the one that holds a match. None says that no stored scope
        matches, so it is returned only once every record was read, opened
        and parsed. A page that fails to be read raises, as in all().

        Args:
            matches: Called on the event loop with each scope read, its
                clone id computed.

        Returns:
            The scope, or None when no stored scope matches.

        Raises:
            ScopeRecordError: no scope that could be read matches, and this
                record could not be: it does not open, or is not a scope.
        """
        prefix = f"{self._prefix}:"
        unread: list[ScopeRecordError] = []
        async with aclosing(self._redis_db.scan_pages(f"{prefix}*")) as pages:
            async for page in pages:
                # No value: the scope was deleted since the SCAN named it (see all()).
                records = [
                    (_key_name(key)[len(prefix) :], value)
                    for key, value in page
                    if value is not None and value != b""
                ]
                scopes, page_unread = await run_sync(_parse_readable, self._keys, records)
                await compute_clone_ids(scope.policy for scope in scopes)
                for scope in scopes:
                    if matches(scope):
                        return scope
                unread += page_unread
        if unread:
            raise unread[0]
        return None

    async def ids(self) -> list[str]:
        """The id of every stored scope, sorted, from the names of the keys alone.

        No record is read. They are the ids of the scopes ``all()`` returns, read the same
        way (a SCAN of the scope keys), without reading and parsing each
        record.
        """
        prefix = f"{self._prefix}:"
        found = set()
        async for key in self._redis_db.scan_keys(f"{prefix}*", _IDS_SCAN_COUNT):
            found.add(key.decode()[len(prefix) :])
        return sorted(found)

    async def page(
        self, after: str | None, limit: int, allowed: Container[str] | None = None
    ) -> ScopePage:
        """Up to ``limit`` stored scopes, sorted by id, from the first id after ``after``.

        The ids come from the names of the keys (``ids()``), and only the
        records of the page are read. One that cannot be read is named in
        the page, with an ERROR that says why.

        Args:
            after: The id the page starts after, stored or not, or None for the first page.
            limit: How many ids to look at.
            allowed: The ids to keep to, or None for every stored scope.

        Returns:
            The page. A scope deleted while it is read is in neither list.
        """
        stored = await self.ids()
        start = 0 if after is None else bisect_right(stored, after)
        wanted = (
            scope_id
            for scope_id in islice(stored, start, None)
            if allowed is None or scope_id in allowed
        )
        # One more than the page holds, to know whether there is a next one.
        scope_ids = list(islice(wanted, limit + 1))
        is_last = len(scope_ids) <= limit
        scope_ids = scope_ids[:limit]

        records = await self._records_of(scope_ids)
        scopes, unread = await run_sync(_parse_readable, self._keys, records)
        if unread:
            logger.error(
                "{count} stored scope record(s) cannot be read, and are listed as "
                "unreadable; the first: {error}",
                count=len(unread),
                error=str(unread[0]),
            )
        await compute_clone_ids(scope.policy for scope in scopes)
        return ScopePage(
            scopes=scopes,
            unreadable=[error.scope_id for error in unread],
            next=None if is_last else scope_ids[-1],
        )

    async def get(self, scope_id: str) -> Scope:
        """The stored scope ``scope_id``, opened when sealed.

        Args:
            scope_id: The id of the scope.

        Returns:
            The scope.

        Raises:
            ScopeNotFoundError: no scope is stored under ``scope_id``.
            ScopeRecordError: a sealed record that does not open.
            ValidationError: the record is not a scope.
        """
        return await self.open_record(scope_id, await self.read_record(scope_id))

    async def read_record(self, scope_id: str) -> bytes:
        """The record of ``scope_id`` as Redis holds it, for ``open_record`` and ``put_over``.

        Args:
            scope_id: The id of the scope.

        Returns:
            The record, empty when no scope is stored under ``scope_id``.
        """
        return await self._redis_db.get(self._redis_key(scope_id)) or b""

    async def open_record(self, scope_id: str, record: bytes) -> Scope:
        """The scope in a record that ``read_record`` read.

        Args:
            scope_id: The id of the scope.
            record: What ``read_record`` returned for it.

        Returns:
            The scope.

        Raises:
            ScopeNotFoundError: ``record`` is empty: no scope was stored.
            ScopeRecordError: a sealed record that does not open.
            ValidationError: the record is not a scope.
        """
        if not record:
            raise ScopeNotFoundError(scope_id)
        scope = _parse_scope(self._keys, scope_id, record)
        # The policy route and a sync compute its clone id next.
        await compute_clone_ids([scope.policy])
        return scope

    async def get_many(self, scope_ids: Sequence[str]) -> dict[str, Scope]:
        """The stored scopes of ``scope_ids``, by id; an id with no record is left out.

        The records are read with RedisDB.get_many (a round trip per 1,000 ids) and parsed off the
        loop.

        Raises:
            ScopeRecordError: a sealed record that does not open, as get()
                raises: the reader asked for that scope, and leaving it out
                would read as deleted.
            ValidationError: a record that is not a scope.
        """
        records = await self._records_of(scope_ids)
        # On a thread, as all() does: hundreds of records opened and parsed
        # on the loop would hold it.
        found = await run_sync(_parse_found, self._keys, records)
        # As get() does, for every scope found at once.
        await compute_clone_ids(scope.policy for scope in found.values())
        return found

    async def put(self, scope: Scope) -> None:
        """Store ``scope``: sealed with OPAL_SCOPES_SECRETS_KEY when it is set, else as its JSON."""
        key = self._redis_key(scope.scope_id)
        if self._keys.sealing_key_id is None:
            await self._redis_db.set(key, scope)
            return
        await self._redis_db.set_text(key, self._sealed(scope))

    async def put_new(self, scope: Scope) -> bool:
        """Store ``scope`` as ``put`` does, but only while no scope is stored under its id.

        Args:
            scope: The scope to store.

        Returns:
            Whether it was stored. When False, read the scope again: another
            write stored one, or this one did and the reply was lost.
        """
        key = self._redis_key(scope.scope_id)
        if await self._redis_db.set_if_absent(key, self._record(scope)):
            return True
        if await self._redis_db.get(key) != b"":
            return False
        # An empty value is no scope to any reader, and must not keep one out.
        await self.put(scope)
        return True

    async def put_over(self, scope: Scope, record: bytes) -> bool:
        """Store ``scope`` as ``put`` does, but only over the record ``read_record`` read.

        Redis compares and stores in one step, so of two servers that read
        the same record, one stores its scope and the other gets False.

        Args:
            scope: The scope to store.
            record: What ``read_record`` returned for its id.

        Returns:
            Whether it was stored: False when the scope was stored or
            deleted since ``record`` was read.
        """
        [stored] = await self._redis_db.replace_many(
            [(self._redis_key(scope.scope_id), record, self._record(scope))]
        )
        return stored

    def _record(self, scope: Scope) -> str:
        """The record ``put`` stores for ``scope``."""
        return scope.model_dump_json() if self.sealing_key_id is None else self._sealed(scope)

    def _sealed(self, scope: Scope) -> str:
        return self._keys.seal(scope.scope_id, scope.model_dump_json().encode("utf-8"))

    async def delete(self, scope_id: str) -> None:
        """Delete the stored scope ``scope_id``; nothing happens when there is none.

        Args:
            scope_id: The id of the scope.
        """
        key = self._redis_key(scope_id)
        await self._redis_db.delete(key)

    def _redis_key(self, scope_id: str) -> str:
        return f"{self._prefix}:{scope_id}"


async def reseal_at_start(repository: ScopeRepository, *, refuse: bool) -> None:
    """Rewrite every stored scope record into the form the key settings ask for.

    As ``ScopeRepository.plan_reseal`` works it out, once per server: the preload in
    gunicorn's master runs it before the fork, and a leader runs it only in a
    process that no preload ran before (uvicorn alone).

    Without OPAL_SCOPES_SECRETS_KEY it logs a WARNING first: records are
    stored as written. A record sealed with a key the settings do not give
    stops the start when ``refuse`` is set, before any record is rewritten.
    A leader passes False: its worker has started, and stopping it would
    only start it again into the same refusal, so the same text goes out
    at ERROR, those records are left as stored, and every other record is
    rewritten. A record that does not open with its key is logged at ERROR
    and left as stored.

    Raises:
        StartRefusedError: with ``refuse``, a record sealed with a key the
            settings do not give; logged at ERROR first.
    """
    global _resealed_at_start  # noqa: PLW0603  # module state that tests set by name
    if _resealed_at_start:
        return
    key_id = repository.sealing_key_id
    if key_id is None:
        logger.warning(_NO_KEY_WARNING)
    plan = await repository.plan_reseal()
    if plan.unknown_keys:
        lost = _lost_keys(plan.unknown_keys)
        if refuse:
            refuse_to_start(f"Cannot start: {lost}.")
        logger.error("{lost}; until then those scopes are left out of every sync", lost=lost)
    for error in plan.unopened:
        logger.error("{error}; it is left as stored", error=str(error))
    rewritten, left = await repository.apply_reseal(plan)
    if rewritten:
        logger.info(
            "Rewrote {count} stored scope record(s) at start, {form}",
            count=rewritten,
            form=(
                f"as their JSON: {KEY_SETTING} is not set"
                if key_id is None
                else f"sealed with key {key_id!r} ({KEY_SETTING})"
            ),
        )
    if left:
        logger.info(
            "{count} stored scope record(s) changed after the start read them, "
            "and were left as written then",
            count=left,
        )
    _resealed_at_start = True
