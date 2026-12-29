"""The client waits before it connects again to a server that refused it.

The server refuses a client it has let in (its token expired, or it named a topic it may not use)
by closing the connection with code 1008 and a reason. The client then waits up to a second, twice
as long after each refusal that follows, 30 seconds at most. A connection that lasted over a minute
starts that again. A refusal while the client connects also waits as any failed attempt does, 120
seconds at most. Each refusal is one WARNING, with the reason and the wait. A stop ends the wait.
Any other close has the client connect again at once, as a restarted server's does.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import websockets
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.pubsub_connection import OpalPubSubClient, pubsub_connect_kwargs
from opal_common.logger import logger
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from websockets.asyncio.server import ServerConnection, serve

#: How long a test waits for what must come before it fails.
STUCK = 30
AN_HOUR = 3600
REASON = "the server does not set OPAL_A_SETTING"
OTHER_REASON = "token expired"
#: How the log line of a refusal starts.
REFUSED = "The server closed the pub/sub connection"
WHEN_REFUSED = pytest.mark.parametrize(
    "while_connecting", [False, True], ids=["refused later", "refused while connecting"]
)


class ClosingServer:
    """Closes each connection on its subscribe, with the next of ``closes``; then it keeps them.

    It answers the subscribe first, unless ``while_connecting``.
    """

    def __init__(self, *closes: tuple[int, str], while_connecting: bool = False) -> None:
        self._closes = list(closes)
        self._while_connecting = while_connecting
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
            closes = request["method"] == "subscribe" and bool(self._closes)
            if not (closes and self._while_connecting):
                answer = {"call_id": request["call_id"], "result": True, "result_type": "bool"}
                await peer.send(json.dumps({"response": answer}))
            if closes:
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


def _warnings(logs: CapturedRecords) -> list[str]:
    """What opal-client warns of, but for the connection that a refusal ends."""
    return [
        line["message"]
        for line in logs.emitted
        if line["name"].startswith("opal_client")
        and line["level"].no >= logger.level("WARNING").no
        and line["message"] != "Disconnected from server"
    ]


def _waits(logs: CapturedRecords) -> list[float]:
    """The wait that the line of each refusal gives."""
    return [line["extra"]["wait"] for line in starting_with(logs.emitted, REFUSED)]


async def _refused_times(logs: CapturedRecords, count: int) -> None:
    async with asyncio.timeout(STUCK):
        while len(starting_with(logs.emitted, REFUSED)) < count:  # noqa: ASYNC110  # a captured log sets no event
            await asyncio.sleep(0.01)


async def _connected_times(server: ClosingServer, count: int) -> None:
    async with asyncio.timeout(STUCK):
        while len(server.connections) < count:  # noqa: ASYNC110  # the server counts, with no event
            await asyncio.sleep(0.01)


def _draw(monkeypatch: pytest.MonkeyPatch, wait: float | None = None) -> None:
    """Have each random wait be ``wait``, or the longest it may be."""
    draws = SimpleNamespace(uniform=lambda _low, high: high if wait is None else wait)
    monkeypatch.setattr("opal_client.pubsub_connection.random", draws)
    monkeypatch.setattr("tenacity.wait.random", draws)


@pytest.mark.asyncio
@WHEN_REFUSED
async def test_a_refused_client_waits_twice_as_long_each_time(
    monkeypatch: pytest.MonkeyPatch, *, while_connecting: bool
) -> None:
    """However short the wait after a failed attempt to connect is drawn."""
    _draw(monkeypatch)
    monkeypatch.setattr("tenacity.wait.random", SimpleNamespace(uniform=lambda low, _high: low))
    waits = [1, 2, 4, 8, 16, 30, 30]
    server = ClosingServer(*[(1008, REASON)] * len(waits), while_connecting=while_connecting)
    clock = LoopClock()

    with capture_records() as logs:
        async with _connected_to(server):
            for refusal, wait in enumerate(waits, start=1):
                await _refused_times(logs, refusal)
                clock.advance(wait)
            await _connected_times(server, len(waits) + 1)

    assert _waits(logs) == waits
    came = server.connections
    for (earlier, later), wait in zip(pairwise(came), waits, strict=True):
        assert later - earlier >= wait


@pytest.mark.asyncio
@WHEN_REFUSED
async def test_each_refusal_is_one_warning_with_the_reason_and_the_wait(
    monkeypatch: pytest.MonkeyPatch, *, while_connecting: bool
) -> None:
    """So whoever looks at the log later sees a refused client, and not a lost connection."""
    _draw(monkeypatch, 0.1)
    reasons = [REASON, REASON, OTHER_REASON]
    server = ClosingServer(
        *[(1008, reason) for reason in reasons], while_connecting=while_connecting
    )

    with capture_records() as logs:
        async with _connected_to(server):
            await _connected_times(server, len(reasons) + 1)

    assert [line.split("/ws: ")[-1] for line in _warnings(logs)] == [
        f"{reason}; retrying in 0.1s." for reason in reasons
    ]


@pytest.mark.asyncio
async def test_a_refusal_is_not_the_reason_of_the_failure_that_follows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As when the server refuses a client and then goes away."""
    _draw(monkeypatch, 0.1)
    server = ClosingServer((1008, REASON), while_connecting=True)

    with capture_records() as logs:
        async with _connected_to(server):
            await _refused_times(logs, 1)
            monkeypatch.setattr(websockets, "connect", AsyncMock(side_effect=ConnectionError))
            async with asyncio.timeout(STUCK):
                while len(_warnings(logs)) < 2:  # noqa: ASYNC110  # a captured log sets no event
                    await asyncio.sleep(0.01)

    assert REASON in _warnings(logs)[0]
    assert REASON not in _warnings(logs)[1]
    assert "ConnectionError" in _warnings(logs)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last_closes",
    [[(1008, OTHER_REASON)], [(1012, "restart"), (1008, OTHER_REASON)]],
    ids=["refused", "restarted, then refused"],
)
async def test_a_refusal_after_a_connection_that_lasted_is_a_first_one(
    monkeypatch: pytest.MonkeyPatch, last_closes: list[tuple[int, str]]
) -> None:
    """As when the token expires again weeks later, or just after the server restarted.

    The connection that lasted ends with the refusal itself, or with a close that is none.
    """
    _draw(monkeypatch)
    refusal = (1008, OTHER_REASON)
    server = ClosingServer(refusal, refusal, *last_closes)
    clock = LoopClock()

    with capture_records() as logs:
        async with _connected_to(server):
            await _refused_times(logs, 1)
            clock.advance(1)
            await _refused_times(logs, 2)
            server.may_close.clear()
            server.subscribed.clear()
            clock.advance(2)
            async with asyncio.timeout(STUCK):
                await server.subscribed.wait()
            clock.advance(61)
            server.may_close.set()
            await _refused_times(logs, 3)

    assert _waits(logs) == [1, 2, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1000, 1012])
