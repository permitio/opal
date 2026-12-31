"""What the scopes leader still owes: scopes whose clients were not told of a change.

A scope's clients are told of a new commit once. When that notice does not go out (a broadcaster
backbone gap, a publish that fails, a clone that cannot be read), nothing else would tell them
before the branch's next commit, so the scope goes on this list and is tried again until its
clients were told. A try tells them the head the clone has by then, not the one that was lost.

A scope whose branch a fetch for another scope moved goes on it too, due at once. A branch can
have thousands of scopes: those whose clients wait for that fetch come first (OwedScopes.first).
"""

import asyncio
import heapq
import itertools
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

# Seconds to the next try after the first failure, the second and so on; the last one is the
# wait after every failure beyond them.
RETRY_PACE = (5.0, 10.0, 20.0, 40.0, 60.0)

# This many tries in a row that told nobody end a clone's run: what keeps them from it is the
# clone's or the backbone's, and its other scopes would fail one by one for the same reason.
_FAILURES_THAT_END_A_RUN = 8

# How many due scopes next_clone hands to their clones before the event loop gets a turn.
_HANDED_OVER_AT_ONCE = 1000

# The rank of a scope that comes first (OwedScopes.first): below all that owe and failed are given.
_FIRST = -1

# For how many seconds a scope comes first, longer than a slow fetch takes, and how many do at
# most. Past that the ones named last do, and the others have their plain rank.
FIRST_FOR = 300.0
MOST_FIRST = 1000

# A due scope in one of its clone's heaps: its order there, its place, and its id.
type _Due = tuple[tuple[int, ...], int, str]


def retry_delay(failures: int) -> float:
    """Seconds to wait before the try that follows ``failures`` failed ones, at least one."""
    return RETRY_PACE[min(failures, len(RETRY_PACE)) - 1]


@dataclass(slots=True)
class _Owed:
    """One scope on the list."""

    source_id: str
    # Of a clone's due scopes the lowest rank is tried first (but see OwedScopes.next_on).
    rank: int = 0
    # Grows each time the scope is owed again: see OwedScopes.number.
    number: int = 0
    failures: int = 0
    # Names its place in the one queue it waits in; None while it is being tried. A queue's
    # other places of the scope are left behind, and skipped when they come up.
    place: int | None = None
    # Whether that queue is its clone's: it is due.
    due: bool = False


@dataclass(slots=True)
class _Clone:
    """The scopes of one clone that are due, and the run that tries them."""

    # Two heaps of the same scopes, in the order of their rank, and of their failures and rank.
    by_rank: list[_Due] = field(default_factory=list)
    by_failures: list[_Due] = field(default_factory=list)
    running: bool = False
    failures_in_a_row: int = 0
    # Runs in a row that ended because nobody could be told.
    pauses: int = 0


