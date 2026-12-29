"""Where data source entries may fetch from, and with which fetch providers.

By default an entry whose host is, or resolves to, a loopback, link-local,
0.0.0.0/8 or cloud metadata address, or the name localhost, is refused with
a WARNING that names OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES, not fetched and
reported as not fetched; private and public addresses are fetched.
OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES=true allows local addresses, but an
entry on the policy store's port (OPAL_POLICY_STORE_URL) is refused whatever
it says when it names the store's host, or when the fetch would connect to an
address the store's host resolves to or, for a policy store on the client's
machine, to one of the machine's own addresses.

OPAL_DATA_UPDATE_ALLOWED_HOSTS and OPAL_DATA_UPDATE_ALLOWED_METHODS apply on
top, and are empty by default: any other host, any method. With hosts listed,
an entry whose URL's host is not one of them (case aside, port not looked at)
is refused the same way, and a callback a data update message names on
another host is dropped with a WARNING. A URL whose host the HTTP libraries
could read differently is refused too. With methods listed, an entry whose
fetch method is not one of them is refused the same way. Entries with inline
data fetch nothing and are applied as before.

The callbacks a data update message names are held to the same rules as its
entries, the address they connect to included; the update itself is applied.
The client's own callbacks are not checked.

An entry fetched with the RPC fetch provider is held to the same rules, the
addresses its host resolves to included.

OPAL_DATA_UPDATE_FETCH_PROVIDERS lists the fetch providers an entry, or a
callback a data update message names, may choose (``config.fetcher``; none
means HttpFetchProvider). It is empty by default: any registered provider.
With providers listed, an entry that chooses another is refused the same way,
and a message callback that does is dropped with a WARNING.
"""

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator, Iterable
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
import uvicorn
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI
from fastapi_websocket_rpc import RpcMethodsBase, WebsocketRPCEndpoint
from opal_client.callbacks.register import CallbacksRegister
from opal_client.config import opal_client_config
from opal_client.data.fetcher import DataFetcher
from opal_client.data.updater import DataUpdater
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
from opal_common.fetcher.fetch_targets import EntryFetchGuard, FetchTargetRefusedError
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.schemas.data import (
    DataEntryReport,
    DataSourceEntry,
    DataUpdate,
    DataUpdateReport,
    JsonableValue,
    UpdateCallback,
)
from opal_common.tests.redaction_fixtures import capture_logs
from starlette.types import Receive, Scope, Send

TOPIC = "policy_data"
LOCAL_SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
STORE_SETTING = "OPAL_POLICY_STORE_URL"
_real_getaddrinfo = socket.getaddrinfo

type _AddressInfo = list[
    tuple[Literal[socket.AddressFamily.AF_INET], socket.SocketKind, int, str, tuple[str, int]]
    | tuple[
        Literal[socket.AddressFamily.AF_INET6],
        socket.SocketKind,
        int,
        str,
        tuple[str, int, int, int] | tuple[int, bytes],
    ]
]


@pytest.fixture(autouse=True)
def fetch_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fetch from a test's own server gets 30 seconds, not the default 10.

    It ends at once; the wait only turns a fetch that never ends into a failure.
    """
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 30)


def _allow(
    monkeypatch: pytest.MonkeyPatch,
    hosts: Iterable[str] = (),
    methods: Iterable[str] = (),
    *,
    local: bool = False,
) -> None:
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOWED_HOSTS", list(hosts), raising=False)
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOWED_METHODS", list(methods), raising=False
    )
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", local, raising=False
    )


def _reporting_updater(data_fetcher: DataFetcher | None = None) -> DataUpdater:
    """An updater that reports its update to a stand-in for the callbacks reporter.

    The updater has the client's own fetcher by default. For the stand-in, see
    ``_entry_reports``.
    """
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_fetcher=data_fetcher,
        data_topics=[TOPIC],
        should_send_reports=True,
    )
    updater.callbacks_reporter.report_update_results = AsyncMock()
    return updater


def _updater(fetched: JsonableValue | None = None) -> DataUpdater:
    """An updater with a stub fetcher.

    As DataFetcher.handle_url does, the stub returns an entry's inline data as it is; any
    other entry gets ``fetched``, or by default a document that names its url.
    """

    async def handle_url(
        *, url: str, data: JsonableValue | None, **_config: object
    ) -> JsonableValue:
        if data is not None:
            return data
        return {"fetched": url} if fetched is None else fetched

    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(side_effect=handle_url)
    return _reporting_updater(fetcher)


async def _update(updater: DataUpdater, *entries: DataSourceEntry) -> None:
    """Applies ``entries`` as the updater's one update, and waits for the task that reports it."""
    await updater._update_policy_data(DataUpdate(entries=list(entries)))
    await updater._tasks.shutdown()


