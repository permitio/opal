"""Data source entries may not make OPAL client fetch from its own host or link.

By default a data source entry, and each redirect its fetch follows, is
refused when its host is, or resolves to, a loopback, link-local, 0.0.0.0/8
or cloud metadata address, or the name localhost: the rules the server's
scope sources follow (opal_common.local_addresses). Private ranges stay
allowed. OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES=true allows local addresses;
the policy store is refused on its port whatever it says: its host as
written, an address that host resolves to when the fetch connects (a lookup
made only for a fetch on that port; one that fails refuses the fetch), and,
for a policy store on this machine, a local address or one of the machine's
own (an address a socket here can bind to). So is a host written as an IPv6
address that Python's ipaddress cannot read, whatever the setting says.

The HTTP fetch provider checks the address it connects to, with aiohttp and
with httpx, so a name that resolves to a local address is refused before a
request is sent. A request through a proxy is checked as written only (the
proxy resolves the name). A fetch without an entry guard, such as one of
the client's own callbacks, is not checked. A refusal is not retried, and
logs one WARNING.
"""

import errno
import logging
import socket
from typing import Never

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
from opal_common.local_addresses import is_local_host, is_own_address
from tenacity import stop_after_attempt

SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
STORE_SETTING = "OPAL_POLICY_STORE_URL"
UNREADABLE = "OPAL cannot read"
# Written as an IPv6 address, which Python's ipaddress does not read (leading
# zeros in its IPv4 part).
UNREADABLE_LOOPBACK = "::ffff:127.000.000.001"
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
        "fd20:ce::254",
        "fd00:c1::a9fe:a9fe",
        "168.63.129.16",
        "::ffff:168.63.129.16",
        "2822734096",
        # The EKS Pod Identity Agent, over IPv6.
        "fd00:ec2::23",
        # A local IPv4 address in an IPv6 address that carries it: NAT64's
        # well-known prefix (RFC 6052), 6to4 and IPv4-compatible.
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b::6464:64c8",
        "2002:7f00:1::",
        "2002:a9fe:a9fe::",
        "::7f00:1",
        "::169.254.169.254",
    ],
)
def test_a_host_on_this_machine_or_its_link_is_local(host) -> None:
    assert is_local_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "fd00::1",
        "fd20:ce::253",
        "168.63.129.15",
        "168.63.129.17",
        "8.8.8.8",
        "2001:4860:4860::8888",
        "fd00:ec2::24",
        "64:ff9b::808:808",
        "64:ff9b::a00:5",
        "2002:808:808::",
        "::808:808",
        "example.com",
        "localhost.example.com",
        "notlocalhost",
    ],
)
def test_private_and_public_hosts_are_not_local(host) -> None:
    assert not is_local_host(host)


def test_an_address_a_socket_here_can_bind_to_is_this_machines_own() -> None:
    assert is_own_address("127.0.0.1")


@pytest.mark.parametrize("address", ["192.0.2.1", "2001:db8::1"])
def test_an_address_of_no_interface_here_is_not_this_machines_own(address) -> None:
    """Documentation addresses (RFC 5737, RFC 3849), which no machine has."""
    assert not is_own_address(address)


