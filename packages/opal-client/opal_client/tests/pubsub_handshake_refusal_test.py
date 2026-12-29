"""The client backs off when the server refuses its pub/sub connection.

A refused websocket handshake (401 or 403: an expired or revoked
OPAL_CLIENT_TOKEN, a rotated signing key, a proxy that answers 403) is
retried with exponential backoff and jitter, up to two minutes apart,
like any other failed connection, instead of at once in a loop. The
pub/sub library logs each refusal once, at WARNING with the HTTP status,
and the wait before the next attempt at INFO. Stopping the updater stops
the retries.
"""

import asyncio
import http
import logging
import re
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Never

import pytest
import pytest_asyncio
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.tests.loop_clock import LoopClock
from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response

#: How the library's line for the wait before the next attempt starts.
AGAIN = "Connecting to "


class RefusingServer:
    def __init__(self, status: http.HTTPStatus) -> None:
        self.status = status
        # when each came, on the event loop's clock
        self.handshakes: list[float] = []
        self.url = ""

    def refuse(self, connection: ServerConnection, _request: Request) -> Response:
        self.handshakes.append(asyncio.get_running_loop().time())
        return connection.respond(self.status, "refused\n")


@pytest_asyncio.fixture(params=[http.HTTPStatus.FORBIDDEN, http.HTTPStatus.UNAUTHORIZED])
async def refusing_server(request: pytest.FixtureRequest) -> AsyncIterator[RefusingServer]:
    server = RefusingServer(request.param)

    async def never_called(_websocket: ServerConnection) -> Never:
        msg = "the handshake should have been refused"
        raise AssertionError(msg)

    async with serve(never_called, "127.0.0.1", 0, process_request=server.refuse) as ws_server:
        port = ws_server.sockets[0].getsockname()[1]
        server.url = f"ws://127.0.0.1:{port}/ws"
        yield server


def _data_updater(url: str) -> DataUpdater:
    return DataUpdater(
        token="refused-token",
        pubsub_url=url,
        data_sources_config_url="http://127.0.0.1:1/data/config",
        fetch_on_connect=False,
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
    )


def _policy_updater(url: str) -> PolicyUpdater:
    return PolicyUpdater(
        token="refused-token",
        pubsub_url=url,
        policy_store=MockPolicyStoreClient(),
    )


def _records(caplog: pytest.LogCaptureFixture, start: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage().startswith(start)]


def _wait_in(line: str) -> float:
    """The wait the library's line before the next attempt names."""
    found = re.search(r" again in ([\d.]+)s$", line)
    assert found is not None, line
    return float(found[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("make_updater", [_data_updater, _policy_updater], ids=["data", "policy"])
async def test_a_refused_handshake_is_retried_with_backoff(
    refusing_server: RefusingServer,
    make_updater: Callable[[str], DataUpdater | PolicyUpdater],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Attempt n waits a random time of up to 2**(n-1) seconds (120 at most) before the next.

    Here always the longest. The test moves the loop's clock past each wait, and each
    handshake comes no sooner.
    """
    caplog.set_level(logging.INFO, logger="fastapi_ws_rpc")
    longest = SimpleNamespace(uniform=lambda _low, high: high)
    monkeypatch.setattr("fastapi_websocket_pubsub.pub_sub_client.random", longest)
    clock = LoopClock()
    updater = make_updater(refusing_server.url)

    await updater.start()
    for attempt in range(1, 6):
        async with asyncio.timeout(30):
            while len(_records(caplog, AGAIN)) < attempt:  # noqa: ASYNC110  # a captured log sets no event
                await asyncio.sleep(0.01)
        clock.advance(2 ** (attempt - 1))
    await asyncio.wait_for(updater.stop(), timeout=30)

    handshakes = refusing_server.handshakes
    refusals = _records(caplog, "RPC connection failed")
    assert len(handshakes) - 1 <= len(refusals) <= len(handshakes)
    status = refusing_server.status.value
    assert {r.getMessage() for r in refusals} == {
        f"RPC connection failed (InvalidStatus, HTTP {status})"
    }
    assert {r.levelno for r in refusals} == {logging.WARNING}
    waits = [_wait_in(r.getMessage()) for r in _records(caplog, AGAIN)]
    assert waits == [min(2**n, 120) for n in range(len(waits))]
    for earlier, later, wait in zip(handshakes, handshakes[1:], waits, strict=False):
        assert later - earlier >= wait - 0.001
