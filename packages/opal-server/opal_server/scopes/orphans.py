"""The orphan sweep: every SCOPES_ORPHAN_SWEEP_INTERVAL seconds, the scopes
leader removes the scope clones in BASE_DIR's git_sources that no stored
scope uses.

A clone stops being used when its scopes are deleted while the purge
broadcast is lost, when a scope's source moves to another URL, branch shard
or credentials (a rotated token or key makes a new clone), and at the
upgrade to this release, whose clone ids differ for sources with
credentials. Nothing else removes such a clone from disk.

Every interval, the first one an interval after the leader starts, one look:

1. List the clones: the real directories named like a source id
   (``SOURCE_ID_RE``). Symlinks and every other name (lock files, hung-op
   markers, host-key records, ``.libgit2-home``, directories a clone is
   being made in) are neither counted nor removed.
2. Read the store, and keep the clones its scopes map to
   (``GitPolicyFetcher.source_id``). Refuse when the store lists no scope at
   all, or when more than SCOPES_ORPHAN_SWEEP_MAX_SHARE of the clones are
   unused: an empty or wrong store looks the same as one whose scopes were
   deleted.
3. A clone unused at two looks at least an interval apart, with no look in
   between finding it used, goes, at most 16 per look, the longest unused
   first. Right before, holding its lock_source, the store is read again: a
   scope stored since that uses it keeps it, as does one a branch of the
   clone names (``refs/heads/scopes/<id>``) that maps to it. A clone a task
   of this process holds (lock_source, a git op in flight) or a git op of
   another process holds (its lock, the repack lock) is kept for the next
   look.

A refused look, or one that cannot read the store or the clones, forgets
every sighting. The sightings live in this process's memory, on the
monotonic clock: a restart or a new leader starts over, which delays a
removal and never hastens one.
"""

import asyncio
import math
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Set

from opal_common.async_utils import run_sync
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    SOURCE_ID_RE,
    GitPolicyFetcher,
    reclaim_clone_dir_unless_busy,
    source_busy,
)
from opal_server.scopes.scope_repository import ScopeNotFoundError

# Removals (and failed attempts) per look: a look that finds many clones
# unused at once spreads their removal over several.
_MAX_REMOVALS_PER_SWEEP = 16
# The local branches a scope's syncs keep in its clone (local_branch_name).
_SCOPE_BRANCH_PREFIXES = ("refs/heads/scopes/", "refs/heads/scopes-hex/")


def orphan_sweep_interval() -> float:
    """SCOPES_ORPHAN_SWEEP_INTERVAL, or 0 (off) unless positive and finite."""
    try:
        value = float(opal_server_config.SCOPES_ORPHAN_SWEEP_INTERVAL)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def orphan_sweep_max_share() -> float:
    """SCOPES_ORPHAN_SWEEP_MAX_SHARE read as 0 to 1; not a number is 0."""
    try:
        value = float(opal_server_config.SCOPES_ORPHAN_SWEEP_MAX_SHARE)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(value):
        return 0.0
    return min(1.0, max(0.0, value))


@dataclass(frozen=True)
class SweepOutcome:
    """What one look did.

    Attributes:
        outcome: ``removed``, ``nothing``, ``refused``, ``store_error``,
            ``store_inconsistent`` or ``disk_error``.
        counted: The clones counted.
        unused: Those no stored scope uses.
        removed: Those removed.
        busy: Those kept because something held them.
        used_again: Those kept because a scope stored since the look's read
            of the store uses them.
        waiting: Those unused for less than an interval so far.
    """

    outcome: str
    counted: int = 0
    unused: int = 0
    removed: int = 0
    busy: int = 0
    used_again: int = 0
    waiting: int = 0


class _Undecided(Exception):
    """A look that decides nothing: ``outcome`` says why."""

    def __init__(self, outcome: str, why: str) -> None:
        super().__init__(why)
        self.outcome = outcome


