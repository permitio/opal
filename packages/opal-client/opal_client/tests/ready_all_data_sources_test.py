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
answers as it does with the setting off.
"""

import asyncio
import json
from collections import defaultdict, deque
from typing import Deque, Dict, List, Optional, Set, Tuple
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_client.policy_store.cedar_client import CedarClient
from opal_client.policy_store.opa_client import OpaClient
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataSourceConfig, DataUpdateReport
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.redaction_fixtures import capture_logs

A = "https://data.example/a"
B = "https://data.example/b"
PERIODIC = "https://data.example/periodic"
REFUSED = "https://elsewhere.example/refused"
DATABASE = "postgresql://db.example/permissions"


class EngineStandIn:
    """The policy and data APIs OPA and cedar-agent serve under /v1: take
    every write."""

    def __init__(self):
        app = web.Application()
        app.router.add_route("*", "/v1/policies/{id:.*}", self._policy)
        app.router.add_route("*", "/v1/data", self._data)
        app.router.add_route("*", "/v1/data/{path:.*}", self._data)
        self.server = TestServer(app)

    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    async def _policy(self, request):
        await request.read()
        return web.json_response({})

    async def _data(self, request):
        await request.read()
        return web.Response(status=204)


class DataSources:
    """The sources the entries name.

    Each answers at once, unless the test holds it, scripts its next calls,
    or makes it fail.
    """

    def __init__(self):
        self.asked: Dict[str, asyncio.Event] = defaultdict(asyncio.Event)
        self.held: Dict[str, asyncio.Event] = {}
        self.failing: Set[str] = set()
        self._scripted: Dict[str, Deque[Tuple[asyncio.Event, bool]]] = defaultdict(
            deque
        )
        self._gates: List[asyncio.Event] = []

    def hold(self, url: str) -> asyncio.Event:
        self.held[url] = asyncio.Event()
        return self.held[url]

    def next_call(self, url: str, fails: bool = False) -> asyncio.Event:
        """Scripts the first call to ``url`` not scripted yet: it waits
        until the returned event is set, then fails or answers."""
        gate = asyncio.Event()
        self._scripted[url].append((gate, fails))
        self._gates.append(gate)
        return gate

    def document(self, url: str):
        return {"source": url}

    async def handle_url(self, url, config=None, data=None):
        self.asked[url].set()
        if self._scripted[url]:
            gate, fails = self._scripted[url].popleft()
            await gate.wait()
            if fails:
                raise OSError(f"{url} is down")
            return self.document(url)
        if url in self.held:
            await self.held[url].wait()
        if url in self.failing:
            raise OSError(f"{url} is down")
        return self.document(url)

    def release_all(self):
        for event in [*self.held.values(), *self._gates]:
            event.set()

    async def stop(self):
        pass


class CedarDataSources(DataSources):
    """Sources that answer with cedar-agent's data: a list of entities."""

    def document(self, url: str):
        return [{"uid": {"type": "Source", "id": url}, "attrs": {}, "parents": []}]


async def _load_policy(store: BasePolicyStoreClient):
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
        entries: List[dict],
        store_backup_path: Optional[str] = None,
    ):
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
        self._finished: asyncio.Queue = asyncio.Queue()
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

    def serve(self, entries: List[dict]):
        """Has the server answer a configuration of ``entries`` from now on."""
        self._configuration_server.return_value = DataSourceConfig(entries=entries)

    async def _report(self, report: DataUpdateReport, **callbacks):
        await self._finished.put(report)

    async def update_done(self) -> DataUpdateReport:
        return await self._finished.get()

    async def load_policy(self):
        await _load_policy(self.store)

    async def ready(self) -> int:
        return (await self.api.get("/ready")).status_code


def _entry(url: str, **fields) -> dict:
    path = "/" + url.rsplit("/", 1)[-1]
    return {"url": url, "topics": ["policy_data"], "dst_path": path, **fields}


def _query(table: str) -> dict:
    return {"fetcher": "PostgresFetchProvider", "query": f"SELECT * FROM {table}"}


def _reports(*updates: DataUpdateReport) -> Dict[str, Tuple[bool, bool]]:
    """Whether each entry of the updates was fetched and saved, by url."""
    return {
        report.entry.url: (report.fetched, report.saved)
        for update in updates
        for report in update.reports
    }


def _warnings(logs) -> List[str]:
    return [line for line in logs.text if "| WARNING" in line]


@pytest_asyncio.fixture
async def engine():
    stand_in = EngineStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest_asyncio.fixture
async def make_client(engine, monkeypatch):
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    clients = []

    def make(
        sources: DataSources,
        entries: List[dict],
        store: Optional[BasePolicyStoreClient] = None,
        store_backup_path: Optional[str] = None,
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


def _waits_for_all(monkeypatch, value: bool):
    monkeypatch.setattr(
        opal_client_config, "READY_WAITS_FOR_ALL_DATA_SOURCES", value, raising=False
    )


def test_the_setting_is_off_by_default():
    assert opal_client_config.READY_WAITS_FOR_ALL_DATA_SOURCES is False


@pytest.mark.asyncio
async def test_ready_waits_until_the_second_entry_is_saved(make_client, monkeypatch):
    _waits_for_all(monkeypatch, True)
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
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, False)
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
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, True)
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


def _refused_for_its_dst_path(monkeypatch) -> dict:
    return _entry(REFUSED, dst_path="/../policies/x")


def _refused_for_its_host(monkeypatch) -> dict:
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOWED_HOSTS", ["data.example"]
    )
    return _entry(REFUSED)


