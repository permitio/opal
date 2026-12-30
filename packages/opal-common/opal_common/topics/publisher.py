import asyncio
import contextlib
from types import TracebackType  # noqa: TC003  # inspect.signature evaluates annotations
from typing import Self, override

from ddtrace.trace import tracer
from fastapi_websocket_pubsub import (  # noqa: TC002  # inspect.signature evaluates annotations
    PubSubEndpoint,
    Topic,
    TopicList,
)
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error


class TopicPublisher:
    """Abstract publisher, base class for the server-side publishers."""

    def __init__(self) -> None:
        """Inits the publisher's asyncio tasks list."""
        self._tasks: set[asyncio.Task[object]] = set()
        self._tasks_lock = asyncio.Lock()

    async def publish(self, topics: TopicList, data: object = None) -> None:
        """Publishes ``data`` on ``topics``."""
        raise NotImplementedError

    async def __aenter__(self) -> Self:
        self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    def start(self) -> None:
        """Starts the publisher."""
        logger.debug("started topic publisher")

    async def _add_task(self, task: asyncio.Task[object]) -> None:
        async with self._tasks_lock:
            self._tasks.add(task)
            task.add_done_callback(self._cleanup_task)

    async def wait(self) -> list[BaseException]:
        """Wait for the publishing tasks running when called.

        The lock is held only to copy the tasks, not while waiting for
        them: a publish waits until every subscriber of its topics has
        been notified, so holding it would block every other publish
        until the slowest of those finished. Finished tasks remove
        themselves (``_cleanup_task``).

        Returns:
            What the tasks it waited for raised, a cancelled one's CancelledError too.
        """
        async with self._tasks_lock:
            tasks = list(self._tasks)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return [result for result in results if isinstance(result, BaseException)]

    async def stop(self) -> None:
        """Stops the publisher once its running publishing tasks ended, and logs their failures."""
        logger.debug("stopping topic publisher")
        failures = await self.wait()
        if failures:
            logger.warning(
                "{count} publish(es) failed and reached no client or only some; the first: {err}",
                count=len(failures),
                err=describe_error(failures[0]),
            )

    def _cleanup_task(self, task: asyncio.Task[object]) -> None:
        """Forget a publish that ended, and log why it failed: its caller has gone on."""
        with contextlib.suppress(KeyError):
            self._tasks.remove(task)
        error = None if task.cancelled() else task.exception()
        if error is not None:
            logger.error(
                "A publish failed and reached no client or only some: {err}",
                err=describe_error(error),
            )


class PeriodicPublisher:
    """Wrapper for a task that publishes to topic on fixed interval periodically."""

    def __init__(
        self,
        publisher: TopicPublisher,
        time_interval: float,
        topic: Topic,
        message: object = None,
        task_name: str = "periodic publish task",
    ) -> None:
        """Inits the publisher.

        Args:
            publisher (TopicPublisher): can publish messages on the pub/sub channel
            time_interval (float): the seconds between publishing consecutive messages
            topic (Topic): the topic to publish on
            message (Any): the message to publish
            task_name (str): the name of the task in log messages
        """
        self._publisher = publisher
        self._interval = time_interval
        self._topic = topic
        self._message = message
        self._task_name = task_name
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    def start(self) -> None:
        """Starts the periodic publisher task."""
        if self._task is not None:
            logger.warning("{} already started", self._task_name)
            return

        logger.info(
            "started {}: topic is '{}', interval is {} seconds",
            self._task_name,
            self._topic,
            self._interval,
        )
        self._task = asyncio.create_task(self._publish_task())

    async def stop(self) -> None:
        """Stops the publisher (cancels any running publishing tasks)."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
            logger.info("cancelled {} to topic: {}", self._task_name, self._topic)

    async def wait_until_done(self) -> None:
        """Waits for the periodic publisher task, which runs until stopped."""
        if self._task is None:
            msg = f"{self._task_name} is not started"
            raise RuntimeError(msg)
        await self._task

    async def _publish_task(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            logger.info(
                "{}: publishing message on topic '{}', next publish is scheduled in {} seconds",
                self._task_name,
                self._topic,
                self._interval,
            )
            # Not ``async with self._publisher``: the publisher may be shared
            # (opal-server's data updates use the same one), and leaving that
            # block waits for every publish pending on it.
            await self._publisher.publish(topics=[self._topic], data=self._message)


class ServerSideTopicPublisher(TopicPublisher):
    """A simple wrapper around a PubSubEndpoint that exposes publish()."""

    def __init__(self, endpoint: PubSubEndpoint) -> None:
        """Inits the publisher.

        Args:
            endpoint (PubSubEndpoint): a pub/sub endpoint
        """
        self._endpoint = endpoint
        super().__init__()

    @property
    def endpoint(self) -> PubSubEndpoint:
        """The pub/sub endpoint this publisher publishes through."""
        return self._endpoint

    async def _publish_impl(self, topics: TopicList, data: object = None) -> None:
        with tracer.trace("topic_publisher.publish", resource=str(topics)):
            await self._endpoint.publish(topics=topics, data=data)

    @override
    async def publish(self, topics: TopicList, data: object = None) -> None:
        """Publishes ``data`` on ``topics`` through the endpoint, in a task."""
        await self._add_task(asyncio.create_task(self._publish_impl(topics, data)))

    async def publish_and_wait(self, topics: TopicList, data: object = None) -> None:
        """Publishes ``data`` on ``topics`` and returns once the publish ended.

        Unlike ``publish``, it raises what the publish raised. With an endpoint that can refuse
        a publish (``publish_or_raise``, opal-server's in a backbone gap), it raises for a
        refused one too, which ``publish`` only logs.
        """
        publish = getattr(self._endpoint, "publish_or_raise", self._endpoint.publish)
        with tracer.trace("topic_publisher.publish", resource=str(topics)):
            await publish(topics=topics, data=data)


class ScopedServerSideTopicPublisher(ServerSideTopicPublisher):
    """A ServerSideTopicPublisher that publishes on its scope's topics."""

    def __init__(self, endpoint: PubSubEndpoint, scope_id: str) -> None:
        super().__init__(endpoint)
        self._scope_id = scope_id

    @override
    async def publish(self, topics: TopicList, data: object = None) -> None:
        """Publishes ``data`` on each of ``topics`` prefixed with the scope id."""
        await super().publish(self._scoped(topics), data)

    @override
    async def publish_and_wait(self, topics: TopicList, data: object = None) -> None:
        """Publishes on the scope's topics and returns once the publish ended, or raises."""
        await super().publish_and_wait(self._scoped(topics), data)

    def _scoped(self, topics: TopicList) -> TopicList:
        scoped_topics = [f"{self._scope_id}:{topic}" for topic in topics]
        logger.debug("Publishing to topics: {topics}", topics=scoped_topics)
        return scoped_topics
