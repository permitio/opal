import asyncio
from collections.abc import AsyncGenerator  # noqa: TC003  # inspect.signature evaluates annotations
from contextlib import asynccontextmanager
from itertools import count
from typing import TYPE_CHECKING, Any, Self, override

from loguru import logger
from opal_common.synchronization._path_index import PathIndex, path_prefixes

if TYPE_CHECKING:
    from collections.abc import Callable


class _Grant(asyncio.Future[None]):
    """Done once a waiter has its path."""

    def __init__(self, leave_queue: Callable[[], None]) -> None:
        super().__init__(loop=asyncio.get_running_loop())
        self._leave_queue = leave_queue

    @override
    def cancel(self, msg: Any | None = None) -> bool:
        """Takes the waiter out of the queue at once: its task runs only later."""
        is_cancelled = super().cancel(msg)
        if is_cancelled:
            self._leave_queue()
        return is_cancelled


class _Claim:
    """A path that a task holds or waits for."""

    def __init__(self, path: str, task: asyncio.Task[object], number: int) -> None:
        self.path = path
        self.task = task
        # its place in the order in which the paths were asked
        self.number = number
        # compared by whole segments, so /user and /users do not overlap; "/" and "" are the root
        stripped = path.rstrip("/")
        keys = tuple(stripped.split("/")) if stripped else ()
        self.paths = frozenset((keys,))
        self.prefixes = frozenset(path_prefixes(keys))
        # while it waits, the claim that is in its way
        self.follows: _Claim | None = None
        # those that follow this one
        self.followers: dict[_Claim, None] = {}


class HierarchicalLock:
    """A hierarchical lock for asyncio, over /-separated paths.

    - If a path is locked, no ancestor or descendant path can be locked.
    - Conversely, if a child path is locked, the parent path cannot be locked
      until all child paths are released.
    - Paths are granted in the order they were asked: a task gets a path when
      no locked path and no earlier waiter's path conflicts with it. A task that
      already holds a path is not held back by earlier waiters, since they may
      be waiting for the path it holds.

    Each waiter follows one claim that is in its way: a locked path, or an earlier waiter, which
    stays in its way when it gets its path. Until that claim is gone the waiter cannot get its
    path. So a release looks only at the waiters that follow the released path, in the order they
    asked, and each of them gets its path or follows another claim that is still in its way.
    """

    def __init__(self) -> None:
        # the claims of the locked paths, by path
        self._locked_paths: dict[str, _Claim] = {}
        # Map of tasks to their acquired locks for re-entrant protection
        self._task_locks: dict[asyncio.Task[object], set[str]] = {}
        # both by the number of the claim
        self._locked = PathIndex[_Claim]()
        self._waiters = PathIndex[_Claim]()
        self._grants: dict[_Claim, _Grant] = {}
        self._numbers = count()
        # the waiters whose claim in the way is gone, until they are looked at
        self._to_check: list[_Claim] = []

    def _in_the_way_of(self, claim: _Claim) -> _Claim | None:
        """A claim that must be gone before ``claim`` gets its path, or None when it can have it.

        The newest of the earlier waiters comes first, as the others are likely to be gone by the
        time it is.
        """
        if claim.task not in self._task_locks:
            earlier = self._waiters.newest(claim, before=claim.number)
            if earlier is not None:
                return earlier
        return self._locked.newest(claim)

    def _take(self, claim: _Claim) -> None:
        self._locked_paths[claim.path] = claim
        self._locked.add(claim.number, claim, claim)
        self._task_locks.setdefault(claim.task, set()).add(claim.path)
        logger.debug("Acquired lock for path: {}", claim.path)

    def _drop(self, claim: _Claim) -> None:
        del self._locked_paths[claim.path]
        self._locked.remove(claim.number)
        self._task_locks[claim.task].remove(claim.path)
        if not self._task_locks[claim.task]:
            del self._task_locks[claim.task]
        logger.debug("Released lock for path: {}", claim.path)
        self._to_check += claim.followers
        self._grant_waiters()

    def _follow(self, claim: _Claim, in_the_way: _Claim) -> None:
        claim.follows = in_the_way
        in_the_way.followers[claim] = None

    def _leave_queue(self, claim: _Claim) -> None:
        """Takes out a waiter that gives up. The next grant looks at those that follow it."""
        if claim.number not in self._waiters:
            return
        self._waiters.remove(claim.number)
        if claim.follows is not None:
            claim.follows.followers.pop(claim, None)
        self._to_check += claim.followers

    def _grant_waiters(self) -> None:
        """Grant the waiters whose path is free, in the order they asked.

        A waiter is granted when its path is free and conflicts with no
        earlier waiter still waiting.
        """
        waiters = sorted(self._to_check, key=lambda claim: claim.number)
        self._to_check = []
        for claim in waiters:
            if claim.number not in self._waiters:
                continue
            in_the_way = self._in_the_way_of(claim)
            if in_the_way is None:
                # it would keep that claim, and through it each one before, while the path is busy
                claim.follows = None
                self._waiters.remove(claim.number)
                self._take(claim)
                self._grants[claim].set_result(None)
            else:
                self._follow(claim, in_the_way)

    async def acquire(self, path: str) -> None:
        """Acquire the lock for the given hierarchical path.

        If an ancestor or descendant path is locked, or a task that asked
        earlier waits for one, this waits until the path is granted.
        """
        task = asyncio.current_task()
        if task is None:
            msg = "acquire() must be called from within a task."
            raise RuntimeError(msg)

        # Prevent re-entrant locking by the same task
        if path in self._task_locks.get(task, set()):
            msg = f"Task {task} cannot re-acquire lock on '{path}'."
            raise RuntimeError(msg)

        claim = _Claim(path, task, next(self._numbers))
        in_the_way = self._in_the_way_of(claim)
        if in_the_way is None:
            self._take(claim)
            return

        logger.debug("Found conflicting path with {!r}, waiting for its turn...", path)
        self._follow(claim, in_the_way)
        self._waiters.add(claim.number, claim, claim)
        granted = self._grants[claim] = _Grant(lambda: self._leave_queue(claim))
        try:
            await granted
        except BaseException:
            if granted.done() and not granted.cancelled():
                # Granted, then cancelled before it woke: pass the path on
                self._drop(claim)
            else:
                self._leave_queue(claim)
                self._grant_waiters()
            raise
        finally:
            del self._grants[claim]

    async def release(self, path: str) -> None:
        """Release the lock for the given path and grant it to the waiters."""
        task = asyncio.current_task()
        if task is None:
            msg = "release() must be called from within a task."
            raise RuntimeError(msg)

        if path not in self._locked_paths:
            msg = f"Cannot release path '{path}' that is not locked."
            raise RuntimeError(msg)

        if path not in self._task_locks.get(task, set()):
            msg = f"Task {task} cannot release lock on '{path}' it does not hold."
            raise RuntimeError(msg)

        self._drop(self._locked_paths[path])

    @asynccontextmanager
    async def lock(self, path: str) -> AsyncGenerator[Self]:
        """Acquire the lock for the given path and return a context manager."""
        await self.acquire(path)
        try:
            yield self
        finally:
            await self.release(path)
