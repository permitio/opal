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
from collections.abc import AsyncIterator, Callable, Sequence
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
from opal_common.local_addresses import (
    host_address,
    is_local_host,
    is_own_address,
    is_private_address,
)
from tenacity import stop_after_attempt

SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
STORE_SETTING = "OPAL_POLICY_STORE_URL"
UNREADABLE = "OPAL cannot read"
# Written as an IPv6 address, which Python's ipaddress does not read (leading
# zeros in its IPv4 part).
UNREADABLE_LOOPBACK = "::ffff:127.000.000.001"
_real_getaddrinfo = socket.getaddrinfo
_AddressInfo = tuple[
    socket.AddressFamily,
    socket.SocketKind,
    int,
    str,
    tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
]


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
        "0.0.0.0",  # noqa: S104  # a host the check must find local, not an address bound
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
        "::ffff:0:7f00:1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b::6464:64c8",
        "2002:7f00:1::",
        "2002:a9fe:a9fe::",
        "::7f00:1",
        "::169.254.169.254",
    ],
)
def test_a_host_on_this_machine_or_its_link_is_local(host: str) -> None:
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
def test_private_and_public_hosts_are_not_local(host: str) -> None:
    assert not is_local_host(host)


@pytest.mark.parametrize(
    "host",
    [
        # The first and last address of each range.
        "10.0.0.0",
        "10.255.255.255",
        "172.16.0.0",
        "172.31.255.255",
        "192.168.0.0",
        "192.168.255.255",
        "100.64.0.0",
        "100.127.255.255",
        "192.0.0.0",
        "192.0.0.255",
        "192.0.2.0",
        "192.0.2.255",
        "192.88.99.0",
        "192.88.99.255",
        "198.18.0.0",
        "198.19.255.255",
        "198.51.100.0",
        "198.51.100.255",
        "203.0.113.0",
        "203.0.113.255",
        "224.0.0.0",
        "239.255.255.255",
        "240.0.0.0",
        "255.255.255.255",
        # IPv6: what is before 2000::/3 and after it, and the ranges in it.
        "64:ff9b:1::",
        "1fff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        "4000::",
        "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        "2001::",
        "2001:1ff:ffff:ffff:ffff:ffff:ffff:ffff",
        "2001:db8::",
        "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff",
        "3fff::",
        "3fff:fff:ffff:ffff:ffff:ffff:ffff:ffff",
        # Some that the standard library takes for global.
        "192.0.0.9",
        "224.0.0.1",
        "2001:1::1",
        "5f00::1",
        "fc00::1",
        "fec0::1",
        "ff02::1",
        "ff0e::1",
        # inet_aton's forms of 10.0.0.5.
        "10.5",
        "167772165",
        "0x0a000005",
        "012.0.0.5",
        # A private IPv4 address in an IPv6 address that carries it.
        "::ffff:10.0.0.5",
        "::ffff:c0a8:102",
        "64:ff9b::a00:5",
        "2002:a00:5::",
        "::10.0.0.5",
        "::ffff:0:10.0.0.5",
    ],
)
def test_a_host_on_a_private_network_is_private(host: str) -> None:
    address = host_address(host)

    assert address is not None
    assert is_private_address(address)


@pytest.mark.parametrize(
    "host",
    [
        # Next to each range.
        "9.255.255.255",
        "11.0.0.0",
        "172.15.255.255",
        "172.32.0.0",
        "192.167.255.255",
        "192.169.0.0",
        "100.63.255.255",
        "100.128.0.0",
        "191.255.255.255",
        "192.0.1.0",
        "192.0.1.255",
        "192.0.3.0",
        "192.88.98.255",
        "192.88.100.0",
        "198.17.255.255",
        "198.20.0.0",
        "198.51.99.255",
        "198.51.101.0",
        "203.0.112.255",
        "203.0.114.0",
        "223.255.255.255",
        "2000::",
        "2000:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        "2001:200::",
        "2001:db7:ffff:ffff:ffff:ffff:ffff:ffff",
        "2001:db9::",
        "3ffe:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        "3fff:1000::",
        "8.8.8.8",
        "2001:4860:4860::8888",
        "::ffff:8.8.8.8",
        "::ffff:0:8.8.8.8",
        "64:ff9b::808:808",
        "2002:808:808::",
    ],
)
def test_a_public_address_is_not_private(host: str) -> None:
    address = host_address(host)

    assert address is not None
    assert not is_private_address(address)


