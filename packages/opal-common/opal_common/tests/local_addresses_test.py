"""Data source entries may not make OPAL client fetch from its own host or link.

By default a data source entry, and each redirect its fetch follows, is
refused when its host is, or resolves to, a loopback, link-local, 0.0.0.0/8
or cloud metadata address, or the name localhost: the rules the server's
scope sources follow (opal_common.local_addresses). Private ranges stay
allowed. OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES=true allows local addresses;
the policy store's own host and port are refused whatever it says.

The HTTP fetch provider checks the address it connects to, with aiohttp and
with httpx, so a name that resolves to a local address is refused before a
request is sent. A request through a proxy is checked as written only (the
proxy resolves the name). A fetch without an entry guard, such as a
callback's, is not checked. A refusal is not retried, and logs one WARNING.
"""

import logging
import socket

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher import fetch_targets
from opal_common.fetcher.fetch_targets import EntryFetchGuard, FetchTargetRefusedError
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from opal_common.local_addresses import is_local_host
from tenacity import stop_after_attempt

SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
STORE_SETTING = "OPAL_POLICY_STORE_URL"
_real_getaddrinfo = socket.getaddrinfo


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "ip6-localhost",
        "ip6-loopback",
        "api.localhost",
        "127.0.0.1",
        "127.255.0.9",
        "127.1",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "0.0.0.0",
        "0.1.2.3",
        "::",
        "169.254.169.254",
        "169.254.0.1",
        "fe80::1",
        "100.100.100.200",
        "fd00:ec2::254",
    ],
)
def test_a_host_on_this_machine_or_its_link_is_local(host):
    assert is_local_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "fd00::1",
        "8.8.8.8",
        "2001:4860:4860::8888",
        "example.com",
        "localhost.example.com",
        "notlocalhost",
    ],
)
def test_private_and_public_hosts_are_not_local(host):
    assert not is_local_host(host)


def _allow_local(monkeypatch, allowed: bool):
    monkeypatch.setattr(
        opal_common_config,
        "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES",
        allowed,
        raising=False,
    )


def test_local_addresses_are_refused_by_default():
    assert opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is False


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/data",
        "http://localhost:8000/data",
        "http://LOCALHOST./data",
        "https://api.localhost/data",
        "http://[::1]/data",
        "http://[::ffff:127.0.0.1]/data",
        "http://[fe80::1%25eth0]/data",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://0.0.0.0:7000/",
    ],
)
def test_an_entry_on_a_local_address_is_refused_by_default(monkeypatch, url):
    _allow_local(monkeypatch, False)

    refusal = EntryFetchGuard("http://opa:8181").refused_url(url)

    assert refusal is not None and SETTING in refusal


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/data",
        "http://172.16.0.1:8181/data",
        "http://192.168.1.10/data",
        "https://api.example.com/data",
        "http://8.8.8.8/data",
    ],
)
def test_an_entry_on_a_private_or_public_address_is_allowed(monkeypatch, url):
    _allow_local(monkeypatch, False)

    assert EntryFetchGuard("http://localhost:8181").refused_url(url) is None


def test_with_the_opt_out_local_entries_are_allowed_but_not_the_policy_stores(
    monkeypatch,
):
    _allow_local(monkeypatch, True)
    guard = EntryFetchGuard("http://localhost:8181")

    for url in (
        "http://127.0.0.1/data",
        "http://localhost:8182/data",
        "http://[::1]:7000/data",
        "http://169.254.169.254/latest/meta-data/",
    ):
        assert guard.refused_url(url) is None, url
    for url in (
        "http://localhost:8181/v1/data",
        "http://LOCALHOST:8181/v1/policies/x",
        "http://127.0.0.1:8181/v1/data",
        "http://[::1]:8181/v1/data",
        "http://0.0.0.0:8181/v1/data",
    ):
        refusal = guard.refused_url(url)
        assert refusal is not None and STORE_SETTING in refusal, url


