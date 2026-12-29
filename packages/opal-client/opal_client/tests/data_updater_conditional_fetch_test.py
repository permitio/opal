"""Conditional fetches of data source entries (``conditional_requests`` in an entry's config).

The data updater sends the validators of an entry's last fetch. On a 304 it writes nothing to
the policy store and reports the entry saved and not modified. It fetches in full, without
validators, after a failed fetch or write, once the store restarted, once another update wrote
over the entry's data, after a reload of all data sources, and after the max age. With the
setting off, the requests and the writes are the same as before. A data fetcher of the caller's
that overrides handle_url sees the conditional fetches too, and fetches in full, with a warning,
when its handle_url takes no validators.

It also holds with the rest of the updater: entries are saved in the order their updates came,
the large-data warning is logged before each save and not for a 304, and a refill of a store
that restarted forgets the validators.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any, override
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client import client as client_module
from opal_client.client import OpalClient
from opal_client.config import OpalClientConfig, opal_client_config
from opal_client.data import conditional_fetches
from opal_client.data import updater as updater_module
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import retry_waits
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.events import FetcherConfig
from opal_common.schemas.data import (
    DataEntryReport,
    DataSourceConfig,
    DataSourceEntry,
    DataSourceEntryWithPollingInterval,
    DataUpdate,
    JsonableValue,
)
from opal_common.schemas.store import JSONPatchAction, StoreTransaction
from opal_common.tests.redaction_fixtures import capture_logs

TOPIC = "policy_data"
STUCK = 30
CONDITIONAL = {"conditional_requests": True}


async def _notify(changed: asyncio.Condition) -> None:
    """Wakes what waits in ``_wait_until`` on ``changed``, to look again."""
    async with changed:
        changed.notify_all()


class Source:
    """Serves ``body`` with an ETag of it, and answers 304 to a request with that ETag.

    With ``last_modified``, both name it too. It also serves other data at ``slow_url``, once
    ``slow_release`` is set. ``changed`` is notified at each request for it.
    """

    def __init__(self) -> None:
        self.body: object = {"alice": {"role": "admin"}}
        self.status = 200
        self.last_modified: str | None = None
        self.requests: list[str | None] = []
        self.modified_since: list[str | None] = []
        self.slow_requests = 0
        self.slow_release = asyncio.Event()
        self.slow_release.set()
        self.changed = asyncio.Condition()
        self.server = TestServer(self._app())

    def _app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/data", self._data)
        app.router.add_get("/slow", self._slow)
        return app

    async def _slow(self, _request: web.Request) -> web.Response:
        self.slow_requests += 1
        await _notify(self.changed)
        await self.slow_release.wait()
        return web.json_response({"slow": True})

    @property
    def slow_url(self) -> str:
        return str(self.server.make_url("/slow"))

    @property
    def etag(self) -> str:
        return '"' + hashlib.sha256(json.dumps(self.body).encode()).hexdigest() + '"'

    async def _data(self, request: web.Request) -> web.Response:
        """Records the If-None-Match and the If-Modified-Since of each request."""
        self.requests.append(request.headers.get("If-None-Match"))
        self.modified_since.append(request.headers.get("If-Modified-Since"))
        if self.status != 200:
            return web.json_response({"error": "none"}, status=self.status)
        validators = {"ETag": self.etag}
        if self.last_modified is not None:
            validators["Last-Modified"] = self.last_modified
        if request.headers.get("If-None-Match") == self.etag:
            return web.Response(status=304, headers=validators)
        if self.body is None:
            return web.Response(body=b"", content_type="application/json")
        return web.json_response(self.body, headers=validators)

    @property
    def url(self) -> str:
        return str(self.server.make_url("/data"))


class Store(MockPolicyStoreClient):
    """Records the writes and transactions. With ``instance_id``, it has one, as OPA does.

    A write waits while ``write_release`` is clear, and so does a read of the instance id while
    ``instance_id_release`` is. ``changed`` is notified as each write starts and ends, and at
    each read of the instance id.
    """

    def __init__(self, instance_id: str | None = None) -> None:
        super().__init__()
        self.changed = asyncio.Condition()
        self.instance_id = instance_id
        self.instance_id_error: Exception | None = None
        self.instance_id_reads = 0
        self.instance_id_release = asyncio.Event()
        self.instance_id_release.set()
        self.writes: list[tuple[str, object]] = []
        self.writes_started = 0
        self.write_release = asyncio.Event()
        self.write_release.set()
        self.patches: list[str] = []
        self.write_error: Exception | None = None
        self.transactions: list[bool] = []

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        self.writes_started += 1
        await _notify(self.changed)
        await self.write_release.wait()
        if self.write_error is not None:
            raise self.write_error
        self.writes.append((path, policy_data))
        await super().set_policy_data(policy_data, path, transaction_id)
        await _notify(self.changed)

    @override
    async def patch_policy_data(
        self, policy_data: list[JSONPatchAction], path: str = "", transaction_id: str | None = None
    ) -> None:
        self.patches.append(path)

    @override
    async def get_instance_id(self) -> str:
        self.instance_id_reads += 1
        await _notify(self.changed)
        await self.instance_id_release.wait()
        if self.instance_id_error is not None:
            raise self.instance_id_error
        if self.instance_id is None:
            return await super().get_instance_id()
        return self.instance_id

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.transactions.append(bool(transaction.success))

    def restart(self, instance_id: str | None) -> None:
        """Comes back empty, as OPA does, with a new instance id."""
        self._data.clear()
        self.instance_id = instance_id


class _RestartsAfterItsFirstWrite(Store):
    """Restarts right after it took its first write, before anything else is asked of it."""

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        await super().set_policy_data(policy_data, path, transaction_id)
        if len(self.writes) == 1:
            self.restart("opa-2")


class _Updater(DataUpdater):
    """Keeps the reports it would send."""

    def __init__(self, store: Store, data_fetcher: DataFetcher | None = None) -> None:
        super().__init__(
            token="client-token",
            pubsub_url="ws://127.0.0.1:1/ws",
            data_sources_config_url="http://127.0.0.1:1/data/config",
            policy_store=store,
            data_fetcher=data_fetcher,
            data_topics=[TOPIC],
            should_send_reports=False,
        )
        self.store = store
        self.reports: list[DataEntryReport] = []

    @override
    async def _send_reports(self, reports: list[DataEntryReport], update: DataUpdate) -> None:
        self.reports.extend(reports)

    async def update(self, entry: DataSourceEntry) -> DataEntryReport:
        """Applies an update with ``entry`` alone, and returns the entry's report."""
        before = len(self.reports)
        await self._update_policy_data(DataUpdate(entries=[entry]))
        (report,) = self.reports[before:]
        return report