@pytest.mark.parametrize("host", ["example.com", "localhost", "10.example.com", "1.2.3.4.5", ""])
def test_a_host_name_is_no_address(host: str) -> None:
    assert host_address(host) is None


def test_an_address_a_socket_here_can_bind_to_is_this_machines_own() -> None:
    assert is_own_address("127.0.0.1")


@pytest.mark.parametrize("address", ["192.0.2.1", "2001:db8::1"])
def test_an_address_of_no_interface_here_is_not_this_machines_own(address: str) -> None:
    """Documentation addresses (RFC 5737, RFC 3849), which no machine has."""
    assert not is_own_address(address)


def test_the_address_this_machine_sends_from_is_its_own() -> None:
    """A UDP connect only picks the route and source address; nothing is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        pytest.skip("this machine has no route to an address off it")

    assert not is_local_host(address)
    assert is_own_address(address)


def test_a_bind_check_that_cannot_tell_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_sockets(*_args: object, **_kwargs: object) -> Never:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(socket, "socket", no_sockets)

    with pytest.raises(PermissionError):
        is_own_address("10.0.0.9")


def _allow_local(monkeypatch: pytest.MonkeyPatch, *, allowed: bool) -> None:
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
def test_an_entry_on_a_local_address_is_refused_by_default(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _allow_local(monkeypatch, allowed=False)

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
def test_an_entry_on_a_private_or_public_address_is_allowed(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _allow_local(monkeypatch, allowed=False)

    assert EntryFetchGuard("http://localhost:8181").refused_url(url) is None


def test_with_the_opt_out_local_entries_are_allowed_but_not_the_policy_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_local(monkeypatch, allowed=True)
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
        assert refusal is not None, url
        assert STORE_SETTING in refusal, url


@pytest.mark.parametrize("allow_local", [False, True])
def test_a_policy_store_on_a_name_is_refused_on_its_port(
    monkeypatch: pytest.MonkeyPatch, *, allow_local: bool
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    for url in ("http://opa:8181/v1/data", "http://OPA.:8181/v1/data"):
        refusal = guard.refused_url(url)
        assert refusal is not None, url
        assert STORE_SETTING in refusal, url
    assert guard.refused_url("http://opa:8182/v1/data") is None
    assert guard.refused_url("http://other:8181/v1/data") is None


def test_a_policy_store_url_without_a_port_has_its_schemes(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_local(monkeypatch, allowed=True)
    guard = EntryFetchGuard("https://opa.internal")

    assert guard.refused_url("https://opa.internal/v1/data") is not None
    assert guard.refused_url("http://opa.internal:443/v1/data") is not None
    assert guard.refused_url("http://opa.internal/v1/data") is None


@pytest.mark.parametrize("allow_local", [False, True])
def test_an_entry_on_an_ipv6_address_opal_cannot_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, *, allow_local: bool
) -> None:
    """Refused whatever the address such a host might reach.

    That is, local, private or the policy store's, as which one it is cannot be
    checked.
    """
    _allow_local(monkeypatch, allowed=allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    for url in (
        f"http://[{UNREADABLE_LOOPBACK}]:8000/data",
        "http://[::ffff:10.000.000.005]/data",
        "http://[0::ffff:010.0.0.5%25eth0]:8181/data",
    ):
        refusal = guard.refused_url(url)
        assert refusal is not None, url
        assert UNREADABLE in refusal, url


async def _refusal(guard: EntryFetchGuard, host: str, port: int, addresses: list[str]) -> str:
    refusal = await guard.refused_addresses(host, port, addresses)
    assert refusal is not None, (host, port, addresses)
    return refusal


@pytest.mark.asyncio
async def test_an_address_check_refuses_what_the_url_check_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_local(monkeypatch, allowed=False)
    guard = EntryFetchGuard("http://localhost:8181")

    assert SETTING in await _refusal(guard, "data.example", 80, ["127.0.0.1"])
    assert SETTING in await _refusal(guard, "data.example", 80, ["10.0.0.5", "169.254.169.254"])
    assert SETTING in await _refusal(guard, "data.example", 80, ["fe80::1%eth0"])
    assert SETTING in await _refusal(guard, "data.example", 80, ["168.63.129.16"])
    assert await guard.refused_addresses("data.example", 80, ["10.0.0.5"]) is None

    _allow_local(monkeypatch, allowed=True)
    assert await guard.refused_addresses("data.example", 80, ["127.0.0.1"]) is None
    assert await guard.refused_addresses("data.example", 80, ["168.63.129.16"]) is None
    assert STORE_SETTING in await _refusal(guard, "data.example", 8181, ["127.0.0.1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_an_address_opal_cannot_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, *, allow_local: bool
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)
    guard = EntryFetchGuard("http://opa:8181")

    refusal = await _refusal(guard, UNREADABLE_LOOPBACK, 8000, [UNREADABLE_LOOPBACK])

    assert UNREADABLE in refusal


class Names(dict[str, list[str] | Callable[[], list[str]]]):
    """Host names answered with the addresses the test gives them.

    A name given a function is answered with what it returns at each lookup;
    a name given none does not resolve. ``asked`` lists every name looked up.
    """

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str | None] = []


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> Names:
    answers = Names()

    def getaddrinfo(  # noqa: PLR0917  # socket.getaddrinfo's own signature
        host: bytes | str | None,
        port: bytes | str | int | None,
        family: int = 0,
        type: int = 0,  # noqa: A002  # socket.getaddrinfo's own parameter name
        proto: int = 0,
        flags: int = 0,
    ) -> Sequence[_AddressInfo]:
        name = host.decode() if isinstance(host, bytes) else host
        answers.asked.append(name)
        if name not in answers:
            return _real_getaddrinfo(host, port, family, type, proto, flags)
        answer = answers[name]
        found: list[_AddressInfo] = []
        for address in answer if isinstance(answer, list) else answer():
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


def _lookups(*answers: list[str]) -> Callable[[], list[str]]:
    """Answers for a name, one per lookup, the last one from then on."""
    pending = list(answers)

    def answer() -> list[str]:
        return pending.pop(0) if len(pending) > 1 else pending[0]

    return answer


@pytest.fixture
def own(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The addresses the test adds are this machine's own, as the bind check would report them.

    No other address is.
    """
    addresses: set[str] = set()
    monkeypatch.setattr(fetch_targets, "is_own_address", lambda address: address in addresses)
    return addresses


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_a_policy_store_on_a_name_is_refused_on_the_addresses_it_resolves_to(
    monkeypatch: pytest.MonkeyPatch, names: Names, *, allow_local: bool
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)
    names["opa"] = ["10.0.0.5"]
    guard = EntryFetchGuard("http://opa:8181")

    assert STORE_SETTING in await _refusal(guard, "10.0.0.5", 8181, ["10.0.0.5"])
    assert STORE_SETTING in await _refusal(guard, "alias", 8181, ["10.0.0.6", "10.0.0.5"])
    assert await guard.refused_addresses("10.0.0.5", 9000, ["10.0.0.5"]) is None
    assert await guard.refused_addresses("other", 8181, ["10.0.0.6"]) is None


