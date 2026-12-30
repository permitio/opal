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
    # Grows with each note of any scope: see TrackedBranches.mark.
    number: int


class TrackedBranches:
    """The clone and branch of each scope, as its record named them when it was last read.

    Written before any Git work: by every full read of the store (``replace``), and by every sync
    of one scope (``note``). Used on one event loop, except for what ``on`` returns.
    """

    def __init__(self) -> None:
        self._scopes: dict[str, _Entry] = {}
        # Source id -> branch -> scope ids. Dicts as ordered sets.
        self._on: dict[str, dict[str, dict[str, None]]] = {}
        self._numbers = itertools.count(1)

    def note(self, scope_id: str, source_id: str, branch: str) -> None:
        """Note what a scope's record, just read, says it is on."""
        entry = self._scopes.get(scope_id)
        if entry is not None and (entry.source_id, entry.branch) == (source_id, branch):
            entry.number = next(self._numbers)
            return
        self.forget(scope_id)
        self._scopes[scope_id] = _Entry(source_id, branch, next(self._numbers))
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
        """A mark to take before a full read of the store, for ``replace``."""
        return next(self._numbers)

    def replace(self, stored: Iterable[tuple[str, str, str]], *, since: int) -> None:
        """Take over a full read of the store.

        Args:
            stored: The scope id, source id and branch of every stored scope.
            since: The ``mark`` taken before the read. A scope that was noted after it was
                stored or moved while the read ran, and what it was noted with stands.
        """
        listed = set()
        for scope_id, source_id, branch in stored:
            listed.add(scope_id)
            entry = self._scopes.get(scope_id)
            if entry is None or entry.number < since:
                self.note(scope_id, source_id, branch)
        for scope_id in [
            scope_id
            for scope_id, entry in self._scopes.items()
            if entry.number < since and scope_id not in listed
        ]:
            self.forget(scope_id)

    def source_ids(self) -> list[str]:
        """The source id of every clone that a scope is on."""
        return list(self._on)

    def source_of(self, scope_id: str) -> str | None:
        """The source id of the clone a scope is on, or None for one that is not known."""
        entry = self._scopes.get(scope_id)
        return None if entry is None else entry.source_id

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
