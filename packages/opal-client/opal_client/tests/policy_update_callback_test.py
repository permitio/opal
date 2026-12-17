"""A policy update fetches every directory the client subscribes to.

The bundle a client fetches is a diff from the policy hash in its store,
and the first fetch of an update moves that hash to the update's commit. A
client that fetched only the subscribed directories an update names lost
the changes of the others when the update came as several messages that
each name one directory (as a Postgres backbone sends an update too big for
its NOTIFY): the later fetches got an empty diff. Each update now fetches
all of them; a directory that did not change adds nothing to a diff, and a
full bundle holds every subscribed directory.
"""

import asyncio
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

SERVICE_A = "policies/service-a"
SERVICE_B = "policies/service-b"
#: The directory of a fetch queued after the others: once the server is asked
#: for it, it was asked for everything queued before.
LAST = "last-fetch"


class PolicyServer:
    """Answers GET /policy with an empty bundle and records the ``path`` values of each request."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []
        self.asked_last = asyncio.Event()
        app = web.Application()
        app.router.add_get("/policy", self._policy)
        self.server = TestServer(app)

    async def _policy(self, request: web.Request) -> web.Response:
        paths = request.query.getall("path", [])
        if paths == [LAST]:
            self.asked_last.set()
        else:
            self.asked.append(sorted(paths))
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


def _updater(*subscriptions: str) -> PolicyUpdater:
    return PolicyUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        subscription_directories=list(subscriptions),
        policy_store=MockPolicyStoreClient(),
    )


def _update(*changed_directories: str) -> dict[str, object]:
    return {
        "old_policy_hash": "a" * 40,
        "new_policy_hash": "b" * 40,
        "changed_directories": list(changed_directories),
    }


async def _receive(
    updater: PolicyUpdater, data: dict[str, object] | None, policy_server: PolicyServer
) -> None:
    """Hands ``updater`` the update ``data`` and runs every fetch it queues."""
    await updater._update_policy_callback(data=data, topic="policy:.")
    await updater.trigger_update_policy([LAST])
    fetching = asyncio.create_task(updater.handle_policy_updates())
    try:
        await asyncio.wait_for(policy_server.asked_last.wait(), timeout=5)
    finally:
        fetching.cancel()
        await fetching


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [SERVICE_A, SERVICE_B])
async def test_an_update_that_names_one_of_two_subscribed_directories_fetches_both(
    named: str, policy_server: PolicyServer
) -> None:
    updater = _updater(SERVICE_A, SERVICE_B)

    await _receive(updater, _update(named), policy_server)

    assert policy_server.asked == [[SERVICE_A, SERVICE_B]]


@pytest.mark.asyncio
async def test_an_update_of_the_one_subscribed_directory_fetches_it(
    policy_server: PolicyServer,
) -> None:
    updater = _updater(SERVICE_A)

    await _receive(updater, _update(".", "policies", SERVICE_A), policy_server)

    assert policy_server.asked == [[SERVICE_A]]


@pytest.mark.asyncio
async def test_an_update_of_a_directory_and_one_under_it_fetches_both(
    policy_server: PolicyServer,
) -> None:
    updater = _updater("policies", SERVICE_A)

    await _receive(updater, _update(".", "policies", SERVICE_A, SERVICE_B), policy_server)

    assert policy_server.asked == [["policies", SERVICE_A]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="no data"),
        pytest.param({"changed_directories": [SERVICE_A]}, id="no policy hashes"),
    ],
)
async def test_an_update_the_client_cannot_read_fetches_nothing(
    data: dict[str, object] | None, policy_server: PolicyServer
) -> None:
    updater = _updater(SERVICE_A, SERVICE_B)

    await _receive(updater, data, policy_server)

    assert policy_server.asked == []
