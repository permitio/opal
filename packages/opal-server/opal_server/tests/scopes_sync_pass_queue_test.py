"""The leader runs one scope sync pass of a kind at a time, with at most one more queued.

The kinds are a poll and a pass of every scope, which don't wait for each other. Of each at most
one runs and one is queued, and a request made while one is queued joins it.

Every request is served by a pass that started after it was made. The queued pass honours the
source backoff only when every request it serves does, so a refresh of every scope that joins the
pass after a backbone gap still gets one without the backoff.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Iterator
from typing import TYPE_CHECKING

import pytest
from opal_common.logger import logger
from opal_server.scopes.task import _SyncPassQueue

if TYPE_CHECKING:
    from loguru import Record


_END_LINE = "Scope sync pass for"


class _Passes:
    """A run_pass that records each call's flags and blocks until released."""

    def __init__(self) -> None:
        self.calls: list[tuple[bool, bool]] = []
        self.started_at: list[int] = []
        self._release: list[asyncio.Event] = []
        self._clock = 0
        self.raise_in: dict[int, Exception] = {}

    def tick(self) -> int:
        self._clock += 1
        return self._clock

    async def __call__(self, *, only_poll_updates: bool, honor_backoff: bool) -> None:
        index = len(self.calls)
        self.calls.append((only_poll_updates, honor_backoff))
        self.started_at.append(self.tick())
        release = asyncio.Event()
        self._release.append(release)
        await release.wait()
        if index in self.raise_in:
            raise self.raise_in[index]

    async def started(self, count: int) -> None:
        for _ in range(10_000):
            if len(self.calls) >= count:
                return
            await asyncio.sleep(0)
        msg = f"{count} passes never started: {self.calls}"
        raise AssertionError(msg)

    def release(self, index: int) -> None:
        self._release[index].set()


async def _settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.fixture
def records() -> Iterator[list[Record]]:
    captured: list[Record] = []
    sink = logger.add(lambda m: captured.append(m.record), level="DEBUG")
    yield captured
    logger.remove(sink)


@contextlib.asynccontextmanager
async def _queue() -> AsyncGenerator[tuple[_SyncPassQueue, _Passes]]:
    passes = _Passes()
    q = _SyncPassQueue(passes)
    try:
        yield q, passes
    finally:
        await q.stop()


def _full() -> dict[str, bool]:
    return {"only_poll_updates": False, "honor_backoff": False}


def _poll() -> dict[str, bool]:
    return {"only_poll_updates": True, "honor_backoff": True}


@pytest.mark.asyncio
async def test_requests_during_a_pass_share_one_follow_up_pass(records: list[Record]) -> None:
    async with _queue() as (q, passes):
        a = asyncio.create_task(q.request(**_full()))
        await passes.started(1)
        b, c, d = (asyncio.create_task(q.request(**_full())) for _ in range(3))
        await _settle()
        assert len(passes.calls) == 1

        passes.release(0)
        await passes.started(2)
        await _settle()
        assert a.done()
        assert not any(t.done() for t in (b, c, d)), "served by the pass that ran"

        passes.release(1)
        await asyncio.wait_for(asyncio.gather(a, b, c, d), timeout=30)
        await _settle()
        assert len(passes.calls) == 2

        ends = [r for r in records if r["level"].name == "INFO" and _END_LINE in r["message"]]
        assert [r["extra"]["requests"] for r in ends] == [1, 3]
        assert all("ended after" in r["message"] for r in ends)
        assert all(r["message"].endswith("(every scope)") for r in ends)


@pytest.mark.asyncio
async def test_two_requests_at_once_run_one_pass() -> None:
    async with _queue() as (q, passes):
        both = asyncio.gather(q.request(**_full()), q.request(**_full()))
        await passes.started(1)
        passes.release(0)
        await asyncio.wait_for(both, timeout=30)
        await _settle()
        assert len(passes.calls) == 1


@pytest.mark.asyncio
async def test_each_request_is_served_by_a_pass_started_after_it() -> None:
    async with _queue() as (q, passes):
        made: dict[str, int] = {}

        async def _request(name: str) -> None:
            made[name] = passes.tick()
            await q.request(**_full())

        first = asyncio.create_task(_request("first"))
        await passes.started(1)
        second = asyncio.create_task(_request("second"))
        await _settle()
        assert passes.started_at[0] > made["first"]
        assert made["second"] > passes.started_at[0], "made after pass 0 started"

        passes.release(0)
        await passes.started(2)
        await _settle()
        assert first.done()
        assert not second.done(), "served by a pass that started before it"
        assert passes.started_at[1] > made["second"]

        passes.release(1)
        await asyncio.wait_for(asyncio.gather(first, second), timeout=30)


@pytest.mark.asyncio
async def test_requests_join_their_own_kind_and_no_backoff_wins() -> None:
    """A poll that joined a queued pass of every scope would wait for it, and for its notices."""
    async with _queue() as (q, passes):

        def ask(*, poll: bool, backoff: bool) -> asyncio.Task[None]:
            return asyncio.create_task(q.request(only_poll_updates=poll, honor_backoff=backoff))

        requests = [ask(poll=True, backoff=True), ask(poll=False, backoff=True)]
        await passes.started(2)
        assert passes.calls == [(True, True), (False, True)]

        requests += [
            ask(poll=True, backoff=True),
            ask(poll=False, backoff=True),
            ask(poll=False, backoff=False),
        ]
        await _settle()
        assert len(passes.calls) == 2
        passes.release(0)
        await passes.started(3)
        assert passes.calls[2] == (True, True), "a poll took over what the refresh asked for"
        passes.release(1)
        await passes.started(4)
        assert passes.calls[3] == (False, False)

        requests += [ask(poll=True, backoff=True), ask(poll=True, backoff=False)]
        await _settle()
        passes.release(2)
        await passes.started(5)
        assert passes.calls[4] == (True, False)
        passes.release(3)
        passes.release(4)
        await asyncio.wait_for(asyncio.gather(*requests), timeout=30)
        assert len(passes.calls) == 5