class _Clock:
    """time.monotonic, as the test sets it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def one_attempt_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test sources listen on 127.0.0.1, and a failed fetch is not tried again at once.

    The timeouts of a fetch (5 and 10 s by default) are an hour, so that one a test holds ends
    only when the test releases it, also on a slow machine.
    """
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", 3600.0)
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 3600)
    monkeypatch.setattr(
        opal_client_config, "DATA_UPDATER_CONN_RETRY", ConnRetryOptions(attempts=1, wait_time=0)
    )


@pytest.fixture(params=["aiohttp", "httpx"])
def http_client(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param)
    return str(request.param)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(updater_module, "time", fake)
    monkeypatch.setattr(conditional_fetches, "time", fake)
    return fake


@pytest_asyncio.fixture
async def source() -> AsyncIterator[Source]:
    data_source = Source()
    await data_source.server.start_server()
    try:
        yield data_source
    finally:
        await data_source.server.close()


async def _started(store: Store) -> _Updater:
    started = _Updater(store)
    await started._data_fetcher.start()
    return started


@pytest_asyncio.fixture
async def updater() -> AsyncIterator[_Updater]:
    started = await _started(Store(instance_id="opa-1"))
    try:
        yield started
    finally:
        await started.stop()


def _entry(url: str, **fields: Any) -> DataSourceEntry:
    fields.setdefault("config", CONDITIONAL)
    fields.setdefault("dst_path", "/users")
    return DataSourceEntry(url=url, topics=[TOPIC], **fields)


