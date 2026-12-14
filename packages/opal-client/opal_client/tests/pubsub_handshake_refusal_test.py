"""The client backs off when the server refuses its pub/sub connection.

A refused websocket handshake (401 or 403: an expired or revoked
OPAL_CLIENT_TOKEN, a rotated signing key, a proxy that answers 403) is
retried with exponential backoff and jitter, up to two minutes apart,
like any other failed connection, instead of at once in a loop. Each
refusal is logged once, at WARNING, with the next wait. Stopping the
updater stops the retries.
"""

import asyncio
import http
import re
from types import SimpleNamespace
from typing import List

import pytest
import pytest_asyncio
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import capture_logs
from websockets.asyncio.server import serve


class RefusingServer:
    def __init__(self, status: http.HTTPStatus):
        self.status = status
        # when each came, on the event loop's clock
        self.handshakes: List[float] = []
        self.url = ""

    def refuse(self, connection, request):
        self.handshakes.append(asyncio.get_running_loop().time())
        return connection.respond(self.status, "refused\n")


@pytest_asyncio.fixture(
    params=[http.HTTPStatus.FORBIDDEN, http.HTTPStatus.UNAUTHORIZED]
)
async def refusing_server(request):
    server = RefusingServer(request.param)

    async def never_called(websocket):
        raise AssertionError("the handshake should have been refused")

    async with serve(
        never_called, "127.0.0.1", 0, process_request=server.refuse
    ) as ws_server:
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


def _refusal_warnings(lines: List[str]) -> List[str]:
    return [
        line
        for line in lines
        if "WARNING" in line and "refused the pub/sub connection" in line
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_updater", [_data_updater, _policy_updater], ids=["data", "policy"]
)
async def test_a_refused_handshake_is_retried_with_backoff(
    refusing_server, make_updater, monkeypatch
):
    """Attempt n waits a random time of up to 2**(n-1) seconds (120 at most)
    before the next one: here always the longest. The test moves the loop's
    clock past each wait, and each handshake comes no sooner."""
    monkeypatch.setattr(
        "tenacity.wait.random", SimpleNamespace(uniform=lambda low, high: high)
    )
    clock = LoopClock(monkeypatch)
    updater = make_updater(refusing_server.url)

    with capture_logs() as logs:
        await updater.start()
        for attempt in range(1, 6):
            async with asyncio.timeout(30):
                while len(_refusal_warnings(logs.text)) < attempt:
                    await asyncio.sleep(0.01)
            clock.skip(2 ** (attempt - 1))
        await asyncio.wait_for(updater.stop(), timeout=30)

    handshakes = refusing_server.handshakes
    warnings = _refusal_warnings(logs.text)
    assert len(handshakes) - 1 <= len(warnings) <= len(handshakes)
    assert str(refusing_server.status.value) in warnings[0]
    assert "OPAL_CLIENT_TOKEN" in warnings[0]
    waits = [float(re.search(r"retrying in ([\d.]+)s", line)[1]) for line in warnings]
    assert waits == [min(2**n, 120) for n in range(len(warnings))]
    for earlier, later, wait in zip(handshakes, handshakes[1:], waits):
        assert later - earlier >= wait - 0.001
