"""A data entry whose data is over
OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES logs a WARNING with its
dst_path, its masked URL and the size, so that a policy store that runs out of
memory can be traced to the entry.

The data of any fetch provider counts, and so does data sent inline in an
update. The size is counted as compact JSON in UTF-8, and the data is saved as
it is. 0 turns the warning off.
"""

from datetime import datetime
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs

WARN_SETTING = "OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES"
FAKE_KEY = "FAKE-KEY-123"
CREDENTIALED_URL = f"https://user:{FAKE_KEY}@data.example.com/users?token={FAKE_KEY}"
USERS = {"users": ["alice", "bob"]}
USERS_BYTES = len('{"users":["alice","bob"]}')


class CustomProvider(BaseFetchProvider):
    """Stands in for a provider from OPAL_FETCH_PROVIDER_MODULES."""

    async def _fetch_(self):
        return USERS


@pytest.fixture
def warn_at(monkeypatch):
    def set_warning_size(size: int) -> None:
        monkeypatch.setattr(
            opal_client_config, "DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES", size
        )

    return set_warning_size


def _updater(data_fetcher) -> DataUpdater:
    return DataUpdater(
        token="fake-client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_fetcher=data_fetcher,
        data_topics=["policy_data"],
        should_send_reports=False,
    )


def _entry(**fields) -> DataSourceEntry:
    return DataSourceEntry(
        **{"url": CREDENTIALED_URL, "dst_path": "/users", **fields},
        topics=["policy_data"],
    )


async def _fetch(fetched: Any, **fields) -> CapturedLogs:
    """The logs of fetching an entry whose fetch provider returns
    ``fetched``, which must come back as it is."""
    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(return_value=fetched)
    with capture_logs() as logs:
        assert await _updater(fetcher)._fetch_data(_entry(**fields)) is fetched
    return logs


def _size_warnings(logs: CapturedLogs) -> List[str]:
    return [line for line in logs.text if "WARNING" in line and WARN_SETTING in line]


@pytest.mark.asyncio
async def test_data_over_the_warning_size_logs_one_warning(warn_at):
    warn_at(USERS_BYTES - 1)

    logs = await _fetch(USERS)

    [warning] = _size_warnings(logs)
    assert "dst_path='/users'" in warning
    assert "'https://***@data.example.com/users?token=***'" in warning
    assert f"is {USERS_BYTES} bytes" in warning
    assert f"{WARN_SETTING} ({USERS_BYTES - 1} bytes)" in warning
    assert FAKE_KEY not in logs.combined


@pytest.mark.asyncio
@pytest.mark.parametrize("headroom", [0, 1])
async def test_data_at_or_under_the_warning_size_logs_none(warn_at, headroom):
    warn_at(USERS_BYTES + headroom)

    assert _size_warnings(await _fetch(USERS)) == []


@pytest.mark.asyncio
async def test_zero_turns_the_warning_off(warn_at):
    warn_at(0)

    assert _size_warnings(await _fetch(USERS)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry",
    [
        {"data": USERS},
        {"url": "custom://users", "config": {"fetcher": "CustomProvider"}},
    ],
    ids=["inline", "custom-provider"],
)
async def test_data_that_no_http_fetch_brings_is_counted_and_saved(warn_at, entry):
    """Through the client's own fetcher: the HTTP fetch provider, which has a
    warning of its own, takes no part in either entry."""
    warn_at(USERS_BYTES - 1)
    fetcher = DataFetcher()
    fetcher._engine.register.register_fetcher("CustomProvider", CustomProvider)
    updater = _updater(fetcher)

    with capture_logs() as logs:
        async with fetcher:
            await updater._update_policy_data(DataUpdate(entries=[_entry(**entry)]))

    [warning] = _size_warnings(logs)
    assert "dst_path='/users'" in warning
    assert f"is {USERS_BYTES} bytes" in warning
    assert await updater._policy_store.get_data("/users") == USERS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetched,size",
    [
        ("é" * 8, 18),
        ({"k": "é" * 8}, 24),
        ({"k": "\ud800"}, 11),
        ({"at": datetime(2026, 1, 1)}, 28),
    ],
    ids=["text", "non-ascii", "lone-surrogate", "datetime"],
)
async def test_the_size_is_counted_as_compact_json_in_utf8(warn_at, fetched, size):
    warn_at(1)

    [warning] = _size_warnings(await _fetch(fetched))
    assert f"is {size} bytes" in warning


@pytest.mark.asyncio
async def test_an_entry_for_the_data_root_is_named_as_such(warn_at):
    warn_at(1)

    [warning] = _size_warnings(await _fetch(USERS, dst_path=""))
    assert "dst_path='/'" in warning


@pytest.mark.asyncio
async def test_data_that_cannot_be_counted_is_passed_on_without_a_warning(warn_at):
    warn_at(1)

    assert _size_warnings(await _fetch({"not": object()})) == []


def test_the_default_warning_size_is_ten_mebibytes():
    assert opal_client_config.DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES == 10 * 1024**2