def _inline(dst_path: str) -> DataSourceEntry:
    return DataSourceEntry(url="", topics=[TOPIC], dst_path=dst_path, data={"bob": {}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize("instance_id", ["opa-1", None], ids=["instance-id", "no-instance-id"])
async def test_a_not_modified_answer_writes_nothing(
    source: Source, instance_id: str | None
) -> None:
    updater = await _started(Store(instance_id=instance_id))
    try:
        first = await updater.update(_entry(source.url))
        second = await updater.update(_entry(source.url))
    finally:
        await updater.stop()

    assert source.requests == [None, source.etag]
    assert updater.store.writes == [("/users", source.body)]
    assert (first.fetched, first.saved, first.not_modified) == (True, True, False)
    assert (second.fetched, second.saved, second.not_modified) == (True, True, True)
    assert second.hash == first.hash
    assert "not_modified" not in first.model_dump()
    assert updater.store.transactions == [True, True]


@pytest.mark.asyncio
async def test_the_validators_a_304_brings_are_sent_next(source: Source, updater: _Updater) -> None:
    await updater.update(_entry(source.url))
    source.last_modified = "Wed, 01 Jan 2020 10:00:00 GMT"
    await updater.update(_entry(source.url))

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, source.etag, source.etag]
    assert source.modified_since == [None, None, source.last_modified]
    assert report.not_modified


@pytest.mark.asyncio
async def test_changed_data_is_fetched_and_saved(source: Source, updater: _Updater) -> None:
    await updater.update(_entry(source.url))
    first_etag = source.etag
    source.body = {"bob": {"role": "viewer"}}

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, first_etag]
    assert not report.not_modified
    assert updater.store.writes[-1] == ("/users", {"bob": {"role": "viewer"}})


@pytest.mark.asyncio
async def test_after_a_failed_write_the_next_fetch_is_full(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))
    first_etag = source.etag
    source.body = {"bob": {}}
    updater.store.write_error = ValueError("the store refuses it")
    failed = await updater.update(_entry(source.url))
    updater.store.write_error = None

    report = await updater.update(_entry(source.url))

    assert failed.saved is False
    assert source.requests == [None, first_etag, None]
    assert report.saved is True
    assert not report.not_modified
    assert updater.store.writes[-1] == ("/users", {"bob": {}})


@pytest.mark.asyncio
async def test_after_a_failed_fetch_the_next_fetch_is_full(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))
    source.status = 404
    failed = await updater.update(_entry(source.url))
    source.status = 200

    report = await updater.update(_entry(source.url))

    assert failed.fetched is False
    assert source.requests == [None, source.etag, None]
    assert not report.not_modified


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_empty_answer_is_refused_and_the_stored_data_kept(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))
    stored = source.body
    source.body = None

    report = await updater.update(_entry(source.url))

    assert report.fetched is False
    assert updater.store.writes == [("/users", stored)]


