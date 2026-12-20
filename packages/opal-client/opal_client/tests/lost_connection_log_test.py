"""A connection the client loses to opal-server is a WARNING; one it ends itself is not."""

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
