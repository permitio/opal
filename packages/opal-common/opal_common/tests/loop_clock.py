"""A clock for the running event loop that a test can move on."""

import asyncio

import pytest


class LoopClock:
    """The running event loop's clock, which a test can move on.

    Every asyncio timeout, sleep and ``call_later`` reads the loop's clock. A
    test gives the code a timeout far longer than the test takes, and calls
    ``skip`` when it wants that timeout to run out. A machine that stops the
    test process for seconds then runs out none of them.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = asyncio.get_running_loop()
        self._loop_time = loop.time
        self._skipped = 0.0
        monkeypatch.setattr(loop, "time", self)

    def __call__(self) -> float:
        return self._loop_time() + self._skipped

    def skip(self, seconds: float) -> None:
        """Move the clock on; the timeouts and sleeps this runs out end on the
        loop's next turns."""
        self._skipped += seconds


async def loop_turns(count: int = 50) -> None:
    """Let the loop run what is ready, and what that makes ready, ``count``
    times over."""
    for _ in range(count):
        await asyncio.sleep(0)
