"""Data over OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES logs a WARNING before it is saved.

The WARNING names the entry, by its masked URL and its dst_path, with the size and the limit, so
that a policy store that runs out of memory storing the data can be traced to the entry. The
data of any fetch provider counts, custom ones included, and so does data sent inline in an
update. The data is saved as it is, and a save that is tried again warns again.

The size is that of the text the client hashes for the entry's report: the data as JSON in UTF-8
with non-ASCII characters escaped, or text as it is. The data is serialized once for both. 0 or
less turns the warning off.
"""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, override
from unittest.mock import AsyncMock, MagicMock, Mock

import aiohttp
import pytest
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import retry_waits
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.schemas.data import (
    DataEntryReport,
    DataSourceEntry,
    DataUpdate,
    DataUpdateReport,
    JsonableValue,
)
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from pydantic import BaseModel, PrivateAttr, field_serializer

TOPIC = "policy_data"
WARN_SETTING = "OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES"
FAKE_KEY = "FAKE-KEY-123"
CREDENTIALED_URL = f"https://user:{FAKE_KEY}@data.example.com/users?token={FAKE_KEY}"
USERS = {"users": ["alice", "bob"]}
# the text the client hashes for USERS
USERS_BYTES = len('{"users": ["alice", "bob"]}')

type SetLimit = Callable[[int], None]


class _Counted(BaseModel):
    """A value that counts how many times it is serialized."""

    text: str
    _serializations: int = PrivateAttr(default=0)

    @field_serializer("text")
    def _count(self, text: str) -> str:
        self._serializations += 1
        return text


def _provider_returning(value: object) -> type[BaseFetchProvider]:
    class CustomProvider(BaseFetchProvider):
        """Stands in for a provider from OPAL_FETCH_PROVIDER_MODULES."""

        @override
        async def _fetch_(self) -> object:
            return value

    return CustomProvider


def _stub_fetcher(fetched: object) -> MagicMock:
    """Stands in for the client's fetcher: inline data as it is, anything else ``fetched``."""

    async def handle_url(*, url: str, config: object, data: JsonableValue | None) -> object:
        del url, config
        return fetched if data is None else data

    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(side_effect=handle_url)
    return fetcher


class _StoreDownOnce(MockPolicyStoreClient):
    """A policy store that cannot be reached for the first write."""

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    @override
    async def set_policy_data(
        self,
        policy_data: JsonableValue,
        path: str = "",
        transaction_id: str | None = None,
    ) -> None:
        self.writes += 1
        if self.writes == 1:
            raise aiohttp.ClientConnectorError(
                Mock(host="opa", port=8181, ssl=False), ConnectionRefusedError("refused")
            )
        await super().set_policy_data(policy_data, path=path, transaction_id=transaction_id)


@pytest.fixture
def warn_at(monkeypatch: pytest.MonkeyPatch) -> SetLimit:
    def set_limit(size: int) -> None:
        monkeypatch.setattr(opal_client_config, "DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES", size)

    return set_limit


@pytest.fixture
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", 0.002)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", 0.002)


def _updater(
    data_fetcher: DataFetcher | MagicMock, store: MockPolicyStoreClient | None = None
) -> DataUpdater:
    updater = DataUpdater(
        token="fake-client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient() if store is None else store,
        data_fetcher=data_fetcher,
        data_topics=[TOPIC],
        should_send_reports=True,
    )
    updater.callbacks_reporter.report_update_results = AsyncMock()
    return updater


def _entry(url: str = CREDENTIALED_URL, dst_path: str = "/users", **fields: Any) -> DataSourceEntry:
    return DataSourceEntry(url=url, dst_path=dst_path, topics=[TOPIC], **fields)


async def _apply(updater: DataUpdater, entry: DataSourceEntry) -> CapturedLogs:
    """The logs of applying ``entry`` as an update, retries included."""
    with capture_logs() as logs:
        await updater._update_policy_data(DataUpdate(entries=[entry]))
        await updater._tasks.shutdown()
    return logs


async def _apply_with_provider(
    value: object, entry: DataSourceEntry
) -> tuple[CapturedLogs, DataUpdater]:
    """Applies ``entry`` with the client's own fetcher, and a custom provider returning ``value``.

    The HTTP fetch provider, which has a warning of its own, takes no part.
    """
    fetcher = DataFetcher()
    fetcher._engine.register.register_fetcher("CustomProvider", _provider_returning(value))
    updater = _updater(fetcher)
    async with fetcher:
        logs = await _apply(updater, entry)
    return logs, updater


def _custom_entry() -> DataSourceEntry:
    return _entry("custom://users", config={"fetcher": "CustomProvider"})


def _size_warnings(logs: CapturedLogs) -> list[str]:
    return [line for line in logs.text if "WARNING" in line and WARN_SETTING in line]


