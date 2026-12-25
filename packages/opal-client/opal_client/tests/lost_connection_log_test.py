"""A connection the client loses to opal-server, or cannot make, is a WARNING.

One that the client ends itself is not.
"""

import asyncio
import logging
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
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import stop_after_attempt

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
    make_updater: Callable[..., DataUpdater | PolicyUpdater], caplog: pytest.LogCaptureFixture
) -> None:
    """The pub/sub library logs each failed attempt, and the wait before the next.

    The attempt at WARNING, with the error's type; the wait at INFO, with the server's address.
    No line shows the credentials in the URL.
    """
    caplog.set_level(logging.INFO, logger="fastapi_ws_rpc")
    port = _unused_port()
    updater = make_updater(
        token="client-token",
        pubsub_url=f"ws://client:url-password@127.0.0.1:{port}/ws",
        policy_store=MockPolicyStoreClient(),
    )

    with capture_logs() as logs:
        await updater.start()
        async with asyncio.timeout(30):
            while not _records(caplog, "Connecting to "):  # noqa: ASYNC110  # a captured log sets no event
                await asyncio.sleep(0.01)
        await updater.stop()

    failure = _records(caplog, "RPC connection failed")[0]
    assert failure.levelno == logging.WARNING
    assert failure.getMessage().startswith("RPC connection failed (ConnectionRefusedError")
    wait = _records(caplog, "Connecting to ")[0]
    assert wait.levelno == logging.INFO
    assert wait.getMessage().startswith(f"Connecting to 127.0.0.1:{port} again in ")
    lines = [record.getMessage() for record in caplog.records] + logs.text
    assert not [line for line in lines if "url-password" in line]


def _records(caplog: pytest.LogCaptureFixture, start: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage().startswith(start)]


@pytest.mark.asyncio
async def test_the_client_warns_when_the_server_does_not_answer_the_load_limit_request() -> None:
    clock = LoopClock()
    time_limit = aiohttp.client.DEFAULT_TIMEOUT.total
    assert time_limit is not None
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
        with capture_logs() as logs:
            request = asyncio.ensure_future(ask_once(limiter))
            await asyncio.wait_for(asked.wait(), 30)
            clock.advance(time_limit + 1)
            await asyncio.wait({request}, timeout=30)
        with pytest.raises(TimeoutError):
            request.result()

    [line] = [line for line in logs.text if "server connection error" in line]
    assert "WARNING" in line
    assert "server connection error: TimeoutError" in line
