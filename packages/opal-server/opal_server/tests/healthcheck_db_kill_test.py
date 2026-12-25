"""The broadcaster's health, as /healthcheck and /healthz/live read it, when the backbone dies.

A real ``EventBroadcaster`` reader runs against a shared in-memory backbone whose ``fault()``
stands for a killed database and ``recover()`` for its return:

* A backbone that comes back keeps the reader running (it reconnects), so the worker stays
  healthy: no needless restart during a blip.
* A backbone the reader gives up on (``BROADCAST_RECONNECT_MAX_RETRIES`` failures in a row)
  makes the worker unhealthy, so Kubernetes can act.

health_endpoints_test.py ties these states to the server's routes.
"""

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi_websocket_pubsub import EventBroadcaster
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    WebSocketRpcEventNotifier,
)
from opal_server import health
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone

if TYPE_CHECKING:
    from opal_server.server import OpalServer


def _broadcaster(backbone: SharedBackbone, max_retries: int) -> EventBroadcaster:
    return EventBroadcaster(
        "memory://",
        WebSocketRpcEventNotifier(),
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        max_retries=max_retries,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
    )


def _healthy(broadcaster: EventBroadcaster) -> bool:
    server = SimpleNamespace(pubsub=SimpleNamespace(broadcaster=broadcaster))
    return health._reader_healthy(cast("OpalServer", cast("Any", server)))


@pytest.mark.asyncio
async def test_the_worker_stays_healthy_through_a_backbone_that_comes_back() -> None:
    backbone = SharedBackbone()
    broadcaster = _broadcaster(backbone, max_retries=0)
    async with broadcaster.get_listening_context():
        await until(lambda: backbone.subscriber_count() >= 1)
        assert _healthy(broadcaster)

        backbone.fault()
        opened = backbone.opened
        await until(lambda: backbone.opened >= opened + 3)
        assert broadcaster.in_gap
        assert _healthy(broadcaster)

        backbone.recover()
        await until(lambda: backbone.subscriber_count() >= 1)
        assert not broadcaster.in_gap
        assert _healthy(broadcaster)


@pytest.mark.asyncio
async def test_the_worker_is_unhealthy_once_the_reader_gives_up() -> None:
    backbone = SharedBackbone()
    broadcaster = _broadcaster(backbone, max_retries=3)
    async with broadcaster.get_listening_context():
        await until(lambda: backbone.subscriber_count() >= 1)
        assert _healthy(broadcaster)

        backbone.fault()
        reader = broadcaster.get_reader_task()
        assert reader is not None
        await asyncio.wait_for(asyncio.wait({reader}), timeout=30)

        assert not _healthy(broadcaster)


def test_the_check_is_off_without_a_broadcaster_or_with_the_setting_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = SimpleNamespace(pubsub=SimpleNamespace(broadcaster=None))
    assert health._reader_healthy(cast("OpalServer", cast("Any", server)))
    monkeypatch.setattr(health.opal_server_config, "BROADCAST_HEALTHCHECK_ENABLED", False)
    broken = SimpleNamespace(is_healthy=False)
    server = SimpleNamespace(pubsub=SimpleNamespace(broadcaster=broken))
    assert health._reader_healthy(cast("OpalServer", cast("Any", server)))
