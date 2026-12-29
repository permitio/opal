from typing import cast

import pytest
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.pubsub_resilience import ReconnectingBroadcaster, SafeConnectionManager
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub
from starlette.websockets import WebSocket, WebSocketState


class _FakeWebSocket:
    def __init__(self, state: WebSocketState = WebSocketState.CONNECTING) -> None:
        self.accepts = 0
        self.closed_code = None
        self.application_state = state

    async def accept(self) -> None:
        self.accepts += 1
        self.application_state = WebSocketState.CONNECTED

    async def close(self, code: int = 1000) -> None:
        self.closed_code = code


def test_double_disconnect_is_idempotent() -> None:
    manager = SafeConnectionManager()
    websocket = cast("WebSocket", object())
    manager.active_connections.append(websocket)

    manager.disconnect(websocket)
    assert websocket not in manager.active_connections

    # The upstream ConnectionManager would raise ValueError('list.remove(x): x not in
    # list') here; SafeConnectionManager must swallow it.
    manager.disconnect(websocket)
    assert websocket not in manager.active_connections


@pytest.mark.asyncio
async def test_the_connection_manager_accepts_only_a_socket_not_yet_accepted() -> None:
    manager = SafeConnectionManager()
    fresh = _FakeWebSocket(WebSocketState.CONNECTING)
    accepted = _FakeWebSocket(WebSocketState.CONNECTED)

    await manager.connect(cast("WebSocket", fresh))
    await manager.connect(cast("WebSocket", accepted))

    assert (fresh.accepts, accepted.accepts) == (1, 0)
    assert manager.active_connections == [fresh, accepted]


@pytest.mark.asyncio
async def test_close_all_staggered_closes_every_connection() -> None:
    manager = SafeConnectionManager()
    sockets = [_FakeWebSocket() for _ in range(4)]
    for websocket in sockets:
        await manager.connect(cast("WebSocket", websocket))

    # No jitter sleeps in the test.
    closed = await manager.close_all_staggered(min_interval=0, max_interval=0)

    assert closed == 4
    # 1012 = "Service Restart" — tells the client to reconnect (and re-reconcile).
    assert all(websocket.closed_code == 1012 for websocket in sockets)


@pytest.mark.asyncio
async def test_close_all_staggered_on_empty_is_noop() -> None:
    manager = SafeConnectionManager()
    assert await manager.close_all_staggered(min_interval=0, max_interval=0) == 0


@pytest.mark.asyncio
async def test_a_resync_logs_how_many_connections_it_closed_once_it_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", True)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_SETTLE_SECONDS", 0.0)
    pubsub = _pubsub(broadcaster_uri="memory://")
    websocket = _FakeWebSocket()
    await pubsub.endpoint.endpoint.manager.connect(cast("WebSocket", websocket))
    broadcaster = pubsub.broadcaster
    assert isinstance(broadcaster, ReconnectingBroadcaster)
    assert broadcaster._on_reconnect is not None

    with capture_logs() as logs:
        await broadcaster._on_reconnect()

    assert websocket.closed_code == 1012
    assert "Resynced this worker's clients: closed 1 connection(s)" in logs.text[-1]
