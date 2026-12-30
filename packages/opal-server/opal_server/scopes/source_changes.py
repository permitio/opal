"""When the source of a scope last changed, for the policy requests that come after it.

Its filters, which are its directories, extensions, manifest and bundle_ignore: a policy request
with a ``base_hash`` gets the difference between that commit and the head of the scope's branch.
The difference says nothing of a change of the filters: a client that holds the head would get no
file the new filters let in, and would keep the files they leave out. So the time of each such
change is stored, and a request whose base is a commit from before it gets the whole policy.

A server cannot tell which filters a client's policy was made with, only the commit it was made of.
So a commit counts as one from before the change until it is dated more than a day after it, a day
being how far the clock of a committer may be ahead. On a branch with no new commits a client
therefore gets the whole policy at each request, which is more to send and never a wrong policy.
Deleting a scope counts as a change of its filters, as it may be stored again with other ones.

Its place, which is the repository, the credentials and the branch: a server may still have the
branch as it was when the scope, or another one, was last on it. The rules of that commit may have
been replaced long ago. So the time the scope moved there is stored too, and a server that has not
fetched the branch since fetches it before it answers.

The times are the fields of two Redis hashes, never part of a scope's record. The leader's orphan
sweep removes those that no stored scope needs, once they are a week old.
"""

import functools
import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error

if TYPE_CHECKING:
    from collections.abc import Container

    from opal_common.schemas.policy_source import GitPolicyScopeSource
    from opal_server.redis_utils import RedisDB

# The hash of the times the filters changed: scope id -> whole seconds since the epoch, in decimal
# digits. A scope's record is stored under "permit.io/Scope:<scope id>", which no scan of the scopes
# takes this key, or the next one, for.
_FILTERS_KEY = "permit.io/ScopeFilterChanges"
# The hash of the times the scopes moved: move_field() -> the same. One field for each place a scope
# moved to, not one for each scope: of two PUTs of a scope at once, the one that is not stored in
# the end must not take the time of the other's move away.
_MOVES_KEY = "permit.io/ScopeMoves"
# A stored value with more digits than this is no time in seconds. (int() raises on a number of
# some thousands of digits.)
_MAX_DIGITS = 18
# How far the clock of a committer may be ahead of the server's: a commit dated less than this
# after a change of the filters may have been made, and sent to a client, before it.
_COMMITTER_CLOCK_SECONDS = 86_400
# How long a time that no stored scope needs is kept.
_KEPT_SECONDS = 7 * 86_400

# Removes each field ARGV[i] that still holds the value ARGV[i + 1]: one stored again since it was
# read stays. Sent twice, it removes the same.
_REMOVE_SCRIPT = """
for i = 1, #ARGV, 2 do
  if redis.call('HGET', KEYS[1], ARGV[i]) == ARGV[i + 1] then
    redis.call('HDEL', KEYS[1], ARGV[i])
  end
end
return 1
"""


def filters_fingerprint(source: GitPolicyScopeSource) -> str:
    """What tells the filters of ``source`` from others: equal ones let the same files through.

    Of the settings a bundle is made with, not of how they are written: the order of a list, a
    repeated entry and ``policies/`` for ``policies`` make no difference.

    Args:
        source: The source of a scope.

    Returns:
        A digest of its directories, extensions, manifest and bundle_ignore.
    """
    return _filters_digest(
        tuple(source.directories),
        tuple(source.extensions),
        tuple(source.bundle_ignore or ()),
        source.manifest,
    )


# A sync pass asks for that of every stored scope, on the event loop, and most have the same few.
@functools.lru_cache(maxsize=1024)
def _filters_digest(
    directories: tuple[str, ...],
    extensions: tuple[str, ...],
    bundle_ignore: tuple[str, ...],
    manifest: str,
) -> str:
    filters = [
        sorted({str(Path(directory)) for directory in directories}),
        sorted(set(extensions)),
        sorted(set(bundle_ignore)),
        str(Path(manifest)),
    ]
    return hashlib.sha256(json.dumps(filters).encode()).hexdigest()


def move_field(scope_id: str, source_id: str, branch: str) -> str:
    """The field that holds when a scope moved to a place.

    Args:
        scope_id: The scope.
        source_id: The clone its source is fetched into (``GitPolicyFetcher.source_id``), which
            tells the repository and the credentials.
        branch: The branch its source names.

    Returns:
        A digest of the place, then the scope id. Neither the branch nor what the source id is made
        of can be read from it.
    """
    place = hashlib.sha256(f"{source_id}\n{branch}".encode()).hexdigest()[:32]
    return f"{place}:{scope_id}"