@pytest.mark.asyncio
async def test_a_restart_is_noticed_when_other_data_refilled_the_store(
    source: Source, updater: _Updater, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the instance id tells: the store has data again, at a path the entry's data lacks."""
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    await updater.update(_entry(source.url, dst_path="/"))
    updater.store.restart("opa-2")
    await updater.update(_inline("/roles"))

    report = await updater.update(_entry(source.url, dst_path="/"))

    assert source.requests == [None, source.etag, None]
    assert not report.not_modified
    assert await updater.store.get_data("/alice") == {"role": "admin"}


@pytest.mark.asyncio
async def test_a_restart_right_after_the_write_is_noticed(source: Source) -> None:
    """The instance id kept with the data is the one read before the write, not the new one."""
    updater = await _started(_RestartsAfterItsFirstWrite(instance_id="opa-1"))
    try:
        await updater.update(_entry(source.url))
        report = await updater.update(_entry(source.url))
    finally:
        await updater.stop()

    assert source.requests == [None, source.etag, None]
    assert not report.not_modified
    assert await updater.store.get_data("/users") == source.body


@pytest.mark.asyncio
async def test_a_store_without_instance_id_that_lost_the_data_gets_it_again(
    source: Source,
) -> None:
    updater = await _started(Store())
    try:
        await updater.update(_entry(source.url))
        updater.store.restart(None)
        report = await updater.update(_entry(source.url))
    finally:
        await updater.stop()

    assert source.requests == [None, source.etag, None]
    assert not report.not_modified
    assert await updater.store.get_data("/users") == source.body


@pytest.mark.asyncio
async def test_the_same_store_is_not_asked_for_the_data(
    source: Source, updater: _Updater, monkeypatch: pytest.MonkeyPatch
) -> None:
    await updater.update(_entry(source.url))
    read = AsyncMock(side_effect=AssertionError("the data was read"))
    monkeypatch.setattr(updater.store, "get_data", read)

    report = await updater.update(_entry(source.url))

    assert report.not_modified
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_instance_id_that_cannot_be_read_means_full_fetches(
    source: Source, updater: _Updater
) -> None:
    updater.store.instance_id_error = PermissionError("403 on GET /v1/config")
    with capture_logs() as logs:
        await updater.update(_entry(source.url))
        report = await updater.update(_entry(source.url))

    assert source.requests == [None, None]
    assert not report.not_modified
    assert len(updater.store.writes) == 2
    warnings = [line for line in logs.text if "| WARNING" in line and "instance id" in line]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_an_instance_id_unreadable_at_a_304_means_a_full_fetch(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))
    updater.store.instance_id_error = OSError("OPA does not answer")

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, source.etag, None]
    assert not report.not_modified
    assert len(updater.store.writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("dst_path", ["/users", "/users/bob", "/"], ids=["same", "below", "above"])
async def test_another_update_of_the_same_data_forgets_the_validators(
    source: Source, updater: _Updater, dst_path: str
) -> None:
    await updater.update(_entry(source.url))
    await updater.update(_inline(dst_path))

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, None]
    assert not report.not_modified


@pytest.mark.asyncio
async def test_an_update_of_other_data_keeps_the_validators(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))
    await updater.update(_inline("/roles"))

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, source.etag]
    assert report.not_modified


@pytest.mark.asyncio
async def test_a_put_and_a_patch_from_one_url_keep_their_own_validators(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url, save_method="PUT"))
    source.body = [{"op": "add", "path": "/bob", "value": {}}]

    report = await updater.update(_entry(source.url, save_method="PATCH"))

    assert source.requests == [None, None]
    assert report.saved is True
    assert updater.store.patches == ["/users"]


@pytest.mark.asyncio
async def test_a_patch_that_was_not_modified_is_applied_again_after_a_write_under_its_path(
    source: Source, updater: _Updater
) -> None:
    """Also at a key that its actions do not name: a move or a copy reads all at its path."""
    source.body = [{"op": "add", "path": "/bob", "value": {}}]
    await updater.update(_entry(source.url, save_method="PATCH"))
    unchanged = await updater.update(_entry(source.url, save_method="PATCH"))
    await updater.update(_inline("/users/carol"))

    after_the_write = await updater.update(_entry(source.url, save_method="PATCH"))

    assert source.requests == [None, source.etag, None]
    assert (unchanged.saved, unchanged.not_modified) == (True, True)
    assert not after_the_write.not_modified
    assert updater.store.patches == ["/users", "/users"]