def _refused_for_its_fetch_provider(monkeypatch) -> dict:
    monkeypatch.setattr(
        opal_client_config, "DATA_UPDATE_FETCH_PROVIDERS", ["HttpFetchProvider"]
    )
    return _entry(REFUSED, config={"fetcher": "PostgresFetchProvider"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refused_entry",
    [
        _refused_for_its_dst_path,
        _refused_for_its_host,
        _refused_for_its_fetch_provider,
    ],
    ids=["dst_path", "host", "fetch-provider"],
)
async def test_an_entry_the_client_refuses_keeps_ready_at_503_and_is_named(
    make_client, monkeypatch, refused_entry
):
    _waits_for_all(monkeypatch, True)
    sources = DataSources()
    client = make_client(sources, [_entry(A), refused_entry(monkeypatch)])
    await client.load_policy()

    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        update = await client.update_done()

    assert _reports(update) == {A: (True, True), REFUSED: (False, False)}
    assert REFUSED not in sources.asked
    assert await client.ready() == 503
    warnings = _warnings(logs)
    assert [
        line for line in warnings if f"Refused data entry for url {REFUSED}" in line
    ]
    assert [
        line for line in warnings if REFUSED in line and "/ready answers 503" in line
    ]
    assert not [line for line in warnings if A in line]


@pytest.mark.asyncio
async def test_ready_waits_for_a_periodic_entry_until_its_first_run_is_saved(
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, True)
    sources = DataSources()
    release_periodic = sources.hold(PERIODIC)
    client = make_client(
        sources, [_entry(A), _entry(PERIODIC, periodic_update_interval=3600)]
    )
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
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, True)
    sources = DataSources()
    sources.next_call(PERIODIC, fails=True).set()
    second_run = sources.next_call(PERIODIC)
    client = make_client(
        sources, [_entry(A), _entry(PERIODIC, periodic_update_interval=1)]
    )
    await client.load_policy()

    with capture_logs() as logs:
        await client.updater.get_base_policy_data()
        first_updates = [await client.update_done(), await client.update_done()]

    assert _reports(*first_updates) == {A: (True, True), PERIODIC: (False, False)}
    assert await client.ready() == 503
    assert [
        line
        for line in _warnings(logs)
        if PERIODIC in line and "/ready answers 503" in line
    ]

    second_run.set()
    assert _reports(await client.update_done()) == {PERIODIC: (True, True)}
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_an_entry_for_a_topic_the_client_skips_is_not_waited_for(
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, True)
    other_topic = {**_entry(B), "topics": ["another_tenant_data"]}
    client = make_client(DataSources(), [_entry(A), other_topic])
    await client.load_policy()

    await client.updater.get_base_policy_data()
    await client.update_done()

    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_entries_that_share_a_url_are_each_waited_for(make_client, monkeypatch):
    """A database's entries name the same url and differ in their query."""
    _waits_for_all(monkeypatch, True)
    sources = DataSources()
    users_query = sources.next_call(DATABASE)
    roles_query = sources.next_call(DATABASE)
    client = make_client(
        sources,
        [
            _entry(DATABASE, dst_path="/users", config=_query("users")),
            _entry(DATABASE, dst_path="/roles", config=_query("roles")),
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
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, True)
    monkeypatch.setattr(
        opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0, raising=False
    )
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
    make_client, monkeypatch
):
    """The first load's entry that is saved after the reload loaded its
    configuration does not count: the reload's own entry for that url does."""
    _waits_for_all(monkeypatch, True)
    monkeypatch.setattr(
        opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0, raising=False
    )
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
    assert _reports(await client.update_done()) == {A: (True, True), B: (True, True)}
    assert await client.ready() == 503

    reload_b.set()
    assert _reports(await client.update_done()) == {B: (True, True)}
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_a_reload_before_ready_without_the_failing_entry_makes_the_client_ready(
    make_client, monkeypatch
):
    _waits_for_all(monkeypatch, True)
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
    make_client, monkeypatch, make_store
):
    _waits_for_all(monkeypatch, True)
    client = make_client(DataSources(), [], make_store())

    await client.updater.get_base_policy_data()
    await client.update_done()
    assert await client.ready() == 503

    await client.load_policy()
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_with_cedar_ready_waits_until_the_second_entry_is_saved(
    make_client, monkeypatch, engine
):
    _waits_for_all(monkeypatch, True)
    sources = CedarDataSources()
    release_b = sources.hold(B)
    client = make_client(
        sources,
        [_entry(A, dst_path=""), _entry(B, dst_path="")],
        CedarClient(cedar_server_url=engine.url()),
    )
    await client.load_policy()

    await client.updater.get_base_policy_data()
    # The update saves its entries in turn: A is saved once B is asked for.
    await sources.asked[B].wait()
    assert await client.ready() == 503

    release_b.set()
    assert _reports(await client.update_done()) == {A: (True, True), B: (True, True)}
    assert await client.ready() == 200


@pytest.mark.asyncio
async def test_a_loaded_backup_answers_ready_before_the_entries_are_saved(
    make_client, monkeypatch, tmp_path
):
    _waits_for_all(monkeypatch, True)
    backup = tmp_path / "opa_backup.json"
    backup.write_text(
        json.dumps(
            {"policies": {"rbac.rego": "package rbac"}, "data": {"users": ["alice"]}}
        )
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
    monkeypatch, waits_for_all, data_updater_off
):
    _waits_for_all(monkeypatch, waits_for_all)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    data_updater = False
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
