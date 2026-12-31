"""OPAL_READY_WAITS_FOR_ALL_DATA_SOURCES: when opal-client's /ready answers 200.

Off (the default), /ready answers 200 once a policy update and one data
update were saved, however many entries the data sources configuration has:
a client with one of many sources loaded is put in service (#801). On, it
answers 200 only once every entry of the configuration the client loaded,
a periodic entry's first run included, was fetched and saved; an entry
that fails, or that the client refuses, keeps it at 503, and the client's
WARNING names it. A periodic entry whose first run failed counts once a
later run saves it. Entries that share a url each count. An entry for a
topic the client does not subscribe to is not waited for. A reload before
the client is ready waits for the entries of the configuration it loaded,
not for those of the load before. Once ready, the client stays ready
through the reloads of a reconnect. An empty configuration is ready with
the policy, with OPA and with Cedar, and Cedar waits for every entry as
OPA does. A loaded backup answers 200, and without a data updater /ready
answers as it does with the setting off. With policy updates off, no policy
comes, and /ready waits for the data only. An inline engine that restarts is
empty: with either value, /ready then waits for the policy and the data
again, and /healthy, which a liveness probe asks, answers as before.
"""

import asyncio
import json
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal, override
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreTypes
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetcherConfig
from opal_common.schemas.data import (
    DataSourceConfig,
    DataSourceEntry,
    DataUpdate,
    DataUpdateReport,
    JsonableValue,
)
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs

A = "https://data.example/a"
B = "https://data.example/b"
PERIODIC = "https://data.example/periodic"
REFUSED = "https://elsewhere.example/refused"
DATABASE = "postgresql://db.example/permissions"


class EngineStandIn:
    """The policy and data APIs OPA and cedar-agent serve under /v1: take every write."""

    def __init__(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/v1/policies/{id:.*}", self._policy)
        app.router.add_route("*", "/v1/data", self._data)
        app.router.add_route("*", "/v1/data/{path:.*}", self._data)
        self.server = TestServer(app)

    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    async def _policy(self, request: web.Request) -> web.Response:
        await request.read()
        return web.json_response({})

    async def _data(self, request: web.Request) -> web.Response:
        await request.read()
        return web.Response(status=204)


class DataSources(DataFetcher):
    """The sources the entries name.

    Each answers at once, unless the test holds it, scripts its next calls,
    or makes it fail.
    """

    def __init__(self) -> None:
        super().__init__()
        self.asked: dict[str, asyncio.Event] = defaultdict(asyncio.Event)
        self.held: dict[str, asyncio.Event] = {}
        self.failing: set[str] = set()
        self._scripted: dict[str, deque[tuple[asyncio.Event, bool]]] = defaultdict(deque)
        self._gates: list[asyncio.Event] = []

    def hold(self, url: str) -> asyncio.Event:
        self.held[url] = asyncio.Event()
        return self.held[url]

    def next_call(self, url: str, *, fails: bool = False) -> asyncio.Event:
        """Scripts the first call to ``url`` not scripted yet.

        It waits until the returned event is set, then fails or answers.
        """
        gate = asyncio.Event()
        self._scripted[url].append((gate, fails))
        self._gates.append(gate)
        return gate

    def document(self, url: str) -> JsonableValue:
        return {"source": url}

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
        self.asked[url].set()
        if self._scripted[url]:
            gate, fails = self._scripted[url].popleft()
            await gate.wait()
            if fails:
                msg = f"{url} is down"
                raise OSError(msg)
            return self.document(url)
        if url in self.held:
            await self.held[url].wait()
        if url in self.failing:
            msg = f"{url} is down"
            raise OSError(msg)
        return self.document(url)

    def release_all(self) -> None:
        for event in [*self.held.values(), *self._gates]:
            event.set()

    @override
    async def stop(self) -> None:
        pass


class CedarDataSources(DataSources):
    """Sources that answer with cedar-agent's data: a list of entities."""

    @override
    def document(self, url: str) -> JsonableValue:
        return [{"uid": {"type": "Source", "id": url}, "attrs": {}, "parents": []}]


async def _load_policy(store: BasePolicyStoreClient) -> None:
    await store.log_transaction(
        StoreTransaction(
            id="policy-update",
            actions=["set_policies"],
            transaction_type=TransactionType.policy,
            success=True,
        )
    )


class Client:
    """An opal-client with a data updater, on the given policy store.

    The configuration server and the update callbacks are stood in:
    ``update_done`` returns the report of the next data update to finish.
    """

    def __init__(
        self,
        store: BasePolicyStoreClient,
        sources: DataSources,
        entries: list[dict[str, Any]],
        store_backup_path: str | None = None,
    ) -> None:
        self.sources = sources
        self.store = store
        self.updater = DataUpdater(
            token="client-token",
            pubsub_url="ws://127.0.0.1:1/ws",
            data_sources_config_url="http://127.0.0.1:1/data/config",
            data_topics=["policy_data"],
            policy_store=self.store,
            data_fetcher=sources,
            should_send_reports=True,
        )
        self._configuration_server = AsyncMock()
        self.updater.get_policy_data_config = self._configuration_server
        self.serve(entries)
        self._finished: asyncio.Queue[DataUpdateReport] = asyncio.Queue()
        self.updater.callbacks_reporter.report_update_results = self._report
        self.opal_client = OpalClient(
            policy_store=self.store,
            data_updater=self.updater,
            policy_updater=False,
            inline_opa_enabled=False,
            store_backup_path=store_backup_path,
        )
        self.api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.opal_client.app),
            base_url="http://opal-client",
        )

    def serve(self, entries: list[dict[str, Any]]) -> None:
        """Has the server answer a configuration of ``entries`` from now on."""
        self._configuration_server.return_value = DataSourceConfig(entries=entries)

    async def _report(
        self, report: DataUpdateReport, *_callbacks: object, **_named_callbacks: object
    ) -> None:
        await self._finished.put(report)

    async def update_done(self) -> DataUpdateReport:
        return await self._finished.get()

    async def load_policy(self) -> None:
        await _load_policy(self.store)

    async def ready(self) -> int:
        return (await self.api.get("/ready")).status_code

    async def healthy(self) -> int:
        return (await self.api.get("/healthy")).status_code