@pytest.mark.asyncio
async def test_the_policy_store_is_looked_up_only_for_a_fetch_on_its_port(
    monkeypatch: pytest.MonkeyPatch, names: Names
) -> None:
    _allow_local(monkeypatch, allowed=False)
    names["opa"] = ["10.0.0.5"]
    guard = EntryFetchGuard("http://opa:8181")

    assert await guard.refused_addresses("data.example", 9000, ["10.0.0.5"]) is None
    assert names.asked == []

    assert await guard.refused_addresses("data.example", 8181, ["10.0.0.6"]) is None
    assert names.asked == ["opa"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
async def test_when_the_policy_stores_name_does_not_resolve_its_port_is_refused(
    monkeypatch: pytest.MonkeyPatch, names: Names, *, allow_local: bool
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)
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
    monkeypatch: pytest.MonkeyPatch, own: set[str], *, allow_local: bool
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)
    own.add("10.0.0.9")
    guard = EntryFetchGuard("http://localhost:8181")

    assert STORE_SETTING in await _refusal(guard, "10.0.0.9", 8181, ["10.0.0.9"])
    assert STORE_SETTING in await _refusal(guard, "client", 8181, ["10.0.0.9"])
    assert await guard.refused_addresses("10.0.0.9", 9000, ["10.0.0.9"]) is None
    assert await guard.refused_addresses("10.0.0.10", 8181, ["10.0.0.10"]) is None


