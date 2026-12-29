import asyncio
import contextlib
import os
import signal
from typing import TYPE_CHECKING, Any, Literal, Self, override

from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_server.config import opal_server_config
from opal_server.policy.watcher.manifest import PolicyBundleSourceRegistry

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from types import TracebackType

    from fastapi_websocket_pubsub import Topic
    from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
    from opal_common.sources.base_policy_source import BasePolicySource

# The pause before the leader tries again to listen to the other workers. It is longer
# than a subscription takes to fail (broadcast_redis.CONNECT_TIMEOUT_SECONDS).
_LISTEN_AGAIN_SECONDS = 30


def _log_failed_trigger(trigger: asyncio.Task[None]) -> None:
    """Log a webhook's trigger that ended with an error; one cancelled at shutdown did not fail."""
    if trigger.cancelled() or (failure := trigger.exception()) is None:
        return
    # An exception can embed a credentialed remote URL, and an HTTP error's
    # repr its request headers; describe_error masks both here as well as in
    # the global log patcher, which only runs once configure_logs() has
    # installed it.
    logger.error("Webhook trigger task failed: {}", describe_error(failure))


class BasePolicyWatcherTask:
    """Manages the asyncio tasks of the policy watcher."""

    def __init__(self, pubsub_endpoint: PubSubEndpoint) -> None:
        self._tasks: list[asyncio.Task[object]] = []
        self._should_stop: asyncio.Event | None = None
        self._pubsub_endpoint = pubsub_endpoint
        self._webhook_tasks: list[asyncio.Task[None]] = []
        self._webhook_topics = [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]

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
        logger.debug("Webhook listener triggered ({})", len(self._webhook_tasks))
        # Rebuild rather than remove-while-iterating: list.remove() inside a
        # `for t in self._webhook_tasks` loop skips the element after each removal,
        # so finished tasks accumulate.
        self._webhook_tasks = [t for t in self._webhook_tasks if not t.done()]
        trigger = asyncio.create_task(self.trigger(topic, data))
        trigger.add_done_callback(_log_failed_trigger)
        self._webhook_tasks.append(trigger)

    async def _listen_to_webhook_notifications(self) -> None:
        # Webhook api route can be hit randomly in all workers, so it publishes a message to
        # the webhook topic. This listener, running in the leader's context, would actually
        # trigger the repo pull
        logger.info("listening on webhook topics: {topics}", topics=self._webhook_topics)
        await self._pubsub_endpoint.subscribe(
            self._webhook_topics,
            self._on_webhook,
        )
        broadcaster = self._pubsub_endpoint.broadcaster
        # The library's annotation leaves out None, which it takes for no broadcaster.
        if broadcaster is None:  # ty: ignore[redundant-condition-strict]  # see above
            return
        missed_webhooks = False
        while True:
            try:
                async with broadcaster.get_listening_context():
                    reader = broadcaster.get_reader_task()
                    if missed_webhooks:
                        # The reader subscribes in its own time, and ends if it cannot.
                        await asyncio.wait({reader}, timeout=_LISTEN_AGAIN_SECONDS)
                        if not reader.done():
                            await self._on_webhook(
                                opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, None
                            )
                    await reader

                    # Stop the watcher if broadcaster disconnects
                    self.signal_stop()
                    return
            except Exception as error:  # noqa: BLE001  # whatever it is, webhooks need the reader
                # Stopping the watcher here would make each new leader stop at once,
                # for as long as the broadcaster is down.
                logger.warning(
                    "The leader cannot listen to the broadcaster, so it misses the webhooks that "
                    "reach other workers; it tries again in {seconds} seconds: {error}",
                    seconds=_LISTEN_AGAIN_SECONDS,
                    error=describe_error(error),
                )
            missed_webhooks = True
            await asyncio.sleep(_LISTEN_AGAIN_SECONDS)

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
        # Same as _log_failed_trigger: bound kwargs land in record["extra"] verbatim,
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
        """Stop the policy source, and every policy watcher task."""
        # Together: a webhook's check that waits for a poll to end must be gone
        # by then, rather than start a fetch of its own.
        await asyncio.gather(self._watcher.stop(), super().stop())

    @override
    async def trigger(self, topic: Topic, data: object) -> None:
        """Triggers the policy watcher from outside to check for changes (git pull).

        The trigger is a webhook, which needs no secret when
        POLICY_REPO_WEBHOOK_SECRET is unset.

        A burst of webhooks costs at most two checks, polls included
        (BasePolicySource.check_for_changes).
        """
        with contextlib.suppress(Exception):  # the source logs it, and checks again
            await self._watcher.check_for_changes()


def policy_webhook_topic(source_id: str) -> str:
    return f"{opal_server_config.POLICY_REPO_WEBHOOK_TOPIC}:{source_id}"


