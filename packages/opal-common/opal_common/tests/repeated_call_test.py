"""``repeated_call`` goes on after a failed call, and waits before the next one."""

import asyncio

import pytest
from opal_common.async_utils import repeated_call

INTERVAL = 0.05


async def _times_of_calls_that_fail(count: int) -> list[float]:
    """The loop times of the first ``count`` calls of a function that always raises."""
    times: list[float] = []
    enough = asyncio.Event()

    async def fail() -> None:
        times.append(asyncio.get_running_loop().time())
        if len(times) == count:
            enough.set()
        msg = "no data"
        raise ValueError(msg)

    task = asyncio.create_task(repeated_call(fail, INTERVAL))
    try:
        await asyncio.wait_for(enough.wait(), timeout=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return times


@pytest.mark.asyncio
async def test_a_call_that_fails_is_followed_by_the_pause_and_another_call() -> None:
    first, second, third = await _times_of_calls_that_fail(3)

    # The loop's clock can be a hair early on some platforms.
    assert second - first >= INTERVAL * 0.9
    assert third - second >= INTERVAL * 0.9
