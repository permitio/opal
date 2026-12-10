"""Where data source entries may fetch from.

By default an entry whose host is, or resolves to, a loopback, link-local,
0.0.0.0/8 or cloud metadata address, or the name localhost, is refused with
a WARNING that names OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES, not fetched and
reported as not fetched; private and public addresses are fetched.
OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES=true allows local addresses, but an
entry on the policy store's host and port (OPAL_POLICY_STORE_URL) is refused
whatever it says.

OPAL_DATA_UPDATE_ALLOWED_HOSTS and OPAL_DATA_UPDATE_ALLOWED_METHODS apply on
top, and are empty by default: any other host, any method. With hosts listed,
an entry whose URL's host is not one of them (case aside, port not looked at)
is refused the same way, and a callback a data update message names on
another host is dropped with a WARNING. A URL whose host the HTTP libraries
could read differently is refused too. With methods listed, an entry whose
fetch method is not one of them is refused the same way. Entries with inline
data fetch nothing and are applied as before.
"""

import socket
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.callbacks.register import CallbacksRegister
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.redaction_fixtures import capture_logs

TOPIC = "policy_data"
LOCAL_SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
_real_getaddrinfo = socket.getaddrinfo


def _allow(monkeypatch, hosts=(), methods=(), local=False):
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOWED_HOSTS", list(hosts), raising=False
    )
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOWED_METHODS", list(methods), raising=False
    )
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", local, raising=False
    )


def _updater() -> DataUpdater:
    async def handle_url(url, config, data):
        return data if data is not None else {"fetched": url}

    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(side_effect=handle_url)
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_fetcher=fetcher,
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    updater._send_reports = AsyncMock()
    return updater


async def _apply(updater: DataUpdater, *entries):
    with capture_logs() as logs:
        await updater._update_policy_data(DataUpdate(entries=list(entries)))
    fetched = [
        call.kwargs["url"]
        for call in updater._data_fetcher.handle_url.await_args_list
        if call.kwargs["data"] is None
    ]
    refusals = [line for line in logs.text if "Refused data entry" in line]
    return fetched, refusals


def _entry(url, dst_path="/x", config=None, data=None):
    return DataSourceEntry(
        url=url, topics=[TOPIC], dst_path=dst_path, config=config, data=data
    )


@pytest.mark.asyncio
async def test_by_default_any_host_and_method_may_be_fetched(monkeypatch):
    _allow(monkeypatch)

    fetched, refusals = await _apply(
        _updater(),
        _entry("https://any.example/data", config={"method": "put"}),
    )

    assert fetched == ["https://any.example/data"]
    assert refusals == []


@pytest.mark.asyncio
async def test_an_entry_on_a_host_not_listed_is_refused(monkeypatch):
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
    reports = updater._send_reports.await_args.args[0]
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
async def test_an_entry_with_a_method_not_listed_is_refused(monkeypatch):
    _allow(monkeypatch, methods=["GET"])

    fetched, refusals = await _apply(
        _updater(),
        _entry("https://data.example/put", "/a", config={"method": "put"}),
        _entry("https://data.example/get", "/b", config={"method": "get"}),
        _entry("https://data.example/default", "/c"),
    )

    assert fetched == ["https://data.example/get", "https://data.example/default"]
    assert len(refusals) == 1
    assert "'put'" in refusals[0] and "OPAL_DATA_UPDATE_ALLOWED_METHODS" in refusals[0]


def test_a_message_callback_on_a_host_not_listed_is_dropped(monkeypatch):
    _allow(monkeypatch, hosts=["callbacks.example"])

    with capture_logs() as logs:
        callbacks = CallbacksRegister().normalize_message_callbacks(
            [
                "https://callbacks.example/report",
                ("https://other.example/collect", HttpFetcherConfig()),
            ]
        )

    assert [url for url, _ in callbacks] == ["https://callbacks.example/report"]
    assert any(
        "Refused callback" in line and "OPAL_DATA_UPDATE_ALLOWED_HOSTS" in line
        for line in logs.text
    )


def test_both_lists_are_empty_by_default():
    assert opal_common_config.DATA_UPDATE_ALLOWED_HOSTS == []
    assert opal_common_config.DATA_UPDATE_ALLOWED_METHODS == []


@pytest.mark.asyncio
async def test_ip_addresses_match_in_any_spelling(monkeypatch):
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


def test_local_addresses_are_refused_by_default():
    assert opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is False


def _policy_store_at(monkeypatch, url):
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", url)


@pytest.mark.asyncio
async def test_by_default_entries_on_local_addresses_are_refused(monkeypatch):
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
    reports = updater._send_reports.await_args.args[0]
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
    monkeypatch,
):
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
async def test_the_allowed_hosts_apply_on_top(monkeypatch):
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
    def __init__(self):
        self.hits = 0
        app = web.Application()
        app.router.add_get("/data", self._data)
        self.server = TestServer(app)

    async def _data(self, request):
        self.hits += 1
        return web.json_response({"fetched": True})


@pytest_asyncio.fixture
async def data_source():
    source = _DataSource()
    await source.server.start_server()
    try:
        yield source
    finally:
        await source.server.close()


@pytest.fixture
def loopback_name(monkeypatch):
    """data.example resolves to 127.0.0.1."""

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name == "data.example":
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
    return "data.example"


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_an_entry_on_a_name_that_resolves_to_loopback(
    data_source, loopback_name, monkeypatch, local
):
    """The client's own fetcher checks the address it connects to: a name the
    URL check cannot see through."""
    _allow(monkeypatch, local=local)
    # a refused fetch ends the wait for its result only at this timeout
    monkeypatch.setattr(opal_common_config, "FETCHING_CALLBACK_TIMEOUT", 1)
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    updater._send_reports = AsyncMock()
    url = f"http://{loopback_name}:{data_source.server.port}/data"

    await updater._data_fetcher.start()
    try:
        await updater._update_policy_data(DataUpdate(entries=[_entry(url, "/a")]))
    finally:
        await updater._data_fetcher.stop()

    reports = updater._send_reports.await_args.args[0]
    assert [r.fetched for r in reports] == [local]
    assert data_source.hits == (1 if local else 0)
