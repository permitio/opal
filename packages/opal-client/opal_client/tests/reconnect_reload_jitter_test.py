"""The full reload after a reconnect waits a random time first.

When an updater's connection to the server comes back (a server restart
reconnects every client at about the same time), the updater waits a
random time of up to OPAL_RECONNECT_RELOAD_JITTER_SECONDS (5 by default)
before its full reload, so the clients' reloads do not all reach the
server and the data sources at once. The first connection after the
updater starts (or is reset, as when connectivity is enabled again)
reloads at once, and 0 turns the wait off.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client import pubsub_connection
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.data import DataSourceConfig

DRAWN_DELAY = 0.3
#: The directory of a fetch queued after the others: once the server is asked
#: for it, it was asked for everything queued before.
LAST = "last-fetch"


class PolicyServer:
    """Answers GET /policy with an empty bundle and counts the requests."""

    def __init__(self):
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
async def policy_server(monkeypatch):
    stand_in = PolicyServer()
    await stand_in.server.start_server()
    base_url = str(stand_in.server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "SERVER_URL", base_url)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


def _data_updater(_policy_server=None):
    """A data updater, its on_connect, and the count of its requests for the
    data sources configuration."""
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
    )
    get_config = AsyncMock(return_value=DataSourceConfig(entries=[]))
    updater.get_policy_data_config = get_config

    async def requests() -> int:
        return get_config.await_count

    return updater, updater.on_connect, requests


def _policy_updater(policy_server):
    """A policy updater, its on_connect, and the count of its requests for a
    policy bundle, once every fetch it has queued ran."""
    updater = PolicyUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        policy_store=MockPolicyStoreClient(),
    )

    async def requests() -> int:
        policy_server.asked_last.clear()
        await updater.trigger_update_policy([LAST])
        fetching = asyncio.create_task(updater.handle_policy_updates())
        try:
            await asyncio.wait_for(policy_server.asked_last.wait(), timeout=5)
        finally:
            fetching.cancel()
            await fetching
        return policy_server.requests

    return updater, updater._on_connect, requests


UPDATERS = pytest.mark.parametrize(
    "make_updater", [_data_updater, _policy_updater], ids=["data", "policy"]
)


@pytest.fixture
def drawn_delays(monkeypatch):
    """Records each random draw and returns DRAWN_DELAY for it."""
    draws = []

    def uniform(low, high):
        draws.append((low, high))
        return DRAWN_DELAY

    monkeypatch.setattr(pubsub_connection.random, "uniform", uniform)
    return draws


async def _connect(on_connect) -> float:
    started = time.monotonic()
    await on_connect(MagicMock(), MagicMock())
    return time.monotonic() - started


@pytest.mark.asyncio
@UPDATERS
async def test_a_reconnect_reloads_after_a_random_wait(
    make_updater, policy_server, drawn_delays
):
    updater, on_connect, requests = make_updater(policy_server)

    first = await _connect(on_connect)
    assert await requests() == 1
    assert first < DRAWN_DELAY
    assert drawn_delays == []

    second = await _connect(on_connect)
    assert await requests() == 2
    assert second >= DRAWN_DELAY
    assert drawn_delays == [(0, opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS)]


@pytest.mark.asyncio
@UPDATERS
async def test_the_first_connect_after_a_reset_reloads_at_once(
    make_updater, policy_server, drawn_delays
):
    updater, on_connect, requests = make_updater(policy_server)
    await _connect(on_connect)

    updater.reset()
    elapsed = await _connect(on_connect)

    assert await requests() == 2
    assert elapsed < DRAWN_DELAY
    assert drawn_delays == []


@pytest.mark.asyncio
@UPDATERS
async def test_zero_turns_the_wait_off(
    make_updater, policy_server, drawn_delays, monkeypatch
):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0)
    updater, on_connect, requests = make_updater(policy_server)

    await _connect(on_connect)
    elapsed = await _connect(on_connect)

    assert await requests() == 2
    assert elapsed < DRAWN_DELAY
    assert drawn_delays == []


def test_the_default_wait_is_at_most_five_seconds():
    assert opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS == 5


@pytest.mark.asyncio
async def test_stopping_during_the_wait_cancels_the_reload(monkeypatch):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 60)
    updater, on_connect, requests = _data_updater()
    await _connect(on_connect)

    reconnect = asyncio.create_task(on_connect(MagicMock(), MagicMock()))
    await asyncio.sleep(0.1)
    reconnect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reconnect

    assert await requests() == 1


@pytest.mark.asyncio
@UPDATERS
async def test_stop_ends_the_wait_at_once_and_skips_the_reload(
    make_updater, policy_server, monkeypatch
):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 60)
    updater, on_connect, requests = make_updater(policy_server)
    await _connect(on_connect)
    reconnect = asyncio.create_task(on_connect(MagicMock(), MagicMock()))
    await asyncio.sleep(0.1)

    started = time.monotonic()
    await asyncio.wait_for(updater.stop(), timeout=5)
    done, _ = await asyncio.wait({reconnect}, timeout=1)

    assert time.monotonic() - started < 1
    assert reconnect in done
    assert await requests() == 1
