"""Blocking work in a thread whose cancelled caller waits for its end (run_to_its_end)."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Never

import pytest
from opal_common.async_utils import run_to_its_end
from opal_common.tests.log_capture import capture_records


@pytest.mark.asyncio
async def test_it_returns_what_the_work_returns() -> None:
    assert await run_to_its_end(lambda: "done") == "done"


@pytest.mark.asyncio
async def test_it_raises_what_the_work_raises() -> None:
    def _fails() -> Never:
        msg = "no space left"
        raise OSError(msg)

    with pytest.raises(OSError, match="no space left"):
        await run_to_its_end(_fails)


@pytest.mark.asyncio
async def test_a_cancelled_caller_has_the_work_stop_and_waits_for_it() -> None:
    """What the work raised as it stopped is in the log: the caller is cancelled all the same."""
    started, stop, ended = threading.Event(), threading.Event(), threading.Event()

    def _works_until_stopped() -> Never:
        started.set()
        stopped = stop.wait(30)
        ended.set()
        msg = "stopped" if stopped else "nobody stopped the work"
        raise RuntimeError(msg)

    caller = asyncio.create_task(run_to_its_end(_works_until_stopped, on_cancel=stop.set))
    assert await asyncio.to_thread(started.wait, 30)

    with capture_records() as captured:
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

    assert ended.is_set()
    lines = [r["message"] for r in captured.deployed if "cancelled task" in r["message"]]
    assert len(lines) == 1, lines
    assert lines[0].endswith("stopped"), lines


@pytest.mark.asyncio
async def test_a_cancelled_caller_does_not_wait_for_work_that_has_not_begun() -> None:
    """Every thread is busy with other work; this one then never runs."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    # It ends by itself only after the guard below has run out.
    other = loop.run_in_executor(None, release.wait, 60)
    ran: list[str] = []
    caller = asyncio.create_task(run_to_its_end(lambda: ran.append("the work")))
    await asyncio.sleep(0)

    caller.cancel()
    await asyncio.wait({caller}, timeout=30)
    ended_before_the_other = caller.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await other
    await loop.run_in_executor(None, ran.append, "what comes after it")

    assert ended_before_the_other
    assert ran == ["what comes after it"]
