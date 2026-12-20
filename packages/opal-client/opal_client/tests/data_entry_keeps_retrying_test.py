"""A data entry that failed is fetched again until it is saved, without undoing newer updates.

An update names an entry's source once, so a client that gave up on a source that was down kept
the old data until something else sent the entry again. The client keeps the entry instead, and
fetches it again with a growing wait until it is saved or a newer update replaces it.

The store must end as if each update had been applied when it came: an entry fetched late never
overwrites a newer one. A newer PUT of the same path, or of a parent, replaces the entry. A newer
PUT under its path, or a patch of its data, is applied at once, and again after the entry. A patch
that cannot be applied twice waits for the entry.

A failed retry is one INFO line. It is no transaction of the policy store, so /healthy says the
same as after the first failure, and the update callbacks get one more report, once it is saved.
"""

import asyncio
import logging
import random
from collections import Counter
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from typing import Any, override
from unittest.mock import AsyncMock

import aiohttp
import jsonpatch
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client import update_retry
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data import pending_entries
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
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
from opal_common.tests.loop_clock import loop_turns
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs, response_error

TOPIC = "policy_data"
USERS = "https://data.example/users"
OTHER_USERS = "https://data.example/other-users"
ALICE = "https://data.example/alice"
LOG = "https://data.example/log"
STUCK = 10


class _Sources(DataFetcher):
    """Answers the fetch of each url with its document, unless the url is in ``failing``."""

    def __init__(self) -> None:
        super().__init__()
        self.documents: dict[str, JsonableValue] = {}
        self.failing: dict[str, Exception] = {}
        self.asked: Counter[str] = Counter()
        self.release = asyncio.Event()
        self.release.set()
        # makes some of the fetches fail, whatever their url
        self.flaky: random.Random | None = None

    @override
    async def handle_url(
        self,
        url: str | None,
        config: FetcherConfig | dict[str, Any] | None = None,
        data: JsonableValue | None = None,
    ) -> JsonableValue:
        if data is not None:
            return data
        assert url is not None
        self.asked[url] += 1
        await self.release.wait()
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


class _Store(MockPolicyStoreClient):
    """Keeps one document, written to as OPA's data API is, and whether transactions succeeded."""

    def __init__(self) -> None:
        super().__init__()
        self.document: dict[str, Any] = {}
        self.transactions: list[bool] = []
        self.error: Exception | None = None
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
            raise aiohttp.ClientConnectionError

    @override
    async def set_policy_data(
        self, policy_data: JsonableValue, path: str = "", transaction_id: str | None = None
    ) -> None:
        await self._reach(path)
        self.put(path, policy_data)

    @override
    async def patch_policy_data(
        self,
        policy_data: list[JSONPatchAction],
        path: str = "",
        transaction_id: str | None = None,
    ) -> None:
        await self._reach(path)
        self.patch(path, policy_data)

    def put(self, path: str, data: JsonableValue) -> None:
        segments = [segment for segment in path.split("/") if segment]
        if not segments:
            assert isinstance(data, dict)
            self.document = deepcopy(data)
            return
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
            msg = "Policy store: unexpected status code: 404"
            raise UnexpectedStatusError(msg, 404) from error

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.transactions.append(transaction.success)


class _Client:
    """A data updater with stand-ins for its sources, its store and the update callbacks."""

    def __init__(self) -> None:
        self.sources = _Sources()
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

    async def update(self, *entries: DataSourceEntry) -> DataUpdateReport:
        """Sends an update of the entries, and waits for its first report."""
        self._updates += 1
        update = DataUpdate(id=f"update-{self._updates}", entries=list(entries))
        await self.updater.trigger_data_update(update)
        async with asyncio.timeout(STUCK):
            while True:
                for report in self.reports:
                    if report.update_id == update.id:
                        return report
                self._reported.clear()
                await self._reported.wait()

    def serve(self, *entries: DataSourceEntryWithPollingInterval) -> None:
        self.configuration_server.return_value = DataSourceConfig(entries=list(entries))

    def has_no_retry_left(self) -> bool:
        retrying = self.updater._retries.task
        return retrying is None or retrying.done()


@pytest_asyncio.fixture
async def client() -> AsyncIterator[_Client]:
    stand_in = _Client()
    try:
        yield stand_in
    finally:
        stand_in.sources.release.set()
        stand_in.store.release.set()
        async with asyncio.timeout(STUCK):
            await stand_in.updater.stop()


def _retry_after(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(update_retry, "FIRST_RETRY_WAIT_SECONDS", seconds)
    monkeypatch.setattr(update_retry, "MAX_RETRY_WAIT_SECONDS", seconds)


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


def _saved(report: DataUpdateReport) -> list[bool | None]:
    return [entry.saved for entry in report.reports]


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK):
        while not condition():  # noqa: ASYNC110  # the updater sets no event for what is awaited
            await asyncio.sleep(0.002)