def test_the_address_this_machine_sends_from_is_its_own() -> None:
    """A UDP connect only picks the route and source address; nothing is
    sent.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        pytest.skip("this machine has no route to an address off it")

    assert not is_local_host(address)
    assert is_own_address(address)


def test_a_bind_check_that_cannot_tell_raises(monkeypatch) -> None:
    def no_sockets(*args, **kwargs) -> Never:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(socket, "socket", no_sockets)

    with pytest.raises(PermissionError):
        is_own_address("10.0.0.9")


def _allow_local(monkeypatch, allowed: bool) -> None:
    monkeypatch.setattr(
        opal_common_config,
        "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES",
        allowed,
        raising=False,
    )


def test_local_addresses_are_refused_by_default() -> None:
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
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[fd20:ce::254]/computeMetadata/v1/",
        "http://[fd00:c1::a9fe:a9fe]/opc/v2/instance/",
        "http://[fd00:ec2::23]/v1/credentials",
        "http://[64:ff9b::a9fe:a9fe]/latest/meta-data/",
        "http://168.63.129.16/data",
        "http://0.0.0.0:7000/",
    ],
)
def test_an_entry_on_a_local_address_is_refused_by_default(monkeypatch, url) -> None:
    _allow_local(monkeypatch, False)

    refusal = EntryFetchGuard("http://opa:8181").refused_url(url)

    assert refusal is not None
    assert SETTING in refusal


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
def test_an_entry_on_a_private_or_public_address_is_allowed(monkeypatch, url) -> None:
    _allow_local(monkeypatch, False)

    assert EntryFetchGuard("http://localhost:8181").refused_url(url) is None


def test_with_the_opt_out_local_entries_are_allowed_but_not_the_policy_stores(
    monkeypatch,
) -> None:
    _allow_local(monkeypatch, True)
    guard = EntryFetchGuard("http://localhost:8181")

    for url in (
        "http://127.0.0.1/data",
        "http://localhost:8182/data",
        "http://[::1]:7000/data",
        "http://169.254.169.254/latest/meta-data/",
        "http://168.63.129.16/data",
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
def test_a_policy_store_on_a_name_is_refused_on_its_port(monkeypatch, allow_local) -> None:
    _allow_local(monkeypatch, allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    assert STORE_SETTING in guard.refused_url("http://opa:8181/v1/data")
    assert STORE_SETTING in guard.refused_url("http://OPA.:8181/v1/data")
    assert guard.refused_url("http://opa:8182/v1/data") is None
    assert guard.refused_url("http://other:8181/v1/data") is None


def test_a_policy_store_url_without_a_port_has_its_schemes(monkeypatch) -> None:
    _allow_local(monkeypatch, True)
    guard = EntryFetchGuard("https://opa.internal")

    assert guard.refused_url("https://opa.internal/v1/data") is not None
    assert guard.refused_url("http://opa.internal:443/v1/data") is not None
    assert guard.refused_url("http://opa.internal/v1/data") is None


@pytest.mark.parametrize("allow_local", [False, True])
def test_an_entry_on_an_ipv6_address_opal_cannot_read_is_refused(monkeypatch, allow_local) -> None:
    """Refused whatever the address such a host might reach (local, private
    or the policy store's), as which one it is cannot be checked.
    """
    _allow_local(monkeypatch, allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    for url in (
        f"http://[{UNREADABLE_LOOPBACK}]:8000/data",
        "http://[::ffff:10.000.000.005]/data",
        "http://[0::ffff:010.0.0.5%25eth0]:8181/data",
    ):
        refusal = guard.refused_url(url)
        assert refusal is not None and UNREADABLE in refusal, url


async def _refusal(guard, host, port, addresses) -> str:
    refusal = await guard.refused_addresses(host, port, addresses)
    assert refusal is not None, (host, port, addresses)
    return refusal


@pytest.mark.asyncio
async def test_an_address_check_refuses_what_the_url_check_does(monkeypatch) -> None:
    _allow_local(monkeypatch, False)
    guard = EntryFetchGuard("http://localhost:8181")

    assert SETTING in await _refusal(guard, "data.example", 80, ["127.0.0.1"])
    assert SETTING in await _refusal(guard, "data.example", 80, ["10.0.0.5", "169.254.169.254"])
    assert SETTING in await _refusal(guard, "data.example", 80, ["fe80::1%eth0"])
    assert SETTING in await _refusal(guard, "data.example", 80, ["168.63.129.16"])
    assert await guard.refused_addresses("data.example", 80, ["10.0.0.5"]) is None

    _allow_local(monkeypatch, True)
    assert await guard.refused_addresses("data.example", 80, ["127.0.0.1"]) is None
    assert await guard.refused_addresses("data.example", 80, ["168.63.129.16"]) is None
    assert STORE_SETTING in await _refusal(guard, "data.example", 8181, ["127.0.0.1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_an_address_opal_cannot_read_is_refused(monkeypatch, allow_local) -> None:
    _allow_local(monkeypatch, allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    refusal = await _refusal(guard, UNREADABLE_LOOPBACK, 8000, [UNREADABLE_LOOPBACK])

    assert UNREADABLE in refusal


class Names(dict):
    """Host names answered with the addresses the test gives them, or, for a
    name given a function, with what it returns at each lookup; a name given
    none does not resolve. ``asked`` lists every name looked up.
    """

    def __init__(self) -> None:
        super().__init__()
        self.asked = []


@pytest.fixture
def names(monkeypatch):
    answers = Names()

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host
        answers.asked.append(name)
        if name not in answers:
            return _real_getaddrinfo(host, port, family, type, proto, flags)
        answer = answers[name]
        found = []
        for address in answer() if callable(answer) else answer:
            is_v6 = ":" in address
            address_family = socket.AF_INET6 if is_v6 else socket.AF_INET
            if family not in (0, socket.AF_UNSPEC, address_family):
                continue
            port_number = int(port or 0)
            sockaddr = (address, port_number, 0, 0) if is_v6 else (address, port_number)
            found.append((address_family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
        if not found:
            raise socket.gaierror(socket.EAI_NONAME, "no address")
        return found

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return answers


def _lookups(*answers):
    """Answers for a name, one per lookup, the last one from then on."""
    pending = list(answers)

    def answer():
        return pending.pop(0) if len(pending) > 1 else pending[0]

    return answer


@pytest.fixture
def own(monkeypatch):
    """The addresses the test adds are this machine's own, as the bind check
    would report them; no other address is.
    """
    addresses = set()
    monkeypatch.setattr(fetch_targets, "is_own_address", lambda address: address in addresses)
    return addresses


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_a_policy_store_on_a_name_is_refused_on_the_addresses_it_resolves_to(
    monkeypatch, names, allow_local
) -> None:
    _allow_local(monkeypatch, allow_local)
    names["opa"] = ["10.0.0.5"]
    guard = EntryFetchGuard("http://opa:8181")

    assert STORE_SETTING in await _refusal(guard, "10.0.0.5", 8181, ["10.0.0.5"])
    assert STORE_SETTING in await _refusal(guard, "alias", 8181, ["10.0.0.6", "10.0.0.5"])
    assert await guard.refused_addresses("10.0.0.5", 9000, ["10.0.0.5"]) is None
    assert await guard.refused_addresses("other", 8181, ["10.0.0.6"]) is None


@pytest.mark.asyncio
async def test_the_policy_store_is_looked_up_only_for_a_fetch_on_its_port(
    monkeypatch, names
) -> None:
    _allow_local(monkeypatch, False)
    names["opa"] = ["10.0.0.5"]
    guard = EntryFetchGuard("http://opa:8181")

    assert await guard.refused_addresses("data.example", 9000, ["10.0.0.5"]) is None
    assert names.asked == []

    assert await guard.refused_addresses("data.example", 8181, ["10.0.0.6"]) is None
    assert names.asked == ["opa"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_when_the_policy_stores_name_does_not_resolve_its_port_is_refused(
    monkeypatch, names, allow_local
) -> None:
    _allow_local(monkeypatch, allow_local)
    names["opa"] = []
    guard = EntryFetchGuard("http://opa:8181")

    refusal = await _refusal(guard, "data.example", 8181, ["10.0.0.6"])

    assert STORE_SETTING in refusal
    assert "'opa'" in refusal
    assert "could not be looked up" in refusal
    assert await guard.refused_addresses("data.example", 9000, ["10.0.0.6"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_a_policy_store_on_this_machine_is_refused_on_the_machines_own_addresses(
    monkeypatch, own, allow_local
) -> None:
    _allow_local(monkeypatch, allow_local)
    own.add("10.0.0.9")
    guard = EntryFetchGuard("http://localhost:8181")

    assert STORE_SETTING in await _refusal(guard, "10.0.0.9", 8181, ["10.0.0.9"])
    assert STORE_SETTING in await _refusal(guard, "client", 8181, ["10.0.0.9"])
    assert await guard.refused_addresses("10.0.0.9", 9000, ["10.0.0.9"]) is None
    assert await guard.refused_addresses("10.0.0.10", 8181, ["10.0.0.10"]) is None


@pytest.mark.asyncio
async def test_a_policy_store_elsewhere_leaves_the_machines_own_addresses_alone(
    monkeypatch, names, own
) -> None:
    _allow_local(monkeypatch, True)
    names["opa"] = ["10.0.0.5"]
    own.add("10.0.0.9")
    guard = EntryFetchGuard("http://opa:8181")

    assert await guard.refused_addresses("10.0.0.9", 8181, ["10.0.0.9"]) is None
    assert await guard.refused_addresses("127.0.0.1", 8181, ["127.0.0.1"]) is None


@pytest.mark.asyncio
async def test_a_policy_store_whose_name_resolves_to_this_machine_is_on_it(
    monkeypatch, names, own
) -> None:
    _allow_local(monkeypatch, True)
    names["opa"] = ["127.0.0.1"]
    own.add("10.0.0.9")
    guard = EntryFetchGuard("http://opa:8181")

    assert STORE_SETTING in await _refusal(guard, "client", 8181, ["10.0.0.9"])
    assert STORE_SETTING in await _refusal(guard, "[::1]", 8181, ["::1"])
    assert await guard.refused_addresses("other", 8181, ["10.0.0.10"]) is None


@pytest.mark.asyncio
async def test_when_the_bind_check_cannot_tell_the_policy_stores_port_is_refused(
    monkeypatch,
) -> None:
    def cannot_tell(address) -> Never:
        raise PermissionError(errno.EACCES, "Permission denied")

    _allow_local(monkeypatch, True)
    monkeypatch.setattr(fetch_targets, "is_own_address", cannot_tell)
    guard = EntryFetchGuard("http://localhost:8181")

    refusal = await _refusal(guard, "10.0.0.9", 8181, ["10.0.0.9"])

    assert STORE_SETTING in refusal
    assert "Permission denied" in refusal
    assert await guard.refused_addresses("10.0.0.9", 9000, ["10.0.0.9"]) is None


# The HTTP fetch provider


class Served:
    """A data source on 127.0.0.1, which also redirects (/redirect?to=)."""

    def __init__(self) -> None:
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
def no_proxies(monkeypatch) -> None:
    """No proxy from this machine's environment; a test sets its own."""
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


@pytest.fixture(params=["aiohttp", "httpx"])
def client(request, monkeypatch, no_proxies):
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param)
    return request.param