@pytest.mark.asyncio
async def test_a_policy_store_elsewhere_leaves_the_machines_own_addresses_alone(
    monkeypatch: pytest.MonkeyPatch, names: Names, own: set[str]
) -> None:
    _allow_local(monkeypatch, allowed=True)
    names["opa"] = ["10.0.0.5"]
    own.add("10.0.0.9")
    guard = EntryFetchGuard("http://opa:8181")

    assert await guard.refused_addresses("10.0.0.9", 8181, ["10.0.0.9"]) is None
    assert await guard.refused_addresses("127.0.0.1", 8181, ["127.0.0.1"]) is None


@pytest.mark.asyncio
async def test_a_policy_store_whose_name_resolves_to_this_machine_is_on_it(
    monkeypatch: pytest.MonkeyPatch, names: Names, own: set[str]
) -> None:
    _allow_local(monkeypatch, allowed=True)
    names["opa"] = ["127.0.0.1"]
    own.add("10.0.0.9")
    guard = EntryFetchGuard("http://opa:8181")

    assert STORE_SETTING in await _refusal(guard, "client", 8181, ["10.0.0.9"])
    assert STORE_SETTING in await _refusal(guard, "[::1]", 8181, ["::1"])
    assert await guard.refused_addresses("other", 8181, ["10.0.0.10"]) is None


@pytest.mark.asyncio
async def test_when_the_bind_check_cannot_tell_the_policy_stores_port_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cannot_tell(_address: str) -> Never:
        raise PermissionError(errno.EACCES, "Permission denied")

    _allow_local(monkeypatch, allowed=True)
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
        port = self.server.port
        assert isinstance(port, int), "the fixtures start the server before a test reads its port"
        return port

    async def _data(self, _request: web.Request) -> web.Response:
        self.hits += 1
        return web.json_response({"ok": True})

    async def _redirect(self, request: web.Request) -> web.Response:
        return web.Response(status=307, headers={"Location": request.query["to"]})


@pytest_asyncio.fixture
async def served() -> AsyncIterator[Served]:
    served = Served()
    await served.server.start_server()
    try:
        yield served
    finally:
        await served.server.close()


def _clear_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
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


@pytest.fixture
def no_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """No proxy from this machine's environment; a test sets its own."""
    _clear_proxies(monkeypatch)