def _counted_clones(clones: Path) -> Set[str]:
    """The names like a source id of the real directories in ``clones``; none
    when it is not there yet.

    Raises:
        OSError: ``clones`` cannot be listed.
    """
    found: Set[str] = set()
    try:
        with os.scandir(clones) as entries:
            for entry in entries:
                if SOURCE_ID_RE.match(entry.name) and entry.is_dir(
                    follow_symlinks=False
                ):
                    found.add(entry.name)
    except FileNotFoundError:
        pass
    return found


def _clone_of(scope: Scope) -> Optional[str]:
    """The source id of the clone a scope uses; None for no git source."""
    if not isinstance(scope.policy, GitPolicyScopeSource):
        return None
    return GitPolicyFetcher.source_id(scope.policy)


def _scope_ids_in_clone(clone: Path) -> Set[str]:
    """The scope ids the clone's local branches name, loose or packed: each as
    written and, for a ``scopes-hex/`` branch or one whose name is hex, decoded
    too.

    Nothing through a symlink; a clone whose refs cannot be read names
    none.
    """
    git_dir = clone / ".git"
    names: Set[str] = set()
    try:
        with open(git_dir / "packed-refs", encoding="utf-8", errors="replace") as f:
            for line in f:
                ref = line.rstrip("\n").partition(" ")[2]
                for prefix in _SCOPE_BRANCH_PREFIXES:
                    if ref.startswith(prefix):
                        names.add(ref[len(prefix) :])
    except OSError:
        pass
    for prefix in _SCOPE_BRANCH_PREFIXES:
        loose = git_dir / prefix.rstrip("/")
        try:
            real = stat.S_ISDIR(os.lstat(loose).st_mode)
        except OSError:
            real = False
        if not real:
            continue
        for root, _, files in os.walk(loose, followlinks=False):
            for name in files:
                names.add(os.path.relpath(os.path.join(root, name), loose))
    ids = set(names)
    for name in names:
        try:
            ids.add(bytes.fromhex(name).decode("utf-8"))
        except ValueError:
            continue
    return ids


async def _bounded(read):
    """``read`` bounded by SCOPES_STORE_READ_TIMEOUT (0 or less: no bound), as
    every store read taken under a source's lock_source is.

    Raises:
        _Undecided: the read timed out.
    """
    timeout = opal_server_config.SCOPES_STORE_READ_TIMEOUT
    if timeout <= 0:
        return await read
    try:
        return await asyncio.wait_for(read, timeout=timeout)
    except asyncio.TimeoutError:
        raise _Undecided(
            "store_error", f"reading the scopes took more than {timeout}s"
        ) from None


