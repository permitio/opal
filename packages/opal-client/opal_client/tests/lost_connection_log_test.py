"""A connection the client loses to opal-server, or cannot make, is a WARNING.

One that the client ends itself is not.
"""

import asyncio
import socket
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.tests.redaction_fixtures import capture_logs

URL = "ws://127.0.0.1:1/ws"


def _channel() -> RpcChannel:
    return RpcChannel(RpcMethodsBase(), AsyncMock())


@pytest.mark.asyncio
async def test_the_policy_updater_warns_of_a_lost_connection_but_not_of_its_own_stop() -> None:
    updater = PolicyUpdater(
        token="client-token", pubsub_url=URL, policy_store=MockPolicyStoreClient()
    )

    with capture_logs() as lost:
        await updater._on_disconnect(_channel())
    await updater.stop()
    with capture_logs() as stopped:
        await updater._on_disconnect(_channel())

    assert _levels(lost.text) == ["WARNING"]
    assert _levels(stopped.text) == ["INFO"]


@pytest.mark.asyncio
async def test_the_data_updater_warns_of_a_lost_connection_but_not_of_its_own_stop() -> None:
    updater = DataUpdater(
        token="client-token", pubsub_url=URL, policy_store=MockPolicyStoreClient()
    )

    with capture_logs() as lost:
        await updater.on_disconnect(_channel())
    await updater.stop()
    with capture_logs() as stopped:
        await updater.on_disconnect(_channel())

    assert _levels(lost.text) == ["WARNING"]
    assert _levels(stopped.text) == ["INFO"]


def _levels(lines: list[str]) -> list[str]:
    return [line.split("|")[1].strip() for line in lines if "Disconnected from server" in line]


def _unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("make_updater", [DataUpdater, PolicyUpdater], ids=["data", "policy"])
async def test_the_client_warns_when_it_cannot_reach_the_server(
    make_updater: Callable[..., DataUpdater | PolicyUpdater],
) -> None:
    port = _unused_port()
    updater = make_updater(
        token="client-token",
        pubsub_url=f"ws://client:url-password@127.0.0.1:{port}/ws",
        policy_store=MockPolicyStoreClient(),
    )

    with capture_logs() as logs:
        await updater.start()
        async with asyncio.timeout(30):
            while not (warnings := _unreachable_warnings(logs.text)):  # noqa: ASYNC110  # a captured log sets no event
                await asyncio.sleep(0.01)
        await updater.stop()

    assert f"127.0.0.1:{port}/ws" in warnings[0]
    assert "ConnectionRefusedError" in warnings[0]
    assert "retrying in" in warnings[0]
    assert "url-password" not in "".join(logs.text)


def _unreachable_warnings(lines: list[str]) -> list[str]:
    return [line for line in lines if "WARNING" in line and "pub/sub connection" in line]