@pytest.fixture(params=["aiohttp", "httpx"])
def client(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sets the HTTP fetch provider's client, and leaves out the machine's proxies."""
    _clear_proxies(monkeypatch)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param)


async def _fetch(url: str, guard: EntryFetchGuard | None = None, attempts: int = 3) -> object:
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=HttpFetcherConfig()))
    provider.set_entry_guard(guard)
    provider.set_retry_config({"stop": stop_after_attempt(attempts), "reraise": True})
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)


def _refusals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "Refused" in record.getMessage()
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("client")
async def test_a_name_that_resolves_to_loopback_is_refused_by_default(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _allow_local(monkeypatch, allowed=False)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard("http://localhost:8181")

    with (
        caplog.at_level(logging.WARNING, logger="opal.fetcher"),
        pytest.raises(FetchTargetRefusedError, match=SETTING),
    ):
        await _fetch(f"http://data.example:{served.port}/data", guard)

    assert served.hits == 0
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert SETTING in refusals[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.usefixtures("client")
async def test_with_the_opt_out_a_name_that_resolves_to_loopback_is_fetched(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local(monkeypatch, allowed=True)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard("http://localhost:8181")

    assert await _fetch(f"http://data.example:{served.port}/data", guard) == {"ok": True}
    assert served.hits == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("client")
async def test_a_name_that_resolves_to_the_metadata_address_is_refused(
    names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local(monkeypatch, allowed=False)
    names["metadata.example"] = ["169.254.169.254"]

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            "http://metadata.example/latest/meta-data/",
            EntryFetchGuard("http://localhost:8181"),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [["203.0.113.10"], []], ids=["public", "none"])
@pytest.mark.usefixtures("no_proxies")
async def test_httpx_checks_the_address_it_connects_to(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch, first: list[str]
) -> None:
    """Httpx's connection looks the name up again after the check before it.

    It may get another answer: the address it connects to is checked too,
    in the same attempt. Here the first lookup answers a public address, or
    none, which leaves the name to the connection, and the second loopback.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "httpx")
    _allow_local(monkeypatch, allowed=False)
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
@pytest.mark.usefixtures("client")
async def test_an_address_as_written_is_refused_before_it_is_reached(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local(monkeypatch, allowed=False)

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch(
            f"http://127.0.0.1:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local", [False, True])
@pytest.mark.usefixtures("client")
async def test_an_ipv6_address_opal_cannot_read_is_refused_before_it_is_reached(
    served: Served, monkeypatch: pytest.MonkeyPatch, *, allow_local: bool
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)

    with pytest.raises(FetchTargetRefusedError, match=UNREADABLE):
        await _fetch(
            f"http://[{UNREADABLE_LOOPBACK}]:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
async def test_the_address_check_alone_refuses_an_ipv6_address_opal_cannot_read(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aiohttp connects to a host with a colon as to an IP address, without its resolver.

    The check of that address refuses it, here with the check of the URL as
    written left out.
    """

    def refuse_no_url(_guard: EntryFetchGuard, _url: str) -> str | None:
        return None

    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    monkeypatch.setattr(EntryFetchGuard, "refused_url", refuse_no_url)
    _allow_local(monkeypatch, allowed=False)

    with pytest.raises(FetchTargetRefusedError, match=UNREADABLE):
        await _fetch(
            f"http://[{UNREADABLE_LOOPBACK}]:{served.port}/data",
            EntryFetchGuard("http://opa:8181"),
        )

    assert served.hits == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("client")
async def test_with_the_opt_out_a_name_on_the_policy_stores_address_is_refused(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local(monkeypatch, allowed=True)
    names["data.example"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://localhost:{served.port}")

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"http://data.example:{served.port}/data", guard)

    assert served.hits == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("client")
async def test_a_fetch_without_an_entry_guard_is_not_checked(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local(monkeypatch, allowed=False)
    names["callback.example"] = ["127.0.0.1"]

    assert await _fetch(f"http://callback.example:{served.port}/data") == {"ok": True}
    assert served.hits == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("client")
async def test_a_request_through_a_proxy_is_checked_as_written(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proxy is on a name that resolves to loopback.

    It is not refused, as the address connected to is the proxy's, not the
    entry's.
    """
    _allow_local(monkeypatch, allowed=False)
    names["proxy.example"] = ["127.0.0.1"]
    monkeypatch.setenv("HTTP_PROXY", f"http://proxy.example:{served.port}")
    guard = EntryFetchGuard("http://opa:8181")

    assert await _fetch("http://data.example/data", guard) == {"ok": True}
    assert served.hits == 1

    with pytest.raises(FetchTargetRefusedError, match=SETTING):
        await _fetch("http://localhost/data", guard)
    assert served.hits == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_proxies")
async def test_a_redirect_through_a_proxy_is_checked_as_written(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through a proxy no address is checked, as the proxy resolves each hop's host.

    The check of each redirect's target as written is the only one. The proxy
    here also serves the redirect.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, allowed=False)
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
def origin_not_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """127.0.0.1, which the test server is on, counts as not local.

    That is so that a fetch can start there and be redirected; every other
    local host still counts.
    """
    is_local = fetch_targets.is_local_host
    monkeypatch.setattr(
        fetch_targets,
        "is_local_host",
        lambda host: host != "127.0.0.1" and is_local(host),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin_not_local")
async def test_a_redirect_to_a_local_address_is_refused(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, allowed=False)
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
async def store() -> AsyncIterator[Served]:
    """Another server on 127.0.0.1, standing for the policy store."""
    store = Served()
    await store.server.start_server()
    try:
        yield store
    finally:
        await store.server.close()


@pytest.mark.asyncio
async def test_with_the_opt_out_a_redirect_to_the_policy_store_is_refused(
    served: Served, store: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, allowed=True)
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
@pytest.mark.usefixtures("client", "origin_not_local")
async def test_an_entry_on_an_address_of_the_policy_stores_name_is_refused(
    served: Served,
    store: Served,
    names: Names,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    allow_local: bool,
) -> None:
    _allow_local(monkeypatch, allowed=allow_local)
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
@pytest.mark.usefixtures("origin_not_local")
async def test_a_redirect_to_an_address_of_the_policy_stores_name_is_refused(
    served: Served, store: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    _allow_local(monkeypatch, allowed=True)
    names["opa"] = ["127.0.0.1"]
    guard = EntryFetchGuard(f"http://opa:{store.port}")
    start = f"http://127.0.0.1:{served.port}/redirect?to="

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"{start}http://127.0.0.1:{store.port}/data", guard)

    assert store.hits == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("client", "origin_not_local")
async def test_when_the_policy_stores_name_does_not_resolve_an_entry_on_its_port_is_refused(
    store: Served, names: Names, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _allow_local(monkeypatch, allowed=False)
    names["opa"] = []
    guard = EntryFetchGuard(f"http://opa:{store.port}")

    with (
        caplog.at_level(logging.WARNING, logger="opal.fetcher"),
        pytest.raises(FetchTargetRefusedError, match="could not be looked up"),
    ):
        await _fetch(f"http://127.0.0.1:{store.port}/data", guard)

    assert store.hits == 0
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert STORE_SETTING in refusals[0].getMessage()
    assert "'opa'" in refusals[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.usefixtures("client", "origin_not_local")
async def test_a_fetch_on_another_port_does_not_look_up_the_policy_store(
    served: Served, names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local(monkeypatch, allowed=False)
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
@pytest.mark.usefixtures("client", "origin_not_local")
async def test_a_policy_store_on_this_machine_is_refused_on_the_machines_own_address(
    served: Served,
    store: Served,
    names: Names,
    monkeypatch: pytest.MonkeyPatch,
    *,
    allow_local: bool,
) -> None:
    """The bind check reports 127.0.0.1 as this machine's own.

    It would report a container's own address the same way.
    """
    _allow_local(monkeypatch, allowed=allow_local)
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
@pytest.mark.usefixtures("client")
async def test_a_policy_store_on_this_machine_is_refused_on_the_address_it_sends_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused before any connection is made, so nothing need listen there."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        pytest.skip("this machine has no route to an address off it")
    _allow_local(monkeypatch, allowed=False)

    with pytest.raises(FetchTargetRefusedError, match=STORE_SETTING):
        await _fetch(f"http://{address}:8181/v1/data", EntryFetchGuard("http://localhost:8181"))
