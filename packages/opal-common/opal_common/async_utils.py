from __future__ import annotations

import asyncio
from functools import partial
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

import loguru
from loguru import logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

T_result = TypeVar("T_result")
P_args = ParamSpec("P_args")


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


class TasksPool:
    """Runs coroutines as tasks, and waits for them (or cancels them) on shutdown."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[object]] = set()
        self._running = True

    def _cleanup_task(self, done_task: asyncio.Task[object]) -> None:
        self._tasks.discard(done_task)

    def add_task(self, f: Coroutine[Any, Any, object]) -> None:
        """Run the coroutine ``f`` as a task of the pool.

        Raises:
            RuntimeError: The pool is shut down.
        """
        if not self._running:
            msg = "TasksPool is already shutdown"
            raise RuntimeError(msg)
        t = asyncio.create_task(f)
        self._tasks.add(t)
        t.add_done_callback(self._cleanup_task)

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
        seconds: The sleep after each call that returns.
        *args: The arguments to call ``func`` with.
        logger: The logger of the errors; loguru's own when None.
    """
    log = logger if logger is not None else loguru.logger
    while True:
        try:
            await func(*args)
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception(
                "Error during repeated call to {func}: {exc}",
                func=func,
                exc=exc,
            )
