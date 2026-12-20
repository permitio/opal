"""A connection the client loses to opal-server, or cannot make, is a WARNING.

One that the client ends itself is not. The reason the server gives for
refusing the client is a WARNING too.
"""

import asyncio
import socket
from collections.abc import Callable
from unittest.mock import AsyncMock

import aiohttp.client
import pytest
from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase
from opal_client.data.updater import DataUpdater
from opal_client.limiter import StartupLoadLimiter
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.pubsub_connection import pubsub_connect_kwargs
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import stop_after_attempt
from websockets.asyncio.server import ServerConnection, serve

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
    assert "url-password" not in "".join(warnings)


def _unreachable_warnings(lines: list[str]) -> list[str]:
    return [line for line in lines if "WARNING" in line and "pub/sub connection" in line]


@pytest.mark.asyncio
async def test_the_client_warns_when_the_server_does_not_answer_the_load_limit_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout = aiohttp.ClientTimeout(total=0.1)
    monkeypatch.setattr(aiohttp.client, "DEFAULT_TIMEOUT", timeout)
    asked = asyncio.Event()

    async def never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        asked.set()
        await reader.read()
        writer.close()

    async with await asyncio.start_server(never_answer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        limiter = StartupLoadLimiter(f"http://127.0.0.1:{port}", "client-token")
        ask_once = limiter.wait_for_server_ready.retry_with(stop=stop_after_attempt(1))
        with capture_logs() as logs, pytest.raises(TimeoutError):
            await ask_once(limiter)

    assert asked.is_set()
    [line] = [line for line in logs.text if "server connection error" in line]
    assert "WARNING" in line
    assert "server connection error: TimeoutError" in line


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "warned"), [(1008, True), (1000, False)])
async def test_the_client_warns_of_the_reason_the_server_refuses_it_with(
    code: int, *, warned: bool
) -> None:
    async def close(peer: ServerConnection) -> None:
        await peer.close(code, "turn on OPAL_A_SETTING")

    async with serve(close, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        connection = pubsub_connect_kwargs()["websocket_client_handler_cls"]()
        await connection.connect(f"ws://127.0.0.1:{port}")
        with capture_logs() as logs:
            message = await asyncio.wait_for(connection.recv(), 30)
        await connection.close()

    assert message is None
    lines = [line for line in logs.text if "turn on OPAL_A_SETTING" in line]
    assert [line.split("|")[1].strip() for line in lines] == (["WARNING"] if warned else [])
