"""The full data reload keeps periodic polling running until it succeeds.

get_base_policy_data (the data trigger route, a reconnect, a policy store
rehydration) fetches the data-sources config first, and replaces the
periodic polling tasks only once that fetch succeeded: a failed fetch
leaves the pollers it found running. Reloads run one at a time, so
concurrent triggers leave exactly one poller per periodic entry.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.data import DataSourceConfig

PERIODIC_CONFIG = DataSourceConfig(
    entries=[
        {
            "url": "https://data.example/a",
            "topics": ["policy_data"],
            "periodic_update_interval": 3600,
        },
        {
            "url": "https://data.example/b",
            "topics": ["policy_data"],
            "periodic_update_interval": 3600,
        },
    ]
)


def _updater() -> DataUpdater:
    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(return_value={"value": 1})
    return DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        data_fetcher=fetcher,
        should_send_reports=False,
    )


def _running(tasks):
    return [task for task in tasks if not task.done()]


@pytest.mark.asyncio
async def test_a_failed_config_fetch_leaves_polling_running():
    updater = _updater()
    updater.get_policy_data_config = AsyncMock(return_value=PERIODIC_CONFIG)
    await updater.get_base_policy_data()
    pollers = list(updater._polling_update_tasks)
    assert len(_running(pollers)) == 2

    updater.get_policy_data_config = AsyncMock(side_effect=OSError("server down"))
    with pytest.raises(OSError):
        await updater.get_base_policy_data(data_fetch_reason="request from sdk")
    await asyncio.sleep(0)

    assert updater._polling_update_tasks == pollers
    assert len(_running(pollers)) == 2
    await updater._stop_polling_update_tasks()


@pytest.mark.asyncio
async def test_a_successful_reload_replaces_the_pollers():
    updater = _updater()
    updater.get_policy_data_config = AsyncMock(return_value=PERIODIC_CONFIG)
    await updater.get_base_policy_data()
    old = list(updater._polling_update_tasks)

    await updater.get_base_policy_data(data_fetch_reason="request from sdk")
    await asyncio.sleep(0)

    assert all(task.cancelled() for task in old)
    assert len(_running(updater._polling_update_tasks)) == 2
    await updater._stop_polling_update_tasks()


@pytest.mark.asyncio
async def test_concurrent_reloads_leave_one_poller_per_entry():
    updater = _updater()

    async def slow_config(url=None):
        await asyncio.sleep(0.2)
        return PERIODIC_CONFIG

    updater.get_policy_data_config = slow_config

    await asyncio.gather(*(updater.get_base_policy_data() for _ in range(3)))
    await asyncio.sleep(0)

    assert len(updater._polling_update_tasks) == 2
    assert len(_running(updater._polling_update_tasks)) == 2
    await updater._stop_polling_update_tasks()
