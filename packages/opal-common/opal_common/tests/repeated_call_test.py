"""``repeated_call`` goes on after a failed call, and waits before the next one."""

import asyncio

import pytest
from opal_common.async_utils import repeated_call
from opal_common.tests.loop_clock import LoopClock, loop_turns

INTERVAL = 3600
STUCK = 30


async def _next_call(calls: asyncio.Queue[float]) -> float:
    async with asyncio.timeout(STUCK):
        return await calls.get()


@pytest.mark.asyncio
async def test_a_call_that_fails_is_followed_by_the_pause_and_another_call() -> None:
    clock = LoopClock()
    calls: asyncio.Queue[float] = asyncio.Queue()

    async def fail() -> None:
        calls.put_nowait(asyncio.get_running_loop().time())
        msg = "no data"
        raise ValueError(msg)

    task = asyncio.create_task(repeated_call(fail, INTERVAL))
    try:
        times = [await _next_call(calls)]
        for _ in range(2):
            clock.advance(INTERVAL / 2)
            await loop_turns()
            assert calls.empty()
            clock.advance(INTERVAL / 2)
            times.append(await _next_call(calls))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    first, second, third = times
    assert second - first >= INTERVAL
    assert third - second >= INTERVAL
