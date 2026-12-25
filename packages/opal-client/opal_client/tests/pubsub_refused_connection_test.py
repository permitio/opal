"""The client waits before it connects again to a server that refused it.

The server refuses a client it has let in (its token expired, or it named a topic it may not
use) by closing the connection with code 1008 and a reason, or one that falls behind with 1013.
The pub/sub library then waits a random time of up to a second, twice as long after each refusal
that follows, 30 seconds at most. A connection that lasted a minute starts that again, and one
that lasted and was closed with another code (as the server's resync after a backbone gap does,
with 1012) has the client connect again at once. Each close is one WARNING with its code and
reason. A stop ends the wait.
"""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from itertools import pairwise
from types import SimpleNamespace

import pytest
from fastapi_websocket_pubsub import PubSubClient
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.pubsub_connection import pubsub_connect_kwargs
from opal_common.tests.loop_clock import LoopClock, loop_turns
from websockets.asyncio.server import ServerConnection, serve

#: How long a test waits for what must come before it fails.
STUCK = 30
AN_HOUR = 3600
REASON = "token expired"
#: How the library's line for the wait after a connection starts.
AGAIN = "Connecting to "


class ClosingServer:
    """Answers each subscribe, then closes the connection with the next of ``closes``.

    Once ``closes`` are used up, it keeps the connections it gets.
    """

    def __init__(self, *closes: tuple[int, str]) -> None:
        self._closes = list(closes)
        # when each connection came, on the event loop's clock
        self.connections: list[float] = []
        self.subscribed = asyncio.Event()
        self.may_close = asyncio.Event()
        self.may_close.set()

    async def serve(self, peer: ServerConnection) -> None:
        self.connections.append(asyncio.get_running_loop().time())
        async for message in peer:
            request = json.loads(message).get("request")
            if request is None:
                continue
            answer = {"call_id": request["call_id"], "result": True, "result_type": "bool"}
            await peer.send(json.dumps({"response": answer}))
            if request["method"] == "subscribe" and self._closes:
                self.subscribed.set()
                await self.may_close.wait()
                await peer.close(*self._closes.pop(0))


@asynccontextmanager
async def _listening(server: ClosingServer) -> AsyncGenerator[str]:
    """The URL of ``server``."""
    async with serve(server.serve, "127.0.0.1", 0) as listening:
        yield f"ws://127.0.0.1:{listening.sockets[0].getsockname()[1]}/ws"


@asynccontextmanager
async def _connected_to(server: ClosingServer) -> AsyncGenerator[None]:
    """An opal-client data updater that connects to ``server``."""
    async with _listening(server) as url:
        updater = DataUpdater(
            token="client-token",
            pubsub_url=url,
            data_sources_config_url="http://127.0.0.1:1/data/config",
            fetch_on_connect=False,
            data_topics=["policy_data"],
            policy_store=MockPolicyStoreClient(),
            should_send_reports=False,
        )
        await updater.start()
        try:
            yield
        finally:
            await asyncio.wait_for(updater.stop(), STUCK)


def _lines(caplog: pytest.LogCaptureFixture, start: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(start)]


def _waits(caplog: pytest.LogCaptureFixture) -> list[float]:
    """The wait that the library's line after each connection gives."""
    return [float(line.rsplit(" in ", 1)[1].removesuffix("s")) for line in _lines(caplog, AGAIN)]


async def _waited_times(caplog: pytest.LogCaptureFixture, count: int) -> None:
    async with asyncio.timeout(STUCK):
        while len(_lines(caplog, AGAIN)) < count:  # noqa: ASYNC110  # a captured log sets no event
            await asyncio.sleep(0.01)


async def _connected_times(server: ClosingServer, count: int) -> None:
    async with asyncio.timeout(STUCK):
        while len(server.connections) < count:  # noqa: ASYNC110  # the server counts, with no event
            await asyncio.sleep(0.01)


@pytest.fixture
def library_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger="fastapi_ws_rpc")
    return caplog


async def _on_update(**_kwargs: object) -> None:
    """What the updaters do with an update; no update comes here."""


def _draw(monkeypatch: pytest.MonkeyPatch, wait: float | None = None) -> None:
    """Have each random wait be ``wait``, or the longest it may be."""
    draws = SimpleNamespace(uniform=lambda _low, high: high if wait is None else wait)
    monkeypatch.setattr("fastapi_websocket_pubsub.pub_sub_client.random", draws)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1008, 1013])
