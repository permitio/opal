"""A publisher's pending publishes do not hold up its other publishes.

opal-server keeps one ``ServerSideTopicPublisher`` per worker: data updates
(``POST /data/config``) and the broadcaster keepalive (a
``PeriodicPublisher``) publish through it. A publish waits until every
subscriber of its topics has been notified, so one that is slow to finish
must not block publishes on other topics, including after the keepalive or
anything else waits for the publisher's tasks.
"""

import asyncio
from collections.abc import Callable
from typing import override

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint, Topic, TopicList
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.topics.publisher import (
    PeriodicPublisher,
    ScopedServerSideTopicPublisher,
    ServerSideTopicPublisher,
)

SLOW = "slow-topic"
# A publish on it fails.
LOST = "lost-topic"
# Turns a hang into a failure: a publish on SLOW never finishes by itself.
TIMEOUT = 30
# The keepalive's interval, which only the test's move of the loop's clock ends.
AN_HOUR = 3600.0


class _Endpoint(PubSubEndpoint):
    """A PubSubEndpoint that records the topics published, and serves no subscriber.

    A publish on SLOW finishes only once ``release`` is set, and one on LOST raises.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.published: list[str] = []
        self._published_more = asyncio.Event()

    @override
    async def publish(self, topics: TopicList | Topic, data: object = None) -> None:
        topics = [topics] if isinstance(topics, str) else topics
        self.published.extend(topics)
        self._published_more.set()
        if SLOW in topics:
            await self.release.wait()
        if any(topic.endswith(LOST) for topic in topics):
            msg = "the broker is gone"
            raise ConnectionError(msg)

    async def until(self, predicate: Callable[[], bool]) -> None:
        """Returns once ``predicate`` holds, looking again after each publish."""
        while not predicate():
            self._published_more.clear()
            await self._published_more.wait()


async def _next_keepalive(clock: LoopClock, endpoint: _Endpoint, count: int) -> None:
    """Move the clock past the keepalive's interval, and wait for its ``count``th publish."""
    await loop_turns()  # the keepalive is asleep until its next publish
    clock.advance(AN_HOUR)
    await asyncio.wait_for(
        endpoint.until(lambda: endpoint.published.count("keepalive") >= count), TIMEOUT
    )


async def _publisher_with_a_slow_publish() -> tuple[_Endpoint, ServerSideTopicPublisher]:
    endpoint = _Endpoint()
    publisher = ServerSideTopicPublisher(endpoint)
    await publisher.publish([SLOW])
    await asyncio.sleep(0)
    return endpoint, publisher


@pytest.mark.asyncio
async def test_a_publish_is_not_blocked_while_the_publisher_waits_for_its_tasks() -> None:
    endpoint, publisher = await _publisher_with_a_slow_publish()
    waiting = asyncio.create_task(publisher.wait())
    await loop_turns()

    await asyncio.wait_for(publisher.publish(["other"]), TIMEOUT)
    await asyncio.wait_for(endpoint.until(lambda: "other" in endpoint.published), TIMEOUT)

    assert not waiting.done()
    endpoint.release.set()
    await asyncio.wait_for(waiting, TIMEOUT)


@pytest.mark.asyncio
async def test_stop_waits_for_the_pending_publishes() -> None:
    endpoint, publisher = await _publisher_with_a_slow_publish()
    stopping = asyncio.create_task(publisher.stop())
    await loop_turns()
    assert not stopping.done()

    endpoint.release.set()

    await asyncio.wait_for(stopping, TIMEOUT)


@pytest.mark.asyncio
async def test_wait_returns_what_the_publishes_raised() -> None:
    publisher = ServerSideTopicPublisher(_Endpoint())
    await publisher.publish(["other"])
    await publisher.publish([LOST])

    [failure] = await asyncio.wait_for(publisher.wait(), TIMEOUT)

    assert isinstance(failure, ConnectionError)


@pytest.mark.asyncio
async def test_a_publish_that_fails_is_logged_when_it_ends() -> None:
    """The caller went on when the publish began, and may never look at it again.

    Mutation: dropping the ended task unread leaves the failure to asyncio, which tells of it
    only when the task is collected.
    """
    publisher = ServerSideTopicPublisher(_Endpoint())

    with capture_records() as logs:
        await publisher.publish(["other"])
        await publisher.publish([LOST])
        await asyncio.wait_for(publisher.wait(), TIMEOUT)

    [line] = starting_with(logs.deployed, "A publish failed")
    assert line["level"].name == "ERROR"
    assert "the broker is gone" in line["message"]


@pytest.mark.asyncio
async def test_a_publish_that_is_cancelled_is_no_failure() -> None:
    """As at a shutdown. Mutation: asking a cancelled task for its error raises in the loop."""
    raised: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: raised.append(context))
    _, publisher = await _publisher_with_a_slow_publish()
    [publishing] = publisher._tasks

    with capture_records() as logs:
        publishing.cancel()
        await asyncio.wait_for(publisher.wait(), TIMEOUT)

    assert raised == []
    assert not starting_with(logs.emitted, "A publish failed")
    assert publisher._tasks == set()


@pytest.mark.asyncio
async def test_stop_logs_the_publishes_that_failed() -> None:
    """Nothing else looks at the tasks of a publisher that stops."""
    publisher = ServerSideTopicPublisher(_Endpoint())
    await publisher.publish([LOST])
    await publisher.publish([LOST])

    with capture_records() as logs:
        await asyncio.wait_for(publisher.stop(), TIMEOUT)

    [line] = starting_with(logs.deployed, "2 publish(es) failed")
    assert line["level"].name == "WARNING"
    assert "the broker is gone" in line["message"]


@pytest.mark.asyncio
async def test_publish_and_wait_returns_once_the_publish_ended_and_raises_its_error() -> None:
    """On the scope's topics, as ``publish``; the failure reaches the caller, not a log line."""
    endpoint = _Endpoint()
    publisher = ServerSideTopicPublisher(endpoint)
    publishing = asyncio.create_task(publisher.publish_and_wait([SLOW]))
    await loop_turns()
    assert not publishing.done()
    endpoint.release.set()
    await asyncio.wait_for(publishing, TIMEOUT)

    scoped = ScopedServerSideTopicPublisher(endpoint, "s1")
    await scoped.publish_and_wait(["policy:."])
    with pytest.raises(ConnectionError):
        await scoped.publish_and_wait([LOST])
    assert endpoint.published == [SLOW, "s1:policy:.", f"s1:{LOST}"]


@pytest.mark.asyncio
async def test_the_keepalive_keeps_publishing_while_a_publish_is_pending() -> None:
    """The keepalive publishes through the shared publisher.

    A pending publish there neither stops it nor blocks the other publishes.
    """
    clock = LoopClock()
    endpoint, publisher = await _publisher_with_a_slow_publish()
    keepalive = PeriodicPublisher(publisher, AN_HOUR, "keepalive")
    keepalive.start()
    try:
        for count in (1, 2, 3):
            await _next_keepalive(clock, endpoint, count)
        await asyncio.wait_for(publisher.publish(["other"]), TIMEOUT)
        await asyncio.wait_for(endpoint.until(lambda: "other" in endpoint.published), TIMEOUT)
    finally:
        await keepalive.stop()
        endpoint.release.set()
        await publisher.wait()
