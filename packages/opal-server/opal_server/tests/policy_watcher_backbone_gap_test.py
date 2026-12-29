"""The policy watcher's leader and the broadcaster backbone.

A webhook can reach any worker, which publishes it on the webhook topic for the leader. One
published during a backbone gap never reaches the leader, so after each gap the leader pulls
the policy repo once in its place (in scopes mode it runs a sync pass instead: see
scopes_task_wiring_test). A broadcaster that gives up stops the watcher.
"""

import asyncio
from typing import override

import pytest
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_notifier import EventNotifier
from opal_server.config import opal_server_config
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.tests.scope_policy_clone_wait_test import on_idle_clock, until
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone

# The fixture the tests with a broadcaster use, from the module that defines it. On its clock
# the broadcaster's first subscribe, a gap once it outlasts operation_timeout, takes no time.
__all__ = ["on_idle_clock"]


class _Watcher(BasePolicyWatcherTask):
    """A watcher that records each pull it is asked for."""

    def __init__(self, endpoint: PubSubEndpoint) -> None:
        super().__init__(endpoint)
        self.pulls: list[tuple[str, object]] = []

    @override
    async def trigger(self, topic: str, data: object) -> None:
        self.pulls.append((topic, data))


def _endpoint(backbone: SharedBackbone, max_retries: int = 0) -> PubSubEndpoint:
    notifier = EventNotifier()
    broadcaster = EventBroadcaster(
        "memory://",
        notifier,
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        max_retries=max_retries,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
        settle_seconds=0,
    )
    return PubSubEndpoint(broadcaster=broadcaster, notifier=notifier)


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.parametrize("resync", [True, False])
@pytest.mark.asyncio
async def test_the_leader_pulls_once_after_a_backbone_gap(
    monkeypatch: pytest.MonkeyPatch, *, resync: bool
) -> None:
    """One pull per gap, with OPAL_BROADCAST_RESYNC_ON_RECONNECT on or off.

    The setting is about the clients' reconnect; one check of the policy
    source reconnects none, and nothing else brings a missed webhook's
    commit before the next poll.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", resync)
    backbone = SharedBackbone()
    endpoint = _endpoint(backbone)
    broadcaster = endpoint.broadcaster
    assert broadcaster is not None
    watcher = _Watcher(endpoint)
    hooks_ran = asyncio.Event()

    async def after_the_watchers_hook() -> None:
        hooks_ran.set()

    async with watcher:
        await until(lambda: broadcaster.is_connected)
        assert watcher.pulls == []
        # The watcher added its hook before it connected: this one runs after it.
        broadcaster.on_reconnect(after_the_watchers_hook)

        backbone.fault()
        await until(lambda: broadcaster.in_gap)
        backbone.recover()

        await asyncio.wait_for(hooks_ran.wait(), 30)
    # Each pull the watcher's hook started ran before this test went on.
    assert watcher.pulls == [(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, None)]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_webhook_published_on_the_topic_makes_the_leader_pull() -> None:
    endpoint = _endpoint(SharedBackbone())
    watcher = _Watcher(endpoint)
    async with watcher:
        await until(lambda: endpoint.broadcaster is not None and endpoint.broadcaster.is_connected)
        await endpoint.publish([opal_server_config.POLICY_REPO_WEBHOOK_TOPIC], {"repo": "x"})
        await until(lambda: watcher.pulls)
    assert watcher.pulls == [(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, {"repo": "x"})]


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_broadcaster_that_gives_up_stops_the_watcher() -> None:
    backbone = SharedBackbone()
    endpoint = _endpoint(backbone, max_retries=2)
    broadcaster = endpoint.broadcaster
    assert broadcaster is not None
    watcher = _Watcher(endpoint)
    async with watcher:
        await until(lambda: broadcaster.is_connected)
        backbone.fault()
        await asyncio.wait_for(watcher.wait_until_should_stop(), timeout=30)
    assert watcher.pulls == []


@pytest.mark.asyncio
async def test_without_a_broadcaster_the_watcher_only_subscribes() -> None:
    endpoint = PubSubEndpoint(notifier=EventNotifier())
    watcher = _Watcher(endpoint)
    webhook = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    async with watcher:
        # It subscribes in a task of its own, and a publish without a broadcaster is delivered
        # at once.
        await until(lambda: webhook in endpoint.notifier._topics)
        await endpoint.publish([webhook], None)
        await until(lambda: watcher.pulls)
        assert watcher.pulls == [(webhook, None)]
        assert not watcher._init_should_stop().is_set()