def _entry(url: str, **fields: Any) -> dict[str, Any]:
    path = "/" + url.rsplit("/", 1)[-1]
    return {"url": url, "topics": ["policy_data"], "dst_path": path, **fields}


def _query(query: str) -> dict[str, str]:
    return {"fetcher": "PostgresFetchProvider", "query": query}


def _reports(*updates: DataUpdateReport) -> dict[str, tuple[bool | None, bool | None]]:
    """Whether each entry of the updates was fetched and saved, by url."""
    return {
        report.entry.url: (report.fetched, report.saved)
        for update in updates
        for report in update.reports
    }


def _warnings(logs: CapturedLogs) -> list[str]:
    return [line for line in logs.text if "| WARNING" in line]


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[EngineStandIn]:
    stand_in = EngineStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest_asyncio.fixture
async def make_client(
    engine: EngineStandIn, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[..., Client]]:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    clients: list[Client] = []

    def make(
        sources: DataSources,
        entries: list[dict[str, Any]],
        store: BasePolicyStoreClient | None = None,
        store_backup_path: str | None = None,
    ) -> Client:
        if store is None:
            store = OpaClient(opa_server_url=engine.url())
        client = Client(store, sources, entries, store_backup_path)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.sources.release_all()
        await client.updater.stop()
        await client.api.aclose()


def _waits_for_all(monkeypatch: pytest.MonkeyPatch, *, value: bool) -> None:
    monkeypatch.setattr(
        opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", value, raising=False
    )


def test_the_setting_is_off_by_default() -> None:
    assert opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES is False


