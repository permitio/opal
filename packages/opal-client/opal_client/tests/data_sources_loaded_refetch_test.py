"""A one-time entry that was not saved is fetched again.

With OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, a one-time entry of the
data sources configuration that was not saved is fetched again.

A one-time entry (one without periodic_update_interval) is fetched once per
load of the configuration. With the setting on, /ready answers 503 until
every entry was saved, so an entry whose source was down when the client
started would keep the client out of rotation until the next reload, which
only a reconnect or POST /data-updater/trigger brings. Instead, the data
updater fetches such an entry again, every REFETCH_WAIT_SECONDS, until it is
saved, a reload replaces the configuration, or the updater stops. An entry
the client refuses is not fetched again: it would be refused again. With the
setting off, nothing changes: an entry is fetched once per load.
"""

import asyncio
from collections import Counter
from typing import TYPE_CHECKING, Any, override
from unittest.mock import AsyncMock

import pytest
from opal_client.config import opal_client_config
from opal_client.data import updater as updater_module
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.fetcher.fetch_targets import FetchTargetRefusedError
from opal_common.schemas.data import (
    DataSourceConfig,
    DataSourceEntryWithPollingInterval,
)
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from opal_common.fetcher.events import FetcherConfig
    from opal_common.schemas.data import JsonableValue

TOPIC = "policy_data"
A = "https://data.example/a"
B = "https://data.example/b"
WAIT = 0.01


class _Sources(DataFetcher):
    """Answers every fetch, but those of the urls in ``failing``, and those in ``refusing``.

    The fetch provider refuses those in ``refusing``.
    """

    def __init__(self, failing: Iterable[str], refusing: Iterable[str] = ()) -> None:
        super().__init__()
        self.failing = set(failing)
        self.refusing = set(refusing)
        self.asked: Counter[str] = Counter()

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
    ) -> JsonableValue:
        assert url is not None
        self.asked[url] += 1
        if url in self.refusing:
            msg = f"host of {url} resolves to 127.0.0.1"
            raise FetchTargetRefusedError(msg)
        if url in self.failing:
            msg = f"{url} is down"
            raise OSError(msg)
        return {"source": url}

    @override
    async def start(self) -> None:
        pass

    @override
    async def stop(self) -> None:
        pass


def _entry(url: str, **fields: Any) -> DataSourceEntryWithPollingInterval:
    """An entry of a data sources configuration."""
    fields.setdefault("dst_path", "/" + url.rsplit("/", 1)[-1])
    return DataSourceEntryWithPollingInterval(url=url, topics=[TOPIC], **fields)


def _updater(sources: _Sources, entries: list[DataSourceEntryWithPollingInterval]) -> DataUpdater:
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_fetcher=sources,
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    updater.get_policy_data_config = AsyncMock(return_value=DataSourceConfig(entries=entries))
    return updater


@pytest.fixture
def waits_for_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", True, raising=False)
    monkeypatch.setattr(updater_module, "REFETCH_WAIT_SECONDS", WAIT)


async def _wait_until(condition: Callable[[], bool], seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(WAIT)


async def _let_refetches_run(rounds: int = 10) -> None:
    """Long enough for several refetches to run, were any scheduled."""
    await asyncio.sleep(WAIT * rounds)


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_an_entry_that_failed_is_saved_once_its_source_answers() -> None:
    sources = _Sources(failing={B})
    updater = _updater(sources, [_entry(A), _entry(B)])
    try:
        with capture_logs() as logs:
            await updater.get_base_policy_data()
            await _wait_until(lambda: sources.asked[B] >= 2)
            assert not updater.data_sources_loaded

            sources.failing.clear()
            await _wait_until(lambda: updater.data_sources_loaded)
    finally:
        await updater.stop()

    assert sources.asked[A] == 1
    refetch_warnings = [
        line
        for line in logs.text
        if "| WARNING" in line and B in line and "fetching it again" in line
    ]
    assert refetch_warnings


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_an_entry_refused_as_written_is_not_fetched_again() -> None:
    sources = _Sources(failing=set())
    refused = _entry(B, dst_path="/../policies/x")
    updater = _updater(sources, [_entry(A), refused])
    try:
        with capture_logs() as logs:
            await updater.get_base_policy_data()
            await _wait_until(lambda: sources.asked[A] == 1)
            await _let_refetches_run()
    finally:
        await updater.stop()

    assert not updater.data_sources_loaded
    refusals = [line for line in logs.text if "Refused data entry" in line]
    assert len(refusals) == 1
    assert B in refusals[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_an_entry_whose_fetch_is_refused_is_not_fetched_again() -> None:
    sources = _Sources(failing=set(), refusing={B})
    updater = _updater(sources, [_entry(A), _entry(B)])
    try:
        await updater.get_base_policy_data()
        await _wait_until(lambda: sources.asked[B] == 1)
        await _let_refetches_run()
    finally:
        await updater.stop()

    assert not updater.data_sources_loaded
    assert sources.asked[B] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_a_periodic_entry_is_left_to_its_own_runs() -> None:
    sources = _Sources(failing={B})
    updater = _updater(sources, [_entry(B, periodic_update_interval=3600)])
    try:
        await updater.get_base_policy_data()
        await _wait_until(lambda: sources.asked[B] == 1)
        await _let_refetches_run()
    finally:
        await updater.stop()

    assert sources.asked[B] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_a_reload_that_drops_the_entry_ends_its_refetches() -> None:
    sources = _Sources(failing={B})
    updater = _updater(sources, [_entry(A), _entry(B)])
    try:
        await updater.get_base_policy_data()
        await _wait_until(lambda: sources.asked[B] >= 2)

        config_mock = updater.get_policy_data_config
        assert isinstance(config_mock, AsyncMock)
        config_mock.return_value = DataSourceConfig(entries=[_entry(A)])
        asked_before_the_reload = sources.asked[B]
        await updater.get_base_policy_data(data_fetch_reason="reconnect")
        await _wait_until(lambda: updater.data_sources_loaded)
        await _let_refetches_run()
    finally:
        await updater.stop()

    assert sources.asked[B] == asked_before_the_reload


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_stop_ends_a_refetch_that_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updater_module, "REFETCH_WAIT_SECONDS", 3600)
    sources = _Sources(failing={B})
    updater = _updater(sources, [_entry(B)])
    await updater.get_base_policy_data()
    await _wait_until(lambda: sources.asked[B] == 1)
    await _let_refetches_run()

    try:
        await asyncio.wait_for(updater.stop(), timeout=5)
    except TimeoutError:
        pytest.fail("stop() waited for a refetch to come due")
    assert sources.asked[B] == 1


@pytest.mark.asyncio
async def test_with_the_setting_off_an_entry_is_fetched_once_per_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", False, raising=False
    )
    monkeypatch.setattr(updater_module, "REFETCH_WAIT_SECONDS", WAIT)
    sources = _Sources(failing={B})
    updater = _updater(sources, [_entry(A), _entry(B)])
    try:
        await updater.get_base_policy_data()
        await _wait_until(lambda: sources.asked[B] == 1)
        await _let_refetches_run()
    finally:
        await updater.stop()

    assert sources.asked[B] == 1
