"""Cancelling a policy bundle fetch stops it at once.

The bundle fetch retries failed attempts
(OPAL_POLICY_UPDATER_CONN_RETRY), except a bundle over the size limit,
but never a cancellation: a cancelled fetch raises CancelledError
without another request, so PolicyUpdater.stop() returns while a fetch
is in flight.
"""

import asyncio
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class HangingPolicyServer:
    def __init__(self) -> None:
        self.requests = 0
        self.received = asyncio.Event()
        app = web.Application()
        app.router.add_get("/policy", self._policy)
        self.server = TestServer(app)

    async def _policy(self, _request: web.Request) -> web.Response:
        self.requests += 1
        self.received.set()
        await asyncio.sleep(60)
        return web.json_response({})


@pytest_asyncio.fixture
async def hanging_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[HangingPolicyServer]:
    stand_in = HangingPolicyServer()
    await stand_in.server.start_server()
    base_url = str(stand_in.server.make_url("")).rstrip("/")
    monkeypatch.setattr(opal_client_config, "SERVER_URL", base_url)
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest.mark.asyncio
async def test_a_cancelled_fetch_raises_at_once_without_retrying(
    hanging_server: HangingPolicyServer,
) -> None:
    task = asyncio.create_task(PolicyFetcher().fetch_policy_bundle())
    await asyncio.wait_for(hanging_server.received.wait(), timeout=30)

    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=30)

    # a retry runs in this task, so none can follow once it is done
    assert task in done
    assert task.cancelled()
    assert hanging_server.requests == 1


@pytest.mark.asyncio
async def test_stop_returns_while_a_fetch_is_in_flight(hanging_server: HangingPolicyServer) -> None:
    updater = PolicyUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        policy_store=MockPolicyStoreClient(),
    )
    updater._policy_update_task = asyncio.create_task(updater.handle_policy_updates())
    await updater.trigger_update_policy(force_full_update=True)
    await asyncio.wait_for(hanging_server.received.wait(), timeout=30)

    # asyncio.wait, unlike wait_for, does not hang on a task that ignores cancel
    stop = asyncio.create_task(updater.stop())
    done, _ = await asyncio.wait({stop}, timeout=30)

    assert stop in done
    assert hanging_server.requests == 1
