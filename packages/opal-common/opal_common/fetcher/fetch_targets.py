"""Which hosts and methods data updates may fetch with.

OPAL_DATA_UPDATE_ALLOWED_HOSTS and OPAL_DATA_UPDATE_ALLOWED_METHODS are
empty by default: any host, any method. On top of them, a data source entry,
or a callback a data update message names, may not reach the client's own
host or link, unless OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is on, nor the
policy store (EntryFetchGuard).
"""

import asyncio
import contextlib
import ipaddress
import socket
from collections.abc import Iterable  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from urllib.parse import urlsplit

from opal_common.config import opal_common_config
from opal_common.local_addresses import is_local_host, is_own_address
from yarl import URL

ALLOW_LOCAL_ADDRESSES_SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
POLICY_STORE_URL_SETTING = "OPAL_POLICY_STORE_URL"
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_LOCAL_ADDRESS = (
    "a loopback, link-local, unspecified (0.0.0.0/8) or cloud metadata address, "
    "or localhost, which a data source entry or a message's callback may reach "
    f"only with {ALLOW_LOCAL_ADDRESSES_SETTING}=true"
)
_POLICY_STORE = (
    f"the policy store's ({POLICY_STORE_URL_SETTING}), which a data source entry "
    "or a message's callback may never reach, whatever "
    f"{ALLOW_LOCAL_ADDRESSES_SETTING} says"
)
_UNREADABLE_ADDRESS = (
    "written as an IP address that OPAL cannot read, so which address it reaches "
    "cannot be checked; a data source entry or a message's callback may never "
    f"reach it, whatever {ALLOW_LOCAL_ADDRESSES_SETTING} says"
)


class FetchTargetRefusedError(ValueError):
    """A fetch, or a redirect it was to follow, was refused before any request was sent there.

    (refused_host, EntryFetchGuard)
    """


def _ascii_host(host: str) -> str | None:
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def canonical_host(host: str) -> str | None:
    """A host name or IP address in one spelling.

    That way two spellings of the same host compare equal.

    Names are put in ASCII and lower case. IP addresses lose IPv6 brackets
    and take their compressed form (``0:0::1`` is ``::1``), and an
    IPv4-mapped IPv6 address becomes its IPv4 address. A dotted quad with
    leading zeros (``010.0.0.1``), which resolvers may read as octal, stays
    as written.
    """
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return _ascii_host(host)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def url_host(url: str) -> str | None:
    """The host a URL names, in canonical_host's spelling, or None.

    None when the URL names no host, or when aiohttp's parser (yarl) and
    the standard library's read different hosts from it, as they may for
    a malformed authority.
    """
    try:
        yarl_host = URL(url).raw_host
        split_host = urlsplit(url).hostname
    except ValueError:
        return None
    if yarl_host is None or yarl_host == "" or split_host is None or split_host == "":
        return None
    host = canonical_host(split_host)
    if host is None or host != canonical_host(yarl_host):
        return None
    return host


def refused_host(url: str) -> str | None:
    """Why a data update may not fetch this URL's host, or None.

    Args:
        url: the URL a data source entry, a message callback or a redirect
            names.

    Returns:
        None when OPAL_DATA_UPDATE_ALLOWED_HOSTS is empty or lists the URL's
        host (case aside; the port is not looked at), else the reason.
    """
    allowed = opal_common_config.DATA_UPDATE_ALLOWED_HOSTS
    if not allowed:
        return None
    host = url_host(url)
    if host is None:
        return "the URL names no host to check against OPAL_DATA_UPDATE_ALLOWED_HOSTS"
    if host in {canonical_host(entry) for entry in allowed}:
        return None
    return f"host {host!r} is not in OPAL_DATA_UPDATE_ALLOWED_HOSTS"


def refused_method(method: str | None) -> str | None:
    """Why a data update may not fetch with this method (None meaning GET), or None.

    None when OPAL_DATA_UPDATE_ALLOWED_METHODS is empty or lists it.
    """
    allowed = opal_common_config.DATA_UPDATE_ALLOWED_METHODS
    if not allowed:
        return None
    method = (method or "get").lower()
    if method in {entry.strip().lower() for entry in allowed}:
        return None
    return f"method {method!r} is not in OPAL_DATA_UPDATE_ALLOWED_METHODS"


