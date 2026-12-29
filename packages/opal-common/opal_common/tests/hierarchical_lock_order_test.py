"""The lock grants paths in the order of its rules, whatever is asked, and for a small cost each.

The lock looks up what is in the way of a path. ``_ScanningLock`` is the same lock without that: it
compares each path with every locked path and every earlier waiter. Both get the same tasks, and
must grant each path in the same turn of the event loop.
"""

import asyncio
import gc
import random
import weakref
from collections.abc import Awaitable, Callable, Iterable
from typing import NamedTuple, Protocol

import pytest
from opal_common import synchronization
from opal_common.synchronization.hierarchical_lock import HierarchicalLock
from opal_common.tests.loop_clock import loop_turns
from opal_common.tests.work_count import counted_work

# spellings of few paths, so that many of them overlap
ROOTS = ["", "/", "//"]
PATHS = ["/a", "/a/", "a", "/ab", "/a/b", "/a//b", "/a/b/c", "/a/bc", "/b", "/b/a/c", "/c", "/c/d"]
TURNS = 60


class _Lock(Protocol):
    async def acquire(self, path: str) -> None: ...

    async def release(self, path: str) -> None: ...


class _Waiter(NamedTuple):
    path: str
    task: asyncio.Task[object] | None
    granted: asyncio.Future[None]


class _ScanningLock:
    def __init__(self) -> None:
        self._holders: dict[str, asyncio.Task[object] | None] = {}
        self._waiters: list[_Waiter] = []

    @staticmethod
    def _is_conflicting(path: str, other: str) -> bool:
        a, b = path.rstrip("/"), other.rstrip("/")
        return not a or not b or a == b or a.startswith(f"{b}/") or b.startswith(f"{a}/")

    def _is_free(self, waiter: _Waiter, earlier: Iterable[_Waiter]) -> bool:
        in_the_way = list(self._holders)
        if waiter.task not in self._holders.values():
            in_the_way += [other.path for other in earlier]
        return not any(self._is_conflicting(waiter.path, path) for path in in_the_way)

    def _grant_waiters(self) -> None:
        still_waiting: list[_Waiter] = []
        for waiter in [waiter for waiter in self._waiters if not waiter.granted.done()]:
            if self._is_free(waiter, still_waiting):
                self._holders[waiter.path] = waiter.task
                waiter.granted.set_result(None)
            else:
                still_waiting.append(waiter)
        self._waiters = still_waiting

    async def acquire(self, path: str) -> None:
        granted = asyncio.get_running_loop().create_future()
        waiter = _Waiter(path, asyncio.current_task(), granted)
        if path in self._holders and self._holders[path] is waiter.task:
            msg = "cannot re-acquire"
            raise RuntimeError(msg)
        if self._is_free(waiter, [other for other in self._waiters if not other.granted.done()]):
            self._holders[path] = waiter.task
            return
        self._waiters.append(waiter)
        try:
            await granted
        except asyncio.CancelledError:
            if not granted.cancelled():
                del self._holders[path]
            self._grant_waiters()
            raise

    async def release(self, path: str) -> None:
        del self._holders[path]
        self._grant_waiters()


class _Step(NamedTuple):
    """A task takes ``path``, and keeps it for some turns of the event loop, or until it ends."""

    path: str
    turns: int
    is_released: bool


class _Plan(NamedTuple):
    """What tasks do, and in which turn each one starts and which ones are cancelled."""

    tasks: list[list[_Step]]
    starts: list[int]
    cancels: list[tuple[int, int]]


