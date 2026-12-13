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

from typing import List
from unittest.mock import AsyncMock

import pytest
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient

SERVICE_A = "policies/service-a"
SERVICE_B = "policies/service-b"


def _updater(*subscriptions: str) -> PolicyUpdater:
    """An updater of ``subscriptions`` whose fetches are recorded, not sent."""
    updater = PolicyUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        subscription_directories=list(subscriptions),
        policy_store=MockPolicyStoreClient(),
    )
    updater.trigger_update_policy = AsyncMock()
    return updater


def _update(*changed_directories: str) -> dict:
    return {
        "old_policy_hash": "a" * 40,
        "new_policy_hash": "b" * 40,
        "changed_directories": list(changed_directories),
    }


async def _fetches_of(updater: PolicyUpdater, data) -> List[List[str]]:
    """The directories of each fetch ``updater`` queues for the update
    ``data``."""
    await updater._update_policy_callback(data=data, topic="policy:.")
    return [
        sorted(call.args[0]) for call in updater.trigger_update_policy.await_args_list
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [SERVICE_A, SERVICE_B])
async def test_an_update_that_names_one_of_two_subscribed_directories_fetches_both(
    named,
):
    updater = _updater(SERVICE_A, SERVICE_B)

    fetches = await _fetches_of(updater, _update(named))

    assert fetches == [[SERVICE_A, SERVICE_B]]


@pytest.mark.asyncio
async def test_an_update_of_the_one_subscribed_directory_fetches_it():
    updater = _updater(SERVICE_A)

    fetches = await _fetches_of(updater, _update(".", "policies", SERVICE_A))

    assert fetches == [[SERVICE_A]]


@pytest.mark.asyncio
async def test_an_update_of_a_directory_and_one_under_it_fetches_both():
    updater = _updater("policies", SERVICE_A)

    fetches = await _fetches_of(updater, _update(".", "policies", SERVICE_A, SERVICE_B))

    assert fetches == [["policies", SERVICE_A]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="no data"),
        pytest.param({"changed_directories": [SERVICE_A]}, id="no policy hashes"),
    ],
)
async def test_an_update_the_client_cannot_read_fetches_nothing(data):
    updater = _updater(SERVICE_A, SERVICE_B)

    fetches = await _fetches_of(updater, data)

    assert fetches == []