async def _fetch(url: str, guard=None, attempts: int = 3):
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=HttpFetcherConfig()))
    provider.set_entry_guard(guard)
    provider.set_retry_config({"stop": stop_after_attempt(attempts), "reraise": True})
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
) -> None:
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
) -> None:
    _allow_local(monkeypatch, True)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard("http://localhost:8181")

    assert await _fetch(f"http://data.example:{served.port}/data", guard) == {"ok": True}
    assert served.hits == 1


@pytest.mark.asyncio
async def test_a_name_that_resolves_to_the_metadata_address_is_refused(
    client, names, monkeypatch
) -> None:
    _allow_local(monkeypatch, False)
    names["metadata.example"] = ["169.254.169.254"]

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            "http://metadata.example/latest/meta-data/",
            EntryFetchGuard("http://localhost:8181"),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [["203.0.113.10"], []], ids=["public", "none"])
async def test_httpx_checks_the_address_it_connects_to(
    served, names, no_proxies, monkeypatch, first
) -> None:
    """Httpx's connection looks the name up again after the check before it,
    and may get another answer: the address it connects to is checked too,
    in the same attempt. Here the first lookup answers a public address, or
    none, which leaves the name to the connection, and the second loopback.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "httpx")
    _allow_local(monkeypatch, False)
    names["rebind.example"] = _lookups(first, ["127.0.0.1"])

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            f"http://rebind.example:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
            attempts=1,
        )

    assert served.hits == 0
    assert names.asked.count("rebind.example") == 2


@pytest.mark.asyncio
async def test_an_address_as_written_is_refused_before_it_is_reached(
    client, served, monkeypatch
) -> None:
    _allow_local(monkeypatch, False)

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            f"http://127.0.0.1:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_an_ipv6_address_opal_cannot_read_is_refused_before_it_is_reached(
    client, served, monkeypatch, allow_local
) -> None:
    _allow_local(monkeypatch, allow_local)

    with pytest.raises(FetchTargetRefusedError, match=UNREADABLE):
        await _fetch(
            f"http://[{UNREADABLE_LOOPBACK}]:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
async def test_the_address_check_alone_refuses_an_ipv6_address_opal_cannot_read(
    served, monkeypatch
) -> None:
    """Aiohttp connects to a host with a colon as to an IP address, without
    its resolver. The check of that address refuses it, here with the check
    of the URL as written left out.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    monkeypatch.setattr(EntryFetchGuard, "refused_url", lambda self, url: None)
    _allow_local(monkeypatch, False)

    with pytest.raises(FetchTargetRefusedError, match=UNREADABLE):
        await _fetch(
            f"http://[{UNREADABLE_LOOPBACK}]:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
async def test_with_the_opt_out_a_name_on_the_policy_stores_address_is_refused(
    client, served, names, monkeypatch
) -> None:
    _allow_local(monkeypatch, True)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://localhost:{served.port}")

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"http://data.example:{served.port}/data", guard)

    assert served.hits == 0