class OrphanCloneSweeper:
    """The leader's orphan sweep over BASE_DIR's git_sources (see the module
    docstring).

    Args:
        base_dir: BASE_DIR.
        scopes: The scope store (a ScopeRepository).
        clock: The monotonic clock the looks and sightings are dated with.
    """

    def __init__(
        self,
        base_dir: Path,
        scopes,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clones = GitPolicyFetcher.base_dir(base_dir)
        self._scopes = scopes
        self._clock = clock
        # source id -> when a look first found it unused, since none found it used.
        self._first_seen: Dict[str, float] = {}

    async def run(self) -> None:
        """Look every SCOPES_ORPHAN_SWEEP_INTERVAL seconds (on), the first one
        an interval after the start, until cancelled.

        A look that fails is logged and forgets every sighting.
        """
        interval = orphan_sweep_interval()
        logger.info(
            "Orphan sweep: looking for scope clones no stored scope uses in {path} "
            "every {interval:.0f}s, refusing while more than {share:.0%} of them "
            "are unused",
            path=str(self._clones),
            interval=interval,
            share=orphan_sweep_max_share(),
        )
        last = self._clock()
        while True:
            # A whole interval by the sightings' clock: a timer that fires a
            # little early would otherwise put every removal off by a look.
            while (left := last + interval - self._clock()) > 0:
                await asyncio.sleep(left)
            last = self._clock()
            try:
                await self.sweep_once(interval)
            except Exception:
                self._first_seen.clear()
                logger.exception("Orphan sweep failed; it forgot what it saw")

    async def sweep_once(self, interval: float) -> SweepOutcome:
        """One look; see the module docstring."""
        try:
            outcome = await self._look(interval)
        except _Undecided as e:
            self._first_seen.clear()
            outcome = SweepOutcome(outcome=e.outcome)
            logger.warning(
                "Orphan sweep: {outcome}: nothing removed, and every sighting "
                "forgotten: {why}",
                outcome=e.outcome,
                why=str(e),
            )
        else:
            metrics.gauge("opal_server.scopes.orphan_clone_dirs", outcome.unused)
        metrics.increment(
            "opal_server.scopes.orphan_sweep", tags={"outcome": outcome.outcome}
        )
        logger.info(
            "Orphan sweep: {counted} clone dirs, {unused} unused, {removed} removed, "
            "outcome {outcome} ({busy} kept busy, {used_again} used again, "
            "{waiting} waiting for a second sighting)",
            counted=outcome.counted,
            unused=outcome.unused,
            removed=outcome.removed,
            outcome=outcome.outcome,
            busy=outcome.busy,
            used_again=outcome.used_again,
            waiting=outcome.waiting,
        )
        return outcome

    async def _look(self, interval: float) -> SweepOutcome:
        try:
            counted = await run_sync(_counted_clones, self._clones)
        except OSError as e:
            raise _Undecided("disk_error", f"cannot list {self._clones}: {e!r}")
        if not counted:
            self._first_seen.clear()
            return SweepOutcome(outcome="nothing")
        scopes = await self._read_scopes()
        used = {source_id for source_id in map(_clone_of, scopes) if source_id}
        unused = counted - used
        self._refuse_unless_vouched(scopes, counted, unused)
        now = self._clock()
        for source_id in list(self._first_seen):
            if source_id not in unused:
                del self._first_seen[source_id]
        for source_id in unused:
            self._first_seen.setdefault(source_id, now)
        due = sorted(
            (s for s, seen in self._first_seen.items() if now - seen >= interval),
            key=lambda s: (self._first_seen[s], s),
        )
        waiting = len(unused) - len(due)
        tally = {"removed": 0, "busy": 0, "used": 0}
        for source_id in due[:_MAX_REMOVALS_PER_SWEEP]:
            result = await self._reclaim(source_id, now)
            if result is not None:
                tally[result] += 1
        return SweepOutcome(
            outcome="removed" if tally["removed"] else "nothing",
            counted=len(counted),
            unused=len(unused),
            removed=tally["removed"],
            busy=tally["busy"],
            used_again=tally["used"],
            waiting=waiting,
        )

    def _refuse_unless_vouched(
        self, scopes: Sequence[Scope], counted: Set[str], unused: Set[str]
    ) -> None:
        """Refuse the look when the store cannot vouch for its clones: it lists
        no scope at all, or more than SCOPES_ORPHAN_SWEEP_MAX_SHARE of the
        clones are unused.

        Raises:
            _Undecided: refused.
        """
        most = orphan_sweep_max_share()
        share = len(unused) / len(counted)
        if not scopes and most < 1.0:
            why = f"the scope store lists no scope at all, beside {len(counted)} clones"
        elif share > most:
            why = (
                f"{len(unused)} of {len(counted)} scope clones ({share:.0%}) are used "
                "by no stored scope, more than OPAL_SCOPES_ORPHAN_SWEEP_MAX_SHARE "
                f"({most:.0%})"
            )
        else:
            return
        metrics.gauge("opal_server.scopes.orphan_clone_dirs", len(unused))
        raise _Undecided(
            "refused",
            f"{why}. A store that lost its scopes, or a server pointed at another "
            "store, looks like this; once the store is right again, or with the "
            "setting raised when they really are unused, the sweep goes on",
        )

    async def _read_scopes(self) -> Sequence[Scope]:
        """Every stored scope.

        Raises:
            _Undecided: the store failed.
        """
        try:
            return await self._scopes.all()
        except Exception as e:
            raise _Undecided("store_error", f"reading the scopes failed: {e!r}")

    async def _user_of(self, source_id: str) -> Optional[str]:
        """The id of a scope stored now whose clone ``source_id`` is: from a
        fresh listing of the store, else (a scope that listing missed) from the
        scope ids the clone's own branches name. For the holder of the clone's
        lock_source, which every sync of it takes.

        Raises:
            _Undecided: the store failed, or a scope the clone's branches
                name is stored and maps to it although the listing missed
                it.
        """
        scopes = await self._read_scopes()
        for scope in scopes:
            if _clone_of(scope) == source_id:
                return scope.scope_id
        listed = {scope.scope_id for scope in scopes}
        named = await run_sync(_scope_ids_in_clone, self._clones / source_id)
        for scope_id in sorted(named - listed):
            try:
                scope = await self._scopes.get(scope_id)
            except ScopeNotFoundError:
                continue
            except Exception as e:
                raise _Undecided(
                    "store_error", f"reading scope {scope_id} failed: {e!r}"
                )
            if _clone_of(scope) == source_id:
                raise _Undecided(
                    "store_inconsistent",
                    f"scope {scope_id}, which a branch of scope clone {source_id} "
                    "names, is stored and uses it, but the listing of the store "
                    "missed it",
                )
        return None

    async def _reclaim(self, source_id: str, now: float) -> Optional[str]:
        """Remove one unused clone: "removed", "busy", "used" (a scope stored
        since the look uses it), or None when it was gone already.

        Raises:
            _Undecided: the store read before the removal failed or was
                incomplete.
        """
        if source_busy(source_id):
            return self._kept_busy(source_id, "a sync or a git op of it runs")
        path = str(self._clones / source_id)
        # Not busy: lock_source is taken without waiting, so nothing of this
        # process starts on the clone in between. A scope stored before the
        # read below is found by it; one stored later has its sync wait for
        # this lock, and that sync clones afresh.
        async with GitPolicyFetcher.lock_source(source_id):
            minted = GitPolicyFetcher.repo_locks.get(source_id)
            try:
                user = await _bounded(self._user_of(source_id))
                if user is not None:
                    self._first_seen.pop(source_id, None)
                    logger.warning(
                        "Orphan sweep: keeping scope clone {source_id}: it is used "
                        "by scope {scope_id}, stored since the look read the store",
                        source_id=source_id,
                        scope_id=user,
                    )
                    return "used"
                # Nothing of this process uses the clone: what it cached of
                # it goes first, its pygit2 handle with the packs it maps.
                GitPolicyFetcher.forget_repo(path)
                GitPolicyFetcher.repos_last_fetched.pop(source_id, None)
                GitPolicyFetcher.forget_source_backoff(source_id)
                GitPolicyFetcher.forget_repack_due(source_id)
                try:
                    reclaimed = await run_sync(reclaim_clone_dir_unless_busy, path)
                except OSError as e:
                    logger.warning(
                        "Orphan sweep: could not remove scope clone {source_id}, "
                        "trying again at the next look: {err!r}",
                        source_id=source_id,
                        err=e,
                    )
                    return "busy"
            finally:
                # No repo_locks entry for a source no scope uses.
                if GitPolicyFetcher.repo_locks.get(source_id) is minted:
                    GitPolicyFetcher.repo_locks.pop(source_id, None)
        if reclaimed is None:
            self._first_seen.pop(source_id, None)
            return None
        if not reclaimed:
            return self._kept_busy(source_id, "a repack or a git op holds its lock")
        unused_since = self._first_seen.pop(source_id, now)
        metrics.increment("opal_server.scopes.orphan_clone_removed")
        logger.info(
            "Orphan sweep: removed scope clone {source_id}, which no stored scope "
            "has used for at least {seconds:.0f}s",
            source_id=source_id,
            seconds=now - unused_since,
        )
        return "removed"

    def _kept_busy(self, source_id: str, why: str) -> str:
        logger.info(
            "Orphan sweep: keeping scope clone {source_id} for now: {why}",
            source_id=source_id,
            why=why,
        )
        return "busy"
