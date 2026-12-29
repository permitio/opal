"""The largest message the client takes on its pub/sub connections.

OPAL_PUBSUB_MAX_MESSAGE_BYTES sets it, 1 MiB by default (the websocket
library's own default). Raised together with the server's limits
(OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES, OPAL_DATA_UPDATE_MAX_BYTES),
larger data updates are applied on the open connection.

A message above the client's limit closes the connection (the websocket
protocol leaves no other way); the client logs a WARNING that names the
client's and the server's settings, then reconnects. So does a message the
client publishes above the server's limit, which the server closes the
connection on: the limit that the WARNING's reason names tells the two apart.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Self

import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubClient, PubSubEndpoint
from fastapi_websocket_rpc.rpc_channel import RpcChannel, RpcChannelClosedException
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.tests.redaction_fixtures import capture_logs

TOPIC = "policy_data"


class InProcessPubSubServer:
    def __init__(self, ws_max_size: int = 16 * 1024 * 1024) -> None:
        self.endpoint = PubSubEndpoint()
        app = FastAPI()
        self.endpoint.register_route(app, "/ws")
        self.server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=0, log_level="warning", ws_max_size=ws_max_size
            )
        )
        self.url = ""

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self.server.serve())
        while not self.server.started:  # noqa: ASYNC110  # uvicorn's Server sets no event once started
            await asyncio.sleep(0.05)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws"
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.server.should_exit = True
        await self._task


@pytest_asyncio.fixture
async def pubsub_server() -> AsyncIterator[InProcessPubSubServer]:
    async with InProcessPubSubServer() as server:
        yield server


class ConnectionCounter:
    def __init__(self) -> None:
        self.connects = 0
        self.connected = asyncio.Event()
        self.client: PubSubClient | None = None

    async def on_connect(self, client: PubSubClient, _channel: RpcChannel) -> None:
        self.connects += 1
        self.client = client
        self.connected.set()


def _update_of(size: int) -> dict[str, object]:
    return {
        "reason": "large inline update",
        "entries": [
            {
                "url": "",
                "data": {"blob": "x" * size},
                "dst_path": "/large",
                "topics": [TOPIC],
            }
        ],
    }


async def _connected_updater(url: str, counter: ConnectionCounter) -> DataUpdater:
    updater = DataUpdater(
        token="client-token",
        pubsub_url=url,
        data_sources_config_url="http://127.0.0.1:1/data/config",
        fetch_on_connect=False,
        data_topics=[TOPIC],
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
        on_connect=[counter.on_connect],
    )
    await updater.start()
    await asyncio.wait_for(counter.connected.wait(), timeout=30)
    counter.connected.clear()
    return updater


@pytest.mark.asyncio
async def test_a_raised_limit_applies_larger_updates_on_the_same_connection(
    pubsub_server: InProcessPubSubServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        opal_client_config,
        "PUBSUB_MAX_MESSAGE_BYTES",
        4 * 1024 * 1024,
        raising=False,
    )
    counter = ConnectionCounter()
    updater = await _connected_updater(pubsub_server.url, counter)
    store = updater._policy_store
    assert isinstance(store, MockPolicyStoreClient)
    try:
        await pubsub_server.endpoint.publish([TOPIC], data=_update_of(2 * 1024 * 1024))
        await asyncio.wait_for(store.wait_for_data(), timeout=30)
    finally:
        await asyncio.wait_for(updater.stop(), timeout=30)

    assert len(store._data["/large"]["blob"]) == 2 * 1024 * 1024
    assert counter.connects == 1


@pytest.mark.asyncio
async def test_a_message_over_the_limit_is_logged_with_the_setting(
    pubsub_server: InProcessPubSubServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_client_config, "PUBSUB_MAX_MESSAGE_BYTES", 100_000, raising=False)
    counter = ConnectionCounter()
    with capture_logs() as logs:
        updater = await _connected_updater(pubsub_server.url, counter)
        try:
            await pubsub_server.endpoint.publish([TOPIC], data=_update_of(200_000))
            await asyncio.wait_for(counter.connected.wait(), timeout=30)
        finally:
            await asyncio.wait_for(updater.stop(), timeout=30)

    warnings = [
        line for line in logs.text if "WARNING" in line and "OPAL_PUBSUB_MAX_MESSAGE_BYTES" in line
    ]
    assert len(warnings) == 1
    assert "(100000 bytes)" in warnings[0]
    assert "limit of 100000 bytes" in warnings[0]
    assert "OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES" in warnings[0]
    assert "OPAL_DATA_UPDATE_MAX_BYTES" in warnings[0]
    assert counter.connects == 2


@pytest.mark.asyncio
async def test_a_publish_over_the_servers_limit_is_not_taken_for_a_message_from_the_server() -> (
    None
):
    """Code that embeds the client may publish on an updater's connection."""
    counter = ConnectionCounter()
    async with InProcessPubSubServer(ws_max_size=50_000) as pubsub_server:
        with capture_logs() as logs:
            updater = await _connected_updater(pubsub_server.url, counter)
            try:
                assert counter.client is not None
                with pytest.raises(RpcChannelClosedException):
                    await counter.client.publish([TOPIC], data=_update_of(100_000))
                await asyncio.wait_for(counter.connected.wait(), timeout=30)
            finally:
                await asyncio.wait_for(updater.stop(), timeout=30)

    [warning] = [
        line for line in logs.text if "WARNING" in line and "OPAL_PUBSUB_MAX_MESSAGE_BYTES" in line
    ]
    assert "limit of 50000 bytes" in warning
    assert "refused a message that the client published" in warning
    assert "on a message from the server larger than" not in warning
    assert counter.connects == 2


def test_the_default_limit_is_one_mebibyte() -> None:
    assert opal_client_config.PUBSUB_MAX_MESSAGE_BYTES == 1024 * 1024
