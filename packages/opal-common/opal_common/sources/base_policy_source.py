import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Protocol

from git.objects.commit import Commit
from opal_common.logger import logger

OnNewPolicyCallback = Callable[[Commit, Commit], Awaitable[object]]
OnPolicyFailureCallback = Callable[[Exception], Awaitable[object]]


class _PollingTask(Protocol):
    """What the polling task runs: a coroutine function, named in its error log."""

    @property
    def __name__(self) -> str: ...

    def __call__(self) -> Awaitable[object]: ...


class BasePolicySource:
    """Base class to support git and api policy source.

    Args:
        remote_source_url(str | None): the base address to request the policy from; None
            when it is unset
        local_clone_path(str):  path for the local git to manage policies
        polling_interval(int):  how many seconds need to wait between polling
    """

    def __init__(
        self,
        remote_source_url: str | None,
        local_clone_path: str | os.PathLike[str],
        polling_interval: int = 0,
    ) -> None:
        self._on_failure_callbacks: list[OnPolicyFailureCallback] = []
        self._on_new_policy_callbacks: list[OnNewPolicyCallback] = []
        self._polling_interval = polling_interval
        self._polling_task: asyncio.Task[None] | None = None
        self.remote_source_url = remote_source_url
        # Path.expanduser raises where there is no home directory; os.path leaves the ~.
        self.local_clone_path = os.path.expanduser(local_clone_path)  # noqa: PTH111  # see above

    def add_on_new_policy_callback(self, callback: OnNewPolicyCallback) -> None:
        """Register a callback that will be called when new policy are detected.

        That is on the monitored repo, after a pull.
        """
        self._on_new_policy_callbacks.append(callback)

    def add_on_failure_callback(self, callback: OnPolicyFailureCallback) -> None:
        """Register a callback that will be called when failure occurred."""
        self._on_failure_callbacks.append(callback)

    async def get_initial_policy_state_from_remote(self) -> None:
        """Init remote data to local repo."""
        raise NotImplementedError

    async def check_for_changes(self) -> None:
        """Trigger check for policy change."""
        raise NotImplementedError

    async def run(self) -> None:
        """Potentially starts the polling task."""
        await self.get_initial_policy_state_from_remote()

        if self._polling_interval > 0:
            logger.info(
                "Launching polling task, interval: {interval} seconds",
                interval=self._polling_interval,
            )
            self._start_polling_task(self.check_for_changes)
        else:
            logger.info("Polling task is off")

    async def stop(self) -> None:
        """Stops the polling task, if it runs."""
        return await self._stop_polling_task()

    def _start_polling_task(self, polling_task: _PollingTask) -> None:
        if self._polling_task is None and self._polling_interval > 0:
            self._polling_task = asyncio.create_task(self._do_polling(polling_task))

    async def _do_polling(self, polling_task: _PollingTask) -> None:
        """Optional task to periodically check the remote for changes.

        That is a git pull and compare hash.
        """
        while True:
            try:
                await polling_task()
            except Exception as ex:  # noqa: BLE001  # a failed poll is logged, and the next one runs
                logger.error(  # noqa: TRY400  # repeats every interval while it fails: one line per poll
                    "Error occurred during polling task {task}: {err}",
                    task=polling_task.__name__,
                    err=ex,
                )
            await asyncio.sleep(self._polling_interval)

    async def _stop_polling_task(self) -> None:
        if self._polling_task is not None:
            self._polling_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._polling_task

    async def _on_new_policy(self, old: Commit, new: Commit) -> None:
        """Triggers callbacks registered with on_new_policy()."""
        await self._run_callbacks(self._on_new_policy_callbacks, old, new)

    async def _run_callbacks(
        self,
        handlers: Iterable[Callable[..., Awaitable[object]]],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Triggers a list of callbacks."""
        await asyncio.gather(*(callback(*args, **kwargs) for callback in handlers))

    async def _on_git_failed(self, exc: Exception) -> None:
        """Will be triggered if a git failure occurred (i.e: repo does not exist, can't clone, etc).

        triggers callbacks registered with on_git_failed().
        """
        await self._run_callbacks(self._on_failure_callbacks, exc)
