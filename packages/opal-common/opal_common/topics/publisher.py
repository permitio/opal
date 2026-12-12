import asyncio
from typing import Any, Optional, Set

from ddtrace import tracer
from fastapi_websocket_pubsub import PubSubClient, PubSubEndpoint, Topic, TopicList
from opal_common.logger import logger


class TopicPublisher:
    """Abstract publisher, base class for client side and server side
    publisher."""

    def __init__(self):
        """Inits the publisher's asyncio tasks list."""
        self._tasks: Set[asyncio.Task] = set()
        self._tasks_lock = asyncio.Lock()

    async def publish(self, topics: TopicList, data: Any = None):
        raise NotImplementedError()

    async def __aenter__(self):
        self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.stop()

    def start(self):
        """Starts the publisher."""
        logger.debug("started topic publisher")

    async def _add_task(self, task: asyncio.Task):
        async with self._tasks_lock:
            self._tasks.add(task)
            task.add_done_callback(self._cleanup_task)

    async def wait(self):
        """Wait for the publishing tasks running when called.

        The lock is held only to copy the tasks, not while waiting for
        them: a publish waits until every subscriber of its topics has
        been notified, so holding it would block every other publish
        until the slowest of those finished. Finished tasks remove
        themselves (``_cleanup_task``).
        """
        async with self._tasks_lock:
            tasks = list(self._tasks)
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stop(self):
        """Stops the publisher (cancels any running publishing tasks)"""
        logger.debug("stopping topic publisher")
        await self.wait()

    def _cleanup_task(self, task: asyncio.Task):
        try:
            self._tasks.remove(task)
        except KeyError:
            ...


class PeriodicPublisher:
    """Wrapper for a task that publishes to topic on fixed interval
    periodically."""

    def __init__(
        self,
        publisher: TopicPublisher,
        time_interval: int,
        topic: Topic,
        message: Any = None,
        task_name: str = "periodic publish task",
    ):
        """Inits the publisher.

        Args:
            publisher (TopicPublisher): can publish messages on the pub/sub channel
            interval (int): the time interval between publishing consecutive messages
            topic (Topic): the topic to publish on
            message (Any): the message to publish
        """
        self._publisher = publisher
        self._interval = time_interval
        self._topic = topic
        self._message = message
        self._task_name = task_name
        self._task: Optional[asyncio.Task] = None

    async def __aenter__(self):
        self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.stop()

    def start(self):
        """Starts the periodic publisher task."""
        if self._task is not None:
            logger.warning(f"{self._task_name} already started")
            return

        logger.info(
            f"started {self._task_name}: topic is '{self._topic}', interval is {self._interval} seconds"
        )
        self._task = asyncio.create_task(self._publish_task())

    async def stop(self):
        """Stops the publisher (cancels any running publishing tasks)"""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info(f"cancelled {self._task_name} to topic: {self._topic}")

    async def wait_until_done(self):
        await self._task

    async def _publish_task(self):
        while True:
            await asyncio.sleep(self._interval)
            logger.info(
                f"{self._task_name}: publishing message on topic '{self._topic}', next publish is scheduled in {self._interval} seconds"
            )
            # Not ``async with self._publisher``: the publisher may be shared
            # (opal-server's data updates use the same one), and leaving that
            # block waits for every publish pending on it.
            await self._publisher.publish(topics=[self._topic], data=self._message)


class ServerSideTopicPublisher(TopicPublisher):
    """A simple wrapper around a PubSubEndpoint that exposes publish()."""

    def __init__(self, endpoint: PubSubEndpoint):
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

    async def _publish_impl(self, topics: TopicList, data: Any = None):
        with tracer.trace("topic_publisher.publish", resource=str(topics)):
            await self._endpoint.publish(topics=topics, data=data)

    async def publish(self, topics: TopicList, data: Any = None):
        await self._add_task(asyncio.create_task(self._publish_impl(topics, data)))


class ClientSideTopicPublisher(TopicPublisher):
    """A simple wrapper around a PubSubClient that exposes publish().

    Provides start() and stop() shortcuts that helps treat this client
    as a separate "process" or task that runs in the background.
    """

    def __init__(self, client: PubSubClient, server_uri: str):
        """Inits the publisher.

        Args:
            client (PubSubClient): a configured not-yet-started pub sub client
            server_uri (str): the URI of the pub sub server we publish to
        """
        self._client = client
        self._server_uri = server_uri
        super().__init__()

    def start(self):
        """Starts the pub/sub client as a background asyncio task.

        the client will attempt to connect to the pubsub server until
        successful.
        """
        super().start()
        self._client.start_client(f"{self._server_uri}")

    async def stop(self):
        """Stops the pubsub client, and cancels any publishing tasks."""
        await self._client.disconnect()
        await super().stop()

    async def wait_until_done(self):
        """When the publisher is a used as a context manager, this method waits
        until the client is done (i.e: terminated) to prevent exiting the
        context."""
        return await self._client.wait_until_done()

    async def publish(self, topics: TopicList, data: Any = None):
        """Publish a message by launching a background task on the event loop.

        Args:
            topics (TopicList): a list of topics to publish the message to
            data (Any): optional data to publish as part of the message
        """
        await self._add_task(
            asyncio.create_task(self._publish(topics=topics, data=data))
        )

    async def _publish(self, topics: TopicList, data: Any = None) -> bool:
        """Do not trigger directly, must be triggered via publish() in order to
        run as a monitored background asyncio task."""
        await self._client.wait_until_ready()
        logger.debug("Publishing to topics: {topics}", topics=topics)
        return await self._client.publish(topics, data)


class ScopedServerSideTopicPublisher(ServerSideTopicPublisher):
    def __init__(self, endpoint: PubSubEndpoint, scope_id: str):
        super().__init__(endpoint)
        self._scope_id = scope_id

    async def publish(self, topics: TopicList, data: Any = None):
        scoped_topics = [f"{self._scope_id}:{topic}" for topic in topics]
        logger.debug("Publishing to topics: {topics}", topics=scoped_topics)
        await super().publish(scoped_topics, data)
