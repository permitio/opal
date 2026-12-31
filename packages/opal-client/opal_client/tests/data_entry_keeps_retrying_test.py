"""A data entry that failed is fetched again until it is saved, without undoing newer updates.

An update names an entry's source once, so a client that gave up on a source that was down kept
the old data until something else sent the entry again. The client keeps the entry instead, and
fetches it again with a growing wait until it is saved or newer data replaces it.

The store must end as if each update had been applied when it came, and it never shows an older
value after a newer one. A newer entry is saved at once. If the document that comes late holds
the same data, the newer value is put into it before it is written, with one write. Only a patch
waits, for an older patch of the same data, until ten minutes after that came at most.

A failed retry is one INFO line. It is no transaction of the policy store, so /healthy says the
same as after the first failure, and the update callbacks get one more report, once it is saved.
What the client gives up on is one WARNING.
"""

import asyncio
import gc
import logging
import random
import weakref
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from copy import deepcopy
from typing import Any, override
from unittest.mock import AsyncMock, Mock
from urllib.parse import unquote

import aiohttp
import jsonpatch
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data import pending_entries, updater
from opal_client.data.fetcher import DataFetcher
from opal_client.data.pending_entries import PendingEntry
from opal_client.data.updater import DataUpdater
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common import retry_waits
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.data import (
    DataSourceConfig,
    DataSourceEntry,
    DataSourceEntryWithPollingInterval,
    DataUpdate,
    DataUpdateReport,
    JsonableValue,
)
from opal_common.schemas.store import JSONPatchAction, StoreTransaction
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs, response_error

TOPIC = "policy_data"
USERS = "https://data.example/users"
OTHER_USERS = "https://data.example/other-users"
ALICE = "https://data.example/alice"
LOG = "https://data.example/log"
STUCK = 30
TEN_MINUTES = 600


def _unreachable() -> aiohttp.ClientConnectorError:
    """No connection was made, so that nothing was sent."""
    return aiohttp.ClientConnectorError(
        Mock(host="opa", port=8181, ssl=False), ConnectionRefusedError("refused")
    )


class _Sources(DataFetcher):
    """Answers the fetch of each url with its document, unless the url is in ``failing``."""

    def __init__(self) -> None:
        super().__init__()
        self.documents: dict[str, JsonableValue] = {}
        self.failing: dict[str, Exception] = {}
        self.asked: Counter[str] = Counter()
        # the fetches of these urls wait for the event
        self.held: defaultdict[str, asyncio.Event] = defaultdict(_set_event)
        # makes some of the fetches fail, whatever their url
        self.flaky: random.Random | None = None

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
        *,
        validators: CacheValidators | None = None,
    ) -> JsonableValue:
        if data is not None:
            return data
        assert url is not None
        self.asked[url] += 1
        await self.held[url].wait()
        if url in self.failing:
            raise self.failing[url]
        if self.flaky is not None and self.flaky.random() < 0.5:
            msg = f"{url} is down"
            raise OSError(msg)
        return deepcopy(self.documents[url])

    @override
    async def start(self) -> None:
        pass

    @override
    async def stop(self) -> None:
        pass


def _set_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


class _Store(MockPolicyStoreClient):
    """Keeps one document, written to as OPA's data API is, and whether transactions succeeded."""

    def __init__(self) -> None:
        super().__init__()
        self.document: dict[str, Any] = {}
        # the document after each write
        self.history: list[dict[str, Any]] = []
        self.transactions: list[bool] = []
        self.refused = 0
        self.error: Exception | None = None
        # raised once the next write is done
        self.lost_answer: Exception | None = None
        self.flaky: random.Random | None = None
        self.held_path: str | None = None
        self.holding = asyncio.Event()
        self.release = asyncio.Event()

    async def _reach(self, path: str) -> None:
        if path == self.held_path:
            self.holding.set()
            await self.release.wait()
        if self.error is not None:
            raise self.error
        if self.flaky is not None and self.flaky.random() < 0.2:
            raise _unreachable()

    def _answer(self) -> None:
        self.history.append(self.document)
        if self.lost_answer is not None:
            error, self.lost_answer = self.lost_answer, None
            raise error

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        await self._reach(path)
        self.put(path, policy_data)
        self._answer()

    @override
    async def patch_policy_data(
        self,
        policy_data: list[JSONPatchAction],
        path: str = "",
        transaction_id: str | None = None,
    ) -> None:
        await self._reach(path)
        self.patch(path, policy_data)
        self._answer()

    def put(self, path: str, data: JsonableValue) -> None:
        segments = [unquote(segment) for segment in path.split("/") if segment]
        if not segments:
            assert isinstance(data, dict)
            self.document = deepcopy(data)
            return
        self.document = deepcopy(self.document)
        *parents, name = segments
        parent = self.document
        for segment in parents:
            parent = parent.setdefault(segment, {})
        parent[name] = deepcopy(data)

    def patch(self, path: str, actions: JsonableValue) -> None:
        operations = []
        for item in actions:
            operation = JSONPatchAction.model_validate(item).model_dump(
                by_alias=True, exclude_none=True
            )
            operations.append({**operation, "path": path.rstrip("/") + operation["path"]})
        try:
            self.document = jsonpatch.apply_patch(self.document, operations)
        except (jsonpatch.JsonPatchException, jsonpatch.JsonPointerException) as error:
            self.refused += 1
            msg = "Policy store: unexpected status code: 404"
            raise UnexpectedStatusError(msg, 404) from error

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.transactions.append(transaction.success)


class _Client:
    """A data updater with stand-ins for its sources, its store and the update callbacks."""

    def __init__(self, sources: _Sources | None = None) -> None:
        self.sources = sources or _Sources()
        self.store = _Store()
        self.updater = DataUpdater(
            token="client-token",
            pubsub_url="ws://127.0.0.1:1/ws",
            data_sources_config_url="http://127.0.0.1:1/data/config",
            policy_store=self.store,
            data_fetcher=self.sources,
            data_topics=[TOPIC],
            should_send_reports=True,
        )
        self.configuration_server = AsyncMock()
        self.updater.get_policy_data_config = self.configuration_server
        self.reports: list[DataUpdateReport] = []
        self._reported = asyncio.Event()
        self.updater.callbacks_reporter.report_update_results = self._report
        self._updates = 0

    async def _report(
        self, report: DataUpdateReport, *_callbacks: object, **_named_callbacks: object
    ) -> None:
        self.reports.append(report)
        self._reported.set()

    async def send(self, *entries: DataSourceEntry) -> str:
        """Sends an update of the entries, and returns its id."""
        self._updates += 1
        update = DataUpdate(id=f"update-{self._updates}", entries=list(entries))
        await self.updater.trigger_data_update(update)
        assert update.id is not None
        return update.id

    async def first_report(self, update_id: str) -> DataUpdateReport:
        async with asyncio.timeout(STUCK):
            while True:
                for report in self.reports:
                    if report.update_id == update_id:
                        return report
                self._reported.clear()
                await self._reported.wait()

    async def update(self, *entries: DataSourceEntry) -> DataUpdateReport:
        """Sends an update of the entries, and waits for its first report."""
        return await self.first_report(await self.send(*entries))

    def serve(self, *entries: DataSourceEntryWithPollingInterval) -> None:
        self.configuration_server.return_value = DataSourceConfig(entries=list(entries))

    def has_no_retry_left(self) -> bool:
        reloading = self.updater._reload_task
        return len(self.updater._pending) == 0 and (reloading is None or reloading.done())


@pytest_asyncio.fixture
async def client() -> AsyncIterator[_Client]:
    stand_in = _Client()
    try:
        yield stand_in
    finally:
        for held in stand_in.sources.held.values():
            held.set()
        stand_in.store.release.set()
        async with asyncio.timeout(STUCK):
            await stand_in.updater.stop()