def _entry_reports(updater: DataUpdater) -> list[DataEntryReport]:
    """The outcome of each entry, from the one report the updater sent."""
    send_report = updater.callbacks_reporter.report_update_results
    assert isinstance(send_report, AsyncMock)
    send_report.assert_awaited_once()
    sent = send_report.await_args
    assert sent is not None
    report = sent.args[0]
    assert isinstance(report, DataUpdateReport)
    return report.reports


async def _apply(updater: DataUpdater, *entries: DataSourceEntry) -> tuple[list[str], list[str]]:
    with capture_logs() as logs:
        await _update(updater, *entries)
    handle_url = updater._data_fetcher.handle_url
    assert isinstance(handle_url, AsyncMock)
    fetched: list[str] = [
        call.kwargs["url"] for call in handle_url.await_args_list if call.kwargs["data"] is None
    ]
    refusals = [line for line in logs.text if "Refused data entry" in line]
    return fetched, refusals


def _entry(
    url: str,
    dst_path: str = "/x",
    config: dict[str, Any] | None = None,
    data: JsonableValue | None = None,
) -> DataSourceEntry:
    return DataSourceEntry(url=url, topics=[TOPIC], dst_path=dst_path, config=config, data=data)


@pytest.mark.asyncio
async def test_by_default_any_host_and_method_may_be_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow(monkeypatch)

    fetched, refusals = await _apply(
        _updater(),
        _entry("https://any.example/data", config={"method": "put"}),
    )

    assert fetched == ["https://any.example/data"]
    assert refusals == []


@pytest.mark.asyncio
async def test_an_entry_on_a_host_not_listed_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(monkeypatch, hosts=["data.example", "10.0.0.5"])
    updater = _updater()

    fetched, refusals = await _apply(
        updater,
        _entry("https://other.example/users", "/a"),
        _entry("https://DATA.example:8443/users", "/b"),
        _entry("http://10.0.0.5/users", "/c"),
        _entry("http://169.254.169.254/latest/meta-data", "/d"),
        _entry("http://data.example\\@other.example/", "/e"),
        _entry("file:///etc/passwd", "/f"),
        _entry("", "/g", data={"inline": True}),
    )

    assert fetched == ["https://DATA.example:8443/users", "http://10.0.0.5/users"]
    assert len(refusals) == 4
    assert all("OPAL_DATA_UPDATE_ALLOWED_HOSTS" in line for line in refusals)
    assert "WARNING" in refusals[0]
    reports = _entry_reports(updater)
    assert [(r.entry.dst_path, r.fetched) for r in reports] == [
        ("/a", False),
        ("/b", True),
        ("/c", True),
        ("/d", False),
        ("/e", False),
        ("/f", False),
        ("/g", True),
    ]


@pytest.mark.asyncio
async def test_an_entry_with_a_method_not_listed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow(monkeypatch, methods=["GET"])

    fetched, refusals = await _apply(
        _updater(),
        _entry("https://data.example/put", "/a", config={"method": "put"}),
        _entry("https://data.example/get", "/b", config={"method": "get"}),
        _entry("https://data.example/default", "/c"),
    )

    assert fetched == ["https://data.example/get", "https://data.example/default"]
    assert len(refusals) == 1
    assert "'put'" in refusals[0]
    assert "OPAL_DATA_UPDATE_ALLOWED_METHODS" in refusals[0]


def test_a_message_callback_on_a_host_not_listed_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow(monkeypatch, hosts=["callbacks.example"])

    with capture_logs() as logs:
        callbacks = CallbacksRegister().normalize_message_callbacks(
            [
                "https://callbacks.example/report",
                ("https://other.example/collect", HttpFetcherConfig()),
            ],
            EntryFetchGuard("http://localhost:8181"),
        )

    assert [url for url, _ in callbacks.publishers] == ["https://callbacks.example/report"]
    assert any(
        "Refused callback" in line and "OPAL_DATA_UPDATE_ALLOWED_HOSTS" in line
        for line in logs.text
    )