class EntryFetchGuard:
    """Where a data source entry's fetch, or a callback a data update message names, may not go.

    On top of OPAL_DATA_UPDATE_ALLOWED_HOSTS: a host on the client's own machine or link
    (opal_common.local_addresses), unless OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is on, and,
    whatever that says, the policy store on its port, and a host written as an IPv6 address
    that ipaddress cannot read, as which address it reaches cannot be told.

    The data updater checks each entry's URL as written (refused_url): the
    policy store's host as written, or, for a policy store on this machine,
    any local host. The callbacks register checks each message callback's
    the same way. The HTTP fetch provider checks each redirect's the same
    way. The HTTP and RPC fetch providers check the addresses they connect
    to (refused_addresses), so that a host name that resolves to a local
    address is refused too, and so is, on the policy store's port, an address
    the store's host resolves to, or, for a policy store on this machine, one
    of the machine's own addresses. The
    client's own callbacks (OPAL_DEFAULT_UPDATE_CALLBACKS, those registered
    through its callbacks API) are sent through a fetcher without a guard,
    and are not checked.
    """

    def __init__(self, policy_store_url: str) -> None:
        """Reads the policy store's host and port from its URL.

        Args:
            policy_store_url: The client's OPAL_POLICY_STORE_URL.
        """
        self._store_host, self._store_port = _host_and_port(policy_store_url)

    def refused_url(self, url: str) -> str | None:
        """Why a data source entry or a message's callback may not reach ``url``, as written.

        None when it may. Each host the URL parsers involved read in it (aiohttp's and the
        standard library's) is checked, and the port each reads, a scheme's
        default included. A host written as an IPv6 address (with a colon)
        that ipaddress cannot read is always refused: a client or resolver
        may still read it as an address, and which one cannot be told.
        """
        hosts = sorted(_hosts_read(url))
        for host in hosts:
            if ":" in host and not _is_ip_address(host):
                return f"host {host!r} is {_UNREADABLE_ADDRESS}"
        if not opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES:
            for host in hosts:
                if is_local_host(host):
                    return f"host {host!r} is {_LOCAL_ADDRESS}"
        if self._store_port in _ports_read(url):
            for host in hosts:
                if self._is_store_host(host):
                    return f"host {host!r} and port {self._store_port} are {_POLICY_STORE}"
        return None

    async def refused_addresses(self, host: str, port: int, addresses: Iterable[str]) -> str | None:
        """Why a fetch may not connect to ``addresses`` on ``port``; None when it may.

        Only for a fetch on the policy store's port, the store's host is
        looked up when it is a name, through the event loop's resolver, at
        each check; when the lookup fails, the fetch is refused, as whether
        it reaches the store cannot be told. So is an address that ipaddress
        cannot read, whatever OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES says.

        Args:
            host: The host name that resolved to them, for the reason.
            port: The port the fetch connects to.
            addresses: The IP addresses ``host`` resolved to.
        """
        found = [_bare(address) for address in addresses]
        for address in found:
            if not _is_ip_address(address):
                return f"host {host!r} is {address!r}, {_UNREADABLE_ADDRESS}"
        if not opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES:
            for address in found:
                if is_local_host(address):
                    return f"host {host!r} resolves to {address}, {_LOCAL_ADDRESS}"
        store_host = self._store_host
        if port != self._store_port or store_host is None:
            return None
        return await self._store_refusal(host, port, store_host, found)

    async def _store_refusal(
        self, host: str, port: int, store_host: str, found: list[str]
    ) -> str | None:
        """Why ``found``, on the policy store's port, may not be reached; None when they may.

        Args:
            host: The host name that resolved to them, for the reason.
            port: The port the fetch connects to: the policy store's.
            store_host: The policy store's host.
            found: The addresses ``host`` resolved to, as _bare writes them.
        """
        try:
            store_addresses = await _addresses_of(store_host, port)
        except (OSError, UnicodeError) as error:
            return (
                f"host {host!r} is on port {port}, and the policy store's host "
                f"{store_host!r} could not be looked up ({error}) to tell whether "
                f"that address and port are {_POLICY_STORE}"
            )
        try:
            store_here = is_local_host(store_host) or any(
                _reaches_this_machine(address) for address in store_addresses
            )
            for address in found:
                if address in store_addresses:
                    why = "an address of the policy store's host"
                elif store_here and _reaches_this_machine(address):
                    why = "an address of this machine, where the policy store is"
                else:
                    continue
                return (
                    f"host {host!r} resolves to {address}, {why}, and that "
                    f"address and port {port} are {_POLICY_STORE}"
                )
        except OSError as error:
            return (
                f"host {host!r} is on port {port}, and whether it resolves to an "
                f"address of this machine, where the policy store is, could not be "
                f"told ({error}); such an address and port are {_POLICY_STORE}"
            )
        return None

    def _is_store_host(self, host: str) -> bool:
        """Whether ``host``, as written, is the policy store's host.

        The same host, or, for a policy store on this machine, any host on this machine or its
        link.
        """
        if self._store_host is None:
            return False
        if host == self._store_host:
            return True
        return is_local_host(host) and is_local_host(self._store_host)