@pytest.mark.asyncio
async def test_ready_waits_until_the_second_entry_is_saved(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    release_b = sources.hold(B)
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()

    await client.updater.get_base_policy_data()
    # The update saves its entries in turn: A is saved once B is asked for.
    await sources.asked[B].wait()
    assert await client.ready() == 503

    release_b.set()
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_by_default_ready_answers_once_the_first_entry_is_saved(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=False)
    sources = DataSources()
    release_b = sources.hold(B)
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()

    await client.updater.get_base_policy_data()
    await sources.asked[B].wait()
    assert await client.ready() == 200

    release_b.set()
    await client.update_done()


@pytest.mark.asyncio
async def test_an_entry_that_fails_keeps_ready_at_503_and_is_named(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    sources.failing.add(B)
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()

    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        await client.update_done()

    assert await client.ready() == 503
    warnings = _warnings(logs)
    assert [line for line in warnings if B in line and "/ready" in line]
    assert not [line for line in warnings if A in line]


@pytest.mark.asyncio
async def test_an_entry_the_client_refuses_keeps_ready_at_503_and_is_named(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    client = make_client(sources, [_entry(A), _entry(REFUSED, dst_path="/../policies/x")])
    await client.load_policy()

    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        update = await client.update_done()

    assert _reports(update) == {A: (True, True), REFUSED: (False, False)}
    assert REFUSED not in sources.asked
    assert await client.ready() == 503
    warnings = _warnings(logs)
    assert [line for line in warnings if f"Refused data entry for url {REFUSED}" in line]
    assert [line for line in warnings if REFUSED in line and "/ready answers 503" in line]
    assert not [line for line in warnings if A in line]


@pytest.mark.asyncio
async def test_ready_waits_for_a_periodic_entry_until_its_first_run_is_saved(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    release_periodic = sources.hold(PERIODIC)
    client = make_client(sources, [_entry(A), _entry(PERIODIC, periodic_update_interval=3600)])
    await client.load_policy()

    await client.updater.get_base_policy_data()
    report = await client.update_done()
    assert [entry_report.entry.url for entry_report in report.reports] == [A]
    assert await client.ready() == 503

    release_periodic.set()
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_a_periodic_entry_whose_first_run_failed_counts_once_a_later_run_saves(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    sources.next_call(PERIODIC, fails=True).set()
    second_run = sources.next_call(PERIODIC)
    client = make_client(sources, [_entry(A), _entry(PERIODIC, periodic_update_interval=1)])
    await client.load_policy()

    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        first_updates = [await client.update_done(), await client.update_done()]

    assert _reports(*first_updates) == {A: (True, True), PERIODIC: (False, False)}
    assert await client.ready() == 503
    assert [line for line in _warnings(logs) if PERIODIC in line and "/ready answers 503" in line]

    second_run.set()
    assert _reports(await client.update_done()) == {PERIODIC: (True, True)}
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_an_entry_for_a_topic_the_client_skips_is_not_waited_for(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    other_topic = {**_entry(B), "topics": ["another_tenant_data"]}
    client = make_client(DataSources(), [_entry(A), other_topic])
    await client.load_policy()

    await client.updater.get_base_policy_data()
    await client.update_done()

    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_entries_that_share_a_url_are_each_waited_for(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database's entries name the same url and differ in their query."""
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    users_query = sources.next_call(DATABASE)
    roles_query = sources.next_call(DATABASE)
    client = make_client(
        sources,
        [
            _entry(DATABASE, dst_path="/users", config=_query("SELECT * FROM users")),
            _entry(DATABASE, dst_path="/roles", config=_query("SELECT * FROM roles")),
        ],
    )
    await client.load_policy()

    await client.updater.get_base_policy_data()
    await sources.asked[DATABASE].wait()
    sources.asked[DATABASE].clear()
    users_query.set()
    # The update saves its entries in turn: the users entry is saved once the
    # roles entry asks.
    await sources.asked[DATABASE].wait()
    assert await client.ready() == 503

    roles_query.set()
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_a_reconnect_reload_after_ready_keeps_the_client_ready(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0, raising=False)
    sources = DataSources()
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()
    await client.updater.on_connect(MagicMock(), MagicMock())
    await client.update_done()
    assert await client.ready() == 200

    release_a = sources.hold(A)
    sources.asked[A].clear()
    sources.failing.add(B)
    await client.updater.on_connect(MagicMock(), MagicMock())
    await sources.asked[A].wait()
    assert await client.ready() == 200

    release_a.set()
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_a_reconnect_reload_before_ready_waits_for_the_entries_it_loaded(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload before the client is ready waits for the entries it loaded.

    The first load's entry that is fetched after the reload loaded its configuration is not
    saved and does not count: the reload's own entry for that url does.
    """
    _waits_for_all(monkeypatch, value=True)
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0, raising=False)
    sources = DataSources()
    first_load_b = sources.next_call(B)
    reload_b = sources.next_call(B)
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()
    await client.updater.on_connect(MagicMock(), MagicMock())
    await sources.asked[B].wait()

    client.serve([_entry(B)])
    await client.updater.on_connect(MagicMock(), MagicMock())
    first_load_b.set()
    assert _reports(await client.update_done()) == {A: (True, True), B: (True, False)}
    assert await client.ready() == 503

    reload_b.set()
    assert _reports(await client.update_done()) == {B: (True, True)}
    assert await client.ready() == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer", "replaces"),
    [
        ({"url": "", "dst_path": "/b", "data": {}}, True),
        ({"url": "", "dst_path": "/", "data": {}}, True),
        ({"url": A, "dst_path": "/b"}, True),
        (
            {
                "url": "",
                "dst_path": "/",
                "save_method": "PATCH",
                "data": [{"op": "replace", "path": "/b", "value": {}}],
            },
            True,
        ),
        ({"url": "", "dst_path": "/b/part", "data": {}}, False),
    ],
)
async def test_an_entry_that_newer_saved_data_replaces_is_not_waited_for(
    make_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    newer: dict[str, Any],
    *,
    replaces: bool,
) -> None:
    """Its source is down, and an update saved all that the entry would write, or a part of it."""
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    sources.failing.add(B)
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()
    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 503

    entry = DataSourceEntry(topics=["policy_data"], **newer)
    await client.updater.trigger_data_update(DataUpdate(entries=[entry]))
    assert _reports(await client.update_done()) == {newer["url"]: (True, True)}

    assert await client.ready() == (200 if replaces else 503)


@pytest.mark.asyncio
async def test_a_reload_before_ready_without_the_failing_entry_makes_the_client_ready(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    sources.failing.add(B)
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()
    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 503

    client.serve([_entry(A)])
    await client.updater.get_base_policy_data(data_fetch_reason="Reload")
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_store",
    [
        lambda: OpaClient(opa_server_url="http://127.0.0.1:1"),
        lambda: CedarClient(cedar_server_url="http://127.0.0.1:1"),
    ],
    ids=["opa", "cedar"],
)
async def test_an_empty_configuration_is_ready_once_the_policy_is_loaded(
    make_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    make_store: Callable[[], BasePolicyStoreClient],
) -> None:
    _waits_for_all(monkeypatch, value=True)
    client = make_client(DataSources(), [], make_store())

    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 503

    await client.load_policy()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_with_cedar_ready_waits_until_the_second_entry_is_saved(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch, engine: EngineStandIn
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = CedarDataSources()
    release_b = sources.hold(B)
    client = make_client(
        sources,
        [_entry(A, dst_path="", data=sources.document(A)), _entry(B, dst_path="")],
        CedarClient(cedar_server_url=engine.url()),
    )
    await client.load_policy()

    await client.updater.get_base_policy_data()
    # A brings its data, so it has its turn before B, and is saved once B is asked for.
    await sources.asked[B].wait()
    assert await client.ready() == 503

    release_b.set()
    assert _reports(await client.update_done()) == {A: (True, True), B: (True, True)}
    assert await client.ready() == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for_all", [False, True], ids=["off", "on"])
@pytest.mark.parametrize(
    ("make_store", "make_sources"),
    [(OpaClient, DataSources), (CedarClient, CedarDataSources)],
    ids=["opa", "cedar"],
)
async def test_after_an_engine_restart_ready_waits_for_policy_and_data_again(
    make_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    engine: EngineStandIn,
    make_store: Callable[[str], BasePolicyStoreClient],
    make_sources: Callable[[], DataSources],
    *,
    waits_for_all: bool,
) -> None:
    _waits_for_all(monkeypatch, value=waits_for_all)
    client = make_client(make_sources(), [_entry(A, dst_path="")], make_store(engine.url()))
    await client.load_policy()
    await client.updater.get_base_policy_data()
    await client.update_done()
    assert (await client.ready(), await client.healthy()) == (200, 200)

    client.opal_client._on_engine_restart()
    assert (await client.ready(), await client.healthy()) == (503, 200)

    await client.load_policy()
    assert await client.ready() == 503

    await client.updater.get_base_policy_data()
    await client.update_done()
    assert (await client.ready(), await client.healthy()) == (200, 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for_all", [False, True], ids=["off", "on"])
@pytest.mark.parametrize(
    ("make_store", "make_sources"),
    [(OpaClient, DataSources), (CedarClient, CedarDataSources)],
    ids=["opa", "cedar"],
)
async def test_with_policy_updates_off_ready_waits_for_the_data_only(
    make_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    engine: EngineStandIn,
    make_store: Callable[..., BasePolicyStoreClient],
    make_sources: Callable[[], DataSources],
    *,
    waits_for_all: bool,
) -> None:
    """No policy is ever saved here: a /ready that waited for one would answer 503 for good."""
    _waits_for_all(monkeypatch, value=waits_for_all)
    sources = make_sources()
    release_b = sources.hold(B)
    client = make_client(
        sources,
        [_entry(A, dst_path="", data=sources.document(A)), _entry(B, dst_path="")],
        make_store(engine.url(), policy_updater_enabled=False),
    )
    assert await client.ready() == 503

    await client.updater.get_base_policy_data()
    # A brings its data, so it has its turn before B, and is saved once B is asked for.
    await sources.asked[B].wait()
    assert await client.ready() == (503 if waits_for_all else 200)

    release_b.set()
    await client.update_done()
    assert (await client.ready(), await client.healthy()) == (200, 200)

    client.opal_client._on_engine_restart()
    assert await client.ready() == 503

    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for_all", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("make_store", [OpaClient, CedarClient], ids=["opa", "cedar"])
async def test_with_both_updaters_off_ready_waits_for_nothing(
    monkeypatch: pytest.MonkeyPatch,
    make_store: Callable[..., BasePolicyStoreClient],
    *,
    waits_for_all: bool,
) -> None:
    _waits_for_all(monkeypatch, value=waits_for_all)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "POLICY_UPDATER_ENABLED", False)
    opal_client = OpalClient(
        policy_store=make_store(
            "http://127.0.0.1:1", data_updater_enabled=False, policy_updater_enabled=False
        ),
        inline_opa_enabled=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=opal_client.app),
        base_url="http://opal-client",
    ) as api:
        assert (await api.get("/ready")).status_code == 200


@pytest.mark.asyncio
async def test_after_an_engine_restart_ready_waits_for_every_entry_again(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_for_all(monkeypatch, value=True)
    sources = DataSources()
    client = make_client(sources, [_entry(A), _entry(B)])
    await client.load_policy()
    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 200

    client.opal_client._on_engine_restart()
    await client.load_policy()
    sources.asked[B].clear()
    release_b = sources.hold(B)
    await client.updater.get_base_policy_data()
    # The update saves its entries in turn: A is saved once B is asked for.
    await sources.asked[B].wait()
    assert await client.ready() == 503

    release_b.set()
    await client.update_done()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_a_loaded_backup_answers_ready_before_the_entries_are_saved(
    make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _waits_for_all(monkeypatch, value=True)
    backup = tmp_path / "opa_backup.json"
    backup.write_text(
        json.dumps({"policies": {"rbac.rego": "package rbac"}, "data": {"users": ["alice"]}})
    )
    sources = DataSources()
    sources.failing.add(B)
    client = make_client(sources, [_entry(A), _entry(B)], store_backup_path=str(backup))
    await client.load_policy()
    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 503

    await client.opal_client.load_store_from_backup()
    assert await client.ready() == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for_all", [False, True], ids=["off", "on"])
@pytest.mark.parametrize(
    "data_updater_off",
    ["data_updater=False", "OPAL_DATA_UPDATER_ENABLED=false"],
)
async def test_without_a_data_updater_ready_answers_as_with_the_setting_off(
    monkeypatch: pytest.MonkeyPatch, *, waits_for_all: bool, data_updater_off: str
) -> None:
    _waits_for_all(monkeypatch, value=waits_for_all)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    data_updater: Literal[False] | None = False
    if data_updater_off == "OPAL_DATA_UPDATER_ENABLED=false":
        monkeypatch.setattr(opal_client_config, "DATA_UPDATER_ENABLED", False)
        data_updater = None
    store = OpaClient(opa_server_url="http://127.0.0.1:1", data_updater_enabled=False)
    opal_client = OpalClient(
        policy_store=store,
        data_updater=data_updater,
        policy_updater=False,
        inline_opa_enabled=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=opal_client.app),
        base_url="http://opal-client",
    ) as api:
        assert (await api.get("/ready")).status_code == 503
        await _load_policy(store)
        assert (await api.get("/ready")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("store_type", [PolicyStoreTypes.OPA, PolicyStoreTypes.CEDAR])
@pytest.mark.parametrize("updates_on", [TransactionType.policy, TransactionType.data])
async def test_the_store_the_client_makes_does_not_wait_for_an_updater_turned_off_in_code(
    monkeypatch: pytest.MonkeyPatch, store_type: PolicyStoreTypes, updates_on: TransactionType
) -> None:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    client = OpalClient(
        policy_store_type=store_type,
        policy_updater=None if updates_on == TransactionType.policy else False,
        data_updater=None if updates_on == TransactionType.data else False,
    )
    assert not await client._answers_ready()

    await client.policy_store.log_transaction(
        StoreTransaction(id="1", actions=["set"], transaction_type=updates_on, success=True)
    )

    assert await client._answers_ready()
    assert await client.policy_store.is_healthy()
