"""Which clone and branch each stored scope is on, and which scopes a branch has.

GitPolicyFetcher.scope_branches does not answer that: a scope gets its entry there only once its
branch was found and its clients were told, so a scope whose branch the remote lacks, or whose
clone was never fetched by this process, has none.
"""

import itertools
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable


@dataclass(slots=True)
class _Entry:
    source_id: str
    branch: str
    # The filters_fingerprint of its source: what else its bundle is made with.
    filters: str
    # Grows with each note of any scope: see TrackedBranches.mark.
    number: int
    # The scope's source has poll_updates.
    polled: bool


class TrackedBranches:
    """The clone and branch of each scope, as its record named them when it was last read.

    Written before any Git work: by every read of the store for a sync pass (``replace``), and by
    every sync of one scope (``note``). Used on one event loop, except for what ``on`` returns.
    """

    def __init__(self) -> None:
        self._scopes: dict[str, _Entry] = {}
        # Source id -> branch -> scope ids. Dicts as ordered sets.
        self._on: dict[str, dict[str, dict[str, None]]] = {}
        self._numbers = itertools.count(1)

    def note(
        self, scope_id: str, source_id: str, branch: str, filters: str, *, polled: bool = False
    ) -> None:
        """Note what a scope's record, just read, says it is on.

        Args:
            scope_id: The scope.
            source_id: The clone its source is fetched into.
            branch: The branch its source names.
            filters: The filters_fingerprint of its source.
            polled: Whether its source has ``poll_updates``.
        """
        entry = self._scopes.get(scope_id)
        if entry is not None and (entry.source_id, entry.branch) == (source_id, branch):
            entry.filters, entry.number = filters, next(self._numbers)
            entry.polled = polled
            return
        self.forget(scope_id)
        self._scopes[scope_id] = _Entry(source_id, branch, filters, next(self._numbers), polled)
        self._on.setdefault(source_id, {}).setdefault(branch, {})[scope_id] = None

    def forget(self, scope_id: str) -> None:
        """Forget a scope that is no longer stored."""
        entry = self._scopes.pop(scope_id, None)
        if entry is None:
            return
        branches = self._on[entry.source_id]
        del branches[entry.branch][scope_id]
        if not branches[entry.branch]:
            del branches[entry.branch]
        if not branches:
            del self._on[entry.source_id]

    def mark(self) -> int:
        """A mark to take before a read of the store, for ``replace``."""
        return next(self._numbers)

    def replace(
        self,
        stored: Iterable[tuple[str, str, str, str, bool]],
        *,
        since: int,
        asked: Collection[str] | None = None,
    ) -> None:
        """Take over a read of the store.

        Args:
            stored: The scope id, source id, branch and filters of every scope the read found,
                and whether it is polled.
            since: The ``mark`` taken before the read. A scope that was noted after it was
                stored or moved while the read ran, and what it was noted with stands.
            asked: The scope ids the read asked for, or None when it was one of every scope. No
                other scope is forgotten for not being found.
        """
        listed = set()
        for scope_id, source_id, branch, filters, polled in stored:
            listed.add(scope_id)
            entry = self._scopes.get(scope_id)
            if entry is None or entry.number < since:
                self.note(scope_id, source_id, branch, filters, polled=polled)
        for scope_id in tuple(self._scopes if asked is None else asked):
            entry = self._scopes.get(scope_id)
            if entry is not None and entry.number < since and scope_id not in listed:
                self.forget(scope_id)

    def count(self) -> int:
        """How many scopes are stored, as far as is known."""
        return len(self._scopes)

    def polled(self) -> list[str]:
        """The ids of the scopes with ``poll_updates``."""
        return [scope_id for scope_id, entry in self._scopes.items() if entry.polled]

    def source_ids(self) -> list[str]:
        """The source id of every clone that a scope is on."""
        return list(self._on)

    def source_of(self, scope_id: str) -> str | None:
        """The source id of the clone a scope is on, or None for one that is not known."""
        entry = self._scopes.get(scope_id)
        return None if entry is None else entry.source_id

    def place_of(self, scope_id: str) -> tuple[str, str] | None:
        """The source id and branch a scope is on, or None for one that is not known."""
        entry = self._scopes.get(scope_id)
        return None if entry is None else (entry.source_id, entry.branch)

    def has(self, source_id: str, branch: str) -> bool:
        """Whether a scope is on this branch of a clone."""
        return branch in self._on.get(source_id, {})

    def rank(self, scope_id: str) -> int:
        """How many scopes are on the scope's branch, itself included; 0 when it is not known."""
        entry = self._scopes.get(scope_id)
        return 0 if entry is None else len(self._on[entry.source_id][entry.branch])

    def on(
        self, source_id: str, asked: Collection[str] | None = None
    ) -> dict[str, Collection[str]]:
        """The branches of a clone that scopes are on, each with the ids of its scopes.

        The ids are live, not a copy: another thread takes a ``tuple`` of them in one step.

        Args:
            source_id: The clone's.
            asked: The branches a fetch asked for, which brings every branch whose name starts
                with one of them too; None for all.
        """
        branches = self._on.get(source_id, {})
        if asked is None:
            return dict(branches)
        starts = tuple(asked)
        return {branch: ids for branch, ids in branches.items() if branch.startswith(starts)}

    def by_filters(self, source_id: str, branch: str) -> dict[str, list[str]]:
        """The ids of the scopes on a branch, by their filters: those of one get the same bundle."""
        found: dict[str, list[str]] = {}
        for scope_id in self._on.get(source_id, {}).get(branch, ()):
            found.setdefault(self._scopes[scope_id].filters, []).append(scope_id)
        return found