class OwedScopes:
    """The scopes whose clients were not told of a change, each with the time of its next try.

    A sync reports to the list: ``number`` as it starts, then ``told`` or ``failed``. ``owe`` puts
    a scope on it that no sync looked at yet. One reader takes the clones that have due scopes
    (``next_clone``) and tries each clone's scopes (``next_on``, ``tried``) until its run ends
    (``run_ended``). A scope is on the list once, however often it is owed, and leaves it only
    when it was told or is no longer stored (``drop``).

    Used on one event loop, by one reader; no method but ``next_clone`` waits.
    """

    def __init__(self) -> None:
        self._scopes: dict[str, _Owed] = {}
        self._clones: dict[str, _Clone] = {}
        # Source ids of clones with due scopes and no run, in the order they became so.
        self._runnable: dict[str, None] = {}
        # Source id -> when a clone none of whose scopes could be told is tried again.
        self._paused: dict[str, float] = {}
        # A heap of (due, place, scope id).
        self._waiting: list[tuple[float, int, str]] = []
        # Such heaps whose scopes are all due, whatever their times say (all_due_now).
        self._released: deque[list[tuple[float, int, str]]] = deque()
        # Until when a scope comes first (``first``), the one named longest ago first.
        self._first: dict[str, float] = {}
        self._numbers = itertools.count(1)
        self._changed = asyncio.Event()

    def __len__(self) -> int:
        return len(self._scopes)

    def __contains__(self, scope_id: object) -> bool:
        return scope_id in self._scopes

    def number(self, scope_id: str) -> int | None:
        """What a sync of the scope reads as it starts, to give to ``told``.

        A scope that is owed again while the sync runs has another number by then: what the sync
        told may be older than what it is owed for, so it stays on the list.
        """
        owed = self._scopes.get(scope_id)
        return None if owed is None else owed.number

    def told(self, scope_id: str, source_id: str, number: int | None) -> None:
        """Note that a sync, which read ``number`` as it started, told the scope's clients."""
        clone = self._clones.get(source_id)
        if clone is not None:
            clone.failures_in_a_row = clone.pauses = 0
            self._paused.pop(source_id, None)
            self._note_due(source_id)
        if number is not None and self.number(scope_id) == number:
            del self._scopes[scope_id]

    def owe(self, scope_id: str, source_id: str, *, rank: int = 0) -> None:
        """Put a scope on the list whose clients are to be told of a change, due at once.

        One that waits for a try already keeps its turn: what kept its clients from being told
        a moment ago may still do.

        Args:
            scope_id: The scope.
            source_id: Its clone's.
            rank: Its place among the clone's due scopes, the lowest first.
        """
        owed = self._owe(scope_id, source_id, rank)
        if owed.place is None:
            self._hand_over(scope_id, owed)

    def failed(self, scope_id: str, source_id: str, *, rank: int = 0) -> None:
        """Note that the scope's clients were not told of a change: it is tried again later.

        One that waits for a try already keeps its turn. The arguments are ``owe``'s.
        """
        owed = self._owe(scope_id, source_id, rank)
        if owed.place is None:
            self._put_off(scope_id, owed)

    def first(self, scope_ids: Iterable[str]) -> None:
        """Have scopes tried before the others of their clones, on the list or not on it yet.

        It puts none on the list. One that is due moves to the front, behind those moved there
        before. One that waits after a failed try, or that comes on the list within FIRST_FOR
        seconds, goes there when it is due.
        """
        until = _now() + FIRST_FOR
        for scope_id in scope_ids:
            self._first.pop(scope_id, None)
            self._first[scope_id] = until
            owed = self._scopes.get(scope_id)
            if owed is None or owed.rank == _FIRST:
                continue
            owed.rank = _FIRST
            if owed.due and owed.place is not None:
                self._hand_over(scope_id, owed)
        for scope_id in list(itertools.islice(self._first, max(0, len(self._first) - MOST_FIRST))):
            del self._first[scope_id]

    def coming_first(self) -> list[str]:
        """The scopes that come first now, those named longest ago first."""
        return [scope_id for scope_id in self._first if self._comes_first(scope_id)]

    def drop(self, scope_id: str) -> None:
        """Take a scope off the list that is no longer stored."""
        self._scopes.pop(scope_id, None)

    def all_due_now(self) -> None:
        """Make every scope due: what kept its clients from being told is over."""
        if self._waiting:
            self._released.append(self._waiting)
            self._waiting = []
        for source_id in list(self._paused):
            self._clones[source_id].pauses = 0
            self._resume(source_id)
        self._changed.set()

    async def next_clone(self) -> str:
        """Wait for a clone with due scopes and no run, and start its run.

        Returns:
            The clone's source id, for ``next_on``, ``tried`` and ``run_ended``.
        """
        while True:
            self._changed.clear()
            if self._hand_over_due():
                await asyncio.sleep(0)
                continue
            if self._runnable:
                source_id = next(iter(self._runnable))
                del self._runnable[source_id]
                self._clones[source_id].running = True
                return source_id
            times = [*self._paused.values(), *(due for due, _, _ in self._waiting[:1])]
            try:
                async with asyncio.timeout_at(min(times, default=None)):
                    await self._changed.wait()
            except TimeoutError:
                continue

    def next_on(self, source_id: str) -> str | None:
        """The next due scope of a clone's run, or None when the run is to end.

        After a run that told nobody, those that failed the fewest times come first until one is
        told. In the order of their rank the same few could take every run's tries, each failing
        for a reason of its own, and the others would never have a turn.
        """
        clone = self._clones[source_id]
        if clone.failures_in_a_row >= _FAILURES_THAT_END_A_RUN:
            return None
        due = clone.by_failures if clone.pauses else clone.by_rank
        while due:
            _, place, scope_id = heapq.heappop(due)
            owed = self._scopes.get(scope_id)
            if owed is not None and owed.place == place:
                owed.place = None
                return scope_id
        # What the other heap still has are places left behind.
        clone.by_rank.clear()
        clone.by_failures.clear()
        return None

    def tried(self, scope_id: str, source_id: str) -> bool:
        """Note that the run's sync of a scope ended.

        Returns:
            Whether the scope is off the list. One that is still on it, although its sync
            reported neither ``told`` nor ``failed``, is put off as a failed one is.
        """
        owed = self._scopes.get(scope_id)
        if owed is None:
            return True
        self._clones[source_id].failures_in_a_row += 1
        if owed.place is None:
            self._put_off(scope_id, owed)
        return False

    def run_ended(self, source_id: str, *, nobody_reached: bool = False) -> None:
        """End a clone's run.

        Args:
            source_id: The clone's.
            nobody_reached: The run found that no scope's clients can be told now. The clone's
                scopes then wait, as after a run whose tries all failed.
        """
        clone = self._clones[source_id]
        clone.running = False
        if nobody_reached or clone.failures_in_a_row >= _FAILURES_THAT_END_A_RUN:
            clone.pauses += 1
            self._paused[source_id] = _now() + retry_delay(clone.pauses)
            self._changed.set()
        clone.failures_in_a_row = 0
        self._note_due(source_id)

    def _owe(self, scope_id: str, source_id: str, rank: int) -> _Owed:
        owed = self._scopes.get(scope_id)
        if owed is None:
            owed = self._scopes[scope_id] = _Owed(source_id)
        owed.source_id = source_id
        owed.rank = _FIRST if self._comes_first(scope_id) else rank
        owed.number = next(self._numbers)
        return owed

    def _comes_first(self, scope_id: str) -> bool:
        until = self._first.get(scope_id)
        return until is not None and _now() < until

    def _put_off(self, scope_id: str, owed: _Owed) -> None:
        owed.failures += 1
        owed.place, owed.due = next(self._numbers), False
        heapq.heappush(self._waiting, (_now() + retry_delay(owed.failures), owed.place, scope_id))
        self._changed.set()

    def _hand_over_due(self) -> bool:
        """Give some of the due scopes to their clones; whether there may be more of them."""
        now = _now()
        for source_id in [paused for paused, until in self._paused.items() if until <= now]:
            self._resume(source_id)
        for _ in range(_HANDED_OVER_AT_ONCE):
            if self._released:
                _, place, scope_id = heapq.heappop(self._released[0])
                if not self._released[0]:
                    self._released.popleft()
            elif self._waiting and self._waiting[0][0] <= now:
                _, place, scope_id = heapq.heappop(self._waiting)
            else:
                return False
            owed = self._scopes.get(scope_id)
            if owed is not None and owed.place == place:
                self._hand_over(scope_id, owed)
        return True

    def _hand_over(self, scope_id: str, owed: _Owed) -> None:
        """Give a scope, which is due, to its clone."""
        owed.place, owed.due = next(self._numbers), True
        clone = self._clones.setdefault(owed.source_id, _Clone())
        heapq.heappush(clone.by_rank, ((owed.rank,), owed.place, scope_id))
        heapq.heappush(clone.by_failures, ((owed.failures, owed.rank), owed.place, scope_id))
        self._note_due(owed.source_id)

    def _resume(self, source_id: str) -> None:
        del self._paused[source_id]
        self._note_due(source_id)

    def _note_due(self, source_id: str) -> None:
        """Put a clone in line for a run, or forget it when it has no due scopes."""
        clone = self._clones[source_id]
        if clone.running or source_id in self._paused:
            return
        if clone.by_rank:
            self._runnable[source_id] = None
            self._changed.set()
        else:
            del self._clones[source_id]


def _now() -> float:
    return asyncio.get_running_loop().time()
