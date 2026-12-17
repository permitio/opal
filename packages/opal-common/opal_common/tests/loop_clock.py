"""A clock for the running event loop that a test can move on."""

import asyncio
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextvars import Context


class LoopClock:
    """The running event loop's clock, which the test moves on.

    A timeout an hour away ends when the test calls ``advance``, after what it
    waited for has happened, and never because the machine was slow. On
    asyncio's loop and on uvloop.

    Real time goes on underneath, so what polls the loop still polls. A guard
    (asyncio.timeout) set before ``advance`` runs out with it: set it after.
    """

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self._real, self.real_call_later = loop.time, loop.call_later
        self._ahead = 0.0
        loop.time = self.time
        if not isinstance(loop, asyncio.BaseEventLoop):
            # uvloop's timers do not read loop.time.
            loop.call_later = self._call_later  # ty: ignore[invalid-assignment]  # duck-typed timer
            loop.call_at = partial(_PolledTimer, self)

    def time(self) -> float:
        return self._real() + self._ahead

    def advance(self, seconds: float) -> None:
        self._ahead += seconds

    def _call_later(
        self,
        delay: float,
        callback: Callable[..., object],
        *args: object,
        context: Context | None = None,
    ) -> _PolledTimer:
        return _PolledTimer(self, self.time() + delay, callback, *args, context=context)


class _PolledTimer:
    """A timer that looks at a LoopClock every 20 ms."""

    def __init__(
        self,
        clock: LoopClock,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: Context | None = None,
    ) -> None:
        self._clock, self._when = clock, when
        self._callback = partial(callback, *args)
        self._context = context
        self._wait()

    def _wait(self) -> None:
        left = min(max(self._when - self._clock.time(), 0.0), 0.02)
        self._handle = self._clock.real_call_later(left, self._look, context=self._context)

    def _look(self) -> None:
        if self._clock.time() < self._when:
            self._wait()
        else:
            self._callback()

    def cancel(self) -> None:
        self._handle.cancel()


async def loop_turns(count: int = 50) -> None:
    """Let the loop run what is ready, and what that makes ready, ``count`` times over."""
    for _ in range(count):
        await asyncio.sleep(0)