@pytest.mark.parametrize("allow_local", [False, True])
def test_a_policy_store_on_a_name_is_refused_on_its_port(monkeypatch, allow_local):
    _allow_local(monkeypatch, allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    assert STORE_SETTING in guard.refused_url("http://opa:8181/v1/data")
    assert STORE_SETTING in guard.refused_url("http://OPA.:8181/v1/data")
    assert guard.refused_url("http://opa:8182/v1/data") is None
    assert guard.refused_url("http://other:8181/v1/data") is None


def test_a_policy_store_url_without_a_port_has_its_schemes(monkeypatch):
    _allow_local(monkeypatch, True)
    guard = EntryFetchGuard("https://opa.internal")

    assert guard.refused_url("https://opa.internal/v1/data") is not None
    assert guard.refused_url("http://opa.internal:443/v1/data") is not None
    assert guard.refused_url("http://opa.internal/v1/data") is None


def test_an_address_check_refuses_what_the_url_check_does(monkeypatch):
    _allow_local(monkeypatch, False)
    guard = EntryFetchGuard("http://localhost:8181")

    assert SETTING in guard.refused_addresses("data.example", 80, ["127.0.0.1"])
    assert SETTING in guard.refused_addresses(
        "data.example", 80, ["10.0.0.5", "169.254.169.254"]
    )
    assert SETTING in guard.refused_addresses("data.example", 80, ["fe80::1%eth0"])
    assert guard.refused_addresses("data.example", 80, ["10.0.0.5"]) is None

    _allow_local(monkeypatch, True)
    assert guard.refused_addresses("data.example", 80, ["127.0.0.1"]) is None
    assert STORE_SETTING in guard.refused_addresses("data.example", 8181, ["127.0.0.1"])


# The HTTP fetch provider


class Served:
    """A data source on 127.0.0.1, which also redirects (/redirect?to=)."""

    def __init__(self):
        self.hits = 0
        app = web.Application()
        app.router.add_get("/data", self._data)
        app.router.add_get("/redirect", self._redirect)
        self.server = TestServer(app)

    @property
    def port(self) -> int:
        return self.server.port

    async def _data(self, request):
        self.hits += 1
        return web.json_response({"ok": True})

    async def _redirect(self, request):
        return web.Response(status=307, headers={"Location": request.query["to"]})


@pytest_asyncio.fixture
async def served():
    served = Served()
    await served.server.start_server()
    try:
        yield served
    finally:
        await served.server.close()


@pytest.fixture
def names(monkeypatch):
    """Host names answered with the addresses the test gives them."""
    answers = {}

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in answers:
            return _real_getaddrinfo(host, port, family, type, proto, flags)
        found = []
        for address in answers[name]:
            is_v6 = ":" in address
            address_family = socket.AF_INET6 if is_v6 else socket.AF_INET
            if family not in (0, socket.AF_UNSPEC, address_family):
                continue
            port_number = int(port or 0)
            sockaddr = (address, port_number, 0, 0) if is_v6 else (address, port_number)
            found.append(
                (address_family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)
            )
        if not found:
            raise socket.gaierror(socket.EAI_NONAME, "no address")
        return found

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return answers


@pytest.fixture(params=["aiohttp", "httpx"])
def client(request, monkeypatch):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param
    )
    for variable in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(variable, raising=False)
    return request.param


async def _fetch(url: str, guard=None):
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=HttpFetcherConfig()))
    provider.set_entry_guard(guard)
    provider.set_retry_config({"stop": stop_after_attempt(3), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


def _refusals(caplog):
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "Refused" in record.getMessage()
    ]


@pytest.mark.asyncio
async def test_a_name_that_resolves_to_loopback_is_refused_by_default(
    client, served, names, monkeypatch, caplog
):
    _allow_local(monkeypatch, False)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard("http://localhost:8181")

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        with pytest.raises(FetchTargetRefusedError, match=SETTING):
            await _fetch(f"http://data.example:{served.port}/data", guard)

    assert served.hits == 0
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert SETTING in refusals[0].getMessage()


@pytest.mark.asyncio
async def test_with_the_opt_out_a_name_that_resolves_to_loopback_is_fetched(
    client, served, names, monkeypatch
):
    _allow_local(monkeypatch, True)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard("http://localhost:8181")

    assert await _fetch(f"http://data.example:{served.port}/data", guard) == {
        "ok": True
    }
    assert served.hits == 1


@pytest.mark.asyncio
async def test_a_name_that_resolves_to_the_metadata_address_is_refused(
    client, names, monkeypatch
):
    _allow_local(monkeypatch, False)
    names["metadata.example"] = ["169.254.169.254"]

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            "http://metadata.example/latest/meta-data/",
            EntryFetchGuard("http://localhost:8181"),
        )