async def test_a_refused_client_waits_twice_as_long_each_time(
    monkeypatch: pytest.MonkeyPatch, library_logs: pytest.LogCaptureFixture, code: int
) -> None:
    _draw(monkeypatch)
    waits = [1, 2, 4, 8, 16, 30, 30]
    server = ClosingServer(*[(code, REASON)] * len(waits))
    clock = LoopClock()

    async with _connected_to(server):
        for refusal, wait in enumerate(waits, start=1):
            await _waited_times(library_logs, refusal)
            clock.advance(wait)
        await _connected_times(server, len(waits) + 1)

    assert _waits(library_logs)[: len(waits)] == waits
    for (earlier, later), wait in zip(pairwise(server.connections), waits, strict=True):
        assert later - earlier >= wait


@pytest.mark.asyncio
async def test_each_refusal_is_one_warning_with_the_code_and_the_reason(
    monkeypatch: pytest.MonkeyPatch, library_logs: pytest.LogCaptureFixture
) -> None:
    _draw(monkeypatch, 0.1)
    server = ClosingServer((1008, REASON), (1008, "another reason"))

    async with _connected_to(server):
        await _connected_times(server, 3)

    closes = [r for r in library_logs.records if r.getMessage().startswith("RPC connection closed")]
    assert [r.getMessage() for r in closes] == [
        f"RPC connection closed (1008): {REASON}",
        "RPC connection closed (1008): another reason",
    ]
    assert {r.levelno for r in closes} == {logging.WARNING}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1000, 1012])
async def test_a_connection_that_lasted_and_closed_otherwise_comes_back_at_once(
    monkeypatch: pytest.MonkeyPatch, library_logs: pytest.LogCaptureFixture, code: int
) -> None:
    """As after the server's resync (1012) or its restart. A wait would be an hour here."""
    _draw(monkeypatch, AN_HOUR)
    server = ClosingServer((code, ""))
    server.may_close.clear()
    clock = LoopClock()

    async with _connected_to(server):
        async with asyncio.timeout(STUCK):
            await server.subscribed.wait()
        clock.advance(61)
        server.may_close.set()
        await _connected_times(server, 2)

    assert _waits(library_logs)[0] == 0


@pytest.mark.asyncio
async def test_a_refusal_after_a_connection_that_lasted_is_a_first_one(
    monkeypatch: pytest.MonkeyPatch, library_logs: pytest.LogCaptureFixture
) -> None:
    """As when the token expires again weeks later."""
    _draw(monkeypatch)
    refusal = (1008, REASON)
    server = ClosingServer(refusal, refusal, refusal)
    clock = LoopClock()

    async with _connected_to(server):
        await _waited_times(library_logs, 1)
        clock.advance(1)
        await _waited_times(library_logs, 2)
        server.may_close.clear()
        server.subscribed.clear()
        clock.advance(2)
        async with asyncio.timeout(STUCK):
            await server.subscribed.wait()
        clock.advance(61)
        server.may_close.set()
        await _waited_times(library_logs, 3)

    assert _waits(library_logs)[:3] == [1, 2, 1]


@pytest.mark.asyncio
async def test_a_stop_ends_the_wait_after_a_refusal(
    monkeypatch: pytest.MonkeyPatch, library_logs: pytest.LogCaptureFixture
) -> None:
    """The wait is an hour here."""
    _draw(monkeypatch, AN_HOUR)
    server = ClosingServer((1008, REASON))

    async with _listening(server) as url:
        client = PubSubClient(["policy_data"], _on_update, **pubsub_connect_kwargs())
        client.start_client(url)
        await _waited_times(library_logs, 1)
        await asyncio.wait_for(client.disconnect(), STUCK)

    assert len(server.connections) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(5))
async def test_a_client_stopped_as_it_starts_ends_as_any_other(turns: int) -> None:
    """Whatever it has come to, its ``disconnect`` raises nothing."""
    server = ClosingServer()
    async with _listening(server) as url:
        client = PubSubClient(["policy_data"], _on_update, **pubsub_connect_kwargs())
        client.start_client(url)
        await loop_turns(turns)
        await asyncio.wait_for(client.disconnect(), STUCK)