class MultiPolicyWatcherTask(BasePolicyWatcherTask):
    def __init__(
        self,
        policy_sources: dict,
        *args,
        manifest_registry: Optional[PolicyBundleSourceRegistry] = None,
        source_configs: Optional[dict] = None,
        source_factory=None,
        **kwargs,
    ):
        self._policy_sources = policy_sources
        self._source_configs = source_configs or {}
        self._source_tasks = {}
        self._manifest_registry = manifest_registry
        self._source_factory = source_factory
        self._manifest_refresh_task = None
        self._reconcile_lock = asyncio.Lock()
        super().__init__(*args, **kwargs)
        if self._manifest_registry is not None:
            self._webhook_topics = [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC]
        else:
            self._webhook_topics = [
                policy_webhook_topic(source_id) for source_id in policy_sources
            ]

    async def start(self):
        await super().start()
        if self._manifest_registry is not None:
            self._manifest_refresh_task = asyncio.create_task(
                self._discover_and_refresh_sources()
            )
            self._tasks.append(self._manifest_refresh_task)
            return
        for source_id, source in self._policy_sources.items():
            self._start_source(source_id, source)

    def _start_source(self, source_id: str, source: BasePolicySource):
        source.add_on_failure_callback(self._fail)
        task = asyncio.create_task(self._run_source(source_id, source))
        self._source_tasks[source_id] = task
        self._tasks.append(task)

    async def _discover_and_refresh_sources(self):
        while True:
            try:
                sources = await self._manifest_registry.get_sources(force=True)
                await self._reconcile_sources(sources.sources)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Unable to load initial API bundle manifest; retrying "
                    "(error type: {error_type})",
                    error_type=type(exc).__name__,
                )
                await asyncio.sleep(5)
        while True:
            await asyncio.sleep(self._manifest_registry.refresh_interval)
            try:
                sources = await self._manifest_registry.get_sources(force=True)
                await self._reconcile_sources(sources.sources)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Unable to refresh API bundle sources; retaining current watchers "
                    "(error type: {error_type})",
                    error_type=type(exc).__name__,
                )

    async def _reconcile_sources(self, source_configs):
        async with self._reconcile_lock:
            await self._reconcile_source_set(source_configs)

    async def _reconcile_source_set(self, source_configs):
        next_configs = {source.source_id: source for source in source_configs}
        changed_ids = {
            source_id
            for source_id, source_config in next_configs.items()
            if source_id not in self._source_configs
            or source_config.model_dump()
            != self._source_configs[source_id].model_dump()
        }
        removed_ids = set(self._source_configs).difference(next_configs)

        replacements = {
            source_id: self._source_factory(next_configs[source_id])
            for source_id in changed_ids
        }

        for source_id in removed_ids | changed_ids:
            task = self._source_tasks.pop(source_id, None)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            old_source = self._policy_sources.pop(source_id, None)
            if old_source is not None:
                await old_source.stop()

        for source_id, source in replacements.items():
            self._policy_sources[source_id] = source
            self._source_configs[source_id] = next_configs[source_id]
            self._start_source(source_id, source)

        for source_id in removed_ids:
            self._source_configs.pop(source_id, None)

    async def _run_source(self, source_id: str, source: BasePolicySource):
        while True:
            try:
                await source.run()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "Policy source {source_id} failed during startup; retrying",
                    source_id=source_id,
                )
                await asyncio.sleep(5)

    async def stop(self):
        if self._manifest_refresh_task is not None:
            self._manifest_refresh_task.cancel()
            await asyncio.gather(self._manifest_refresh_task, return_exceptions=True)
            self._manifest_refresh_task = None
        await asyncio.gather(
            *(source.stop() for source in self._policy_sources.values()),
            return_exceptions=True,
        )
        await super().stop()

    async def trigger(self, topic: Topic, data: Any):
        if self._manifest_registry is not None:
            source_id = data.get("source_id") if isinstance(data, dict) else None
            try:
                sources = await self._manifest_registry.get_sources(force=True)
                await self._reconcile_sources(sources.sources)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Unable to reconcile manifest before webhook dispatch "
                    "(error type: {error_type})",
                    error_type=type(exc).__name__,
                )
            if source_id is None:
                await asyncio.gather(
                    *(source.check_for_changes() for source in self._policy_sources.values())
                )
                return
            source = self._policy_sources.get(source_id)
            if source is not None:
                await source.check_for_changes()
            return

        topic = str(topic)
        if topic == opal_server_config.POLICY_REPO_WEBHOOK_TOPIC:
            await asyncio.gather(
                *(source.check_for_changes() for source in self._policy_sources.values())
            )
            return
        for source_id, source in self._policy_sources.items():
            if topic == policy_webhook_topic(source_id):
                await source.check_for_changes()
                return