def is_from_before(commit_time: int | None, filters_changed_at: int) -> bool:
    """Whether a client may hold a commit's policy as filters since replaced made it.

    Args:
        commit_time: When the commit was made, in seconds since the epoch; None for one the clone
            does not have, whose time nobody knows.
        filters_changed_at: When the scope's filters last changed (``LastChanges``).

    Returns:
        False only for a commit dated more than a day after the change.
    """
    return commit_time is None or commit_time <= filters_changed_at + _COMMITTER_CLOCK_SECONDS


def _seconds(value: bytes | None) -> int | None:
    """A stored time; None for a value that is none."""
    if value is None or not value.isdigit() or len(value) > _MAX_DIGITS:
        return None
    return int(value)


class LastChanges(NamedTuple):
    """When the source of a scope last changed, in seconds since the epoch.

    Each is None when no such change is stored.
    """

    #: Its filters.
    filters_at: int | None = None
    #: The repository, the credentials or the branch: when it got those it has now.
    moved_at: int | None = None


class SourceChanges:
    """The store of when the scopes' sources last changed, in Redis."""

    def __init__(self, redis_db: RedisDB) -> None:
        """Read and write the times in ``redis_db``, where the scopes are stored."""
        self._redis_db = redis_db
        self._failing = False

    async def note_filter_change(self, scope_id: str) -> None:
        """Store that the filters of ``scope_id`` change now.

        Called before the scope is stored with its new filters, or deleted: a policy request that
        reads the new record then finds the time too. A change that is not stored after all costs
        the scope's clients whole policies where a difference would do. It raises what the Redis
        client raises.

        Args:
            scope_id: The scope whose filters change.
        """
        await self._redis_db.set_hash_field(_FILTERS_KEY, scope_id, str(int(time.time())))

    async def note_move(self, moved_to: str) -> None:
        """Store that a scope moves now.

        Called before the scope is stored with its new source, for the reason
        ``note_filter_change`` gives. A move that is not stored after all leaves a time that fits no
        stored scope, or the one of a scope that is there already, whose clients then wait for one
        more fetch. It raises what the Redis client raises.

        Args:
            moved_to: The ``move_field`` of the scope and its new place.
        """
        await self._redis_db.set_hash_field(_MOVES_KEY, moved_to, str(int(time.time())))

    async def last_changes(self, scope_id: str, moved_to: str) -> LastChanges:
        """When the source of ``scope_id`` last changed, read in one round trip.

        Read after the scope's record, for the reason ``note_filter_change`` gives.

        Args:
            scope_id: The scope to read the times of.
            moved_to: The ``move_field`` of the scope and the place its record names.

        Returns:
            The times. While Redis does not answer, which is logged once until it does, the filters
            count as changed now: they may have, and the whole policy is never a wrong one. No move
            is known then. The clients of a scope that did move are told once its branch is fetched.
            A move dated later than now, by a server whose clock is ahead, counts as one of now: it
            is compared with this server's fetches, and none would count as one since.
        """
        try:
            filters_at, moved_at = await self._redis_db.hash_fields(
                [(_FILTERS_KEY, scope_id), (_MOVES_KEY, moved_to)]
            )
        except Exception as error:  # noqa: BLE001  # whatever fails, the request is answered without them (logged)
            if not self._failing:
                self._failing = True
                logger.warning(
                    "Could not read from Redis when the sources of scopes last changed: {error}. "
                    "Until this worker can, each client that asks for its policy gets the whole "
                    "of it, not the difference between two commits, and one of a scope that was "
                    "just moved gets the branch as this server last fetched it. It logs when it "
                    "can again",
                    error=describe_error(error),
                )
            return LastChanges(filters_at=int(time.time()))
        if self._failing:
            self._failing = False
            logger.info("Read from Redis again when the sources of scopes last changed")
        moved = _seconds(moved_at)
        if moved is not None:
            moved = min(moved, int(time.time()))
        return LastChanges(_seconds(filters_at), moved)

    async def forget_gone_scopes(self, stored: Container[str], places: Container[str]) -> None:
        """Remove the times older than a week that no stored scope needs.

        It raises what the Redis client raises.

        Args:
            stored: The ids of every stored scope.
            places: The ``move_field`` of every stored scope and its place.
        """
        oldest_kept = time.time() - _KEPT_SECONDS
        for key, needed in ((_FILTERS_KEY, stored), (_MOVES_KEY, places)):
            async for page in self._redis_db.hash_pages(key):
                gone: list[bytes] = []
                for field, value in page.items():
                    changed_at = _seconds(value)
                    if field.decode(errors="replace") not in needed and (
                        changed_at is None or changed_at < oldest_kept
                    ):
                        gone += (field, value)
                if gone:
                    await self._redis_db.run_script(_REMOVE_SCRIPT, key, *gone)