@pytest.mark.asyncio
async def test_entries_with_other_configs_keep_their_own_validators(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))

    await updater.update(_entry(source.url, config={**CONDITIONAL, "headers": {"X-Tenant": "b"}}))

    assert source.requests == [None, None]


@pytest.mark.asyncio
async def test_a_reload_of_all_data_sources_fetches_in_full(
    source: Source, updater: _Updater, monkeypatch: pytest.MonkeyPatch
) -> None:
    await updater.update(_entry(source.url))
    entry = DataSourceEntryWithPollingInterval(
        url=source.url, topics=[TOPIC], dst_path="/users", config=CONDITIONAL
    )
    config = AsyncMock(return_value=DataSourceConfig(entries=[entry]))
    monkeypatch.setattr(updater, "get_policy_data_config", config)

    await updater.get_base_policy_data(data_fetch_reason="reconnect")
    await _wait_until(updater.store.changed, lambda: len(updater.store.writes) == 2)

    assert source.requests == [None, None]


@pytest.mark.asyncio
async def test_a_store_that_lost_its_data_has_every_entry_fetched_in_full(
    source: Source, updater: _Updater
) -> None:
    await updater.update(_entry(source.url))
    updater.forget_loaded_data()

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, None]
    assert not report.not_modified


@pytest.mark.asyncio
async def test_the_max_age_counts_from_the_last_full_fetch(
    source: Source, updater: _Updater, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS", 60.0)
    await updater.update(_entry(source.url))
    clock.now += 59
    within = await updater.update(_entry(source.url))
    clock.now += 1
    at_the_max_age = await updater.update(_entry(source.url))
    clock.now += 1
    after_the_full_fetch = await updater.update(_entry(source.url))

    assert source.requests == [None, source.etag, None, source.etag]
    assert within.not_modified
    assert not at_the_max_age.not_modified
    assert after_the_full_fetch.not_modified


@pytest.mark.asyncio
async def test_the_entries_used_least_recently_are_forgotten_past_the_cap(
    source: Source, updater: _Updater, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conditional_fetches, "MAX_KEPT_FETCHES", 1)
    await updater.update(_entry(source.url, dst_path="/users"))
    await updater.update(_entry(source.url, dst_path="/roles"))
    await updater.update(_entry(source.url, dst_path="/users"))

    await updater.update(_entry(source.url, dst_path="/users"))

    assert source.requests == [None, None, None, source.etag]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_off_by_default_the_requests_and_writes_are_as_before(
    source: Source, updater: _Updater
) -> None:
    first = await updater.update(_entry(source.url, config=None))
    second = await updater.update(_entry(source.url, config=None))

    assert source.requests == [None, None]
    assert len(updater.store.writes) == 2
    for report in (first, second):
        assert report.saved is True
        assert "not_modified" not in report.model_dump()


class _OwnFetcher(DataFetcher):
    """A caller's own data fetcher, which does not know of validators."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    @override
    async def handle_url(  # ty: ignore[incompatible-method-override]  # written before validators
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
    ) -> JsonableValue:
        self.calls += 1
        return {"source": url}

    @override
    async def start(self) -> None:
        pass

    @override
    async def stop(self) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [None, CONDITIONAL], ids=["off", "on"])
async def test_a_fetcher_without_validators_keeps_working(config: dict[str, bool] | None) -> None:
    fetcher = _OwnFetcher()
    updater = _Updater(Store(instance_id="opa-1"), data_fetcher=fetcher)
    url = "https://data.example/users"
    try:
        reports = [await updater.update(_entry(url, config=config)) for _ in range(2)]
    finally:
        await updater.stop()

    assert fetcher.calls == 2
    assert all(report.saved and not report.not_modified for report in reports)
    assert len(updater.store.writes) == 2


class _RecordingFetcher(DataFetcher):
    """A caller's own data fetcher that records the validators of each fetch and passes it on."""

    def __init__(self) -> None:
        super().__init__()
        self.validators: list[CacheValidators | None] = []

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None,
        data: JsonableValue | None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue | ValidatedData | NotModified | None:
        self.validators.append(validators)
        return await super().handle_url(url, config, data, validators=validators)


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_override_of_handle_url_sees_the_conditional_fetch(source: Source) -> None:
    fetcher = _RecordingFetcher()
    updater = _Updater(Store(instance_id="opa-1"), data_fetcher=fetcher)
    await fetcher.start()
    try:
        first = await updater.update(_entry(source.url))
        second = await updater.update(_entry(source.url))
    finally:
        await updater.stop()

    assert fetcher.validators == [None, CacheValidators(etag=source.etag)]
    assert source.requests == [None, source.etag]
    assert (second.fetched, second.saved, second.not_modified) == (True, True, True)
    assert second.hash == first.hash
    assert updater.store.writes == [("/users", source.body)]


class _AddingFetcher(DataFetcher):
    """A caller's own data fetcher, written before validators, that adds to the fetched data."""

    @override
    async def handle_url(  # ty: ignore[incompatible-method-override]  # written before validators
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
    ) -> JsonableValue:
        fetched = await super().handle_url(url, config, data)
        assert isinstance(fetched, dict)
        return {**fetched, "tenant": "acme"}


class _KeywordsFetcher(DataFetcher):
    """A caller's own data fetcher that passes each fetch on with whatever keywords it has."""

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        **kwargs: Any,
    ) -> JsonableValue | ValidatedData | NotModified | None:
        return await super().handle_url(url, config, data, **kwargs)


