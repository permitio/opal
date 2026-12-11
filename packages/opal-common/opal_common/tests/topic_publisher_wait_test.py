"""A publisher's pending publishes do not hold up its other publishes.

opal-server keeps one ``ServerSideTopicPublisher`` per worker: data updates
(``POST /data/config``) and the broadcaster keepalive (a
``PeriodicPublisher``) publish through it. A publish waits until every
subscriber of its topics has been notified, so one that is slow to finish
must not block publishes on other topics, including after the keepalive or
anything else waits for the publisher's tasks.
"""

import asyncio
from typing import Any, List

import pytest
from opal_common.topics.publisher import PeriodicPublisher, ServerSideTopicPublisher

SLOW = "slow-topic"
TIMEOUT = 2


class _Endpoint:
    """The part of a PubSubEndpoint the publisher calls: a publish on SLOW
    finishes only once ``release`` is set."""

    def __init__(self):
        self.release = asyncio.Event()
        self.published: List[str] = []

    async def publish(self, topics: List[str], data: Any = None):
        self.published.extend(topics)
        if SLOW in topics:
            await self.release.wait()


async def _publisher_with_a_slow_publish():
    endpoint = _Endpoint()
    publisher = ServerSideTopicPublisher(endpoint)
    await publisher.publish([SLOW])
    await asyncio.sleep(0)
    return endpoint, publisher


@pytest.mark.asyncio
async def test_a_publish_is_not_blocked_while_the_publisher_waits_for_its_tasks():
    endpoint, publisher = await _publisher_with_a_slow_publish()
    waiting = asyncio.create_task(publisher.wait())
    await asyncio.sleep(0.05)

    await asyncio.wait_for(publisher.publish(["other"]), TIMEOUT)
    await asyncio.wait_for(_until(lambda: "other" in endpoint.published), TIMEOUT)

    assert not waiting.done()
    endpoint.release.set()
    await asyncio.wait_for(waiting, TIMEOUT)


@pytest.mark.asyncio
async def test_wait_returns_once_the_tasks_it_found_finish():
    endpoint, publisher = await _publisher_with_a_slow_publish()
    waiting = asyncio.create_task(publisher.wait())
    await asyncio.sleep(0.05)
    assert not waiting.done()

    endpoint.release.set()

    await asyncio.wait_for(waiting, TIMEOUT)


@pytest.mark.asyncio
async def test_stop_waits_for_the_pending_publishes():
    endpoint, publisher = await _publisher_with_a_slow_publish()
    stopping = asyncio.create_task(publisher.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done()

    endpoint.release.set()

    await asyncio.wait_for(stopping, TIMEOUT)


@pytest.mark.asyncio
async def test_the_keepalive_keeps_publishing_while_a_publish_is_pending():
    """The keepalive publishes through the shared publisher; a pending publish
    there neither stops it nor blocks the other publishes."""
    endpoint, publisher = await _publisher_with_a_slow_publish()
    keepalive = PeriodicPublisher(publisher, 0.05, "keepalive")
    keepalive.start()
    try:
        await asyncio.wait_for(
            _until(lambda: endpoint.published.count("keepalive") >= 3), TIMEOUT
        )
        await asyncio.wait_for(publisher.publish(["other"]), TIMEOUT)
        await asyncio.wait_for(_until(lambda: "other" in endpoint.published), TIMEOUT)
    finally:
        await keepalive.stop()
        endpoint.release.set()
        await publisher.wait()


async def _until(predicate):
    while not predicate():
        await asyncio.sleep(0.01)
