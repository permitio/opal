"""The full reload after a reconnect can wait a random time first.

When an updater's connection to the server comes back, it reloads at once.
A server restart reconnects every client at about the same time: with
OPAL_RECONNECT_RELOAD_JITTER_SECONDS above 0 the updater waits a random
time of up to that before its full reload, so the clients' reloads do not
all reach the server and the data sources at once. The first connection
after the updater starts (or is reset, as when connectivity is enabled
again) reloads at once with any value.

A stop, or the new connection closing, ends the wait at once: no reload
follows, and after a close the updater connects again. After a connect
callback of the code that embeds the client raised, it connects again too, but
only once it has reloaded.

The tests choose the time drawn: an hour, a wait only an event can end, or
none. Each then follows the updater from event to event.
"""

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
import pytest_asyncio
import uvicorn
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI
from fastapi_websocket_pubsub import PubSubClient, PubSubEndpoint
from fastapi_websocket_rpc import RpcMethodsBase
from fastapi_websocket_rpc.rpc_channel import RpcChannel, RpcChannelClosedException
from opal_client import pubsub_connection
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.data import DataSourceConfig
from opal_common.tests.loop_clock import LoopClock, loop_turns

AN_HOUR = 3600
#: The longest wait that the tests with a wait set.
LONGEST_WAIT = 5
#: How long a test waits for an event before it fails. Only a broken wait gets there.
STUCK = 30
#: How the RPC library names a line of this file, as the place an error was raised.
_THIS_FILE = "tests/reconnect_reload_jitter_test.py"
#: The directory of a fetch queued after the others: once the server is asked
#: for it, it was asked for everything queued before.
LAST = "last-fetch"

type _OnConnect = Callable[[PubSubClient, RpcChannel], Coroutine[object, object, None]]
type _Requests = Callable[[], Awaitable[int]]
type _MakeUpdater = Callable[..., tuple[DataUpdater | PolicyUpdater, _OnConnect, _Requests]]


class PolicyServer:
    """Answers GET /policy with an empty bundle and counts the requests."""

    def __init__(self) -> None:
        self.requests = 0
        self.asked_last = asyncio.Event()
        app = web.Application()
        app.router.add_get("/policy", self._policy)
        self.server = TestServer(app)

    async def _policy(self, request: web.Request) -> web.Response:
        if request.query.getall("path", []) == [LAST]:
            self.asked_last.set()
        else:
            self.requests += 1
        return web.json_response(
            {"manifest": [], "hash": "b" * 40, "data_modules": [], "policy_modules": []}
        )


@pytest_asyncio.fixture
async def policy_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PolicyServer]:
    stand_in = PolicyServer()
    await stand_in.server.start_server()
    base_url = str(stand_in.server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "SERVER_URL", base_url)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


def _data_updater(
    _policy_server: PolicyServer | None = None,
    pubsub_url: str = "ws://127.0.0.1:1/ws",
    **kwargs: Any,
) -> tuple[DataUpdater, _OnConnect, _Requests]:
    """A data updater, its on_connect, and the count of its requests.

    The requests counted are those for the data sources configuration.
    """
    updater = DataUpdater(
        token="client-token",
        pubsub_url=pubsub_url,
        data_sources_config_url="http://127.0.0.1:1/data/config",
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
        **kwargs,
    )
    get_config = AsyncMock(return_value=DataSourceConfig(entries=[]))
    updater.get_policy_data_config = get_config

    async def requests() -> int:
        return get_config.await_count

    return updater, updater.on_connect, requests


def _policy_updater(
    policy_server: PolicyServer, pubsub_url: str = "ws://127.0.0.1:1/ws", **kwargs: Any
) -> tuple[PolicyUpdater, _OnConnect, _Requests]:
    """A policy updater, its on_connect, and the count of its requests.

    The requests counted are those for a policy bundle, once every fetch it has queued ran.
    """
    updater = PolicyUpdater(
        token="client-token",
        pubsub_url=pubsub_url,
        policy_store=MockPolicyStoreClient(),
        **kwargs,
    )

    async def requests() -> int:
        policy_server.asked_last.clear()
        await updater.trigger_update_policy([LAST])
        started = updater._policy_update_task is not None
        fetching = None if started else asyncio.create_task(updater.handle_policy_updates())
        try:
            async with asyncio.timeout(STUCK):
                await policy_server.asked_last.wait()
        finally:
            if fetching is not None:
                fetching.cancel()
                await fetching
        return policy_server.requests

    return updater, updater._on_connect, requests


UPDATERS = pytest.mark.parametrize(
    "make_updater", [_data_updater, _policy_updater], ids=["data", "policy"]
)