async def test_any_other_close_has_the_client_connect_again_at_once(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A wait would be an hour here."""
    _draw(monkeypatch, AN_HOUR)
    server = ClosingServer((code, "bye"))

    with capture_records() as logs:
        async with _connected_to(server):
            await _connected_times(server, 2)

    assert starting_with(logs.emitted, REFUSED) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("while_connecting", "longest"),
    [(False, 30), (True, 120)],
    ids=["refused later", "refused while connecting"],
)
async def test_a_client_is_back_within_the_longest_wait_once_the_server_takes_it(
    monkeypatch: pytest.MonkeyPatch, *, while_connecting: bool, longest: int
) -> None:
    """After ten refusals, each followed by the longest wait there may be."""
    _draw(monkeypatch)
    server = ClosingServer(*[(1008, REASON)] * 10, while_connecting=while_connecting)
    clock = LoopClock()

    with capture_records() as logs:
        async with _connected_to(server):
            for refusal in range(1, 11):
                await _refused_times(logs, refusal)
                clock.advance(longest)
            await _connected_times(server, 11)

    waits = _waits(logs)
    assert max(waits) == longest
    assert waits[-1] == longest


@pytest.mark.asyncio
@WHEN_REFUSED
async def test_a_stop_ends_the_wait_after_a_refusal(
    monkeypatch: pytest.MonkeyPatch, *, while_connecting: bool
) -> None:
    """The wait is an hour here."""
    _draw(monkeypatch, AN_HOUR)
    server = ClosingServer((1008, REASON), while_connecting=while_connecting)

    async with _listening(server) as url:
        client = OpalPubSubClient(["policy_data"], **pubsub_connect_kwargs(url))
        with capture_records() as logs:
            client.start_client(url)
            await _refused_times(logs, 1)
            await asyncio.wait_for(client.disconnect(), STUCK)

    assert len(server.connections) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(5))
async def test_a_client_stopped_as_it_starts_ends_as_any_other(turns: int) -> None:
    """Whatever it has come to, its ``disconnect`` raises nothing."""
    server = ClosingServer()
    async with _listening(server) as url:
        client = OpalPubSubClient(["policy_data"], **pubsub_connect_kwargs(url))
        client.start_client(url)
        await loop_turns(turns)
        await asyncio.wait_for(client.disconnect(), STUCK)


@pytest.mark.asyncio
async def test_clients_refused_together_do_not_come_back_together() -> None:
    """Each draws its own wait, from the upper half of the longest it may be."""
    clients = 20
    refused = asyncio.Barrier(clients)

    async def refuse_together(peer: ServerConnection) -> None:
        await refused.wait()
        await peer.close(1008, OTHER_REASON)

    async with serve(refuse_together, "127.0.0.1", 0) as listening:
        url = f"ws://127.0.0.1:{listening.sockets[0].getsockname()[1]}"

        async def connect_and_be_refused() -> None:
            new_connection = pubsub_connect_kwargs(url)["websocket_client_handler_cls"]
            connection = new_connection()
            await connection.connect(url)
            assert await connection.recv() is None
            await connection.close()
            # the wait comes first, and then there is nothing to connect to
            with pytest.raises(websockets.exceptions.InvalidURI):
                await new_connection().connect("no-url")

        with capture_records() as logs:
            async with asyncio.timeout(STUCK), asyncio.TaskGroup() as group:
                for _ in range(clients):
                    group.create_task(connect_and_be_refused())

    waits = _waits(logs)
    assert len(set(waits)) == clients
    assert min(waits) >= 0.5
    assert max(waits) <= 1
    # 20 draws from half a second all within a tenth of one: once in 10**12 runs
    assert max(waits) - min(waits) > 0.1