@pytest.mark.asyncio
async def test_a_fetch_without_an_entry_guard_is_not_checked(
    client, served, names, monkeypatch
) -> None:
    _allow_local(monkeypatch, False)
    names["callback.example"] = ["127.0.0.1"]

    assert await _fetch(f"http://callback.example:{served.port}/data") == {"ok": True}
    assert served.hits == 1


@pytest.mark.asyncio
async def test_a_request_through_a_proxy_is_checked_as_written(
    client, served, names, monkeypatch
) -> None:
    """The proxy is on a name that resolves to loopback: it is not refused,
    as the address connected to is the proxy's, not the entry's.
    """
    _allow_local(monkeypatch, False)
    names["proxy.example"] = ["127.0.0.1"]
    monkeypatch.setenv("HTTP_PROXY", f"http://proxy.example:{served.port}")
    guard = EntryFetchGuard("http://opa:8181")

    assert await _fetch("http://data.example/data", guard) == {"ok": True}
    assert served.hits == 1

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch("http://localhost/data", guard)
    assert served.hits == 1


@pytest.mark.asyncio
async def test_a_redirect_through_a_proxy_is_checked_as_written(
    served, names, no_proxies, monkeypatch
) -> None:
    """Through a proxy no address is checked, as the proxy resolves each
    hop's host: the check of each redirect's target as written is the only
    one. The proxy here also serves the redirect.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, False)
    names["proxy.example"] = ["127.0.0.1"]
    monkeypatch.setenv("HTTP_PROXY", f"http://proxy.example:{served.port}")
    guard = EntryFetchGuard("http://opa:8181")
    start = "http://data.example/redirect?to="

    for target in (
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/data",
    ):
        with pytest.raises(FetchTargetRefusedError, match=SETTING):
            await _fetch(f"{start}{target}", guard)

    assert served.hits == 0


@pytest.fixture
def origin_not_local(monkeypatch) -> None:
    """127.0.0.1, which the test server is on, counts as not local, so that a
    fetch can start there and be redirected; every other local host still
    counts.
    """
    is_local = fetch_targets.is_local_host
    monkeypatch.setattr(
        fetch_targets,
        "is_local_host",
        lambda host: host != "127.0.0.1" and is_local(host),
    )


@pytest.mark.asyncio
async def test_a_redirect_to_a_local_address_is_refused(
    served, names, origin_not_local, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, False)
    names["metadata.example"] = ["169.254.169.254"]
    guard = EntryFetchGuard("http://opa:8181")
    start = f"http://127.0.0.1:{served.port}/redirect?to="

    assert await _fetch(f"{start}http://127.0.0.1:{served.port}/data", guard) == {"ok": True}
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
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, True)
    guard = EntryFetchGuard(f"http://localhost:{store.port}")
    start = f"http://127.0.0.1:{served.port}/redirect?to="

    assert await _fetch(f"{start}http://127.0.0.1:{served.port}/data", guard) == {"ok": True}
    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"{start}http://localhost:{store.port}/data", guard)

    assert (served.hits, store.hits) == (1, 0)


# The policy store by address. 127.0.0.1, where the test servers listen, counts
# as not local here (origin_not_local), so that it stands for a private address,
# such as the 10.0.0.5 a policy store's name resolves to, or a container's own.


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_an_entry_on_an_address_of_the_policy_stores_name_is_refused(
    client, served, store, names, origin_not_local, monkeypatch, caplog, allow_local
) -> None:
    _allow_local(monkeypatch, allow_local)
    names["opa"] = ["127.0.0.1"]
    names["alias"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://opa:{store.port}")

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        for url in (
            f"http://127.0.0.1:{store.port}/data",
            f"http://alias:{store.port}/data",
        ):
            with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
                await _fetch(url, guard)

    assert await _fetch(f"http://127.0.0.1:{served.port}/data", guard) == {"ok": True}
    assert (store.hits, served.hits) == (0, 1)
    refusals = _refusals(caplog)
    assert len(refusals) == 2
    assert all(STORE_SETTING in refusal.getMessage() for refusal in refusals)


@pytest.mark.asyncio
async def test_a_redirect_to_an_address_of_the_policy_stores_name_is_refused(
    served, store, names, origin_not_local, monkeypatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, True)
    names["opa"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://opa:{store.port}")
    start = f"http://127.0.0.1:{served.port}/redirect?to="

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"{start}http://127.0.0.1:{store.port}/data", guard)

    assert store.hits == 0


@pytest.mark.asyncio
async def test_when_the_policy_stores_name_does_not_resolve_an_entry_on_its_port_is_refused(
    client, store, names, origin_not_local, monkeypatch, caplog
) -> None:
    _allow_local(monkeypatch, False)
    names["opa"] = []
    guard = EntryFetchGuard(f"http://opa:{store.port}")

    with caplog.at_level(logging.WARNING, logger="opal.fetcher"):
        with pytest.raises(FetchTargetRefusedError, match="could not be looked up"):
            await _fetch(f"http://127.0.0.1:{store.port}/data", guard)

    assert store.hits == 0
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert STORE_SETTING in refusals[0].getMessage()
    assert "'opa'" in refusals[0].getMessage()


@pytest.mark.asyncio
async def test_a_fetch_on_another_port_does_not_look_up_the_policy_store(
    client, served, names, origin_not_local, monkeypatch
) -> None:
    _allow_local(monkeypatch, False)
    names["opa"] = ["127.0.0.1"]
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard("http://opa:8181")
    assert served.port != 8181

    assert await _fetch(f"http://127.0.0.1:{served.port}/data", guard) == {"ok": True}
    assert await _fetch(f"http://data.example:{served.port}/data", guard) == {"ok": True}

    assert "data.example" in names.asked
    assert "opa" not in names.asked


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_a_policy_store_on_this_machine_is_refused_on_the_machines_own_address(
    client, served, store, names, origin_not_local, monkeypatch, allow_local
) -> None:
    """The bind check reports 127.0.0.1 as this machine's own, as it would a
    container's own address.
    """
    _allow_local(monkeypatch, allow_local)
    names["client.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://localhost:{store.port}")

    for url in (
        f"http://127.0.0.1:{store.port}/data",
        f"http://client.example:{store.port}/data",
    ):
        with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
            await _fetch(url, guard)

    assert await _fetch(f"http://127.0.0.1:{served.port}/data", guard) == {"ok": True}
    assert (store.hits, served.hits) == (0, 1)


@pytest.mark.asyncio
async def test_a_policy_store_on_this_machine_is_refused_on_the_address_it_sends_from(
    client, monkeypatch
) -> None:
    """Refused before any connection is made, so nothing need listen there."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        pytest.skip("this machine has no route to an address off it")
    _allow_local(monkeypatch, False)

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"http://{address}:8181/v1/data", EntryFetchGuard("http://localhost:8181"))