@pytest.mark.asyncio
async def test_an_override_without_validators_gets_the_data_as_before_in_full(
    source: Source,
) -> None:
    """The fetch it passes on returns the data, and not a ValidatedData that it does not know.

    Every update is saved, and one warning names the fetcher and what it needs.
    """
    fetcher = _AddingFetcher()
    updater = _Updater(Store(instance_id="opa-1"), data_fetcher=fetcher)
    await fetcher.start()
    try:
        with capture_logs() as logs:
            reports = [await updater.update(_entry(source.url)) for _ in range(3)]
    finally:
        await updater.stop()

    assert source.requests == [None, None, None]
    assert all(report.saved and not report.not_modified for report in reports)
    saved = {"alice": {"role": "admin"}, "tenant": "acme"}
    assert updater.store.writes == [("/users", saved)] * 3
    assert not [line for line in logs.text if "| ERROR" in line]
    [warning] = [line for line in logs.text if "| WARNING" in line and "handle_url" in line]
    assert "_AddingFetcher" in warning
    assert "pass it on to super().handle_url()" in warning


@pytest.mark.asyncio
async def test_an_override_that_passes_its_keywords_on_makes_conditional_fetches(
    source: Source,
) -> None:
    fetcher = _KeywordsFetcher()
    updater = _Updater(Store(instance_id="opa-1"), data_fetcher=fetcher)
    await fetcher.start()
    try:
        with capture_logs() as logs:
            await updater.update(_entry(source.url))
            second = await updater.update(_entry(source.url))
    finally:
        await updater.stop()

    assert source.requests == [None, source.etag]
    assert second.not_modified
    assert not [line for line in logs.text if "| WARNING" in line and "handle_url" in line]