def _retry_after(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(retry_waits, "FIRST_RETRY_WAIT_SECONDS", seconds)
    monkeypatch.setattr(retry_waits, "MAX_RETRY_WAIT_SECONDS", seconds)


@pytest.fixture
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    _retry_after(monkeypatch, 0.002)


@pytest.fixture
def no_retry_comes_due(monkeypatch: pytest.MonkeyPatch) -> None:
    _retry_after(monkeypatch, 3600)


def _entry(url: str, dst_path: str, save_method: str = "PUT") -> DataSourceEntry:
    return DataSourceEntry(url=url, topics=[TOPIC], dst_path=dst_path, save_method=save_method)


def _config_entry(url: str, dst_path: str, **fields: Any) -> DataSourceEntryWithPollingInterval:
    return DataSourceEntryWithPollingInterval(url=url, topics=[TOPIC], dst_path=dst_path, **fields)


def _put(dst_path: str, data: JsonableValue) -> DataSourceEntry:
    return DataSourceEntry(url="", topics=[TOPIC], dst_path=dst_path, data=data)


def _patch(dst_path: str, *added: tuple[str, object]) -> DataSourceEntry:
    """A patch that adds each value at its path, with its data in the update."""
    return DataSourceEntry(
        url="",
        topics=[TOPIC],
        dst_path=dst_path,
        save_method="PATCH",
        data=[JSONPatchAction(op="add", path=path, value=value) for path, value in added],
    )


def _removal(dst_path: str, path: str) -> DataSourceEntry:
    return DataSourceEntry(
        url="",
        topics=[TOPIC],
        dst_path=dst_path,
        save_method="PATCH",
        data=[JSONPatchAction(op="remove", path=path)],
    )


def _saved(report: DataUpdateReport) -> list[bool | None]:
    return [entry.saved for entry in report.reports]


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(0.002)


def _loud(logs: CapturedLogs) -> list[str]:
    """The lines at WARNING and above."""
    return [line for line in logs.text if "| WARNING" in line or "| ERROR" in line]


def _given_up(logs: CapturedLogs) -> list[str]:
    return [line for line in _loud(logs) if "is not tried again" in line]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_an_update_is_saved_once_its_source_recovers(client: _Client) -> None:
    """No newer update comes: the client asks again by itself."""
    client.sources.documents[USERS] = {"alice": {"role": "admin"}}
    client.sources.failing[USERS] = OSError("down")
    with capture_logs() as logs:
        first = await client.update(_entry(USERS, "/users"))
        loud_after_the_failure = _loud(logs)
        await _until(lambda: client.sources.asked[USERS] >= 4)
        assert client.store.transactions == [False]

        client.sources.failing.clear()
        await _until(lambda: len(client.reports) == 2)
        await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"alice": {"role": "admin"}}}
    assert client.store.transactions == [False, True]
    assert _saved(first) == [False]
    assert client.reports[1].update_id == first.update_id
    assert _saved(client.reports[1]) == [True]
    assert len(client.reports) == 2
    assert len([line for line in loud_after_the_failure if "fetching it again" in line]) == 1
    assert _loud(logs) == loud_after_the_failure
    assert len([line for line in logs.text if "| INFO" in line and "at last" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("interval", [None, 3600], ids=["one-time", "periodic"])
async def test_an_entry_of_the_configuration_is_saved_once_its_source_recovers(
    client: _Client, interval: float | None
) -> None:
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.failing[USERS] = OSError("down")
    client.serve(_config_entry(USERS, "/users", periodic_update_interval=interval))

    await client.updater.get_base_policy_data()
    await _until(lambda: client.sources.asked[USERS] >= 3)
    client.sources.failing.clear()
    await _until(lambda: client.store.document == {"users": {"alice": {}}})

    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_an_update_is_saved_once_the_policy_store_recovers(client: _Client) -> None:
    """The store is tried again quietly: only the first failure is a failed transaction."""
    client.store.error = aiohttp.ClientConnectionError()
    with capture_logs() as logs:
        first = await client.update(_put("/users", {"alice": {}}))
        assert _saved(first) == [False]
        loud_after_the_failure = _loud(logs)
        await _until(lambda: len([line for line in logs.text if "| INFO" in line]) >= 10)

        client.store.error = None
        await _until(lambda: len(client.reports) == 2)

    assert client.store.document == {"users": {"alice": {}}}
    assert _saved(client.reports[1]) == [True]
    assert client.store.transactions == [False, True]
    assert _loud(logs) == loud_after_the_failure


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("newer_path", ["/users", "users/", "/"])
async def test_a_newer_update_of_the_path_or_a_parent_replaces_the_retries(
    client: _Client, newer_path: str
) -> None:
    client.sources.documents[USERS] = {"alice": {"role": "old"}}
    client.sources.failing[USERS] = OSError("down")
    newer: dict[str, Any] = {"alice": {"role": "new"}}
    if newer_path == "/":
        newer = {"users": newer}
    await client.update(_entry(USERS, "/users"))

    await client.update(_put(newer_path, newer))
    asked = client.sources.asked[USERS]
    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.sources.asked[USERS] == asked
    assert client.store.document == {"users": {"alice": {"role": "new"}}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("newer_recovers", [True, False])
async def test_of_two_updates_that_failed_the_newest_that_can_be_fetched_stays(
    client: _Client, *, newer_recovers: bool
) -> None:
    """The newer one replaces the older one once it is saved, and not before."""
    client.sources.documents = {USERS: {"from": "older"}, OTHER_USERS: {"from": "newer"}}
    client.sources.failing = {USERS: OSError("down"), OTHER_USERS: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(OTHER_USERS, "/users"))

    if newer_recovers:
        client.sources.failing.clear()
    else:
        client.sources.failing = {OTHER_USERS: response_error({}, status=404)}
    await _until(client.has_no_retry_left)

    expected = "newer" if newer_recovers else "older"
    assert client.store.document == {"users": {"from": expected}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_newer_updates_of_a_part_of_the_data_outlive_the_retry(client: _Client) -> None:
    """The older document comes last, with an older alice and no carol."""
    client.sources.documents[USERS] = {"alice": {"role": "old"}, "bob": {"role": "viewer"}}
    client.sources.documents[ALICE] = {"role": "admin"}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))

    await client.update(_entry(ALICE, "/users/alice"))
    await client.update(_patch("/users", ("/carol", {"role": "editor"})))
    newer = {"alice": {"role": "admin"}, "carol": {"role": "editor"}}
    assert client.store.document == {"users": newer}

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    recovered = {"users": {**newer, "bob": {"role": "viewer"}}}
    assert client.store.document == recovered
    # one write, which holds the newer data: nobody reads the older alice in between
    assert client.store.history[2:] == [recovered]
    assert client.sources.asked[ALICE] == 1
    # the two newer updates were saved at once, and are not reported again
    await _until(lambda: len(client.reports) == 4)
    assert [_saved(report) for report in client.reports] == [[False], [True], [True], [True]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_later_entries_of_one_update_outlive_the_retry_of_an_earlier_one(
    client: _Client,
) -> None:
    client.sources.documents[USERS] = {"alice": {"role": "old"}, "bob": {}}
    client.sources.failing[USERS] = OSError("down")

    first = await client.update(
        _entry(USERS, "/users"), _put("/users/alice", {"role": "admin"}), _put("/groups", {})
    )
    assert _saved(first) == [False, True, True]
    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {
        "users": {"alice": {"role": "admin"}, "bob": {}},
        "groups": {},
    }
    await _until(lambda: len(client.reports) == 2)
    assert [entry.entry.url for entry in client.reports[1].reports] == [USERS]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_last_report_of_an_update_is_the_one_of_the_retry(client: _Client) -> None:
    """The first entry is saved at last while the update still waits for its second one."""
    client.sources.documents = {USERS: {}, OTHER_USERS: {}}
    client.sources.failing[USERS] = OSError("down")
    client.sources.held[OTHER_USERS].clear()
    await client.send(_entry(USERS, "/users"), _entry(OTHER_USERS, "/other"))
    await _until(lambda: client.sources.asked[OTHER_USERS] == 1)

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)
    await loop_turns()
    assert client.store.document == {"users": {}}
    client.sources.held[OTHER_USERS].set()
    await _until(lambda: len(client.reports) == 2)

    assert [_saved(report) for report in client.reports] == [[False, True], [True]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize(
    ("stored", "patched_at_once"),
    [({}, False), ({"log": {"lines": ["stale"]}}, True)],
    ids=["the store has nothing to patch yet", "the store has older data"],
)
async def test_a_patch_of_the_missing_data_is_applied_to_it_once(
    client: _Client, stored: dict[str, Any], *, patched_at_once: bool
) -> None:
    client.store.document = stored
    client.sources.documents[LOG] = {"lines": ["first"]}
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))

    patched = await client.update(_patch("/log", ("/lines/-", "second")))
    assert _saved(patched) == [patched_at_once]
    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    recovered = {"log": {"lines": ["first", "second"]}}
    assert client.store.document == recovered
    if patched_at_once:
        assert client.store.history[1:] == [recovered]
        assert client.store.transactions == [False, True, True]
    await _until(lambda: len(client.reports) == (3 if patched_at_once else 4))


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_patches_of_the_same_data_wait_for_the_one_that_failed(client: _Client) -> None:
    """Each is applied once, in the order they came. A patch of other data is applied at once."""
    client.store.document = {"log": {"lines": []}, "other": {"lines": []}}
    client.sources.documents[LOG] = [{"op": "add", "path": "/lines/-", "value": "first"}]
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log", "PATCH"))

    second = await client.update(_patch("/", ("/log/lines/-", "second")))
    third = await client.update(_patch("/log", ("/lines/-", "third")))
    other = await client.update(_patch("/", ("/other/lines/-", "only")))
    assert [_saved(report) for report in (second, third, other)] == [[False], [False], [True]]
    assert client.store.document == {"log": {"lines": []}, "other": {"lines": ["only"]}}

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {
        "log": {"lines": ["first", "second", "third"]},
        "other": {"lines": ["only"]},
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_two_updates_that_name_one_patch_are_both_applied(client: _Client) -> None:
    client.store.document = {"log": {"lines": []}}
    client.sources.documents[LOG] = [{"op": "add", "path": "/lines/-", "value": "x"}]
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log", "PATCH"))
    await client.update(_entry(LOG, "/log", "PATCH"))

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["x", "x"]}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("ends", ["saved", "replaced", "given up"])
async def test_what_waits_for_a_patch_goes_on_at_once_when_that_one_ends(
    client: _Client, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """Its own next attempt would be an hour away."""
    client.store.document = {"log": {"lines": [], "by": {}}}
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log/by", "PATCH"))
    client.sources.held[LOG].clear()
    asked = client.sources.asked[LOG]
    await _until(lambda: client.sources.asked[LOG] > asked)
    _retry_after(monkeypatch, 3600)
    waits = await client.update(_patch("/log", ("/lines/-", "second"), ("/by/second", 2)))
    assert _saved(waits) == [False]

    if ends == "saved":
        client.sources.documents[LOG] = [{"op": "add", "path": "/first", "value": 1}]
        client.sources.failing.clear()
        by = {"first": 1, "second": 2}
    elif ends == "replaced":
        await client.update(_put("/log/by", {"third": 3}))
        by = {"third": 3}
    else:
        client.sources.failing[LOG] = response_error({}, status=404)
        by = {"second": 2}
    client.sources.held[LOG].set()

    await _until(lambda: client.store.document == {"log": {"lines": ["second"], "by": by}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_that_removes_data_late_leaves_the_newer_data_under_it(
    client: _Client,
) -> None:
    client.store.document = {"users": {"alice": {}, "bob": {"role": "old"}}, "log": {"old": 1}}
    client.sources.documents[LOG] = [
        {"op": "remove", "path": "/users"},
        {"op": "remove", "path": "/log"},
    ]
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/", "PATCH"))
    await client.update(_put("/users/bob", {"role": "new"}))
    await client.update(_put("/log", {"new": 1}))

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"bob": {"role": "new"}}, "log": {"new": 1}}
    assert all(document["users"]["bob"] for document in client.store.history)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_holds_later_ones_back_for_ten_minutes_at_most(client: _Client) -> None:
    """Its source never recovers. What waited for it is applied, whatever its own source."""
    clock = LoopClock()
    client.store.document = {"log": {"lines": []}}
    client.sources.failing[LOG] = OSError("down")
    client.sources.documents[ALICE] = [{"op": "add", "path": "/lines/-", "value": "fetched"}]
    with capture_logs() as logs:
        await client.update(_entry(LOG, "/log", "PATCH"))
        await client.update(_entry(ALICE, "/log", "PATCH"))
        await client.update(_patch("/log", ("/lines/-", "inline")))
        await _until(lambda: client.sources.asked[ALICE] == 1)
        assert client.store.document == {"log": {"lines": []}}

        clock.advance(TEN_MINUTES)
        await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["fetched", "inline"]}}
    assert len(_given_up(logs)) == 1
    assert LOG in _given_up(logs)[0]
    assert "(path /log)" in _given_up(logs)[0]
    waits = [line for line in _loud(logs) if "It waits for" in line]
    assert [
        f"waits for data entry for url {url} (path /log)" in line
        for url, line in zip((LOG, ALICE), waits, strict=True)
    ] == [True, True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_of_the_configuration_is_fetched_again_until_its_source_is_back(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No update brings it, and /ready waits for it. Later patches wait for ten minutes."""
    monkeypatch.setattr(opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", True)
    clock = LoopClock()
    client.store.document = {"log": {}}
    client.sources.documents[LOG] = [
        {"op": "add", "path": "/from", "value": "configuration"},
        {"op": "add", "path": "/only", "value": "configuration"},
    ]
    client.sources.failing[LOG] = OSError("down")
    client.serve(_config_entry(LOG, "/log", save_method="PATCH"))
    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        await _until(lambda: client.sources.asked[LOG] > 1)
        await client.update(_patch("/log", ("/from", "update")))
        assert client.store.document == {"log": {}}
        clock.advance(TEN_MINUTES)
        await _until(lambda: client.store.document == {"log": {"from": "update"}})
        assert not client.updater.data_sources_loaded
        assert len([line for line in _loud(logs) if "no longer wait for it" in line]) == 1

        clock.advance(TEN_MINUTES)
        asked = client.sources.asked[LOG]
        await _until(lambda: client.sources.asked[LOG] > asked + 1)
        client.sources.failing.clear()
        await _until(lambda: client.updater.data_sources_loaded)

    assert client.store.document == {"log": {"from": "update", "only": "configuration"}}
    assert _given_up(logs) == []
    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_document_is_fetched_again_for_as_long_as_it_takes(client: _Client) -> None:
    clock = LoopClock()
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))

    clock.advance(100 * TEN_MINUTES)
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked + 1)
    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"alice": {}}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_the_store_refused_removes_no_newer_item(client: _Client) -> None:
    """The older document, whose source is down, has the item that the first one removes."""
    client.store.document = {"log": {"lines": []}}
    client.sources.documents[LOG] = {"lines": ["old"]}
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))
    await client.update(_removal("/log/lines", "/0"))
    await client.update(_removal("/log/lines", "/0"))
    await client.update(_patch("/log", ("/lines/-", "new")))

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["new"]}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_the_store_refuses_holds_back_others_for_ten_minutes_at_most(
    client: _Client,
) -> None:
    """It waits for a document whose source is down, which may hold what it patches."""
    clock = LoopClock()
    client.store.document = {"other": {"lines": []}}
    client.sources.documents[LOG] = {"lines": ["first"]}
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))
    with capture_logs() as logs:
        for value in ("second", "third"):
            await client.update(_patch("/", ("/log/lines/-", value), ("/other/lines/-", value)))
        waits = await client.update(_patch("/other", ("/lines/-", "fourth")))
        assert _saved(waits) == [False]

        clock.advance(TEN_MINUTES)
        await _until(lambda: client.store.document == {"other": {"lines": ["fourth"]}})
    passed = [line for line in _loud(logs) if "no longer wait for it" in line]
    assert len(passed) == 2
    assert _given_up(logs) == []

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert sorted(client.store.document["log"]["lines"]) == ["first", "second", "third"]
    assert sorted(client.store.document["other"]["lines"]) == ["fourth", "second", "third"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_the_store_refuses_goes_on_when_any_older_entry_is_saved(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another one, whose source stays down, may hold what it patches too."""
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.failing = {USERS: OSError("down"), LOG: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    client.sources.held[USERS].clear()
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked)
    _retry_after(monkeypatch, 3600)
    await client.update(_entry(LOG, "/users"))
    await client.update(_patch("/users", ("/alice/role", "admin")))

    del client.sources.failing[USERS]
    client.sources.held[USERS].set()

    await _until(lambda: client.store.document == {"users": {"alice": {"role": "admin"}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_refused_patch_is_applied_at_once_after_the_data_it_lacked(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its own next attempt is an hour away."""
    client.sources.documents[LOG] = {"lines": []}
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))
    client.sources.held[LOG].clear()
    asked = client.sources.asked[LOG]
    await _until(lambda: client.sources.asked[LOG] > asked)
    _retry_after(monkeypatch, 3600)
    refused = await client.update(_patch("/log", ("/lines/-", "second")))
    assert _saved(refused) == [False]

    client.sources.failing.clear()
    client.sources.held[LOG].set()

    await _until(lambda: client.store.document == {"log": {"lines": ["second"]}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_that_is_being_saved_is_not_given_up(client: _Client) -> None:
    """The ten minutes are for its source, which answered just before they were over."""
    clock = LoopClock()
    client.store.document = {"log": {"lines": []}}
    client.sources.documents[LOG] = [{"op": "add", "path": "/lines/-", "value": "x"}]
    client.sources.failing[LOG] = OSError("down")
    client.store.held_path = "/log"
    with capture_logs() as logs:
        await client.update(_entry(LOG, "/log", "PATCH"))
        client.sources.failing.clear()
        async with asyncio.timeout(STUCK):
            await client.store.holding.wait()

        clock.advance(TEN_MINUTES)
        await loop_turns()
        client.store.release.set()
        await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["x"]}}
    assert _given_up(logs) == []
    assert "no longer wait" not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_document_the_store_refuses_is_fetched_again(client: _Client) -> None:
    """Its source may have another one by then, whatever the older entry's source has."""
    client.sources.failing[LOG] = OSError("down for good")
    await client.update(_entry(LOG, "/users"))
    client.sources.documents[USERS] = {"alice": "no such data"}
    client.store.error = UnexpectedStatusError("status code 400", 400)
    await client.update(_entry(USERS, "/users"))

    client.store.error = None
    client.sources.documents[USERS] = {"alice": {}}

    await _until(lambda: client.store.document == {"users": {"alice": {}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_the_store_refuses_is_tried_once_for_each_older_entry(
    client: _Client,
) -> None:
    """Nothing else can bring what it lacks."""
    client.sources.documents = {USERS: {}, ALICE: {}}
    client.sources.failing = {USERS: OSError("down"), ALICE: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(ALICE, "/users/alice"))
    await client.update(_patch("/users", ("/alice/role", "admin")))
    asked = client.sources.asked[ALICE]
    await _until(lambda: client.sources.asked[ALICE] > asked + 5)
    assert client.store.refused == 1

    del client.sources.failing[USERS]
    await _until(lambda: client.store.refused == 2)
    asked = client.sources.asked[ALICE]
    await _until(lambda: client.sources.asked[ALICE] > asked + 5)
    assert client.store.refused == 2

    del client.sources.failing[ALICE]
    await _until(lambda: client.store.document == {"users": {"alice": {"role": "admin"}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_refused_after_its_ten_minutes_holds_back_no_other(client: _Client) -> None:
    """The store was down for longer than that, and refuses it once it is back."""
    clock = LoopClock()
    client.store.document = {"other": {"lines": []}}
    client.sources.failing[LOG] = OSError("down for good")
    await client.update(_entry(LOG, "/log"))
    client.store.error = _unreachable()
    await client.update(_patch("/", ("/log/lines/-", "both"), ("/other/lines/-", "both")))
    await client.update(_patch("/other", ("/lines/-", "second")))
    clock.advance(TEN_MINUTES)
    await loop_turns()
    assert client.store.history == []

    client.store.error = None

    await _until(lambda: client.store.document == {"other": {"lines": ["second"]}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_the_store_may_have_is_not_applied_twice(client: _Client) -> None:
    """The store took it, and the connection broke before it said so."""
    client.store.document = {"log": {"lines": []}}
    client.store.lost_answer = aiohttp.ServerDisconnectedError()
    with capture_logs() as logs:
        await client.update(_patch("/log", ("/lines/-", "once")))
        await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["once"]}}
    assert len(_given_up(logs)) == 1
    assert "may have it" in _given_up(logs)[0]
    assert "(path /log)" in _given_up(logs)[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_of_object_keys_is_repeated_after_a_lost_answer(client: _Client) -> None:
    """To set a key twice changes nothing, so it is safe, and the client learns the answer."""
    client.store.document = {"users": {}}
    client.store.lost_answer = aiohttp.ServerDisconnectedError()
    await client.update(_patch("/users", ("/alice", {"role": "admin"})))

    await _until(lambda: len(client.reports) == 2)

    assert client.store.document == {"users": {"alice": {"role": "admin"}}}
    assert _saved(client.reports[1]) == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_newer_data_is_not_fetched_again_for_an_older_document(client: _Client) -> None:
    """Its source may be gone by then: the client kept what it saved."""
    client.sources.documents[USERS] = {"alice": {"role": "old"}, "bob": {}}
    client.sources.documents[ALICE] = {"role": "admin"}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(ALICE, "/users/alice"))

    client.sources.failing = {ALICE: response_error({}, status=410)}
    await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"alice": {"role": "admin"}, "bob": {}}}
    client.configuration_server.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_refused_patch_that_is_gone_does_not_hold_back_the_data(client: _Client) -> None:
    """Nor is it fetched again: the client has it."""
    client.sources.documents[LOG] = {"lines": ["first"]}
    client.sources.documents[ALICE] = [{"op": "add", "path": "/lines/-", "value": "second"}]
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))
    refused = await client.update(_entry(ALICE, "/log", "PATCH"))
    assert _saved(refused) == [False]

    client.sources.failing = {ALICE: response_error({}, status=404)}
    await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["first", "second"]}}
    assert client.sources.asked[ALICE] == 1
    client.configuration_server.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_two_spellings_of_one_path_take_turns(client: _Client) -> None:
    """The store decodes both to the same key, so the one that came last must be written last."""
    client.store.held_path = "/a%20b"
    older = await client.send(_put("/a%20b", {"from": "older"}))
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()
    newer = await client.send(_put("/a b", {"from": "newer"}))
    await loop_turns()
    assert client.store.history == []

    client.store.release.set()
    await client.first_report(older)
    await client.first_report(newer)

    assert client.store.history[-1] == {"a b": {"from": "newer"}}
    assert len(client.store.history) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("earlier", "later", "expected", "waits"),
    [
        pytest.param(
            _put("/b", {"from": "earlier"}),
            _put("/b", {"from": "later"}),
            {"from": "later"},
            False,
            id="document-after-document",
        ),
        pytest.param(
            _patch("/b", ("/from", "earlier")),
            _patch("/b", ("/from", "later")),
            {"from": "later", "lines": []},
            True,
            id="patch-after-patch",
        ),
        pytest.param(
            _put("/b", {"from": "earlier", "lines": []}),
            _patch("/b", ("/from", "later")),
            {"from": "later", "lines": []},
            False,
            id="patch-after-document",
        ),
        pytest.param(
            _patch("/b", ("/from", "earlier")),
            _put("/b", {"from": "later"}),
            {"from": "later"},
            False,
            id="document-after-patch",
        ),
        pytest.param(
            _patch("/b", ("/lines/-", "earlier")),
            _patch("/b", ("/lines/-", "later")),
            {"from": "start", "lines": ["earlier", "later"]},
            True,
            id="items-added-to-one-list",
        ),
        pytest.param(
            _patch("/b", ("/from", "earlier")),
            _patch("/b", ("/to", "later")),
            {"from": "earlier", "lines": [], "to": "later"},
            False,
            id="patches-of-other-keys",
        ),
    ],
)
async def test_an_entry_of_an_earlier_update_does_not_undo_a_later_update(
    client: _Client,
    earlier: DataSourceEntry,
    later: DataSourceEntry,
    expected: dict[str, Any],
    *,
    waits: bool,
) -> None:
    """The earlier update's first entry is slow to fetch, and its second writes /b.

    The later update writes /b while the first entry is fetched: at once, but for a patch that
    must follow the earlier patch, which waits for it. The store ends with the later value.
    """
    client.store.document = {"b": {"from": "start", "lines": []}}
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.held[USERS].clear()
    earlier_id = await client.send(_entry(USERS, "/users"), earlier)
    await _until(lambda: client.sources.asked[USERS] == 1)
    later_id = await client.send(later)
    await loop_turns()
    assert len(client.store.history) == (0 if waits else 1)

    client.sources.held[USERS].set()

    assert _saved(await client.first_report(earlier_id)) == [True, True]
    assert _saved(await client.first_report(later_id)) == [True]
    assert client.store.document == {"users": {"alice": {}}, "b": expected}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_an_entry_that_fails_in_its_turn_keeps_the_later_data_saved_before(
    client: _Client,
) -> None:
    """Its source is down when its turn comes, after a later update wrote a part of its data."""
    client.sources.documents = {USERS: {}, OTHER_USERS: {"alice": {"role": "old"}, "bob": {}}}
    client.sources.held[USERS].clear()
    client.sources.failing[OTHER_USERS] = OSError("down")
    earlier = await client.send(_entry(USERS, "/users"), _entry(OTHER_USERS, "/people"))
    await _until(lambda: client.sources.asked[USERS] == 1)
    assert _saved(await client.update(_put("/people/alice", {"role": "new"}))) == [True]

    client.sources.held[USERS].set()
    assert _saved(await client.first_report(earlier)) == [True, False]
    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {
        "users": {},
        "people": {"alice": {"role": "new"}, "bob": {}},
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_later_update_that_failed_first_is_the_one_that_is_saved_in_the_end(
    client: _Client,
) -> None:
    """Two updates name one source, which is down, and an update between them writes alice.

    The later one fails while the earlier one still waits for its turn, and then that fails too.
    What the source has once it is back is newer than the update between them.
    """
    client.sources.documents = {LOG: {}, USERS: {"alice": {"role": "viewer"}}}
    client.sources.held[LOG].clear()
    client.sources.failing[USERS] = OSError("down")
    earlier = await client.send(_entry(LOG, "/log"), _entry(USERS, "/users"))
    await _until(lambda: client.sources.asked[LOG] == 1)
    assert _saved(await client.update(_put("/users/alice", {"role": "admin"}))) == [True]
    later = await client.update(_entry(USERS, "/users"))
    assert _saved(later) == [False]

    with capture_logs() as logs:
        client.sources.held[LOG].set()
        assert _saved(await client.first_report(earlier)) == [True, False]
    # only the later one is fetched again, which the log said when that failed
    assert "fetching it again" not in logs.combined
    client.sources.failing.clear()
    await _until(lambda: len(client.reports) == 4)

    assert client.store.document == {"log": {}, "users": {"alice": {"role": "viewer"}}}
    assert client.has_no_retry_left()
    assert client.reports[3].update_id == later.update_id
    assert _saved(client.reports[3]) == [True]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_an_entry_that_the_store_fails_in_its_turn_adds_the_later_item_once(
    client: _Client,
) -> None:
    """Its data came in the update, and a later update added an item to its list first.

    The store does not answer when the entry's turn comes. The retry puts the later item into
    the update's data again, which still is as it came.
    """
    client.store.document = {"b": {"lines": []}}
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.held[USERS].clear()
    earlier = await client.send(_entry(USERS, "/users"), _put("/b", {"lines": []}))
    await _until(lambda: client.sources.asked[USERS] == 1)
    assert _saved(await client.update(_patch("/b", ("/lines/-", "x")))) == [True]
    client.store.held_path = "/b"

    client.sources.held[USERS].set()
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()
    client.store.error = aiohttp.ClientConnectionError()
    client.store.release.set()
    first = await client.first_report(earlier)
    client.store.error = None
    await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"alice": {}}, "b": {"lines": ["x"]}}
    assert _saved(first) == [True, False]
    assert first.reports[1].entry.data == {"lines": []}


class _Mix:
    """Random entries that write /a, /b or a part of them, each with a number of its own."""

    def __init__(self, seed: int, sources: _Sources) -> None:
        self._random = random.Random(seed)  # noqa: S311  # a mix to repeat, not cryptography
        self._sources = sources
        self._numbers = 0
        self._fetched: list[DataSourceEntry] = []

    def updates(self) -> list[list[DataSourceEntry]]:
        """Updates to send at once."""
        return [
            [self._entry() for _ in range(self._random.randint(1, 3))]
            for _ in range(self._random.randint(1, 4))
        ]

    def _entry(self) -> DataSourceEntry:
        if self._fetched and self._random.random() < 0.15:
            again = self._random.choice(self._fetched)
            return _entry(again.url, again.dst_path, again.save_method)
        self._numbers += 1
        number = self._numbers
        added = {"op": "add", "path": "/lines/-", "value": number}
        document = {"lines": [number], "from": number}
        numbered = {"from": number}
        fetched: list[tuple[str, str, JsonableValue]] = [
            ("/", "PUT", {"a": document, "b": deepcopy(document)}),
            ("/a", "PUT", document),
            ("/a/x", "PUT", numbered | {"deep": numbered}),
            ("/a", "PATCH", [added]),
            ("/a/x", "PATCH", [{"op": "replace", "path": "/from", "value": number}]),
            ("/", "PATCH", [{"op": "remove", "path": "/a/x"}]),
        ]
        inline = [
            _patch("/a", ("/lines/-", number)),
            _patch("/", ("/a/lines/-", number), ("/b/lines/-", number)),
            _patch("/a/x", ("/patched", number)),
            _patch("/a", ("/x/from", number)),
            _patch("/a/x", ("/deep", numbered)),
            _removal("/a", "/x/deep"),
            _removal("/a", "/x"),
            _removal("/a/lines", "/0"),
            _put("/a/x", numbered),
            _put("/b", document),
        ]
        kind = self._random.randrange(len(fetched) + len(inline))
        if kind >= len(fetched):
            return inline[kind - len(fetched)]
        path, save_method, data = fetched[kind]
        url = f"https://data.example/{number}"
        self._sources.documents[url] = data
        if self._random.random() < 0.15:
            self._sources.failing[url] = OSError("down for good")
        self._fetched.append(_entry(url, path, save_method))
        return self._fetched[-1]


def _as_if_saved_in_order(
    stored: dict[str, Any], entries: Iterable[DataSourceEntry], sources: _Sources
) -> dict[str, Any]:
    """The document once each entry was applied in the order given, but those never fetched."""
    store = _Store()
    store.document = stored
    for entry in entries:
        if entry.url in sources.failing:
            continue
        data = entry.data if entry.data is not None else sources.documents[entry.url]
        if entry.save_method == "PUT":
            store.put(entry.dst_path, data)
            continue
        try:
            store.patch(entry.dst_path, data)
        except UnexpectedStatusError:
            # nothing there to patch: the store refuses the same patch when its turn comes
            continue
    return store.document


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("seed", range(20))
async def test_the_store_ends_as_if_each_update_had_been_applied_when_it_came(
    client: _Client, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever fails, and however the retries and the newer updates interleave.

    At each save, it is as if those that were saved by then had been applied in the order they
    came. The updates run side by side, so an entry of a later update may have its turn before
    the last entries of an earlier one. Some name a source that is down for good, and some the
    same source as one before.
    """
    stored = {"a": {"lines": []}, "b": {"lines": []}}
    client.store.document = deepcopy(stored)
    mix = _Mix(seed, client.sources)
    flaky = random.Random(seed + 1000)  # noqa: S311  # what fails, not cryptography
    client.sources.flaky = client.store.flaky = flaky
    problems: list[str] = []
    saved: dict[int, DataSourceEntry] = {}
    note_saved = client.updater._pending.saved

    def check_saved(item: PendingEntry) -> list[PendingEntry]:
        saved[item.write.order] = item.entry
        in_order = (saved[order] for order in sorted(saved))
        expected = _as_if_saved_in_order(stored, in_order, client.sources)
        if client.store.document != expected:
            problems.append(
                f"after {item.entry} the store has {client.store.document}, not {expected}"
            )
        return note_saved(item)

    monkeypatch.setattr(client.updater._pending, "saved", check_saved)
    came: list[DataSourceEntry] = []
    sent: dict[str, int] = {}
    for _ in range(20):
        updates: dict[str, int] = {}
        for entries in mix.updates():
            came.extend(entries)
            updates[await client.send(*entries)] = len(entries)
        for update_id in updates:
            await client.first_report(update_id)
        sent |= updates
    client.sources.flaky = client.store.flaky = None
    # nothing is left to wait for once the sources that are down for good say so
    for url in client.sources.failing:
        client.sources.failing[url] = response_error({}, status=404)
    await _until(client.has_no_retry_left)
    await loop_turns()

    expected = _as_if_saved_in_order(stored, came, client.sources)
    if client.store.document != expected:
        problems.append(f"the store has {client.store.document}, not {expected}")
    for update_id, entries in sent.items():
        first, *later = [
            _saved(report) for report in client.reports if report.update_id == update_id
        ]
        if (
            len(first) != entries
            or len(later) > first.count(False)
            or any(r != [True] for r in later)
        ):
            problems.append(f"the reports of {update_id} are {[first, *later]}")
    assert not problems, f"seed {seed}: {problems}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_a_source_that_refuses_the_fetch_is_not_asked_again(
    client: _Client, status: int
) -> None:
    client.sources.failing[USERS] = response_error({}, status=status)
    with capture_logs() as logs:
        await client.update(_entry(USERS, "/users"))

    assert client.has_no_retry_left()
    assert "fetching it again" not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_an_update_the_policy_store_refuses_is_not_tried_again(client: _Client) -> None:
    client.store.error = UnexpectedStatusError("Policy store: unexpected status code: 400", 400)
    await client.update(_put("/users", {}))

    assert client.has_no_retry_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_retries_end_when_the_source_refuses_the_fetch(client: _Client) -> None:
    client.sources.failing[USERS] = OSError("down")
    with capture_logs() as logs:
        await client.update(_entry(USERS, "/users"))
        client.sources.failing[USERS] = response_error({}, status=404)
        await _until(client.has_no_retry_left)

    assert client.store.transactions == [False]
    assert len(_given_up(logs)) == 1


@pytest.mark.asyncio
async def test_sources_that_stay_down_do_not_keep_one_that_recovered_waiting(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every entry is always due, and more of them fail than are fetched at once."""
    _retry_after(monkeypatch, 0)
    for number in range(20):
        url = f"https://data.example/{number}"
        client.sources.failing[url] = OSError("down")
        await client.update(_entry(url, f"/{number}"))
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))

    del client.sources.failing[USERS]

    await _until(lambda: client.store.document == {"users": {"alice": {}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_source_that_does_not_answer_holds_back_no_other(client: _Client) -> None:
    """Its entries are all due before the one whose source recovers."""
    for number in range(200):
        url = f"https://user-{number}:secret@hangs.example:8443/{number}"
        client.sources.failing[url] = OSError("down")
        await client.update(_entry(url, f"/{number}"))
        client.sources.held[url].clear()
    client.sources.documents[USERS] = {"alice": {}}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))

    client.sources.failing.clear()

    await _until(lambda: client.store.document == {"users": {"alice": {}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_sources_that_do_not_answer_hold_back_no_inline_update(client: _Client) -> None:
    """It has nothing to fetch, so it does not queue with those that have."""
    for number in range(20):
        url = f"https://{number}.example/"
        client.sources.failing[url] = OSError("down")
        await client.update(_entry(url, f"/{number}"))
        client.sources.held[url].clear()
    client.store.error = _unreachable()
    await client.update(_put("/users", {"alice": {}}))

    client.store.error = None

    await _until(lambda: client.store.document == {"users": {"alice": {}}})


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_too_many_waiting_entries_cost_the_oldest_source(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The update that came before it with its data stays, and nothing is loaded again."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 2)
    client.store.error = _unreachable()
    with_password = USERS.replace("//", "//user:secret@")
    client.sources.documents[with_password] = {}
    with capture_logs() as logs:
        await client.update(_put("/first", {}))
        await client.update(_entry(with_password, "/users"))
        await client.update(_put("/second", {}))

    assert len(_given_up(logs)) == 1
    assert "data.example/users" in _given_up(logs)[0]
    assert "(path /users)" in _given_up(logs)[0]
    assert "secret" not in logs.combined
    assert len(client.updater._pending) == 2
    client.configuration_server.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_store_that_stays_down_costs_the_oldest_inline_updates_in_the_end(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are many more by then than the sources that the client gives up first."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 2)
    client.store.error = _unreachable()
    with capture_logs() as logs:
        for number in range(6):
            await client.update(_put(f"/{number}", {}))

    assert len(client.updater._pending) == 4
    assert len(_given_up(logs)) == 2
    assert "(path /0)" in _given_up(logs)[0]
    assert "(path /1)" in _given_up(logs)[1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_entries_of_the_configuration_do_not_count_as_too_many(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There are as many as the configuration has, and they are all loaded in the end."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 1)
    names = ("a", "b", "c")
    for name in names:
        client.sources.documents[f"https://data.example/{name}"] = {"name": name}
        client.sources.failing[f"https://data.example/{name}"] = OSError("down")
    client.serve(*(_config_entry(f"https://data.example/{name}", f"/{name}") for name in names))
    await client.updater.get_base_policy_data()
    await _until(lambda: len(client.updater._pending) == 3)

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {name: {"name": name} for name in names}
    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_updates_that_were_saved_do_not_count_as_waiting(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 1)
    client.sources.documents[USERS] = {"0": {"role": "old"}, "bob": {}}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    for number in range(5):
        await client.update(_put(f"/users/{number}", {"role": "new"}))

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    newer = {str(number): {"role": "new"} for number in range(5)}
    assert client.store.document == {"users": {**newer, "bob": {}}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_the_data_kept_for_a_source_that_stays_down_is_bounded(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source is given up, not the newer data, which is in the store."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.failing = {USERS: OSError("down"), LOG: OSError("down")}
    await client.update(_entry(LOG, "/log"))
    await client.update(_entry(USERS, "/users"))
    with capture_logs() as logs:
        await client.update(_put("/users/alice", {"about": "a" * 10_000}))

    assert len(_given_up(logs)) == 1
    assert USERS in _given_up(logs)[0]
    assert client.store.document == {"users": {"alice": {"about": "a" * 10_000}}}
    assert len(client.updater._pending) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_every_source_that_data_is_kept_for_is_given_up_at_once(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The data stays until the last of them is gone."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.failing = {USERS: OSError("down"), OTHER_USERS: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(OTHER_USERS, "/users"))
    with capture_logs() as logs:
        await client.update(_put("/users/alice", {"about": "a" * 10_000}))

    assert len(_given_up(logs)) == 2
    assert len(client.updater._pending) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_newer_data_kept_for_an_entry_that_waits_for_its_turn_costs_no_source(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Giving up a source that is down would not free it, and the entry's turn comes soon."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    about = {"about": "a" * 10_000}
    client.sources.documents = {USERS: {}, OTHER_USERS: {}}
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))
    await client.update(_put("/log/lines", []))
    client.sources.held[USERS].clear()
    earlier = await client.send(_entry(USERS, "/users"), _entry(OTHER_USERS, "/people"))
    await _until(lambda: client.sources.asked[USERS] == 1)
    with capture_logs() as logs:
        assert _saved(await client.update(_put("/people/alice", about))) == [True]
        client.sources.held[USERS].set()
        assert _saved(await client.first_report(earlier)) == [True, True]

    assert _given_up(logs) == []
    assert len(client.updater._pending) == 1
    assert client.store.document == {"log": {"lines": []}, "users": {}, "people": {"alice": about}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_newer_data_counts_once_no_entry_that_waits_for_its_turn_needs_it(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The waiting entry is refused in its turn: the data is then kept for the late one alone."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.documents[USERS] = {}
    client.sources.failing = {OTHER_USERS: OSError("down"), ALICE: response_error({}, status=404)}
    await client.update(_entry(OTHER_USERS, "/people"))
    client.sources.held[USERS].clear()
    earlier = await client.send(_entry(USERS, "/users"), _entry(ALICE, "/people/alice"))
    await _until(lambda: client.sources.asked[USERS] == 1)
    with capture_logs() as logs:
        await client.update(_put("/people/alice/profile", {"about": "a" * 10_000}))
        assert _given_up(logs) == []
        client.sources.held[USERS].set()
        assert _saved(await client.first_report(earlier)) == [True, False]

    assert len(_given_up(logs)) == 2
    assert OTHER_USERS in _given_up(logs)[1]
    assert len(client.updater._pending) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_the_data_of_the_configuration_does_not_count_as_too_much(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is as much as the configuration has, and no update goes for it."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.store.error = _unreachable()
    client.serve(_config_entry("", "/users", data={"about": "a" * 30_000}))
    await client.updater.get_base_policy_data()
    await _until(lambda: len(client.updater._pending) == 1)
    with capture_logs() as logs:
        await client.update(_put("/log", {}))

    assert len(client.updater._pending) == 2
    assert _given_up(logs) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_configuration_entry_is_not_given_up_for_the_data_kept_for_it(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No update brings it. What its source has in the end takes the place of the newer data."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.documents[USERS] = {"bob": {}}
    client.sources.failing[USERS] = OSError("down")
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    await _until(lambda: len(client.updater._pending) == 1)
    with capture_logs() as logs:
        await client.update(_put("/users/alice", {"about": "a" * 10_000}))
        await client.update(_put("/users/carol", {}))
        client.sources.failing.clear()
        await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"bob": {}, "carol": {}}}
    assert len([line for line in _loud(logs) if "must be sent again" in line]) == 1
    assert _given_up(logs) == []
    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_document_that_was_fetched_before_newer_data_does_not_replace_it(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More newer data came than may be kept, so the document is fetched once more."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    about = {"about": "a" * 10_000}
    client.sources.documents[USERS] = {"alice": {"about": "old"}}
    client.sources.failing[USERS] = OSError("down")
    client.serve(_config_entry(USERS, "/users"))
    await client.updater.get_base_policy_data()
    await _until(lambda: len(client.updater._pending) == 1)
    client.store.held_path = "/users/alice"
    newer = asyncio.create_task(client.update(_put("/users/alice", about)))
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()
    client.sources.failing.clear()
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked)
    await loop_turns()

    client.sources.documents[USERS] = {"alice": about, "bob": {}}
    client.store.release.set()
    await newer
    await _until(client.has_no_retry_left)

    assert client.store.history == [
        {"users": {"alice": about}},
        {"users": {"alice": about, "bob": {}}},
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_patches_that_wait_for_a_source_cost_the_source(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They came with their data, and are applied once it is given up."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.store.document = {"log": {"lines": []}}
    client.sources.failing = {USERS: OSError("down"), LOG: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(LOG, "/log", "PATCH"))
    lines = [str(number) * 4_000 for number in range(3)]
    with capture_logs() as logs:
        for line in lines:
            await client.update(_patch("/log", ("/lines/-", line)))
        await _until(lambda: client.store.document == {"log": {"lines": lines}})

    assert len(_given_up(logs)) == 1
    assert LOG in _given_up(logs)[0]


async def _load(client: _Client, *entries: DataSourceEntryWithPollingInterval) -> None:
    """Loads a data sources configuration of these entries, whose sources all answer."""
    client.serve(*entries)
    await client.updater.get_base_policy_data()
    await _until(lambda: client.updater.data_sources_loaded)
    client.configuration_server.reset_mock()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_updates_given_up_for_room_are_loaded_again_once_their_source_recovers(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The configuration covers their data. While the source is down, nothing is loaded."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 2)
    client.sources.documents[USERS] = {}
    await _load(client, _config_entry(USERS, "/users"))
    urls = [f"{USERS}/{number}" for number in range(5)]
    client.sources.failing = {url: OSError("down") for url in (USERS, *urls)}
    for number, url in enumerate(urls):
        await client.update(_entry(url, f"/users/{number}"))
    assert len(client.updater._pending) == 2
    asked = client.sources.asked[urls[-1]]
    await _until(lambda: client.sources.asked[urls[-1]] > asked + 2)
    client.configuration_server.assert_not_awaited()

    users = {str(number): {"role": "new"} for number in range(5)}
    client.sources.documents = {USERS: users}
    client.sources.documents |= {url: {"role": "new"} for url in urls}
    client.sources.failing.clear()
    await _until(lambda: client.store.document == {"users": users})
    await _until(client.has_no_retry_left)

    client.configuration_server.assert_awaited_once()
    assert not client.updater._lost


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("refusal", [None, UnexpectedStatusError("status code 404", 404)])
async def test_a_source_whose_only_entry_was_given_up_is_asked_until_it_answers(
    client: _Client, monkeypatch: pytest.MonkeyPatch, refusal: Exception | None
) -> None:
    """Another source that recovers says nothing of it. Any answer does, also a refusal."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.documents = {OTHER_USERS: {}, USERS: {}, LOG: {}}
    await _load(client, _config_entry(OTHER_USERS, "/users"))
    other_log = LOG.replace("https", "http")
    client.sources.documents[other_log] = {"lines": []}
    client.sources.failing = {USERS: OSError("down"), other_log: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(other_log, "/log"))
    with capture_logs() as logs:
        await client.update(_put("/users/alice", {"about": "a" * 10_000}))
    assert len(_given_up(logs)) == 1
    assert "loaded again once its source answers" in _given_up(logs)[0]
    del client.sources.failing[other_log]
    await _until(client.has_no_retry_left)
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked + 2)
    client.configuration_server.assert_not_awaited()

    client.sources.documents[OTHER_USERS] = {"bob": {}}
    client.sources.failing = {} if refusal is None else {USERS: refusal}
    await _until(lambda: client.store.document == {"users": {"bob": {}}, "log": {"lines": []}})
    await _until(client.has_no_retry_left)

    client.configuration_server.assert_awaited_once()
    # a finished task leaves the pool one turn of the event loop later
    await _until(lambda: not client.updater._tasks._tasks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_patch_given_up_after_ten_minutes_is_made_up_for_once_its_source_recovers(
    client: _Client,
) -> None:
    """That other fetches from its host succeed, as they did all the time, is no recovery.

    It is none either when such a fetch is made again because the store did not take its data.
    """
    clock = LoopClock()
    client.sources.documents = {ALICE: {"lines": ["first"]}, USERS: {}}
    await _load(client, _config_entry(ALICE, "/log"))
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log", "PATCH"))
    clock.advance(TEN_MINUTES)
    await _until(client.has_no_retry_left)
    client.store.error = _unreachable()
    await client.update(_entry(USERS, "/users"))
    await _until(lambda: client.sources.asked[USERS] > 2)
    client.store.error = None
    await _until(client.has_no_retry_left)
    asked = client.sources.asked[LOG]
    await _until(lambda: client.sources.asked[LOG] > asked + 2)
    client.configuration_server.assert_not_awaited()

    client.sources.documents[ALICE] = {"lines": ["first", "second"]}
    client.sources.documents[LOG] = [{"op": "add", "path": "/lines/-", "value": "second"}]
    client.sources.failing.clear()
    recovered = {"users": {}, "log": {"lines": ["first", "second"]}}
    await _until(lambda: client.store.document == recovered)
    await _until(client.has_no_retry_left)

    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize(("is_inline", "given_up"), [(True, 2), (False, 4)])
async def test_updates_given_up_are_loaded_again_once_the_store_recovers(
    client: _Client, monkeypatch: pytest.MonkeyPatch, *, is_inline: bool, given_up: int
) -> None:
    """The sources of those that name a url answer all the time."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 2)
    client.sources.documents = {f"{USERS}/{number}": {"role": "new"} for number in range(6)}
    client.sources.documents[USERS] = {}
    await _load(client, _config_entry(USERS, "/users"))
    client.store.error = _unreachable()
    with capture_logs() as logs:
        for number in range(6):
            path = f"/users/{number}"
            inline, named = _put(path, {"role": "new"}), _entry(f"{USERS}/{number}", path)
            await client.update(inline if is_inline else named)
    assert len(_given_up(logs)) == given_up
    assert "loaded again once the policy store takes data" in _given_up(logs)[0]
    retries = [late.retries for late in client.updater._pending._late]
    await _until(
        lambda: all(
            late.retries > before + 2
            for late, before in zip(client.updater._pending._late, retries, strict=True)
        )
    )
    client.configuration_server.assert_not_awaited()

    users = {str(number): {"role": "new"} for number in range(6)}
    client.sources.documents[USERS] = users
    client.store.error = None
    await _until(lambda: client.store.document == {"users": users})
    await _until(client.has_no_retry_left)

    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_source_is_back_once_any_fetch_that_failed_there_succeeds(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry that was given up may name a url that stays broken."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 1)
    client.sources.documents = {ALICE: {"lines": ["first"]}, USERS: {}}
    await _load(client, _config_entry(ALICE, "/log"))
    client.sources.failing = {LOG: OSError("down"), USERS: OSError("down")}
    await client.update(_entry(LOG, "/log"))
    await client.update(_entry(USERS, "/users"))
    assert len(client.updater._pending) == 1

    client.sources.documents[ALICE] = {"lines": ["first", "second"]}
    del client.sources.failing[USERS]
    recovered = {"users": {}, "log": {"lines": ["first", "second"]}}
    await _until(lambda: client.store.document == recovered)

    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_last_failure_of_an_update_says_what_it_is_given_up_for(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store failed first, and takes data again, but now the source is down."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.documents = {USERS: {}}
    client.store.error = _unreachable()
    await client.update(_entry(USERS, "/users"))
    client.sources.failing[USERS] = OSError("down")
    client.store.error = None
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked + 2)
    with capture_logs() as logs:
        await client.update(_put("/users/alice", {"about": "a" * 10_000}))

    assert len(_given_up(logs)) == 1
    assert "loaded again once its source answers" in _given_up(logs)[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_few_of_many_sources_whose_updates_were_given_up_are_asked(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recovery of one brings the data of all."""
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 0)
    monkeypatch.setattr(updater, "_MOST_LOST_SOURCES", 2)
    client.sources.documents[USERS] = {}
    await _load(client, _config_entry(USERS, "/users"))
    urls = [f"https://{number}.example/" for number in range(4)]
    for number, url in enumerate(urls):
        client.sources.failing[url] = OSError("down")
        await client.update(_entry(url, f"/users/{number}"))
    asked = client.sources.asked.copy()
    await _until(lambda: all(client.sources.asked[url] > asked[url] + 2 for url in urls[2:]))
    assert len(client.updater._tasks._tasks) == 2

    users = {str(number): {} for number in range(4)}
    client.sources.documents = {USERS: users, urls[3]: {}}
    del client.sources.failing[urls[3]]
    await _until(lambda: client.store.document == {"users": users})
    await _until(client.has_no_retry_left)

    client.configuration_server.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_load_made_since_then_stands_for_the_one_after_the_recovery(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its entries are fetched again until they are saved, so they bring what was given up."""
    monkeypatch.setattr(pending_entries, "MAX_KEPT_BYTES", 10_000)
    client.sources.documents[USERS] = {}
    await _load(client, _config_entry(USERS, "/users"))
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    await client.update(_put("/users/alice", {"about": "a" * 10_000}))
    assert len(client.updater._pending) == 0

    await client.updater.get_base_policy_data()
    await _until(lambda: len(client.updater._pending) == 1)
    client.sources.documents[USERS] = {"bob": {}}
    client.sources.failing.clear()
    await _until(lambda: client.store.document == {"users": {"bob": {}}})
    await _until(client.has_no_retry_left)

    client.configuration_server.assert_awaited_once()
    await _until(lambda: not client.updater._tasks._tasks)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_after_an_engine_restart_the_reload_is_made_until_the_server_answers(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine lost its data, and the connection to the server, which reloads it, is up."""
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    opal_client = OpalClient(
        policy_store=client.store,
        data_updater=client.updater,
        policy_updater=False,
        inline_opa_enabled=False,
    )
    client.sources.documents[USERS] = {"alice": {}}
    configuration = DataSourceConfig(entries=[_config_entry(USERS, "/users")])
    client.configuration_server.side_effect = [
        aiohttp.ClientConnectionError(),
        UnexpectedStatusError("status code 503", 503),
        configuration,
    ]

    await opal_client._rehydrate_data()
    await _until(lambda: client.store.document == {"users": {"alice": {}}})
    await _until(client.has_no_retry_left)

    assert client.configuration_server.await_count == 3


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_after_an_engine_restart_the_new_load_replaces_the_late_entries(
    client: _Client,
) -> None:
    """All of the configuration is waited for again, with the entry that was late before."""
    client.sources.documents = {USERS: {"alice": {}}, LOG: {"lines": ["old"]}}
    client.serve(_config_entry(USERS, "/users"), _config_entry(LOG, "/log"))
    await client.updater.get_base_policy_data()
    await _until(lambda: client.updater.data_sources_loaded)
    client.sources.failing[LOG] = OSError("down")
    await client.updater.get_base_policy_data()
    await _until(lambda: len(client.updater._pending) == 1)
    assert client.updater.data_sources_loaded

    client.store.document = {}
    client.store.history.clear()
    client.updater.forget_loaded_data()
    client.updater.schedule_reload("the policy engine restarted")
    await _until(lambda: client.store.document == {"users": {"alice": {}}})
    asked = client.sources.asked[LOG]
    await _until(lambda: client.sources.asked[LOG] > asked + 1)
    assert len(client.updater._pending) == 1
    assert not client.updater.data_sources_loaded

    client.sources.documents[LOG] = {"lines": ["new"]}
    client.sources.failing.clear()
    await _until(lambda: client.updater.data_sources_loaded)

    users = {"users": {"alice": {}}}
    assert client.store.history == [users, users | {"log": {"lines": ["new"]}}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_after_an_engine_restart_a_late_update_brings_the_newer_data_under_it_back(
    client: _Client,
) -> None:
    client.serve(_config_entry(LOG, "/log"))
    client.sources.documents[LOG] = {"lines": []}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    await client.update(_put("/users/bob", {"role": "new"}))
    assert client.store.document == {"users": {"bob": {"role": "new"}}}

    client.store.document = {}
    client.updater.forget_loaded_data()
    client.updater.schedule_reload("the policy engine restarted")
    await _until(lambda: client.updater.data_sources_loaded)
    client.sources.documents[USERS] = {"alice": {}, "bob": {"role": "old"}}
    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {
        "log": {"lines": []},
        "users": {"alice": {}, "bob": {"role": "new"}},
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_reload_the_server_refuses_is_not_made_again(client: _Client) -> None:
    client.configuration_server.side_effect = UnexpectedStatusError("status code 401", 401)
    with capture_logs() as logs:
        client.updater.schedule_reload("the policy engine restarted")
        await _until(client.has_no_retry_left)

    assert client.configuration_server.await_count == 1
    assert len([line for line in _loud(logs) if "No longer loading" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_reload_is_not_made_after_another_one(client: _Client) -> None:
    """It comes due while a reconnect asks for the data sources, which are loaded once."""
    clock = LoopClock()
    answer = asyncio.Event()

    async def configuration(**_arguments: object) -> DataSourceConfig:
        await answer.wait()
        return DataSourceConfig(entries=[])

    client.configuration_server.side_effect = configuration
    client.updater.schedule_reload("the policy engine restarted")
    loading = asyncio.create_task(client.updater.get_base_policy_data())
    await loop_turns()
    clock.advance(2 * 3600)
    await loop_turns()

    answer.set()
    await loading
    await _until(client.has_no_retry_left)

    assert client.updater._pending.config_load == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_reload_that_another_load_came_before_asks_for_nothing(client: _Client) -> None:
    clock = LoopClock()
    client.serve()
    client.updater.schedule_reload("the policy engine restarted")
    await loop_turns()
    await client.updater.get_base_policy_data()

    clock.advance(2 * 3600)
    await _until(client.has_no_retry_left)

    assert client.configuration_server.await_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_restart_after_the_other_load_is_followed_by_a_reload(client: _Client) -> None:
    """The load between two restarts of the engine does not stand for a reload after them."""
    clock = LoopClock()
    client.serve()
    client.updater.schedule_reload("the policy engine restarted")
    await loop_turns()
    await client.updater.get_base_policy_data()
    client.updater.schedule_reload("the policy engine restarted")

    clock.advance(2 * 3600)
    await _until(client.has_no_retry_left)

    assert client.configuration_server.await_count == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_a_reload_is_over_once_it_was_made(client: _Client) -> None:
    """So a restart right after it is followed by another."""
    clock = LoopClock()
    client.serve()
    for loads in (1, 2):
        client.updater.schedule_reload("the policy engine restarted")
        await loop_turns()
        clock.advance(2 * 3600)
        await _until(lambda loads=loads: client.configuration_server.await_count == loads)
        await loop_turns()
        assert client.has_no_retry_left()


@pytest.mark.asyncio
async def test_a_load_that_a_newer_one_replaced_stops_writing(client: _Client) -> None:
    """The newer configuration has the data of its time, and the older one would undo it."""
    client.sources.documents = {USERS: {"from": "older"}, LOG: {}}
    client.sources.held[USERS].clear()
    older, newer = {"from": "older"}, {"from": "newer"}
    client.serve(
        _config_entry(USERS, "/users"),
        _config_entry("", "/groups", data=older),
        _config_entry(LOG, "/log"),
    )
    await client.updater.get_base_policy_data()
    await _until(lambda: client.sources.asked[USERS] == 1)
    client.serve(_config_entry("", "/groups", data=newer))
    await client.updater.get_base_policy_data()
    await _until(lambda: client.store.document == {"groups": newer})

    client.sources.held[USERS].set()
    await _until(lambda: len(client.reports) == 2)

    assert client.store.history == [{"groups": newer}]
    assert client.sources.asked[LOG] == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_stop_ends_the_wait_for_a_retry(client: _Client) -> None:
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    assert not client.has_no_retry_left()

    async with asyncio.timeout(STUCK):
        await client.updater.stop()

    assert client.has_no_retry_left()
    assert client.sources.asked[USERS] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_stop_ends_a_retry_that_waits_for_its_source(client: _Client) -> None:
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    client.sources.held[USERS].clear()
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked)

    async with asyncio.timeout(STUCK):
        await client.updater.stop()

    assert client.has_no_retry_left()
    assert client.store.document == {}


async def _hold_an_update_that_is_being_saved(client: _Client) -> None:
    """Another entry of the update comes after it."""
    client.store.held_path = "/users"
    await client.send(_put("/users", {}), _put("/groups", {}))
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()


async def _hold_a_late_entry_that_is_being_saved(client: _Client) -> None:
    """It is written with one request for each key, and another entry waits for its source."""
    client.sources.documents[USERS] = {"users": {"alice": {}}, "groups": {}}
    client.sources.failing = {USERS: OSError("down"), LOG: OSError("down")}
    await client.update(_entry(USERS, "/"))
    await client.update(_entry(LOG, "/log"))
    client.store.held_path = "/users"
    del client.sources.failing[USERS]
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()


@pytest.mark.asyncio
async def test_stop_does_not_wait_for_a_store_that_does_not_answer(client: _Client) -> None:
    """The update that is being written gets some seconds, and then is cancelled."""
    clock = LoopClock()
    await _hold_an_update_that_is_being_saved(client)

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    assert not stopping.done()
    clock.advance(5)
    async with asyncio.timeout(STUCK):
        await stopping

    assert client.store.document == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_stop_lets_a_late_entry_that_is_being_saved_end(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store may go on serving, with no half of a document. Nothing is tried again."""
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    await _hold_a_late_entry_that_is_being_saved(client)

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    asked = client.sources.asked.copy()
    assert not stopping.done()
    assert len(client.updater._tasks._tasks) == 1
    client.store.release.set()
    async with asyncio.timeout(STUCK):
        await stopping

    assert client.store.document == {"users": {"alice": {}}, "groups": {}}
    assert _saved(client.reports[-1]) == [True]
    client.updater.forget_loaded_data()
    client.updater.schedule_reload("the policy engine restarted")
    await loop_turns()
    assert client.has_no_retry_left()
    assert client.sources.asked == asked


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize(
    "hold", [_hold_an_update_that_is_being_saved, _hold_a_late_entry_that_is_being_saved]
)
async def test_a_stop_that_is_cancelled_cancels_what_is_being_saved(
    client: _Client,
    monkeypatch: pytest.MonkeyPatch,
    hold: Callable[[_Client], Awaitable[None]],
) -> None:
    monkeypatch.setattr(opal_client_config, "SPLIT_ROOT_DATA", True)
    await hold(client)
    subscriber = asyncio.create_task(asyncio.sleep(3600))
    client.updater._subscriber_task = subscriber

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    assert subscriber.cancelled()  # the server's updates end before the wait for the write
    assert not stopping.done()
    stopping.cancel()
    async with asyncio.timeout(STUCK):
        await asyncio.wait({stopping})

    assert stopping.cancelled()
    assert not client.updater._tasks._tasks
    client.store.release.set()
    await loop_turns()
    assert client.store.document == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_an_entry_that_is_late_keeps_nothing_of_the_others_of_its_update(
    client: _Client,
) -> None:
    client.sources.failing[USERS] = OSError("down")
    others = [_put(f"/log/{number}", {"line": number}) for number in range(3)]
    references = [weakref.ref(entry) for entry in others]
    await client.update(_entry(USERS, "/users"), *others)
    assert client.store.document == {"log": {str(n): {"line": n} for n in range(3)}}
    assert len(client.updater._pending) == 1

    others.clear()
    client.reports.clear()
    await loop_turns()
    gc.collect()

    assert [reference() for reference in references] == [None, None, None]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_stop_ends_the_wait_for_a_source_that_was_given_up(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pending_entries, "MAX_LATE_ENTRIES", 0)
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    assert len(client.updater._pending) == 0
    assert client.updater._tasks._tasks

    async with asyncio.timeout(STUCK):
        await client.updater.stop()

    await loop_turns()
    assert not client.updater._tasks._tasks


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_the_clients_own_fetcher_makes_each_retry_in_one_quiet_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The first fetch makes its own attempts and logs its failure; a retry does neither."""
    attempts = 3
    monkeypatch.setattr(
        opal_client_config,
        "DATA_UPDATER_CONN_RETRY",
        ConnRetryOptions(attempts=attempts, wait_time=0),
    )
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
    requests: list[int] = []
    answers = [503] * (attempts + 3) + [200]

    async def users(_request: web.Request) -> web.Response:
        status = answers[min(len(requests), len(answers) - 1)]
        requests.append(status)
        return web.json_response({"alice": {}}, status=status)

    app = web.Application()
    app.router.add_get("/users", users)
    store = _Store()
    async with TestServer(app) as server:
        updater = DataUpdater(
            token="client-token",
            pubsub_url="ws://127.0.0.1:1/ws",
            data_sources_config_url="http://127.0.0.1:1/data/config",
            policy_store=store,
            data_topics=[TOPIC],
            should_send_reports=False,
        )
        await updater._data_fetcher.start()
        await updater._retry_fetcher.start()
        try:
            with (
                capture_logs() as logs,
                caplog.at_level(logging.INFO, logger="opal.fetcher"),
            ):
                url = str(server.make_url("/users"))
                await updater.trigger_data_update(DataUpdate(entries=[_entry(url, "/users")]))
                await _until(lambda: store.transactions == [False, True])
        finally:
            await updater.stop()

    assert store.document == {"users": {"alice": {}}}
    assert requests == answers
    worker_error = "Failed to process fetch event"
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("opal.fetcher") and record.levelno >= logging.WARNING
    ] == [worker_error]
    # a test that configured the logs before this one has the worker's line here too
    loud = [line for line in _loud(logs) if worker_error not in line]
    assert len(loud) == 3
    for once in ("Failed to fetch data for entry url", "fetching it again", "transaction failed"):
        assert len([line for line in loud if once in line]) == 1
