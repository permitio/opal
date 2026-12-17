import asyncio
import os
import signal
from typing import TYPE_CHECKING, Any, Literal, Self, override

from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_server.config import opal_server_config

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from types import TracebackType

    from fastapi_websocket_pubsub import Topic
    from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
    from opal_common.sources.base_policy_source import BasePolicySource


class BasePolicyWatcherTask:
    """Manages the asyncio tasks of the policy watcher."""

    def __init__(self, pubsub_endpoint: PubSubEndpoint) -> None:
        self._tasks: list[asyncio.Task[object]] = []
        self._should_stop: asyncio.Event | None = None
        self._pubsub_endpoint = pubsub_endpoint
        self._webhook_tasks: list[asyncio.Task[None]] = []

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    async def _on_webhook(self, topic: Topic, data: object) -> None:
        logger.debug("Webhook listener triggered ({count})", count=len(self._webhook_tasks))
        # Rebuild rather than remove-while-iterating: list.remove() inside a
        # `for t in self._webhook_tasks` loop skips the element after each removal,
        # so finished tasks accumulate. Retrieve exceptions before dropping the
        # references — otherwise a failed trigger() is only reported by asyncio's
        # generic "Task exception was never retrieved" at GC time.
        for t in self._webhook_tasks:
            if t.done() and not t.cancelled() and (failure := t.exception()) is not None:
                # An exception can embed a credentialed remote URL, and an
                # HTTP error's repr its request headers; describe_error masks
                # both here as well as in the global log patcher, which only
                # runs once configure_logs() has installed it.
                error = describe_error(failure)
                logger.error("Webhook trigger task failed: {error}", error=error)
        self._webhook_tasks = [t for t in self._webhook_tasks if not t.done()]
        self._webhook_tasks.append(asyncio.create_task(self.trigger(topic, data)))

    async def _listen_to_webhook_notifications(self) -> None:
        # Webhook api route can be hit randomly in all workers, so it publishes a message to
        # the webhook topic. This listener, running in the leader's context, would actually
        # trigger the repo pull

        async def _subscribe_internal() -> None:
            logger.info(
                "listening on webhook topic: '{topic}'",
                topic=opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
            )
            await self._pubsub_endpoint.subscribe(
                [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC],
                self._on_webhook,
            )

        if self._pubsub_endpoint.broadcaster is not None:
            async with self._pubsub_endpoint.broadcaster.get_listening_context():
                await _subscribe_internal()
                await self._pubsub_endpoint.broadcaster.get_reader_task()

                # Stop the watcher if broadcaster disconnects
                self.signal_stop()
        else:
            # If no broadcaster is configured, just subscribe, no need to wait on anything
            await _subscribe_internal()

    async def start(self) -> None:
        """Starts the policy watcher and registers a failure callback to terminate gracefully."""
        logger.info("Launching policy watcher")
        self._tasks.append(asyncio.create_task(self._listen_to_webhook_notifications()))
        self._init_should_stop()

    async def stop(self) -> None:
        """Stops all policy watcher tasks."""
        logger.info("Stopping policy watcher")
        for task in self._tasks + self._webhook_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks, *self._webhook_tasks, return_exceptions=True)

    async def trigger(self, topic: Topic, data: object) -> None:
        """Triggers the policy watcher from outside to check for changes (git pull).

        Args:
            topic: The webhook topic the trigger came on.
            data: The webhook message.

        Raises:
            NotImplementedError: always; a subclass implements it.
        """
        raise NotImplementedError

    def wait_until_should_stop(self) -> Coroutine[Any, Any, Literal[True]]:
        """Waits until self.signal_stop() is called on the watcher.

        allows us to keep the repo watcher context alive until signalled
        to stop from outside.

        Returns:
            The wait, to await.
        """
        return self._init_should_stop().wait()

    def signal_stop(self) -> None:
        """Signal the repo watcher it should stop."""
        self._init_should_stop().set()

    def _init_should_stop(self) -> asyncio.Event:
        if self._should_stop is None:
            self._should_stop = asyncio.Event()
        return self._should_stop

    async def _fail(self, exc: BaseException) -> None:
        """Called when the watcher fails, and stops all tasks gracefully."""
        # Same as _on_webhook: bound kwargs land in record["extra"] verbatim,
        # which the message-only patcher never sees.
        logger.error(
            "policy watcher failed with exception: {err}",
            err=describe_error(exc),
        )
        self.signal_stop()
        # trigger uvicorn graceful shutdown
        os.kill(os.getpid(), signal.SIGTERM)


class PolicyWatcherTask(BasePolicyWatcherTask):
    """Watches a git or API policy source, outside scopes mode, and checks it on webhooks."""

    def __init__(self, policy_source: BasePolicySource, *args: Any, **kwargs: Any) -> None:
        self._watcher = policy_source
        # At most one check runs and one waits (see trigger).
        self._check_lock = asyncio.Lock()
        self._check_waiting = False
        super().__init__(*args, **kwargs)

    @override
    async def start(self) -> None:
        """Start the policy watcher and the policy source's run."""
        await super().start()
        self._watcher.add_on_failure_callback(self._fail)
        run = asyncio.create_task(self._watcher.run())
        run.add_done_callback(self._on_run_done)
        self._tasks.append(run)

    def _on_run_done(self, run: asyncio.Task[object]) -> None:
        """Send a watcher's run that raised down the failure path too.

        A run that raised (anything its own failure callbacks did not take)
        gets an ERROR, and the worker stops, rather than a task nobody looks at
        until shutdown.
        """
        if run.cancelled():
            return
        failure = run.exception()
        if failure is None:
            return
        failing = asyncio.ensure_future(self._fail(failure))
        self._tasks.append(failing)

    @override
    async def stop(self) -> None:
        """Stop the policy source, then every policy watcher task."""
        await self._watcher.stop()
        return await super().stop()

    @override
    async def trigger(self, topic: Topic, data: object) -> None:
        """Triggers the policy watcher from outside to check for changes (git pull).

        The trigger is a webhook, which needs no secret when
        POLICY_REPO_WEBHOOK_SECRET is unset.

        At most one check runs and one waits. A trigger that comes while
        one waits is served by that one, which starts after it came, and
        returns at once, so a burst of webhooks costs at most two
        checks.
        """
        if self._check_waiting:
            logger.debug("A policy check is already waiting; this trigger joins it")
            return
        self._check_waiting = True
        async with self._check_lock:
            self._check_waiting = False
            await self._watcher.check_for_changes()