class Draws:
    """Stands in for the ``random`` module: each draw gives ``delay``."""

    def __init__(self) -> None:
        self.delay: float = AN_HOUR
        self.ranges: list[tuple[float, float]] = []
        self._drawn = asyncio.Event()

    def uniform(self, low: float, high: float) -> float:
        self.ranges.append((low, high))
        self._drawn.set()
        return self.delay

    async def next(self) -> None:
        """Waits until an updater draws the time it is about to wait."""
        async with asyncio.timeout(STUCK):
            await self._drawn.wait()
        self._drawn.clear()


@pytest_asyncio.fixture
async def draws(monkeypatch: pytest.MonkeyPatch) -> Draws:
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", LONGEST_WAIT)
    stand_in = Draws()
    # this module's draws only: the retries of a connection attempt draw too
    monkeypatch.setattr(pubsub_connection, "random", stand_in)
    return stand_in


def _channel() -> RpcChannel:
    return RpcChannel(RpcMethodsBase(), AsyncMock())


async def _connect(on_connect: _OnConnect) -> None:
    async with asyncio.timeout(STUCK):
        await on_connect(MagicMock(), _channel())


async def _ended(task: asyncio.Task[None]) -> None:
    """Waits for ``task`` to end, however it does."""
    done, _ = await asyncio.wait({task}, timeout=STUCK)
    assert done, "the wait did not end"


@pytest.mark.asyncio
@UPDATERS
async def test_a_reconnect_reloads_after_the_time_drawn(
    make_updater: _MakeUpdater, policy_server: PolicyServer, draws: Draws
) -> None:
    _, on_connect, requests = make_updater(policy_server)
    await _connect(on_connect)
    assert await requests() == 1
    assert draws.ranges == []

    draws.delay = 0
    await _connect(on_connect)

    assert await requests() == 2
    assert draws.ranges == [(0, LONGEST_WAIT)]


@pytest.mark.asyncio
@UPDATERS
async def test_a_reconnect_does_not_reload_during_the_wait(
    make_updater: _MakeUpdater, policy_server: PolicyServer, draws: Draws
) -> None:
    _, on_connect, requests = make_updater(policy_server)
    await _connect(on_connect)

    reconnect = asyncio.create_task(on_connect(MagicMock(), _channel()))
    await draws.next()

    assert await requests() == 1
    assert not reconnect.done()
    reconnect.cancel()
    await _ended(reconnect)
    assert reconnect.cancelled()
    assert await requests() == 1


@pytest.mark.asyncio
@UPDATERS
async def test_the_first_connect_after_a_reset_reloads_at_once(
    make_updater: _MakeUpdater, policy_server: PolicyServer, draws: Draws
) -> None:
    updater, on_connect, requests = make_updater(policy_server)
    await _connect(on_connect)

    updater.reset()
    await _connect(on_connect)

    assert await requests() == 2
    assert draws.ranges == []


@pytest.mark.asyncio
@UPDATERS
async def test_zero_turns_the_wait_off(
    make_updater: _MakeUpdater,
    policy_server: PolicyServer,
    draws: Draws,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0)
    _, on_connect, requests = make_updater(policy_server)

    await _connect(on_connect)
    await _connect(on_connect)

    assert await requests() == 2
    assert draws.ranges == []


def test_there_is_no_wait_by_default() -> None:
    assert opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS == 0


@pytest.mark.asyncio
@UPDATERS
async def test_stop_ends_the_wait_and_skips_the_reload(
    make_updater: _MakeUpdater, policy_server: PolicyServer, draws: Draws
) -> None:
    updater, on_connect, requests = make_updater(policy_server)
    await _connect(on_connect)
    reconnect = asyncio.create_task(on_connect(MagicMock(), _channel()))
    await draws.next()

    await updater.stop()

    await _ended(reconnect)
    assert reconnect.exception() is None
    assert await requests() == 1


class PubSubServer:
    """A pub/sub server that can close its clients' connections.

    It does so as a worker of the OPAL server does after a gap of its broadcast channel.
    """

    def __init__(self) -> None:
        self._endpoint = PubSubEndpoint()
        app = FastAPI()
        self._endpoint.register_route(app, "/ws")
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        # Listening from here on, so a client may connect before the server runs.
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self._socket.getsockname()[1]}/ws"

    async def __aenter__(self) -> Self:
        self._serving = asyncio.create_task(self._server.serve([self._socket]))
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.should_exit = True
        await self._serving

    async def close_connections(self) -> None:
        for websocket in list(self._endpoint.endpoint.manager.active_connections):
            await websocket.close(code=1012)