def _loud(logs: CapturedLogs) -> list[str]:
    """The lines at WARNING and above."""
    return [line for line in logs.text if "| WARNING" in line or "| ERROR" in line]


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
    client.store.error = aiohttp.ClientConnectionError()
    first = await client.update(_put("/users", {"alice": {}}))
    assert _saved(first) == [False]

    client.store.error = None
    await _until(lambda: len(client.reports) == 2)

    assert client.store.document == {"users": {"alice": {}}}
    assert _saved(client.reports[1]) == [True]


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
async def test_a_newer_update_that_fails_too_is_the_one_fetched_again(client: _Client) -> None:
    client.sources.documents = {USERS: {"from": "older"}, OTHER_USERS: {"from": "newer"}}
    client.sources.failing = {USERS: OSError("down"), OTHER_USERS: OSError("down")}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(OTHER_USERS, "/users"))
    asked = client.sources.asked[USERS]

    client.sources.failing.clear()
    await _until(client.has_no_retry_left)

    assert client.store.document == {"users": {"from": "newer"}}
    assert client.sources.asked[USERS] == asked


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

    assert client.store.document == {"users": {**newer, "bob": {"role": "viewer"}}}
    # the two newer updates were saved at once, and are not reported again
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

    assert client.store.document == {"log": {"lines": ["first", "second"]}}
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
async def test_newer_data_that_cannot_be_fetched_twice_is_not_undone(client: _Client) -> None:
    """The older document would overwrite it for good, so all data is loaded again instead."""
    client.sources.documents[USERS] = {"alice": {"role": "old"}, "bob": {}}
    client.sources.documents[ALICE] = {"role": "admin"}
    client.sources.failing[USERS] = OSError("down")
    client.serve(_config_entry(OTHER_USERS, "/other-users"))
    client.sources.documents[OTHER_USERS] = {"carol": {}}
    await client.update(_entry(USERS, "/users"))
    await client.update(_entry(ALICE, "/users/alice"))

    client.sources.failing[ALICE] = response_error({}, status=410)
    del client.sources.failing[USERS]
    with capture_logs() as logs:
        await _until(lambda: "other-users" in client.store.document)
        await _until(client.has_no_retry_left)

    assert client.store.document == {
        "users": {"alice": {"role": "admin"}},
        "other-users": {"carol": {}},
    }
    assert len([line for line in _loud(logs) if "loading all data sources again" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_refused_patch_that_is_gone_does_not_hold_back_the_data(client: _Client) -> None:
    """The store never had the patch, so there is nothing newer for the document to undo."""
    client.sources.documents[LOG] = {"lines": ["first"]}
    client.sources.documents[ALICE] = [{"op": "add", "path": "/lines/-", "value": "second"}]
    client.sources.failing[LOG] = OSError("down")
    await client.update(_entry(LOG, "/log"))
    refused = await client.update(_entry(ALICE, "/log", "PATCH"))
    assert _saved(refused) == [False]

    client.sources.failing = {ALICE: response_error({}, status=404)}
    await _until(client.has_no_retry_left)

    assert client.store.document == {"log": {"lines": ["first"]}}
    client.configuration_server.assert_not_awaited()


def _random_entry(rng: random.Random, number: int, sources: _Sources) -> DataSourceEntry:
    """An update of /a, /b or a part of them, which leaves ``number`` where it writes."""
    added = {"op": "add", "path": "/lines/-", "value": number}
    fetched: list[tuple[str, str, JsonableValue]] = [
        ("/", "PUT", {"a": {"lines": [number]}, "b": {"lines": [number]}}),
        ("/a", "PUT", {"lines": [number]}),
        ("/a/x", "PUT", {"put": number}),
        ("/a", "PATCH", [added]),
    ]
    inline = [
        _patch("/a", ("/lines/-", number)),
        _patch("/", ("/a/lines/-", number), ("/b/lines/-", number)),
        _patch("/a/x", ("/patched", number)),
        _put("/b", {"lines": [number]}),
    ]
    kind = rng.randrange(len(fetched) + len(inline))
    if kind >= len(fetched):
        return inline[kind - len(fetched)]
    path, save_method, document = fetched[kind]
    url = f"https://data.example/{number}"
    sources.documents[url] = document
    return _entry(url, path, save_method)


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
@pytest.mark.parametrize("seed", range(20))
async def test_the_store_ends_as_if_each_update_had_been_applied_when_it_came(
    client: _Client, seed: int
) -> None:
    """Whatever fails, and however the retries and the newer updates interleave."""
    rng = random.Random(seed)  # noqa: S311  # a mix of updates to repeat, not cryptography
    flaky = random.Random(seed + 1000)  # noqa: S311  # same, for what fails
    in_order = _Store()
    for store in (client.store, in_order):
        store.document = {"a": {"lines": []}, "b": {"lines": []}}
    client.sources.flaky = client.store.flaky = flaky

    for number in range(60):
        entry = _random_entry(rng, number, client.sources)
        await client.update(entry)
        data = entry.data if entry.data is not None else client.sources.documents[entry.url]
        if entry.save_method == "PUT":
            in_order.put(entry.dst_path, data)
        else:
            try:
                in_order.patch(entry.dst_path, data)
            except UnexpectedStatusError:
                # no /a/x to patch: the store refuses the same patch when its turn comes
                continue
    client.sources.flaky = client.store.flaky = None
    await _until(client.has_no_retry_left)

    assert client.store.document == in_order.document


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_a_source_that_refuses_the_fetch_is_not_asked_again(
    client: _Client, status: int
) -> None:
    client.sources.failing[USERS] = response_error({}, status=status)
    with capture_logs() as logs:
        await client.update(_entry(USERS, "/users"))

    assert len(client.updater._pending) == 0
    assert client.has_no_retry_left()
    assert "fetching it again" not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_an_update_the_policy_store_refuses_is_not_tried_again(client: _Client) -> None:
    client.store.error = UnexpectedStatusError("Policy store: unexpected status code: 400", 400)
    await client.update(_put("/users", {}))

    assert len(client.updater._pending) == 0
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
    assert len([line for line in _loud(logs) if "No longer fetching" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_too_many_waiting_entries_become_a_full_reload(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list of entries to fetch again is bounded, and what does not fit is not lost."""
    monkeypatch.setattr(pending_entries, "MAX_PENDING_ENTRIES", 2)
    urls = {f"https://data.example/{name}": name for name in ("a", "b", "c")}
    for url, name in urls.items():
        client.sources.documents[url] = {"name": name}
        client.sources.failing[url] = OSError("down")
    client.serve(*(_config_entry(url, f"/{name}") for url, name in urls.items()))

    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        await _until(lambda: client.configuration_server.await_count >= 3)
        assert len(client.updater._pending) <= 2
        client.sources.failing.clear()
        await _until(client.has_no_retry_left)
        await _until(lambda: len(client.store.document) == 3)

    assert client.store.document == {name: {"name": name} for name in urls.values()}
    assert len([line for line in _loud(logs) if "loading all data sources again" in line]) == 1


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
async def test_a_reload_the_server_refuses_is_not_made_again(client: _Client) -> None:
    client.configuration_server.side_effect = UnexpectedStatusError("status code 401", 401)
    with capture_logs() as logs:
        client.updater.schedule_reload("the policy engine restarted")
        await _until(client.has_no_retry_left)

    assert client.configuration_server.await_count == 1
    assert len([line for line in _loud(logs) if "No longer loading" in line]) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_comes_due")
async def test_stop_ends_the_wait_for_a_retry(client: _Client) -> None:
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    retrying = client.updater._retries.task
    assert retrying is not None
    assert not retrying.done()

    async with asyncio.timeout(STUCK):
        await client.updater.stop()

    assert retrying.done()
    assert len(client.updater._pending) == 0
    assert client.sources.asked[USERS] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_stop_ends_a_retry_that_waits_for_its_source(client: _Client) -> None:
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    retrying = client.updater._retries.task
    assert retrying is not None
    client.sources.release.clear()
    asked = client.sources.asked[USERS]
    await _until(lambda: client.sources.asked[USERS] > asked)

    async with asyncio.timeout(STUCK):
        await client.updater.stop()

    assert retrying.done()
    assert client.store.document == {}


async def _hold_a_retry_that_writes_the_newer_data_back(client: _Client) -> None:
    """The older document is in the store, and the newer part of it is being written again."""
    client.sources.documents[USERS] = {"alice": {"role": "old"}, "bob": {}}
    client.sources.failing[USERS] = OSError("down")
    await client.update(_entry(USERS, "/users"))
    await client.update(_put("/users/alice", {"role": "admin"}))
    client.store.held_path = "/users/alice"
    client.sources.failing.clear()
    async with asyncio.timeout(STUCK):
        await client.store.holding.wait()


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_stop_lets_a_retry_write_the_newer_data_back(client: _Client) -> None:
    await _hold_a_retry_that_writes_the_newer_data_back(client)

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    assert not stopping.done()
    client.store.release.set()
    async with asyncio.timeout(STUCK):
        await stopping

    assert client.store.document == {"users": {"alice": {"role": "admin"}, "bob": {}}}


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_retries")
async def test_a_stop_that_is_cancelled_cuts_the_write_of_a_retry(client: _Client) -> None:
    await _hold_a_retry_that_writes_the_newer_data_back(client)
    retries = client.updater._retries.task
    assert retries is not None
    subscriber = asyncio.create_task(asyncio.sleep(3600))
    client.updater._subscriber_task = subscriber
    report = asyncio.Event()
    client.updater._tasks.add_task(report.wait())

    stopping = asyncio.create_task(client.updater.stop())
    await loop_turns()
    assert subscriber.cancelled()  # the server's updates end before the wait for the write
    stopping.cancel()
    async with asyncio.timeout(STUCK):
        await asyncio.wait({stopping})

    assert stopping.cancelled()
    assert retries.done()
    assert client.updater._retries.task is None
    assert not client.updater._tasks._tasks
    client.store.release.set()
    await loop_turns()
    assert client.store.document == {"users": {"alice": {"role": "old"}, "bob": {}}}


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
