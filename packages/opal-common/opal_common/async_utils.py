from __future__ import annotations

import asyncio
import contextlib
import threading
from functools import partial
from typing import TYPE_CHECKING, Any

import loguru
from loguru import logger
from opal_common.logging_utils.errors import describe_error

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine


async def run_sync[**P_args, T_result](
    func: Callable[P_args, T_result], *args: P_args.args, **kwargs: P_args.kwargs
) -> T_result:
    """Shorthand for running a sync function in an executor within an async context.

    For example:
        def sync_function_that_takes_time_to_run(arg1, arg2):
            time.sleep(5)

        async def async_function():
            await run_sync(sync_function_that_takes_time_to_run, 1, arg2=5)
    """
    return await asyncio.get_event_loop().run_in_executor(None, partial(func, *args, **kwargs))


async def run_to_its_end[T](
    func: Callable[[], T], *, on_cancel: Callable[[], object] | None = None
) -> T:
    """Run ``func`` in an executor; a cancelled caller ends only once it has returned.

    Cancelling does not stop a thread: the caller keeps what it holds, such as a
    lock, until the thread is done with what that guards. ``func`` that waits for
    a free thread is dropped instead, and never runs.

    Args:
        func: The blocking function to run.
        on_cancel: Called on the event loop when the caller is cancelled, to
            have ``func`` return soon.
    """
    # Taken once: by the thread that begins func, or by the cancel that drops it.
    turn = threading.Lock()

    def _begin() -> T:
        if not turn.acquire(blocking=False):
            raise asyncio.CancelledError
        return func()

    # The executor's future, not a task: an event loop that closes cancels its
    # tasks, and a cancelled one would look done with its thread still running.
    running = asyncio.get_running_loop().run_in_executor(None, _begin)
    try:
        await asyncio.wait({running})
    except asyncio.CancelledError:
        if turn.acquire(blocking=False):
            running.cancel()
            raise
        if on_cancel is not None:
            on_cancel()
        while not running.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({running})
        if (error := running.exception()) is not None:
            logger.info(
                "The work of a cancelled task ended with {error}",
                error=describe_error(error),
            )
        raise
    return running.result()


class TasksPool:
    """Runs coroutines as tasks, and waits for them (or cancels them) on shutdown."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[object]] = set()
        self._running = True

    def _cleanup_task(self, done_task: asyncio.Task[object]) -> None:
        self._tasks.discard(done_task)

    def add_task(self, f: Coroutine[Any, Any, object]) -> asyncio.Task[object]:
        """Run the coroutine ``f`` as a task of the pool, and return the task.

        Raises:
            RuntimeError: The pool is shut down.
        """
        if not self._running:
            msg = "TasksPool is already shutdown"
            raise RuntimeError(msg)
        t = asyncio.create_task(f)
        self._tasks.add(t)
        t.add_done_callback(self._cleanup_task)
        return t

    def restart(self) -> None:
        """Re-arms the pool so new tasks can be added after a shutdown.

        Must only be called after shutdown() has completed, ensuring all
        previous tasks have finished and their done-callbacks have run.
        """
        self._running = True
        self._tasks = set()

    async def shutdown(self, *, force: bool = False) -> None:
        """Wait for them to finish.

        Args:
            force: If True, cancel all tasks immediately.
        """
        self._running = False
        if force:
            for t in self._tasks:
                t.cancel()

        results = await asyncio.gather(
            *self._tasks,
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.exception(
                    "Error on task during shutdown of TasksPool: {result}",
                    result=result,
                )


async def repeated_call(
    func: Callable[..., Awaitable[object]],
    seconds: float,
    *args: Any,
    logger: loguru.Logger | None = None,
) -> None:
    """Await ``func(*args)`` and sleep ``seconds``, over and over, logging what it raises.

    Args:
        func: The coroutine function to call.
        seconds: The sleep after each call, one that raised included.
        *args: The arguments to call ``func`` with.
        logger: The logger of the errors; loguru's own when None.
    """
    log = logger if logger is not None else loguru.logger
    while True:
        try:
            await func(*args)
        except Exception as exc:
            log.exception(
                "Error during repeated call to {func}: {exc}",
                func=func,
                exc=exc,
            )
        await asyncio.sleep(seconds)
