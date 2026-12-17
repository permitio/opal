import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Iterable  # noqa: TC003  # inspect.signature evaluates annotations
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Self

from loguru import logger


@dataclass
class _Waiter:
    path: str
    task: asyncio.Task[object]
    granted: asyncio.Future[None]


class HierarchicalLock:
    """A hierarchical lock for asyncio, over /-separated paths.

    - If a path is locked, no ancestor or descendant path can be locked.
    - Conversely, if a child path is locked, the parent path cannot be locked
      until all child paths are released.
    - Paths are granted in the order they were asked: a task gets a path when
      no locked path and no earlier waiter's path conflicts with it. A task that
      already holds a path is not held back by earlier waiters, since they may
      be waiting for the path it holds.
    """

    def __init__(self) -> None:
        # locked_paths: set of currently locked string paths
        self._locked_paths: set[str] = set()
        # Map of tasks to their acquired locks for re-entrant protection
        self._task_locks: dict[asyncio.Task[object], set[str]] = {}
        # Tasks waiting for a path, in the order they asked
        self._waiters: deque[_Waiter] = deque()

    @staticmethod
    def _is_conflicting(p1: str, p2: str) -> bool:
        """Whether two /-separated paths are the same path, or one is an ancestor of the other.

        Compared by whole segments, so /user and /users do not conflict. The
        data root, "/" or "", conflicts with every path.
        """
        a, b = p1.rstrip("/"), p2.rstrip("/")
        if not a or not b or a == b:
            return True
        return a.startswith(b + "/") or b.startswith(a + "/")

    def _can_take(self, path: str, task: asyncio.Task[object], earlier: Iterable[str]) -> bool:
        if any(self._is_conflicting(path, lp) for lp in self._locked_paths):
            return False
        if task in self._task_locks:
            return True
        return not any(self._is_conflicting(path, wp) for wp in earlier)

    def _take(self, path: str, task: asyncio.Task[object]) -> None:
        self._locked_paths.add(path)
        self._task_locks.setdefault(task, set()).add(path)
        logger.debug("Acquired lock for path: {}", path)

    def _drop(self, path: str, task: asyncio.Task[object]) -> None:
        self._locked_paths.remove(path)
        self._task_locks[task].remove(path)
        if not self._task_locks[task]:
            del self._task_locks[task]
        logger.debug("Released lock for path: {}", path)
        self._grant_waiters()

    def _grant_waiters(self) -> None:
        """Grant the waiters whose path is free, in the order they asked.

        A waiter is granted when its path is free and conflicts with no
        earlier waiter still waiting.
        """
        still_waiting: list[str] = []
        for waiter in list(self._waiters):
            if waiter.granted.done():
                continue
            if self._can_take(waiter.path, waiter.task, still_waiting):
                self._waiters.remove(waiter)
                self._take(waiter.path, waiter.task)
                waiter.granted.set_result(None)
            else:
                still_waiting.append(waiter.path)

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

        earlier = [w.path for w in self._waiters if not w.granted.done()]
        if self._can_take(path, task, earlier):
            self._take(path, task)
            return

        logger.debug("Found conflicting path with {!r}, waiting for its turn...", path)
        waiter = _Waiter(path, task, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        try:
            await waiter.granted
        except BaseException:
            if waiter.granted.done() and not waiter.granted.cancelled():
                # Granted, then cancelled before it woke: pass the path on
                self._drop(path, task)
            else:
                self._waiters.remove(waiter)
                self._grant_waiters()
            raise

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

        self._drop(path, task)

    @asynccontextmanager
    async def lock(self, path: str) -> AsyncGenerator[Self]:
        """Acquire the lock for the given path and return a context manager."""
        await self.acquire(path)
        try:
            yield self
        finally:
            await self.release(path)