def _random_plan(rng: random.Random) -> _Plan:
    tasks = [
        [
            _Step(
                rng.choice(ROOTS if rng.random() < 0.1 else PATHS),
                rng.randrange(4),
                rng.random() < 0.6,
            )
            for _ in range(rng.randrange(1, 5))
        ]
        for _ in range(12)
    ]
    starts = [rng.randrange(TURNS // 3) for _ in tasks]
    cancels = [
        (turn, task)
        for turn in range(TURNS)
        for task in range(len(tasks))
        # after the last start more often: two tasks that each hold a path the other waits for
        # need it to go on
        if rng.random() < (0.01 if turn < TURNS // 3 else 0.03)
    ]
    return _Plan(tasks, starts, cancels)


class _Run:
    """Runs the tasks of a plan, and notes in which turn each took and released a path."""

    def __init__(self, lock: _Lock) -> None:
        self._lock = lock
        self._turn = 0
        self.trace: list[tuple[int, int, str, str]] = []

    def _note(self, name: int, event: str, path: str) -> None:
        self.trace.append((self._turn, name, event, path))

    async def _release(self, name: int, path: str) -> None:
        await self._lock.release(path)
        self._note(name, "released", path)

    async def _work(self, name: int, steps: list[_Step]) -> None:
        held: list[str] = []
        try:
            for step in steps:
                try:
                    await self._lock.acquire(step.path)
                except RuntimeError:
                    self._note(name, "refused", step.path)
                    continue
                held.append(step.path)
                self._note(name, "took", step.path)
                await loop_turns(step.turns)
                if step.is_released:
                    await self._release(name, held.pop())
        finally:
            for path in held:
                await self._release(name, path)

    async def go(self, plan: _Plan) -> None:
        tasks: dict[int, asyncio.Task[None]] = {}
        for self._turn in range(TURNS):
            for name, start in enumerate(plan.starts):
                if start == self._turn:
                    tasks[name] = asyncio.create_task(self._work(name, plan.tasks[name]))
            for turn, name in plan.cancels:
                if turn == self._turn and name in tasks:
                    tasks[name].cancel()
            await asyncio.sleep(0)
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_paths_are_granted_as_when_each_is_compared_with_all_others() -> None:
    taken = 0
    for seed in range(150):
        plan = _random_plan(random.Random(seed))  # noqa: S311  # a mix to repeat, not a secret
        lock = HierarchicalLock()
        run, scanning_run = _Run(lock), _Run(_ScanningLock())
        await run.go(plan)
        await scanning_run.go(plan)

        assert run.trace == scanning_run.trace, f"seed {seed}"
        taken += sum(event == "took" for _, _, event, _ in run.trace)
        # nothing is left in the way, not even of the root
        root = asyncio.create_task(lock.acquire("/"))
        await loop_turns(1)
        assert root.done(), f"seed {seed}"
    # the tasks did not only wait for one another
    assert taken > 150 * len(plan.tasks)


@pytest.mark.asyncio
async def test_a_path_that_never_gets_free_keeps_no_task_that_is_done() -> None:
    lock = HierarchicalLock()

    async def hold(until: asyncio.Event) -> None:
        async with lock.lock("/users"):
            await until.wait()

    def ask() -> tuple[asyncio.Task[None], asyncio.Event]:
        may_end = asyncio.Event()
        return asyncio.create_task(hold(may_end)), may_end

    done = weakref.WeakSet[asyncio.Task[None]]()
    holder, waiter = ask(), ask()
    await loop_turns()
    for _ in range(20):
        task, may_end = holder
        may_end.set()
        await task
        done.add(task)
        holder, waiter = waiter, ask()
        await loop_turns()
    del task
    gc.collect()

    assert not done
    for task, may_end in (holder, waiter):
        may_end.set()
        await task


async def _paths_at_once(paths: list[str], holds: str | None = None) -> None:
    """One task for each of ``paths`` takes it, while ``holds`` is held until all have asked."""
    lock = HierarchicalLock()
    may_end = asyncio.Event()

    async def work(path: str) -> None:
        async with lock.lock(path):
            await may_end.wait()

    if holds is not None:
        await lock.acquire(holds)
    tasks = [asyncio.create_task(work(path)) for path in paths]
    await loop_turns()
    if holds is not None:
        await lock.release(holds)
    may_end.set()
    await asyncio.gather(*tasks)


@pytest.mark.parametrize(
    "burst",
    [
        pytest.param(lambda n: _paths_at_once([f"/t{i}" for i in range(n)]), id="other-paths"),
        pytest.param(lambda n: _paths_at_once(["/users"] * n), id="one-path"),
        pytest.param(
            lambda n: _paths_at_once([f"/users/u{i}" for i in range(n)], holds="/users"),
            id="all-under-a-held-path",
        ),
        pytest.param(
            lambda n: _paths_at_once([*(f"/users/u{i}" for i in range(n)), "/users"]),
            id="one-above-all-others",
        ),
    ],
)
@pytest.mark.asyncio
async def test_twice_as_many_paths_take_about_twice_the_work(
    burst: Callable[[int], Awaitable[None]],
) -> None:
    """To compare each path with all others would take four times the work."""
    steps = []
    for tasks in (200, 400):
        with counted_work(synchronization) as work:
            await burst(tasks)
        steps.append(work.steps)

    assert 0 < steps[1] < 2.5 * steps[0]
