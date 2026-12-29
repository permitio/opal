"""Until every entry of the data sources configuration is saved, each is fetched again.

With OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES on, /ready answers 503 until every entry was saved,
so an entry that the client gave up on would keep it out of rotation until the next reload,
which only a reconnect or POST /data-updater/trigger brings. An entry that fails is always
fetched again (see data_entry_keeps_retrying_test); one that /ready waits for is fetched again
also after an answer that would end the retries of another entry, such as a 404. Only an entry
that this client refuses is not: it would be refused again. A reload that replaces the
configuration ends the retries of its entries.
"""

import asyncio
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any, override
from unittest.mock import AsyncMock

import pytest
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import retry_waits
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.fetcher.fetch_targets import FetchTargetRefusedError
from opal_common.schemas.data import (
    DataSourceConfig,
    DataSourceEntryWithPollingInterval,
    JsonableValue,
)
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import capture_logs, response_error

TOPIC = "policy_data"
A = "https://data.example/a"
B = "https://data.example/b"
WAIT = 0.01


class _Sources(DataFetcher):
    """Answers every fetch, but those of the urls in ``failing``, ``missing`` and ``refusing``.

    The source answers 404 for those in ``missing``, and the fetch provider refuses those in
    ``refusing``.
    """

    def __init__(self, failing: Iterable[str], refusing: Iterable[str] = ()) -> None:
        super().__init__()
        self.failing = set(failing)
        self.refusing = set(refusing)
        self.missing: set[str] = set()
        self.asked: Counter[str] = Counter()

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        assert url is not None
        self.asked[url] += 1
        if url in self.refusing:
            msg = f"host of {url} resolves to 127.0.0.1"
            raise FetchTargetRefusedError(msg)
        if url in self.missing:
            raise response_error({}, url, status=404)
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
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", WAIT)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", WAIT)


async def _wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(30):  # only turns a hang into a failure
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(WAIT)


async def _let_refetches_run(clock: LoopClock) -> None:
    """Lets a retry come due and run, were any scheduled, however slow the machine is.

    A retry waits at most WAIT on the loop's clock: this moves ``clock`` past it, then lets the
    loop run what the retry does.
    """
    await loop_turns()  # a retry that is being scheduled starts its wait
    clock.advance(WAIT)
    await loop_turns()


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
@pytest.mark.parametrize("interval", [None, 3600], ids=["one-time", "periodic"])
@pytest.mark.parametrize("answer", ["failing", "missing"])
async def test_an_entry_that_failed_is_saved_once_its_source_answers(
    answer: str, interval: float | None
) -> None:
    sources = _Sources(failing=())
    urls_without_answer = sources.failing if answer == "failing" else sources.missing
    urls_without_answer.add(B)
    updater = _updater(sources, [_entry(A), _entry(B, periodic_update_interval=interval)])
    try:
        with capture_logs() as logs:
            await updater.get_base_policy_data()
            await _wait_until(lambda: sources.asked[B] >= 2)
            assert not updater.data_sources_loaded

            urls_without_answer.clear()
            await _wait_until(lambda: updater.data_sources_loaded)
    finally:
        await updater.stop()

    assert sources.asked[A] == 1
    retry_warnings = [
        line
        for line in logs.text
        if "| WARNING" in line and B in line and "fetching it again" in line
    ]
    assert len(retry_warnings) == 1
    assert "/ready answers 503" in retry_warnings[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_an_entry_refused_as_written_is_not_fetched_again() -> None:
    clock = LoopClock()
    sources = _Sources(failing=set())
    refused = _entry(B, dst_path="/../policies/x")
    updater = _updater(sources, [_entry(A), refused])
    try:
        with capture_logs() as logs:
            await updater.get_base_policy_data()
            await _wait_until(lambda: sources.asked[A] == 1)
            await _let_refetches_run(clock)
    finally:
        await updater.stop()

    assert not updater.data_sources_loaded
    refusals = [line for line in logs.text if "Refused data entry" in line]
    assert len(refusals) == 1
    assert B in refusals[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_an_entry_whose_fetch_is_refused_is_not_fetched_again() -> None:
    clock = LoopClock()
    sources = _Sources(failing=set(), refusing={B})
    updater = _updater(sources, [_entry(A), _entry(B)])
    try:
        await updater.get_base_policy_data()
        await _wait_until(lambda: sources.asked[B] == 1)
        await _let_refetches_run(clock)
    finally:
        await updater.stop()

    assert not updater.data_sources_loaded
    assert sources.asked[B] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("waits_for_all")
async def test_a_reload_that_drops_the_entry_ends_its_retries() -> None:
    clock = LoopClock()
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
        await _let_refetches_run(clock)
    finally:
        await updater.stop()

    assert sources.asked[B] == asked_before_the_reload