@pytest.mark.asyncio
async def test_a_poll_runs_beside_a_pass_of_every_scope_and_stop_ends_both(
    records: list[Record],
) -> None:
    """With one line for both, no poll starts before the pass of every scope is done."""
    async with _queue() as (q, passes):
        full = asyncio.create_task(q.request(**_full()))
        await passes.started(1)
        poll = asyncio.create_task(q.request(**_poll()))
        await passes.started(2)
        waiting = [
            asyncio.create_task(q.request(**kind)) for kind in (_poll(), _poll(), _full(), _full())
        ]
        await _settle()
        assert passes.calls == [(False, False), (True, True)], "two of a kind ran at once"

        passes.release(1)
        await asyncio.wait_for(poll, timeout=30)
        await passes.started(3)
        assert passes.calls[2] == (True, True)
        assert not full.done()
        [end] = [r["message"] for r in records if _END_LINE in r["message"]]
        assert end.endswith("(polled scopes)")

        await asyncio.wait_for(q.stop(), timeout=30)
        _, pending = await asyncio.wait([full, *waiting], timeout=30)
        assert not pending, "a waiter was left waiting after stop()"
        assert all(request.cancelled() for request in (full, *waiting))
        assert len(passes.calls) == 3


@pytest.mark.asyncio
async def test_a_raising_pass_resolves_waiters_and_runs_the_queued_one(
    records: list[Record],
) -> None:
    async with _queue() as (q, passes):
        passes.raise_in[0] = OSError("disk")
        a = asyncio.create_task(q.request(**_full()))
        await passes.started(1)
        b = asyncio.create_task(q.request(**_full()))
        await _settle()

        passes.release(0)
        await asyncio.wait_for(a, timeout=30)  # returns, does not raise
        await passes.started(2)
        passes.release(1)
        await asyncio.wait_for(b, timeout=30)

        errors = [r for r in records if r["level"].name == "ERROR"]
        assert len(errors) == 1, [r["message"] for r in errors]
        exception = errors[0]["exception"]
        assert exception is not None, "logged without its traceback"
        assert "disk" in str(exception.value)


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_the_shared_pass() -> None:
    async with _queue() as (q, passes):
        running = asyncio.create_task(q.request(**_full()))
        await passes.started(1)
        leaver = asyncio.create_task(q.request(**_full()))
        stayer = asyncio.create_task(q.request(**_full()))
        await _settle()

        leaver.cancel()
        await _settle()
        passes.release(0)
        await passes.started(2)
        passes.release(1)
        await asyncio.wait_for(asyncio.gather(running, stayer), timeout=30)
        assert leaver.cancelled()
        assert len(passes.calls) == 2


@pytest.mark.asyncio
async def test_a_cancelled_waiter_of_the_running_pass_leaves_it_running() -> None:
    async with _queue() as (q, passes):
        leaver = asyncio.create_task(q.request(**_full()))
        stayer = asyncio.create_task(q.request(**_full()))
        await passes.started(1)
        leaver.cancel()
        await _settle()
        passes.release(0)
        await asyncio.wait_for(stayer, timeout=30)
        assert leaver.cancelled()
        assert len(passes.calls) == 1


@pytest.mark.asyncio
async def test_stop_cancels_the_running_pass_and_releases_waiters() -> None:
    cancelled = asyncio.Event()

    async def _run_pass(*, only_poll_updates: bool, honor_backoff: bool) -> None:
        del only_poll_updates, honor_backoff  # a pass that only waits to be cancelled
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    q = _SyncPassQueue(_run_pass)
    running = asyncio.create_task(q.request(**_full()))
    for _ in range(50):
        await asyncio.sleep(0)
    queued = asyncio.create_task(q.request(**_full()))
    await _settle()

    await asyncio.wait_for(q.stop(), timeout=30)
    assert cancelled.is_set(), "the running pass was not cancelled"
    done, pending = await asyncio.wait({running, queued}, timeout=30)
    assert not pending, "a waiter was left waiting after stop()"
    assert all(t.cancelled() for t in done)

    await asyncio.wait_for(q.stop(), timeout=30)  # a second stop is a no-op


@pytest.mark.asyncio
async def test_request_after_stop_runs_no_pass() -> None:
    passes = _Passes()
    q = _SyncPassQueue(passes)
    await q.stop()
    await asyncio.wait_for(q.request(**_full()), timeout=30)
    await _settle()
    assert passes.calls == []


@pytest.mark.asyncio
async def test_a_request_after_the_queue_went_idle_starts_a_new_pass() -> None:
    async with _queue() as (q, passes):
        first = asyncio.create_task(q.request(**_full()))
        await passes.started(1)
        passes.release(0)
        await asyncio.wait_for(first, timeout=30)
        await _settle()

        second = asyncio.create_task(q.request(**_full()))
        await passes.started(2)
        passes.release(1)
        await asyncio.wait_for(second, timeout=30)
        assert len(passes.calls) == 2
