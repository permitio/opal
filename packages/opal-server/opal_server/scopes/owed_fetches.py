"""What the scopes leader still has to fetch: clones it could not, and commits no fetch brought.

A refresh asks once. When its fetch fails (the host does not answer, a timeout, no git slot free),
nothing else asks again before the next refresh or sync pass, and the scopes on its branch keep
their old policy. So the clone goes on this list, and one fetch of every branch that is owed there
is tried again until it works.

A fetch can also work and not bring the commit it was for, from a Git host that answers from a
copy that is behind. That commit is looked for again for a while (``want``).

A policy request can also be refused for want of a fetch that nothing is about to run, and a
refresh can end before its fetch, when the store cannot be read. The branch goes on the list too
(``need``).

Not on the list: a fetch that fails until somebody repairs something, such as a refused key.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from opal_server.scopes.owed import retry_delay

if TYPE_CHECKING:
    from collections.abc import Collection, Container, Mapping

# Seconds for which a failed fetch is tried again at retry_delay's pace. From then on the
# source's failure backoff says when.
RETRY_TIME = 24 * 3600.0

# Seconds between two fetches of a clone that look for a commit, and for how long it is looked for.
SEARCH_PACE = 30.0
SEARCH_TIME = 600.0

# How many commits are looked for in a clone at once: past it, the one asked for first is given up.
_MOST_WANTED = 20


class WantedCommit(NamedTuple):
    """A commit that a branch should have, and no fetch brought yet."""

    branch: str
    commit: str
    # The branch's head as the search began. Once it moved, the search is over.
    head: str


@dataclass(slots=True)
class _Clone:
    """One clone on the list."""

    host: str
    # When its fetches began to fail, and when it is tried next.
    since: float
    due: float
    # The branches a fetch that failed was to bring, or that need one, and whether a refresh or a
    # policy request asked for the branch (or only a sync pass or the remote check did).
    branches: dict[str, bool] = field(default_factory=dict)
    # Each commit that is looked for, and when that ends.
    wanted: dict[WantedCommit, float] = field(default_factory=dict)
    failures: int = 0
    running: bool = False
    # Of the run under way: the branches the remote check found behind meanwhile, which the run's
    # fetch may have read before their new commits, and whether a fetch worked.
    found_meanwhile: set[str] = field(default_factory=set)
    worked: bool = False


@dataclass(slots=True)
class _SilentHost:
    """A host none of whose clones could be fetched since one of them failed."""

    due: float = 0.0
    failures: int = 1


class OwedFetches:
    """The clones that are to be fetched again, each with the time of its next try.

    Syncs report to the list: ``failed``, ``brought`` and ``want``. So does the remote check:
    ``behind``. And ``need`` is for a fetch that something waits for and nobody began. One
    reader takes the clones as they come due (``next_clone``), asks what to fetch (``asks``), and
    says when it is done (``run_ended``). A clone is on the list once, and tried by one fetch at
    a time.

    While a host does not answer, one of its clones is tried at a time, in turn: each try waits
    for its whole timeout, and the others would wait beside it for the same host.

    Used on one event loop, by one reader; no method but ``next_clone`` waits.
    """

    def __init__(self) -> None:
        self._clones: dict[str, _Clone] = {}
        self._silent: dict[str, _SilentHost] = {}
        self._changed = asyncio.Event()

    def __len__(self) -> int:
        return len(self._clones)

    def __contains__(self, source_id: object) -> bool:
        return source_id in self._clones

    def failed(
        self, source_id: str, host: str, branches: Collection[str], *, refreshed: bool
    ) -> bool:
        """Note that a fetch failed which may work when it is tried again.

        Args:
            source_id: The clone's.
            host: The host it is fetched from.
            branches: The branches the fetch was for.
            refreshed: A refresh asked for them, or a policy request did, and not a sync pass.

        Returns:
            Whether the clone had no failed fetch on the list before.
        """
        clone = self._on_the_list(source_id, host)
        first = not clone.branches
        if first:
            clone.since, clone.failures = _now(), 1
            clone.due = min(clone.due, _now() + retry_delay(1))
        for branch in branches:
            clone.branches[branch] = clone.branches.get(branch, False) or refreshed
        self._silent.setdefault(host, _SilentHost())
        self._changed.set()
        return first

    def behind(
        self, source_id: str, host: str, branches: Mapping[str, bool], *, due_now: bool = False
    ) -> bool:
        """Note that a remote, which just answered, has other commits than its clone.

        The host's clones are not held back for it any more. One that is on the list for a failed
        fetch keeps its pace, since a fetch can fail although the remote answers.

        Args:
            source_id: The clone's.
            host: The host it is fetched from.
            branches: The branches to fetch, if any, each with whether a refresh asked for it.
            due_now: What made the clone's fetches fail is over: its next try does not wait.

        Returns:
            Whether one of the branches was not on the list before.
        """
        self._silent.pop(host, None)
        self._changed.set()
        clone = self._on_the_list(source_id, host) if branches else self._clones.get(source_id)
        if clone is None:
            return False
        if branches and not clone.branches:
            clone.since, clone.failures, clone.due = _now(), 0, _now()
        if due_now:
            clone.due = _now()
        new = not branches.keys() <= clone.branches.keys()
        for branch, refreshed in branches.items():
            clone.branches[branch] = clone.branches.get(branch, False) or refreshed
        if clone.running:
            clone.found_meanwhile.update(branches)
        return new

    def need(self, source_id: str, host: str, branch: str) -> None:
        """Have a branch fetched that needs it, unless a fetch comes first.

        A policy request was refused for it, and asked for a fetch itself, which mostly runs before
        this one is due and settles it (``brought``). Or a refresh or an announcement of a commit
        ended before its fetch. A clone that is on the list for a failed fetch keeps its pace.

        Args:
            source_id: The clone's.
            host: The host it is fetched from.
            branch: The branch.
        """
        clone = self._on_the_list(source_id, host)
        if not clone.branches:
            clone.since, clone.failures = _now(), 0
            clone.due = min(clone.due, _now() + retry_delay(1))
        clone.branches[branch] = True
        self._changed.set()

    def want(self, source_id: str, host: str, wanted: WantedCommit) -> bool:
        """Look for a commit which the last fetch of its branch did not bring.

        Returns:
            Whether it was not looked for before.
        """
        clone = self._on_the_list(source_id, host)
        if wanted in clone.wanted:
            return False
        clone.wanted[wanted] = _now() + SEARCH_TIME
        if len(clone.wanted) > _MOST_WANTED:
            del clone.wanted[next(iter(clone.wanted))]
        self._changed.set()
        return True

    def wanted(self, source_id: str) -> list[WantedCommit]:
        """The commits that are looked for in a clone."""
        clone = self._clones.get(source_id)
        return [] if clone is None else list(clone.wanted)

    def found(self, source_id: str, wanted: WantedCommit) -> None:
        """Stop looking for a commit: the branch has it, or moved to another head."""
        clone = self._clones.get(source_id)
        if clone is not None:
            clone.wanted.pop(wanted, None)
            self._settle(source_id)

    def brought(self, source_id: str, host: str, asked: Collection[str] | None) -> frozenset[str]:
        """Note that a fetch worked, whoever asked for it.

        A branch that the remote check found behind during the clone's run stays on the list for
        one more fetch: this one may have read it before the commit that the check saw.

        Args:
            source_id: The clone's.
            host: The host it was fetched from, which is not silent any more.
            asked: The branches it asked for, which brings every branch whose name starts with
                one of them too; None for all.

        Returns:
            The branches it brought that a failed refresh had asked for.
        """
        if self._silent.pop(host, None) is not None:
            self._changed.set()
        clone = self._clones.get(source_id)
        if clone is None:
            return frozenset()
        starts = ("",) if asked is None else tuple(asked)
        brought = [branch for branch in clone.branches if branch.startswith(starts)]
        refreshed = frozenset(branch for branch in brought if clone.branches.pop(branch))
        clone.branches |= dict.fromkeys(clone.found_meanwhile.intersection(brought), False)
        clone.worked = clone.running
        self._settle(source_id)
        return refreshed

    def only_a_pass_asked(self, source_id: str, branch: str) -> bool:
        """Whether a sync pass or the remote check had a branch fetched, and no refresh."""
        clone = self._clones.get(source_id)
        return clone is not None and clone.branches.get(branch) is False

    def drop(self, source_id: str) -> None:
        """Take a clone off the list: no stored scope uses it, or somebody has to repair it."""
        clone = self._clones.pop(source_id, None)
        if clone is not None:
            self._forget_an_unused_host(clone.host)

    async def next_clone(self) -> str:
        """Wait for a clone that is due, and start its run.

        Returns:
            The clone's source id, for ``asks`` and ``run_ended``.
        """
        while True:
            self._changed.clear()
            due, source_id = self._next()
            if source_id is not None and due <= _now():
                self._clones[source_id].running = True
                return source_id
            try:
                async with asyncio.timeout_at(None if source_id is None else due):
                    await self._changed.wait()
            except TimeoutError:
                continue

    def asks(self, source_id: str, stored: Container[str]) -> list[str]:
        """The branches a clone's run is to fetch, those a refresh asked for first.

        Args:
            source_id: The clone's.
            stored: The branches stored scopes are on. What was owed for others is forgotten.
        """
        clone = self._clones.get(source_id)
        if clone is None:
            return []
        clone.branches = {b: r for b, r in clone.branches.items() if b in stored}
        clone.wanted = {w: end for w, end in clone.wanted.items() if w.branch in stored}
        by_refresh = sorted(clone.branches, key=lambda branch: not clone.branches[branch])
        return list(dict.fromkeys([*by_refresh, *(w.branch for w in clone.wanted)]))

    def past_retry_time(self, source_id: str) -> bool:
        """Whether a clone's fetches have failed for longer than RETRY_TIME."""
        clone = self._clones.get(source_id)
        return clone is not None and bool(clone.branches) and _now() - clone.since > RETRY_TIME

    def run_ended(self, source_id: str, *, wait: float = 0.0) -> list[WantedCommit]:
        """End a clone's run, and put off what it did not settle.

        Args:
            source_id: The clone's.
            wait: The least number of seconds to its next try.

        Returns:
            The commits that were looked for long enough, and are given up.
        """
        self._changed.set()
        clone = self._clones.get(source_id)
        if clone is None:
            return []
        clone.running = False
        clone.found_meanwhile.clear()
        worked, clone.worked = clone.worked, False
        now = _now()
        given_up = [wanted for wanted, end in clone.wanted.items() if end <= now]
        for wanted in given_up:
            del clone.wanted[wanted]
        if clone.branches:
            if worked:
                clone.since, clone.failures = now, 0
            clone.failures += 1
            clone.due = now + max(retry_delay(clone.failures), wait)
            silent = self._silent.get(clone.host)
            if silent is not None:
                silent.failures += 1
                silent.due = now + retry_delay(silent.failures)
        else:
            clone.due = now + SEARCH_PACE
        self._settle(source_id)
        return given_up

    def _on_the_list(self, source_id: str, host: str) -> _Clone:
        clone = self._clones.get(source_id)
        if clone is None:
            now = _now()
            clone = self._clones[source_id] = _Clone(host, since=now, due=now + SEARCH_PACE)
        return clone

    def _settle(self, source_id: str) -> None:
        """Take a clone off the list that nothing is owed for, unless its run goes on."""
        clone = self._clones[source_id]
        if not (clone.running or clone.branches or clone.wanted):
            self.drop(source_id)

    def _forget_an_unused_host(self, host: str) -> None:
        if all(clone.host != host for clone in self._clones.values()):
            self._silent.pop(host, None)

    def _next(self) -> tuple[float, str | None]:
        """The clone to try next, and when; no clone when none waits."""
        trying = Counter(clone.host for clone in self._clones.values() if clone.running)
        first: tuple[float, float, str] | None = None
        for source_id, clone in self._clones.items():
            silent = self._silent.get(clone.host)
            if clone.running or (silent is not None and trying[clone.host]):
                continue
            due = clone.due if silent is None else max(clone.due, silent.due)
            # Of a silent host's clones, which are all due with it, the one that waits longest.
            turn = (due, clone.due, source_id)
            first = turn if first is None else min(first, turn)
        return (0.0, None) if first is None else (first[0], first[2])


def _now() -> float:
    return asyncio.get_running_loop().time()