@pytest.mark.asyncio
async def test_an_address_as_written_is_refused_before_it_is_reached(
    client, served, monkeypatch
):
    _allow_local(monkeypatch, False)

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            f"http://127.0.0.1:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
async def test_with_the_opt_out_a_name_on_the_policy_stores_address_is_refused(
    client, served, names, monkeypatch
):
    _allow_local(monkeypatch, True)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://localhost:{served.port}")

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"http://data.example:{served.port}/data", guard)

    assert served.hits == 0


@pytest.mark.asyncio
async def test_a_fetch_without_an_entry_guard_is_not_checked(
    client, served, names, monkeypatch
):
    _allow_local(monkeypatch, False)
    names["callback.example"] = ["127.0.0.1"]

    assert await _fetch(f"http://callback.example:{served.port}/data") == {"ok": True}
    assert served.hits == 1


@pytest.mark.asyncio
async def test_a_request_through_a_proxy_is_checked_as_written(
    client, served, names, monkeypatch
):
    """The proxy is on a name that resolves to loopback: it is not refused,
    as the address connected to is the proxy's, not the entry's."""
    _allow_local(monkeypatch, False)
    names["proxy.example"] = ["127.0.0.1"]
    monkeypatch.setenv("HTTP_PROXY", f"http://proxy.example:{served.port}")
    guard = EntryFetchGuard("http://opa:8181")

    assert await _fetch("http://data.example/data", guard) == {"ok": True}
    assert served.hits == 1

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch("http://localhost/data", guard)
    assert served.hits == 1


@pytest.fixture
def origin_not_local(monkeypatch):
    """127.0.0.1, which the test server is on, counts as not local, so that a
    fetch can start there and be redirected; every other local host still
    counts."""
    is_local = fetch_targets.is_local_host
    monkeypatch.setattr(
        fetch_targets,
        "is_local_host",
        lambda host: host != "127.0.0.1" and is_local(host),
    )


@pytest.mark.asyncio
async def test_a_redirect_to_a_local_address_is_refused(
    served, names, origin_not_local, monkeypatch, caplog
):
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, False)
    names["metadata.example"] = ["169.254.169.254"]
    guard = EntryFetchGuard("http://opa:8181")
    start = f"http://127.0.0.1:{served.port}/redirect?to="

    assert await _fetch(f"{start}http://127.0.0.1:{served.port}/data", guard) == {
        "ok": True
    }
    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        with pytest.raises(FetchTargetRefusedError, match=SETTING):
            await _fetch(f"{start}http://localhost:{served.port}/data", guard)
        with pytest.raises(FetchTargetRefusedError, match=SETTING):
            await _fetch(f"{start}http://metadata.example/latest/meta-data/", guard)

    assert served.hits == 1
    assert len(_refusals(caplog)) == 2


@pytest_asyncio.fixture
async def store():
    """Another server on 127.0.0.1, standing for the policy store."""
    store = Served()
    await store.server.start_server()
    try:
        yield store
    finally:
        await store.server.close()


@pytest.mark.asyncio
async def test_with_the_opt_out_a_redirect_to_the_policy_store_is_refused(
    served, store, monkeypatch
):
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, True)
    guard = EntryFetchGuard(f"http://localhost:{store.port}")
    start = f"http://127.0.0.1:{served.port}/redirect?to="

    assert await _fetch(f"{start}http://127.0.0.1:{served.port}/data", guard) == {
        "ok": True
    }
    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"{start}http://localhost:{store.port}/data", guard)

    assert (served.hits, store.hits) == (1, 0)
