"""The list, in Redis, of the branches that a server lacks and wants a copy of the policy of.

A new server cannot tell a branch that was deleted from its repository from one that never was
there. It puts both on the list, and a server whose clone has such a branch makes the copy
(policy_copies), once its own check of the repository shows that the branch is lost.

The list is the hash ``permit.io/PolicyCopiesWanted``: a field for each branch, named by its
branch_id, with when it was last asked for (epoch seconds). A branch is on it for an hour after
that, and the hash ends an hour after the last one was asked for.
"""

import hashlib
import re
import time
from typing import TYPE_CHECKING

import pygit2
from opal_server.git_cli import clone_id_problem
from opal_server.git_fetcher import RepoInterface, fetch_mark_after

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

    from opal_server.redis_utils import RedisDB

_WANTED_KEY = "permit.io/PolicyCopiesWanted"
_WANTED_SECONDS = 3600
# How many branches one script puts on the list.
_LOT = 1000

_TIME_RE = re.compile(rb"[0-9]{1,15}")

# Puts the fields ARGV[3] and on in the hash, each with the value ARGV[1], and has the hash end in
# ARGV[2] seconds. One script, so that a server that dies leaves no hash without an end.
_ASK_SCRIPT = """
for i = 3, #ARGV do
  redis.call('HSET', KEYS[1], ARGV[i], ARGV[1])
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""


def branch_id(source_id: str, branch: str) -> str:
    """What names a branch of a clone in Redis: a digest, as scope records are stored sealed."""
    return hashlib.sha256(f"{source_id}\0{branch}".encode()).hexdigest()


class WantedCopies:
    """The list: the ids of branches (branch_id)."""

    def __init__(self, redis_db: RedisDB) -> None:
        """Hold the Redis of the list.

        Args:
            redis_db: The Redis that every server stores its scopes in.
        """
        self._db = redis_db

    async def read(self) -> dict[str, bytes]:
        """Read the list, and take off what was not asked for within the last hour.

        Returns:
            The branches, each with a value that is another one once it is asked for again.
        """
        since = time.time() - _WANTED_SECONDS
        wanted: dict[str, bytes] = {}
        old: list[bytes] = []
        async for page in self._db.hash_pages(_WANTED_KEY):
            for field, asked_at in page.items():
                if _TIME_RE.fullmatch(asked_at) and int(asked_at) > since:
                    wanted[field.decode(errors="replace")] = asked_at
                else:
                    old.append(field)
        if old:
            await self._db.delete_hash_fields(_WANTED_KEY, old)
        return wanted

    async def ask_for(self, branch_ids: Collection[str]) -> bool:
        """Put branches on the list, or renew when they were asked for; False for none at all."""
        ids = tuple(branch_ids)
        now = int(time.time())
        for start in range(0, len(ids), _LOT):
            lot = ids[start : start + _LOT]
            await self._db.run_script(_ASK_SCRIPT, _WANTED_KEY, now, _WANTED_SECONDS, *lot)
        return bool(ids)

    async def take_off(self, branch_ids: Collection[str]) -> None:
        """Take branches off the list: there is a copy, or the repository has them again."""
        if branch_ids:
            await self._db.delete_hash_fields(_WANTED_KEY, branch_ids)


def branches_in(clone: Path, branches: Collection[str]) -> frozenset[str] | None:
    """Those of ``branches`` that a clone has; None when it cannot be served; blocking.

    Args:
        clone: The clone's directory, which may be missing.
        branches: The branches to look for.
    """
    try:
        if clone_id_problem(clone) is not None:
            return None
        repo = pygit2.Repository(str(clone))
    except OSError, pygit2.GitError:
        return None
    try:
        return frozenset(b for b in branches if RepoInterface.has_remote_branch(repo, b, "origin"))
    finally:
        repo.free()


def branches_not_brought(clone: Path, branches: Collection[str], since: float) -> frozenset[str]:
    """Those of ``branches`` that a fetch or clone asked for, and that did not come; blocking.

    None of a clone whose fetch failed: that a host is down says nothing about a branch.

    Args:
        clone: The clone's directory, which may be missing.
        branches: The branches it is to have.
        since: Only a fetch that started since then counts (epoch seconds).
    """
    held = branches_in(clone, branches)
    if held is None:
        return frozenset()
    lacking = frozenset(branches) - held
    return frozenset(b for b in lacking if fetch_mark_after(clone, b, since) is True)