@pytest.mark.asyncio
async def test_a_not_modified_answer_to_a_full_fetch_is_a_failed_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fetch provider of the caller's may answer so, though no validators were sent.

    The store may lack the data, so the entry is fetched again, as after any failed fetch.
    """
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", 0)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", 0)
    url = "https://data.example/users"
    fetcher = _OwnFetcher()
    answers = [NotModified(validators=CacheValidators(etag='"v1"')), {"source": url}]
    monkeypatch.setattr(fetcher, "handle_url", AsyncMock(side_effect=answers))
    updater = _Updater(Store(instance_id="opa-1"), data_fetcher=fetcher)
    try:
        with capture_logs() as logs:
            report = await updater.update(_entry(url))
            await _wait_until(updater.store.changed, lambda: len(updater.store.writes) == 1)
    finally:
        await updater.stop()

    assert (report.fetched, report.saved) == (False, False)
    assert "Fetched 'not modified' without validators" in logs.combined
    assert updater.store.writes == [("/users", {"source": url})]


# With the order of updates, the large-data warning, and the refill of a store that restarted


def _start_held_update(
    updater: _Updater, source: Source, entry: DataSourceEntry
) -> asyncio.Task[None]:
    """Starts an update whose first entry the slow source holds, so ``entry`` waits its turn."""
    source.slow_release.clear()
    slow = DataSourceEntry(url=source.slow_url, topics=[TOPIC], dst_path="/slow")
    return asyncio.create_task(updater._update_policy_data(DataUpdate(entries=[slow, entry])))


@pytest.mark.asyncio
async def test_an_older_entry_of_the_same_data_waiting_for_its_turn_means_a_full_fetch(
    source: Source, updater: _Updater
) -> None:
    """Its data may have to be put into what that older entry writes, and a 304 brings none."""
    await updater.update(_entry(source.url))
    earlier = _start_held_update(updater, source, _inline("/users/bob"))
    await _wait_until(source.changed, lambda: source.slow_requests == 1)

    later = await updater.update(_entry(source.url))
    source.slow_release.set()
    await earlier
    again = await updater.update(_entry(source.url))

    assert source.requests == [None, None, source.etag]
    assert not later.not_modified
    assert again.not_modified
    # the later update replaces the older entry, which is not written after it
    assert [path for path, _ in updater.store.writes] == ["/users", "/users", "/slow"]


@pytest.mark.asyncio
async def test_a_save_with_the_data_of_a_later_update_put_into_it_keeps_no_validators(
    source: Source, updater: _Updater
) -> None:
    """The store has more than the source's data then, which a 304 must not leave there.

    The entry of the earlier update waits for its turn while a later update writes under its
    path. As if saved in order, the earlier entry's data is written with the later data in it.
    """
    await updater.update(_entry(source.url))
    earlier = _start_held_update(updater, source, _entry(source.url))
    await _wait_until(source.changed, lambda: source.slow_requests == 1)
    await updater.update(_inline("/users/bob"))
    source.slow_release.set()
    await earlier
    assert updater.store.writes[-1] == ("/users", {"alice": {"role": "admin"}, "bob": {"bob": {}}})

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, None, None]
    assert not report.not_modified
    assert updater.store.writes[-1] == ("/users", source.body)


def _size_warnings(lines: list[str]) -> list[str]:
    return [
        line
        for line in lines
        if "| WARNING" in line and "OPAL_DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES" in line
    ]


@pytest.mark.asyncio
async def test_the_large_data_warning_comes_before_each_save_and_not_for_a_304(
    source: Source, updater: _Updater, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_LARGE_PAYLOAD_WARNING_BYTES", 1)
    warnings: list[int] = []
    with capture_logs() as logs:
        await updater.update(_entry(source.url))
        warnings.append(len(_size_warnings(logs.text)))
        await updater.update(_entry(source.url))
        warnings.append(len(_size_warnings(logs.text)))
        # the 304 is not trusted, and the full fetch after it is saved
        updater.store.restart("opa-2")
        await updater.update(_entry(source.url))
        warnings.append(len(_size_warnings(logs.text)))

    assert warnings == [1, 1, 2]
    assert len(updater.store.writes) == 2


@pytest.mark.asyncio
async def test_a_changed_instance_id_forgets_the_validators_of_every_entry_saved_before(
    source: Source, updater: _Updater
) -> None:
    """Every entry lost its data in the restart, but those saved since keep their validators."""
    await updater.update(_entry(source.url, dst_path="/users"))
    await updater.update(_entry(source.url, dst_path="/roles"))
    updater.store.restart("opa-2")

    after_the_restart = await updater.update(_entry(source.url, dst_path="/users"))
    roles = await updater.update(_entry(source.url, dst_path="/roles"))
    users = await updater.update(_entry(source.url, dst_path="/users"))

    # the 304 that tells of the restart, the full fetches after it, and a 304 to a later save
    assert source.requests == [None, None, source.etag, None, None, source.etag]
    assert (after_the_restart.saved, after_the_restart.not_modified) == (True, False)
    assert not roles.not_modified
    assert users.not_modified
    assert await updater.store.get_data("/users") == source.body
    assert await updater.store.get_data("/roles") == source.body


@pytest.mark.asyncio
async def test_validators_of_a_save_that_all_were_forgotten_during_are_not_kept(
    source: Source, updater: _Updater
) -> None:
    """As when the store is refilled while the data is written: the refill may replace it."""
    updater.store.write_release.clear()
    saving = asyncio.create_task(updater.update(_entry(source.url)))
    await _wait_until(updater.store.changed, lambda: updater.store.writes_started == 1)
    updater.forget_loaded_data()
    updater.store.write_release.set()
    await saving

    report = await updater.update(_entry(source.url))

    assert source.requests == [None, None]
    assert not report.not_modified


@pytest.mark.asyncio
async def test_a_304_whose_validators_are_forgotten_during_its_check_is_not_trusted(
    source: Source, updater: _Updater
) -> None:
    """As when the store is refilled while its instance id is read."""
    await updater.update(_entry(source.url))
    reads = updater.store.instance_id_reads
    updater.store.instance_id_release.clear()
    checking = asyncio.create_task(updater.update(_entry(source.url)))
    await _wait_until(updater.store.changed, lambda: updater.store.instance_id_reads == reads + 1)
    updater.forget_loaded_data()
    updater.store.instance_id_release.set()

    report = await checking

    assert source.requests == [None, source.etag, None]
    assert not report.not_modified
    assert len(updater.store.writes) == 2


@pytest.mark.asyncio
async def test_a_refill_of_an_opa_that_restarted_loads_every_entry_in_full(
    source: Source, updater: _Updater, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client's refill after OPA restarts (OPAL_POLICY_STORE_REHYDRATION_ENABLED)."""
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_LIVENESS_PROBE_ENABLED", False)
    entry = DataSourceEntryWithPollingInterval(
        url=source.url, topics=[TOPIC], dst_path="/users", config=CONDITIONAL
    )
    config = AsyncMock(return_value=DataSourceConfig(entries=[entry]))
    monkeypatch.setattr(updater, "get_policy_data_config", config)
    client = OpalClient(policy_store=updater.store, policy_updater=False, data_updater=updater)
    await updater.update(_entry(source.url))
    updater.store.restart("opa-2")

    await client._refill_restarted_store()
    await _wait_until(updater.store.changed, lambda: len(updater.store.writes) == 2)

    assert source.requests == [None, None]
    assert await updater.store.get_data("/users") == source.body


def _client_config(monkeypatch: pytest.MonkeyPatch, max_age: str) -> OpalClientConfig:
    monkeypatch.setenv("OPAL_DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS", max_age)
    return OpalClientConfig(prefix="OPAL_")


def test_the_max_age_is_unset_by_default() -> None:
    assert OpalClientConfig(prefix="OPAL_").DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS is None


@pytest.mark.parametrize("max_age", ["0", "-1", "inf", "soon"])
def test_a_max_age_that_is_not_above_zero_is_refused(
    monkeypatch: pytest.MonkeyPatch, max_age: str
) -> None:
    with pytest.raises(SystemExit, match="DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS"):
        _client_config(monkeypatch, max_age)


def test_a_max_age_is_read_in_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _client_config(monkeypatch, "30").DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS == 30.0


async def _wait_until(changed: asyncio.Condition, condition: Callable[[], bool]) -> None:
    """Waits until ``condition`` holds, looking again at each notice of ``changed``."""
    async with asyncio.timeout(STUCK), changed:
        await changed.wait_for(condition)
