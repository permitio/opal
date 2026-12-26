"""One build of a thing at a time, shared by every request that asks for it while it runs."""

import asyncio
import copy
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from functools import partial

from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error


@dataclass(eq=False)
class _Build[T]:
    """A build under way, and how many callers wait for it now."""

    task: asyncio.Future[T]
    waiters: int = 0


class SharedBuilds[K: Hashable, T]:
    """Builds what callers ask for by key, one build a key at a time, and shares its result.

    A caller that asks for a key while its build runs waits for that build
    instead of starting another, and gets what it made. The key must name
    everything the result depends on: two callers with one key get the same
    result. A build that ends, however it ends, is forgotten at once: the next
    caller starts a new one. Nothing is kept of a finished build.

    The builds are tasks of their own. A caller that is cancelled only stops
    waiting: the build goes on for the others, and ends even when no one waits
    for it any more. A build that fails raises its error in each of its
    callers, each a copy of its own, so that what one caller's handler sets on
    it is not what another's sees.

    For one event loop, as a worker has: the builds are its tasks.
    """

    def __init__(self, what: str) -> None:
        """Make the builds of ``what``, the thing they make, as log lines name it."""
        self._what = what
        self._running: dict[K, _Build[T]] = {}

    async def run(self, key: K, build: Callable[[], Awaitable[T]]) -> T:
        """Return what the build of ``key`` makes: the one under way, else ``build()``.

        Args:
            key: Everything the result depends on.
            build: Makes the result, when no build of ``key`` is under way.

        Returns:
            What the build made.

        Raises:
            Exception: A copy of the error the build ended with.
        """
        running = self._running.get(key)
        if running is None or running.task.done():
            running = _Build(asyncio.ensure_future(build()))
            self._running[key] = running
            running.task.add_done_callback(partial(self._ended, key, running))
        running.waiters += 1
        try:
            await asyncio.wait({running.task})
        finally:
            running.waiters -= 1
        task = running.task
        if not task.cancelled() and (error := task.exception()) is not None:
            raise _own_copy(error)
        return task.result()

    def _ended(self, key: K, running: _Build[T], task: asyncio.Future[T]) -> None:
        # Before the callers waiting for it wake: their count is still theirs.
        if self._running.get(key) is running:
            del self._running[key]
        if task.cancelled():
            return
        # Taken here, so that a failure no caller waited for is not reported
        # as an exception that was never retrieved.
        error = task.exception()
        if error is not None and running.waiters == 0:
            logger.info(
                "A build of a {what} ended with {error}, after every request that "
                "waited for it had gone",
                what=self._what,
                error=describe_error(error),
            )


def _own_copy[E: BaseException](error: E) -> E:
    """Return a copy of ``error`` for one caller to raise and change.

    The copy has the error's args, so its message, and its attributes, notes,
    cause, context and traceback. An error whose class does not take back the
    arguments it holds (one made with keyword arguments) is copied without
    calling its class.

    Args:
        error: The error to copy.

    Returns:
        The copy, of the error's class.
    """
    try:
        mine = copy.copy(error)
    except Exception:  # noqa: BLE001  # its class does not take back its args; made without it below
        mine = type(error).__new__(type(error), *error.args)
        mine.__dict__.update(error.__dict__)
    # A class that makes its message from what it is given made another one from the args.
    mine.args = error.args
    notes = getattr(error, "__notes__", None)
    if notes is not None:
        mine.__notes__ = list(notes)
    mine.__cause__ = error.__cause__
    mine.__context__ = error.__context__
    mine.__suppress_context__ = error.__suppress_context__
    return mine.with_traceback(error.__traceback__)
