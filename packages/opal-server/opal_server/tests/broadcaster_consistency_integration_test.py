"""Two workers on one backbone converge after the backbone was down.

Each worker has its own notifier and broadcaster on a shared in-memory backbone that delivers
a broadcast only to the connections subscribed at that moment, as Postgres's LISTEN/NOTIFY
does. An update published during an outage reaches the other worker once the backbone is
back, as the broadcaster held it; and the hook OPAL resyncs its clients from runs once for an
outage, also one in which the connection came and went again before it settled.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

import pytest
from fastapi_websocket_pubsub import EventBroadcaster
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS, Subscription
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    WebSocketRpcEventNotifier,
)
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone


class Worker:
    """One server worker: its notifier, its broadcaster, and what its clients would get."""

    def __init__(self, backbone: SharedBackbone, name: str, settle_seconds: float) -> None:
        self.name = name
        self.notifier = WebSocketRpcEventNotifier()
        self.broadcaster = EventBroadcaster(
            "memory://",
            self.notifier,
            channel=CHANNEL,
            broadcast_type=backbone.factory,
            backoff_min=0.01,
            backoff_max=0.02,
            operation_timeout=1.0,
            settle_seconds=settle_seconds,
        )
        self.store: list[tuple[str, object]] = []

    async def record(self, subscription: Subscription, data: object) -> None:
        self.store.append((subscription.topic, data))

    async def publish(self, topic: str, data: object) -> None:
        await self.notifier.notify([topic], data, notifier_id=f"{self.name}-publisher")


@asynccontextmanager
async def _running(*workers: Worker) -> AsyncGenerator[None]:
    """The workers, each listening to the backbone and sharing its own notifications."""
    async with AsyncExitStack() as stack:
        for worker in workers:
            await worker.notifier.subscribe(f"{worker.name}-store", ALL_TOPICS, worker.record)
            await stack.enter_async_context(worker.broadcaster)
        yield


@pytest.mark.asyncio
async def test_workers_converge_after_a_backbone_outage() -> None:
    backbone = SharedBackbone()
    a = Worker(backbone, "A", settle_seconds=0.05)
    b = Worker(backbone, "B", settle_seconds=0.05)
    async with _running(a, b):
        await until(lambda: backbone.subscriber_count() == 2)

        await a.publish("policy_data", {"u": 1})
        await until(lambda: ("policy_data", {"u": 1}) in b.store)

        backbone.fault()
        await until(lambda: a.broadcaster.in_gap and b.broadcaster.in_gap)

        await a.publish("policy_data", {"u": 2})
        assert ("policy_data", {"u": 2}) in a.store
        assert ("policy_data", {"u": 2}) not in b.store

        backbone.recover()
        await until(lambda: ("policy_data", {"u": 2}) in b.store)

        for store in (a.store, b.store):
            assert ("policy_data", {"u": 1}) in store
            assert ("policy_data", {"u": 2}) in store


@pytest.mark.asyncio
async def test_the_resync_hook_runs_once_for_an_outage_that_flaps_before_it_settles() -> None:
    backbone = SharedBackbone()
    settle = 0.3
    worker = Worker(backbone, "A", settle_seconds=settle)
    resyncs: list[int] = []

    async def resync() -> None:
        resyncs.append(worker.broadcaster.gap_count)

    worker.broadcaster.on_reconnect(resync)
    async with _running(worker):
        await until(lambda: worker.broadcaster.is_connected)
        for _ in range(2):
            backbone.fault()
            await until(lambda: worker.broadcaster.in_gap)
            backbone.recover()
            await until(lambda: worker.broadcaster.is_connected)

        await until(lambda: resyncs)
        await asyncio.sleep(settle * 2)

        assert resyncs == [2]