@pytest.mark.asyncio
@UPDATERS
async def test_a_connection_closed_during_the_wait_is_made_again(
    make_updater: _MakeUpdater,
    policy_server: PolicyServer,
    draws: Draws,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The servers of a fleet resync their clients one after the other.

    So a client that just connected again can lose that connection too. That
    is no error: the pub/sub library logs none, and no traceback.
    """
    caplog.set_level(logging.INFO)
    connections: asyncio.Queue[str] = asyncio.Queue()

    async def on_connect(_client: PubSubClient, channel: RpcChannel) -> None:
        connections.put_nowait(channel.id)

    async def next_connection() -> str:
        async with asyncio.timeout(STUCK):
            return await connections.get()

    async with PubSubServer() as server:
        updater, _, _ = make_updater(policy_server, pubsub_url=server.url, on_connect=[on_connect])
        await updater.start()
        try:
            first = await next_connection()
            await server.close_connections()
            second = await next_connection()
            await draws.next()

            await server.close_connections()

            third = await next_connection()
            assert len({first, second, third}) == 3
        finally:
            await updater.stop()
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == []


@pytest.mark.asyncio
@UPDATERS
async def test_a_connect_callback_that_always_fails_does_not_keep_the_updater_from_reloading(
    make_updater: _MakeUpdater, policy_server: PolicyServer, draws: Draws
) -> None:
    async def on_connect(_client: PubSubClient, _channel: RpcChannel) -> None:
        msg = "a fault"
        raise RuntimeError(msg)

    draws.delay = 5
    clock = LoopClock()
    async with PubSubServer() as server:
        updater, _, requests = make_updater(
            policy_server, pubsub_url=server.url, on_connect=[on_connect]
        )
        await updater.start()
        try:
            await draws.next()  # connected for the second time
            draws.delay = AN_HOUR
            await loop_turns()  # the callback has failed, and the reload still waits
            clock.advance(5)
            await draws.next()  # and for the third

            assert await requests() == 2
        finally:
            await updater.stop()


@pytest.mark.asyncio
async def test_after_a_load_that_ended_as_cancelled_the_updater_connects_again(
    draws: Draws,
) -> None:
    """As when something that the load awaits is cancelled: nothing was loaded."""
    async with PubSubServer() as server:
        updater, _, _ = _data_updater(pubsub_url=server.url)
        updater.get_policy_data_config = AsyncMock(side_effect=asyncio.CancelledError)
        await updater.start()
        try:
            await draws.next()  # connected for the second time
        finally:
            await updater.stop()


@pytest.mark.asyncio
@UPDATERS
@pytest.mark.parametrize(
    ("error", "line"),
    [
        pytest.param(
            aiohttp.ServerDisconnectedError(),
            f"RPC connection failed (ServerDisconnectedError) at {_THIS_FILE}:",
            id="server-disconnected",
        ),
        pytest.param(
            RpcChannelClosedException("closed"),
            "RPC connection failed (RpcChannelClosedException)",
            id="channel-closed",
        ),
        pytest.param(
            KeyError("a fault"),
            f"RPC connection failed (KeyError) at {_THIS_FILE}:",
            id="a-fault-names-its-place",
        ),
    ],
)
async def test_a_failing_connect_callback_is_one_warning_without_a_traceback(
    make_updater: _MakeUpdater,
    policy_server: PolicyServer,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    line: str,
) -> None:
    """The pub/sub library logs it, and connects again.

    Its WARNING names the error's type, and the line of the callback that raised it, but not
    the error's text. A server that went away while the client connected is no ERROR, and
    neither is a fault in the callback.
    """
    caplog.set_level(logging.INFO)
    connections: list[str] = []
    connected_again = asyncio.Event()

    async def on_connect(_client: PubSubClient, channel: RpcChannel) -> None:
        connections.append(channel.id)
        if len(connections) == 1:
            raise error
        connected_again.set()

    async with PubSubServer() as server:
        updater, _, _ = make_updater(policy_server, pubsub_url=server.url, on_connect=[on_connect])
        await updater.start()
        try:
            async with asyncio.timeout(STUCK):
                await connected_again.wait()
        finally:
            await updater.stop()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    tracebacks = [
        r for r in caplog.records if isinstance(r.exc_info, tuple) and r.exc_info[1] is not None
    ]
    assert tracebacks == []
    failures = [r for r in caplog.records if r.getMessage().startswith("RPC connection failed")]
    assert [r.levelno for r in failures] == [logging.WARNING]
    assert failures[0].getMessage().startswith(line)


@pytest.mark.parametrize(
    ("error", "lost"),
    [
        pytest.param(TimeoutError(), True, id="a-request-the-server-did-not-answer-in-time"),
        pytest.param(ConnectionResetError(), True, id="connection-reset"),
        pytest.param(RpcChannelClosedException("closed"), True, id="channel-closed"),
        pytest.param(aiohttp.ServerDisconnectedError(), True, id="server-disconnected"),
        pytest.param(
            aiohttp.ClientSSLError(MagicMock(), OSError("bad certificate")),
            False,
            id="tls-is-a-fault-of-the-setup",
        ),
        pytest.param(KeyError("a fault"), False, id="a-fault"),
    ],
)
def test_what_counts_as_losing_the_server(error: BaseException, *, lost: bool) -> None:
    """A request the server does not answer in time raises TimeoutError in aiohttp."""
    assert pubsub_connection.lost_server(error) is lost