def test_both_lists_are_empty_by_default() -> None:
    assert opal_common_config.DATA_UPDATE_ALLOWED_HOSTS == []
    assert opal_common_config.DATA_UPDATE_ALLOWED_METHODS == []


@pytest.mark.asyncio
async def test_ip_addresses_match_in_any_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(monkeypatch, hosts=["[::1]", "10.0.0.1", "FE80::0:1"], local=True)

    fetched, refusals = await _apply(
        _updater(),
        _entry("http://[::1]/a", "/a"),
        _entry("http://[0:0::1]/b", "/b"),
        _entry("http://[::ffff:10.0.0.1]/c", "/c"),
        _entry("http://[fe80::1]/d", "/d"),
        _entry("http://010.0.0.1/e", "/e"),
        _entry("http://[::2]/f", "/f"),
    )

    assert fetched == [
        "http://[::1]/a",
        "http://[0:0::1]/b",
        "http://[::ffff:10.0.0.1]/c",
        "http://[fe80::1]/d",
    ]
    assert len(refusals) == 2


def test_local_addresses_are_refused_by_default() -> None:
    assert opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is False


def _policy_store_at(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", url)


@pytest.mark.asyncio
async def test_by_default_entries_on_local_addresses_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow(monkeypatch)
    _policy_store_at(monkeypatch, "http://opa:8181")
    updater = _updater()

    fetched, refusals = await _apply(
        updater,
        _entry("http://127.0.0.1:7000/policy-store/config", "/a"),
        _entry("http://localhost/data", "/b"),
        _entry("http://[::1]:8080/data", "/c"),
        _entry("http://169.254.169.254/latest/meta-data/iam/", "/d"),
        _entry("http://opa:8181/v1/data", "/e"),
        _entry("http://10.0.0.5/data", "/f"),
        _entry("https://api.example.com/data", "/g"),
    )

    assert fetched == ["http://10.0.0.5/data", "https://api.example.com/data"]
    assert len(refusals) == 5
    assert all("WARNING" in line for line in refusals)
    assert all(LOCAL_SETTING in line for line in refusals[:4])
    assert "OPAL_POLICY_STORE_URL" in refusals[4]
    reports = _entry_reports(updater)
    assert [(r.entry.dst_path, r.fetched) for r in reports] == [
        ("/a", False),
        ("/b", False),
        ("/c", False),
        ("/d", False),
        ("/e", False),
        ("/f", True),
        ("/g", True),
    ]


@pytest.mark.asyncio
async def test_with_the_opt_out_local_entries_are_fetched_but_not_the_policy_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow(monkeypatch, local=True)
    _policy_store_at(monkeypatch, "http://localhost:8181")

    fetched, refusals = await _apply(
        _updater(),
        _entry("http://127.0.0.1:9000/data", "/a"),
        _entry("http://localhost/data", "/b"),
        _entry("http://[::1]:8080/data", "/c"),
        _entry("http://169.254.169.254/latest/meta-data/iam/", "/d"),
        _entry("http://localhost:8181/v1/policies/injected", "/e"),
        _entry("http://127.0.0.1:8181/v1/data", "/f"),
    )

    assert fetched == [
        "http://127.0.0.1:9000/data",
        "http://localhost/data",
        "http://[::1]:8080/data",
        "http://169.254.169.254/latest/meta-data/iam/",
    ]
    assert len(refusals) == 2
    assert all("OPAL_POLICY_STORE_URL" in line for line in refusals)


@pytest.mark.asyncio
async def test_the_allowed_hosts_apply_on_top(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(monkeypatch, hosts=["127.0.0.1", "data.example"])

    fetched, refusals = await _apply(
        _updater(),
        _entry("http://127.0.0.1/data", "/a"),
        _entry("https://data.example/data", "/b"),
        _entry("http://10.0.0.5/data", "/c"),
    )

    assert fetched == ["https://data.example/data"]
    assert LOCAL_SETTING in refusals[0]
    assert "OPAL_DATA_UPDATE_ALLOWED_HOSTS" in refusals[1]

    _allow(monkeypatch, hosts=["127.0.0.1"], local=True)

    fetched, refusals = await _apply(
        _updater(),
        _entry("http://127.0.0.1/data", "/a"),
        _entry("http://localhost/data", "/b"),
    )

    assert fetched == ["http://127.0.0.1/data"]
    assert len(refusals) == 1
    assert "OPAL_DATA_UPDATE_ALLOWED_HOSTS" in refusals[0]


class _DataSource:
    def __init__(self) -> None:
        self.hits = 0
        app = web.Application()
        app.router.add_get("/data", self._data)
        self.server = TestServer(app)

    async def _data(self, _request: web.Request) -> web.Response:
        self.hits += 1
        return web.json_response({"fetched": True})


@pytest_asyncio.fixture
async def data_source() -> AsyncIterator[_DataSource]:
    source = _DataSource()
    await source.server.start_server()
    try:
        yield source
    finally:
        await source.server.close()


async def _reports_of_real_fetches(*entries: DataSourceEntry) -> list[DataEntryReport]:
    """Applies ``entries`` with the client's own fetcher, and returns its reports."""
    updater = _reporting_updater()
    await updater._data_fetcher.start()
    try:
        await _update(updater, *entries)
    finally:
        await updater._data_fetcher.stop()
    return _entry_reports(updater)


async def _fetch_for_real(*entries: DataSourceEntry) -> list[tuple[str, bool | None]]:
    """Applies ``entries`` with the client's own fetcher.

    Returns:
        Each entry's dst_path and whether it was fetched.
    """
    reports = await _reports_of_real_fetches(*entries)
    return [(r.entry.dst_path, r.fetched) for r in reports]


def _refusals(caplog: pytest.LogCaptureFixture) -> list[str]:
    """OPAL's warnings of a refused fetch.

    Not the RPC library's line for the connection that a refusal ended, which names only the
    error type: ``RPC connection failed (FetchTargetRefusedError)``.
    """
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.getMessage().startswith("Refused")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_an_entry_on_a_name_that_resolves_to_loopback(
    data_source: _DataSource, loopback_name: str, monkeypatch: pytest.MonkeyPatch, *, local: bool
) -> None:
    """The client's own fetcher checks the address it connects to.

    That is, a name the URL check cannot see through.
    """
    _allow(monkeypatch, local=local)
    url = f"http://{loopback_name}:{data_source.server.port}/data"

    reports = await _fetch_for_real(_entry(url, "/a"))

    assert reports == [("/a", local)]
    assert data_source.hits == (1 if local else 0)


@pytest.mark.asyncio
async def test_a_refused_fetch_fails_at_once_with_one_warning(
    data_source: _DataSource,
    loopback_name: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fetch the HTTP fetch provider refuses ends the client fetcher's wait at once.

    It ends the wait with the refusal, and is logged once, as a WARNING: no ERROR from the
    fetch worker, nor a timeout from the client's fetcher. The wait for a fetch, and the one
    before a second attempt, take an hour here.
    """
    _allow(monkeypatch)
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 3600)
    monkeypatch.setattr(
        opal_client_config, "DATA_UPDATER_CONN_RETRY", ConnRetryOptions(wait_time=3600)
    )
    url = f"http://{loopback_name}:{data_source.server.port}/data"

    async with DataFetcher(entry_guard=EntryFetchGuard("http://localhost:8181")) as fetcher:
        with (
            capture_logs() as logs,
            caplog.at_level(logging.DEBUG, "opal.fetcher"),
            pytest.raises(FetchTargetRefusedError) as refusal,
        ):
            async with asyncio.timeout(30):
                await fetcher.handle_url(url, config=None, data=None)

    assert data_source.hits == 0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"Refused to fetch {url}: {refusal.value}"]
    assert [r for r in caplog.records if r.levelno > logging.WARNING] == []
    levels = [json.loads(line)["record"]["level"]["name"] for line in logs.serialized]
    assert "ERROR" not in levels


@pytest.mark.asyncio
async def test_a_refused_fetch_logs_no_error_of_the_updaters_own(
    loopback_name: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The data updater reports an entry whose fetch the HTTP fetch provider refuses as not fetched.

    It does so without an ERROR and a traceback of its own for the refusal: the policy
    store's transaction log still records the failed entry, as it does any failed entry.
    """
    _allow(monkeypatch)
    url = f"http://{loopback_name}:9/data"

    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        [report] = await _reports_of_real_fetches(_entry(url, "/refused"))

    assert (report.fetched, report.saved) == (False, False)
    refusals = _refusals(caplog)
    assert len(refusals) == 1, refusals
    assert refusals[0].startswith(f"Refused to fetch {url}: ")
    records = [json.loads(line)["record"] for line in logs.serialized]
    errors = [r["message"] for r in records if r["level"]["no"] >= logging.ERROR]
    assert [e for e in errors if not e.startswith("OPA transaction failed")] == []
    assert [r["message"] for r in records if r["exception"]] == []


class _RpcMethods(RpcMethodsBase):
    async def get_data(self) -> dict[str, bool]:
        return {"fetched": True}


class _RpcSource:
    """An RPC data source on 127.0.0.1: the WebSocket connections it got."""

    def __init__(self) -> None:
        self.connections = 0
        self.port = 0
        app = FastAPI()
        WebsocketRPCEndpoint(_RpcMethods()).register_route(app, "/rpc")
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            self.connections += 1
        await self._app(scope, receive, send)


RPC_CONFIG = {
    "fetcher": "FastApiRpcFetchProvider",
    "rpc_method_name": "get_data",
    "rpc_arguments": {},
}


@pytest_asyncio.fixture
async def rpc_source() -> AsyncIterator[_RpcSource]:
    source = _RpcSource()
    server = uvicorn.Server(
        uvicorn.Config(
            source,
            host="127.0.0.1",
            port=0,
            log_config=None,
            log_level="warning",
            lifespan="off",
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                await task
                msg = "uvicorn stopped before it started serving"
                raise RuntimeError(msg)
            await asyncio.sleep(0.01)
        source.port = server.servers[0].sockets[0].getsockname()[1]
        yield source
    finally:
        server.should_exit = True
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_an_rpc_entry_on_a_name_that_resolves_to_loopback(
    rpc_source: _RpcSource,
    loopback_name: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    local: bool,
) -> None:
    """The RPC fetch provider checks the addresses a name resolves to, as the HTTP one does.

    No connection is opened to a refused one.
    """
    _allow(monkeypatch, local=local)
    url = f"ws://{loopback_name}:{rpc_source.port}/rpc"

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        reports = await _fetch_for_real(_entry(url, "/a", config=RPC_CONFIG))

    assert reports == [("/a", local)]
    assert rpc_source.connections == (1 if local else 0)
    refusals = _refusals(caplog)
    assert len(refusals) == (0 if local else 1)
    assert all(LOCAL_SETTING in line for line in refusals)


@pytest.mark.asyncio
async def test_an_rpc_entry_whose_name_resolves_to_loopback_only_to_connect(
    rpc_source: _RpcSource, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The connection looks the name up again.

    The address it connected to is checked too, before the opening handshake is sent.
    """
    _allow(monkeypatch)
    lookups: list[str] = []

    def getaddrinfo(
        host: bytes | str | None, port: bytes | str | int | None, *args: Any, **kwargs: Any
    ) -> _AddressInfo:
        name = host.decode() if isinstance(host, bytes) else host
        if name != "turns.example":
            return _real_getaddrinfo(host, port, *args, **kwargs)
        lookups.append(name)
        address = "10.0.0.5" if len(lookups) == 1 else "127.0.0.1"
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, int(port or 0)),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    url = f"ws://turns.example:{rpc_source.port}/rpc"

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        reports = await _fetch_for_real(_entry(url, "/a", config=RPC_CONFIG))

    assert reports == [("/a", False)]
    assert rpc_source.connections == 0
    assert len(lookups) == 2
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert "resolves to 127.0.0.1" in refusals[0]


@pytest_asyncio.fixture
async def policy_store() -> AsyncIterator[_DataSource]:
    """Another server on 127.0.0.1, standing for the policy store."""
    store = _DataSource()
    await store.server.start_server()
    try:
        yield store
    finally:
        await store.server.close()


@pytest.fixture
def stand_in(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """127.0.0.1 stands for a private address, with ``origin_not_local``.

    The private address is 10.0.0.5, which the policy store's name opa and another name for
    it, alias, resolve to, or the client's own address.
    """
    request.getfixturevalue("origin_not_local")

    def getaddrinfo(
        host: bytes | str | None, port: bytes | str | int | None, *args: Any, **kwargs: Any
    ) -> _AddressInfo:
        name = host.decode() if isinstance(host, bytes) else host
        if name in ("opa", "alias"):
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("127.0.0.1", int(port or 0)),
                )
            ]
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.usefixtures("stand_in")
async def test_an_entry_on_an_address_of_the_policy_stores_name_is_refused(
    data_source: _DataSource,
    policy_store: _DataSource,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    local: bool,
) -> None:
    _allow(monkeypatch, local=local)
    store_port = policy_store.server.port
    _policy_store_at(monkeypatch, f"http://opa:{store_port}")

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        reports = await _fetch_for_real(
            _entry(f"http://127.0.0.1:{store_port}/data", "/a"),
            _entry(f"http://alias:{store_port}/data", "/b"),
            _entry(f"http://127.0.0.1:{data_source.server.port}/data", "/c"),
        )

    assert reports == [("/a", False), ("/b", False), ("/c", True)]
    assert (policy_store.hits, data_source.hits) == (0, 1)
    refusals = _refusals(caplog)
    assert len(refusals) == 2
    assert all(STORE_SETTING in line for line in refusals)


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.usefixtures("stand_in")
async def test_an_entry_on_the_clients_own_address_on_the_policy_stores_port_is_refused(
    data_source: _DataSource,
    policy_store: _DataSource,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    local: bool,
) -> None:
    """The policy store is the inline engine, on localhost.

    The bind check reports 127.0.0.1 as this machine's own, as it would the client's own
    address, which reaches an engine that listens on every interface.
    """
    _allow(monkeypatch, local=local)
    store_port = policy_store.server.port
    _policy_store_at(monkeypatch, f"http://localhost:{store_port}")

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        reports = await _fetch_for_real(
            _entry(f"http://127.0.0.1:{store_port}/data", "/a"),
            _entry(f"http://127.0.0.1:{data_source.server.port}/data", "/b"),
        )

    assert reports == [("/a", False), ("/b", True)]
    assert (policy_store.hits, data_source.hits) == (0, 1)
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert STORE_SETTING in refusals[0]


class _Hooks:
    """Callback receivers on 127.0.0.1: the requests each path gets."""

    def __init__(self) -> None:
        self.hits: dict[str, int] = {}
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._hook)
        self.server = TestServer(app, host="127.0.0.1")

    async def _hook(self, request: web.Request) -> web.Response:
        key = f"{request.method} {request.path}"
        self.hits[key] = self.hits.get(key, 0) + 1
        return web.json_response({})


@pytest_asyncio.fixture
async def hooks() -> AsyncIterator[_Hooks]:
    receiver = _Hooks()
    await receiver.server.start_server()
    try:
        yield receiver
    finally:
        await receiver.server.close()


@pytest_asyncio.fixture
async def store_hooks() -> AsyncIterator[_Hooks]:
    """A receiver on 127.0.0.1, standing for the policy store."""
    receiver = _Hooks()
    await receiver.server.start_server()
    try:
        yield receiver
    finally:
        await receiver.server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_a_message_callback_is_held_to_the_entries_rules(
    hooks: _Hooks,
    store_hooks: _Hooks,
    loopback_name: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    local: bool,
) -> None:
    """Which of a message's callbacks are sent, by default and with the opt-out.

    A message's callback on 127.0.0.1, on a name that resolves to it, or on the policy store
    (DELETE on its policy API) is not sent by default; with the opt-out only the policy
    store's is not.

    The update is applied, and the client's default callback, on
    localhost, is sent each time, also when the message names it.
    """
    _allow(monkeypatch, local=local)
    _policy_store_at(monkeypatch, f"http://localhost:{store_hooks.server.port}")
    monkeypatch.setattr(
        opal_client_config,
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig(method="post", process_data=False),
    )
    port = hooks.server.port
    default_url = f"http://localhost:{port}/default"
    store = MockPolicyStoreClient()
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=store,
        data_topics=[TOPIC],
        should_send_reports=True,
        callbacks_register=CallbacksRegister([default_url]),
    )
    callbacks = [
        f"http://127.0.0.1:{port}/loopback",
        f"http://{loopback_name}:{port}/resolves-to-loopback",
        (
            f"http://localhost:{store_hooks.server.port}/v1/policies/p",
            HttpFetcherConfig(method="delete"),
        ),
        default_url,
    ]
    update = DataUpdate(
        entries=[_entry("", "/x", data={"applied": True})],
        callback=UpdateCallback(callbacks=callbacks),
    )

    await updater._callbacks_reporter.start()
    try:
        with capture_logs() as logs:
            await updater._update_policy_data(update)
            await updater._tasks.shutdown()
    finally:
        await updater._callbacks_reporter.stop()

    assert await store.get_data("/x") == {"applied": True}
    sent = {"POST /default": 2}
    if local:
        sent |= {"POST /loopback": 1, "POST /resolves-to-loopback": 1}
    assert (hooks.hits, store_hooks.hits) == (sent, {})
    refusals = [line for line in logs.text if "Refused callback" in line]
    assert len(refusals) == (1 if local else 2)
    assert (STORE_SETTING if local else LOCAL_SETTING) in refusals[-1]


def _allow_providers(monkeypatch: pytest.MonkeyPatch, *providers: str) -> None:
    monkeypatch.setattr(opal_client_config, "DATA_UPDATE_FETCH_PROVIDERS", list(providers))


def test_the_default_allows_any_provider() -> None:
    assert opal_client_config.DATA_UPDATE_FETCH_PROVIDERS == []


@pytest.mark.asyncio
async def test_by_default_any_provider_may_be_chosen(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_providers(monkeypatch)

    fetched, refusals = await _apply(
        _updater(), _entry("ws://rpc.example/rpc", "/rpc", config=RPC_CONFIG)
    )

    assert fetched == ["ws://rpc.example/rpc"]
    assert refusals == []


@pytest.mark.asyncio
async def test_an_entry_naming_a_provider_not_listed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_providers(monkeypatch, "HttpFetchProvider")
    updater = _updater({"value": 1})
    store = updater._policy_store
    assert isinstance(store, MockPolicyStoreClient)

    fetched, refusals = await _apply(
        updater,
        _entry("ws://rpc.example/rpc", "/rpc", config=RPC_CONFIG),
        _entry("https://data.example/users", "/users"),
        _entry(
            "",
            "/inline",
            config={"fetcher": "FastApiRpcFetchProvider"},
            data={"inline": True},
        ),
    )

    assert fetched == ["https://data.example/users"]
    assert store._data == {"/users": {"value": 1}, "/inline": {"inline": True}}
    assert len(refusals) == 1
    assert "WARNING" in refusals[0]
    assert "FastApiRpcFetchProvider" in refusals[0]
    assert "OPAL_DATA_UPDATE_FETCH_PROVIDERS" in refusals[0]
    reports = _entry_reports(updater)
    assert [(r.entry.dst_path, r.fetched, r.saved) for r in reports] == [
        ("/rpc", False, False),
        ("/users", True, True),
        ("/inline", True, True),
    ]


@pytest.mark.asyncio
async def test_an_entry_naming_no_provider_uses_the_http_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_providers(monkeypatch, "MyProvider")

    fetched, refusals = await _apply(
        _updater(),
        _entry("https://data.example/users", "/users"),
        _entry("https://data.example/mine", "/mine", config={"fetcher": "MyProvider"}),
    )

    assert fetched == ["https://data.example/mine"]
    assert len(refusals) == 1
    assert "'HttpFetchProvider'" in refusals[0]


def test_by_default_message_callbacks_may_name_any_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_providers(monkeypatch)
    rpc_config = HttpFetcherConfig(fetcher="FastApiRpcFetchProvider")

    callbacks = CallbacksRegister().normalize_message_callbacks(
        [("ws://callbacks.example/rpc", rpc_config)],
        EntryFetchGuard("http://localhost:8181"),
    )

    assert [url for url, _ in callbacks.publishers] == ["ws://callbacks.example/rpc"]


def test_a_message_callback_naming_a_provider_not_listed_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_providers(monkeypatch, "HttpFetchProvider")
    rpc_config = HttpFetcherConfig(fetcher="FastApiRpcFetchProvider")

    with capture_logs() as logs:
        callbacks = CallbacksRegister().normalize_message_callbacks(
            [
                "https://callbacks.example/plain",
                ("https://callbacks.example/http", HttpFetcherConfig()),
                ("ws://callbacks.example/rpc", rpc_config),
            ],
            EntryFetchGuard("http://localhost:8181"),
        )

    assert [url for url, _ in callbacks.publishers] == [
        "https://callbacks.example/plain",
        "https://callbacks.example/http",
    ]
    refusals = [line for line in logs.text if "Refused callback" in line]
    assert len(refusals) == 1
    assert "ws://callbacks.example/rpc" in refusals[0]
