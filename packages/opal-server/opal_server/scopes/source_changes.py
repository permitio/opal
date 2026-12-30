"""When the filters of a scope's source last changed, for the policy requests that come after it.

A policy request with a ``base_hash`` gets the difference between that commit and the head of the
scope's branch. The difference says nothing of a change of the scope's filters (the directories,
extensions, manifest and bundle_ignore of its source): a client that holds the head would get no
file the new filters let in, and would keep the files they leave out. So the time of each such
change is stored, and a request whose base is a commit from before it gets the whole policy.

A server cannot tell which filters a client's policy was made with, only the commit it was made of.
So a commit counts as one from before the change until it is dated more than a day after it, a day
being how far the clock of a committer may be ahead. On a branch with no new commits a client
therefore gets the whole policy at each request, which is more to send and never a wrong policy.

The times are the fields of one Redis hash, by scope id, never part of a scope's record. Deleting a
scope stores one too, as the scope may be stored again with other filters. The leader's orphan
sweep removes those of the scopes that have been gone for a week.
"""

import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error

if TYPE_CHECKING:
    from collections.abc import Container

    from opal_common.schemas.policy_source import GitPolicyScopeSource
    from opal_server.redis_utils import RedisDB

# The hash of the times: scope id -> whole seconds since the epoch, in decimal digits. A scope's
# record is stored under "permit.io/Scope:<scope id>", which no scan of the scopes takes this key
# for.
_FILTERS_KEY = "permit.io/ScopeFilterChanges"
# A stored value with more digits than this is no time in seconds. (int() raises on a number of
# some thousands of digits.)
_MAX_DIGITS = 18
# How far the clock of a committer may be ahead of the server's: a commit dated less than this
# after a change of the filters may have been made, and sent to a client, before it.
_COMMITTER_CLOCK_SECONDS = 86_400
# How long the time of a scope that is no longer stored is kept.
_GONE_SCOPE_SECONDS = 7 * 86_400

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
    filters = [
        sorted({str(Path(directory)) for directory in source.directories}),
        sorted(set(source.extensions)),
        sorted(set(source.bundle_ignore or ())),
        str(Path(source.manifest)),
    ]
    return hashlib.sha256(json.dumps(filters).encode()).hexdigest()


def is_from_before(commit_time: int | None, filters_changed_at: int) -> bool:
    """Whether a client may hold a commit's policy as filters since replaced made it.

    Args:
        commit_time: When the commit was made, in seconds since the epoch; None for one the clone
            does not have, whose time nobody knows.
        filters_changed_at: When the scope's filters last changed (``last_filter_change``).

    Returns:
        False only for a commit dated more than a day after the change.
    """
    return commit_time is None or commit_time <= filters_changed_at + _COMMITTER_CLOCK_SECONDS


def _seconds(value: bytes | None) -> int | None:
    """A stored time; None for a value that is none."""
    if value is None or not value.isdigit() or len(value) > _MAX_DIGITS:
        return None
    return int(value)


class SourceChanges:
    """The store of when the scopes' filters last changed, in Redis."""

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

    async def last_filter_change(self, scope_id: str) -> int | None:
        """When the filters of ``scope_id`` last changed.

        Read after the scope's record, for the reason ``note_filter_change`` gives.

        Args:
            scope_id: The scope to read the time of.

        Returns:
            The time in seconds since the epoch. None when no change is stored, and when Redis
            does not answer, which is logged once until it does: the request is then answered as
            one of a scope whose filters never changed.
        """
        try:
            value = await self._redis_db.hash_field(_FILTERS_KEY, scope_id)
        except Exception as error:  # noqa: BLE001  # whatever fails, the request is answered without it (logged)
            if not self._failing:
                self._failing = True
                logger.warning(
                    "Could not read from Redis when the filters of scopes last changed: {error}. "
                    "Until this worker can, a client that asks for its policy after such a change "
                    "may get only the difference between two commits, without the files the "
                    "change lets in or leaves out. It logs when it can again",
                    error=describe_error(error),
                )
            return None
        if self._failing:
            self._failing = False
            logger.info("Read from Redis again when the filters of scopes last changed")
        return _seconds(value)

    async def forget_gone_scopes(self, stored: Container[str]) -> None:
        """Remove the times older than a week of the scopes that are not in ``stored``.

        It raises what the Redis client raises.

        Args:
            stored: The ids of every stored scope.
        """
        oldest_kept = time.time() - _GONE_SCOPE_SECONDS
        async for page in self._redis_db.hash_pages(_FILTERS_KEY):
            gone: list[bytes] = []
            for field, value in page.items():
                changed_at = _seconds(value)
                if field.decode(errors="replace") not in stored and (
                    changed_at is None or changed_at < oldest_kept
                ):
                    gone += (field, value)
            if gone:
                await self._redis_db.run_script(_REMOVE_SCRIPT, _FILTERS_KEY, *gone)