def _reports(updater: DataUpdater) -> list[DataEntryReport]:
    """The entry reports of each report the updater sent, in order."""
    send_report = updater.callbacks_reporter.report_update_results
    assert isinstance(send_report, AsyncMock)
    reports: list[DataEntryReport] = []
    for sent in send_report.await_args_list:
        report = sent.args[0]
        assert isinstance(report, DataUpdateReport)
        reports.extend(report.reports)
    return reports


@pytest.mark.asyncio
async def test_large_data_from_a_custom_provider_logs_one_warning_and_is_serialized_once(
    warn_at: SetLimit,
) -> None:
    payload = _Counted(text="x" * 100)
    hashed = '{"text": "' + "x" * 100 + '"}'
    warn_at(len(hashed) - 1)

    logs, updater = await _apply_with_provider(payload, _custom_entry())

    [warning] = _size_warnings(logs)
    assert "Data entry for url custom://users (path /users)" in warning
    assert f"has {len(hashed)} bytes of data" in warning
    assert f"{WARN_SETTING} ({len(hashed) - 1} bytes)" in warning
    assert payload._serializations == 1
    assert await updater._policy_store.get_data("/users") is payload
    [report] = _reports(updater)
    assert report.saved is True
    assert report.hash == hashlib.sha256(hashed.encode()).hexdigest()


@pytest.mark.asyncio
async def test_data_sent_inline_is_counted_and_saved(warn_at: SetLimit) -> None:
    warn_at(USERS_BYTES - 1)
    fetcher = DataFetcher()
    updater = _updater(fetcher)

    async with fetcher:
        logs = await _apply(updater, _entry("", data=USERS))

    [warning] = _size_warnings(logs)
    assert "Data entry for url (inline) (path /users)" in warning
    assert f"has {USERS_BYTES} bytes of data" in warning
    assert await updater._policy_store.get_data("/users") == USERS


@pytest.mark.asyncio
async def test_a_source_is_named_by_its_masked_url(warn_at: SetLimit) -> None:
    warn_at(USERS_BYTES - 1)

    logs = await _apply(_updater(_stub_fetcher(USERS)), _entry())

    [warning] = _size_warnings(logs)
    assert "url https://***@data.example.com/users?token=*** (path /users)" in warning
    assert FAKE_KEY not in logs.combined


@pytest.mark.asyncio
@pytest.mark.parametrize("headroom", [0, 1])
async def test_data_at_or_under_the_limit_logs_no_warning(warn_at: SetLimit, headroom: int) -> None:
    warn_at(USERS_BYTES + headroom)

    assert _size_warnings(await _apply(_updater(_stub_fetcher(USERS)), _entry())) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1])
async def test_zero_or_less_turns_the_warning_off(warn_at: SetLimit, limit: int) -> None:
    warn_at(limit)

    assert _size_warnings(await _apply(_updater(_stub_fetcher(USERS)), _entry())) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fetched", "hashed"),
    [
        ("é" * 8, "é" * 8),
        ({"k": "é" * 8}, '{"k": "' + "\\u00e9" * 8 + '"}'),
        ({"at": datetime(2026, 1, 1, tzinfo=UTC)}, '{"at": "2026-01-01T00:00:00Z"}'),
    ],
    ids=["text", "non-ascii", "datetime"],
)
async def test_the_size_is_that_of_the_text_the_report_hashes(
    warn_at: SetLimit, fetched: object, hashed: str
) -> None:
    warn_at(1)
    updater = _updater(_stub_fetcher(fetched))

    [warning] = _size_warnings(await _apply(updater, _entry()))

    assert f"has {len(hashed.encode())} bytes of data" in warning
    [report] = _reports(updater)
    assert report.hash == hashlib.sha256(hashed.encode()).hexdigest()


@pytest.mark.asyncio
async def test_an_entry_for_the_data_root_is_named_as_such(warn_at: SetLimit) -> None:
    warn_at(1)

    [warning] = _size_warnings(await _apply(_updater(_stub_fetcher(USERS)), _entry(dst_path="")))

    assert "(path /)" in warning


@pytest.mark.asyncio
async def test_data_that_cannot_be_serialized_is_saved_without_a_warning(
    warn_at: SetLimit,
) -> None:
    warn_at(1)
    fetched = {"not": object()}
    updater = _updater(_stub_fetcher(fetched))

    assert _size_warnings(await _apply(updater, _entry())) == []
    assert await updater._policy_store.get_data("/users") is fetched


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_save_that_is_tried_again_warns_again(warn_at: SetLimit) -> None:
    warn_at(USERS_BYTES - 1)
    store = _StoreDownOnce()
    updater = _updater(_stub_fetcher(USERS), store)

    logs = await _apply(updater, _entry())

    assert store.writes == 2
    assert len(_size_warnings(logs)) == 2
    assert await store.get_data("/users") == USERS
    assert [report.saved for report in _reports(updater)] == [False, True]


def test_the_default_limit_is_ten_mebibytes() -> None:
    assert opal_client_config.DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES == 10 * 1024**2