async def check_resolved(guard: EntryFetchGuard, host: str, port: int) -> None:
    """Refuse ``host`` when what it resolves to now is refused by ``guard``.

    A name that does not resolve is left to the connection, which fails.

    Raises:
        FetchTargetRefusedError: ``guard`` refuses an address ``host``
            resolves to, on ``port``.
    """
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError, UnicodeError:
        return
    refusal = await guard.refused_addresses(host, port, [str(info[4][0]) for info in infos])
    if refusal is not None:
        raise FetchTargetRefusedError(refusal)


async def _addresses_of(host: str, port: int) -> frozenset[str]:
    """``host`` itself when it is an IP address or a local name, else the addresses it resolves to.

    It is looked up now, through the event loop's resolver.

    Raises:
        OSError: The lookup failed.
        UnicodeError: ``host`` is not a name a lookup can take.
    """
    if is_local_host(host) or _is_ip_address(host):
        return frozenset({host})
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return frozenset(_bare(str(info[4][0])) for info in infos)


def _reaches_this_machine(address: str) -> bool:
    """Whether ``address`` is on this machine.

    A local address, or one of the machine's own (is_own_address, which raises OSError when it
    cannot tell).
    """
    return is_local_host(address) or (_is_ip_address(address) and is_own_address(address))


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _bare(host: str) -> str:
    """``host`` as is_local_host takes it, in canonical_host's spelling.

    Lowercased, without brackets, a zone or a trailing dot.
    """
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0].rstrip(".")
    return canonical_host(host) or host


def _hosts_read(url: str) -> set[str]:
    """The hosts aiohttp's URL parser (yarl) and the standard library's read in ``url``.

    As _bare writes them.
    """
    hosts: set[str | None] = set()
    with contextlib.suppress(ValueError):
        hosts.add(URL(url).raw_host)
    with contextlib.suppress(ValueError):
        hosts.add(urlsplit(url).hostname)
    return {_bare(host) for host in hosts if host is not None and host != ""}


def _ports_read(url: str) -> set[int]:
    """The ports yarl and the standard library read in ``url``.

    A scheme's default port when it names none.
    """
    ports: set[int | None] = set()
    with contextlib.suppress(ValueError):
        ports.add(URL(url).port)
    try:
        parts = urlsplit(url)
        ports.add(parts.port or _DEFAULT_PORTS.get(parts.scheme.lower()))
    except ValueError:
        pass
    return {port for port in ports if port is not None}


def _host_and_port(url: str) -> tuple[str | None, int | None]:
    """The host, as _bare writes it, and the port of ``url``.

    None for either that it does not give.
    """
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None, None
    port = port or _DEFAULT_PORTS.get(parts.scheme.lower())
    return (_bare(host) if host is not None and host != "" else None), port
