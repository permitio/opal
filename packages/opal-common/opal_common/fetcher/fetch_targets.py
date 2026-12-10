"""Which hosts and methods data updates may fetch with.

OPAL_DATA_UPDATE_ALLOWED_HOSTS and OPAL_DATA_UPDATE_ALLOWED_METHODS are
empty by default: any host, any method. On top of them, a data source entry
may not reach the client's own host or link, unless
OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is on, nor the policy store
(EntryFetchGuard).
"""

import ipaddress
from typing import Iterable, Optional, Set, Tuple
from urllib.parse import urlsplit

from opal_common.config import opal_common_config
from opal_common.local_addresses import is_local_host
from yarl import URL

ALLOW_LOCAL_ADDRESSES_SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
POLICY_STORE_URL_SETTING = "OPAL_POLICY_STORE_URL"
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_LOCAL_ADDRESS = (
    "a loopback, link-local, unspecified (0.0.0.0/8) or cloud metadata address, "
    "or localhost, which a data source entry may fetch from only with "
    f"{ALLOW_LOCAL_ADDRESSES_SETTING}=true"
)
_POLICY_STORE = (
    f"the policy store's ({POLICY_STORE_URL_SETTING}), which a data source entry "
    f"may never fetch from, whatever {ALLOW_LOCAL_ADDRESSES_SETTING} says"
)


class FetchTargetRefusedError(ValueError):
    """A fetch, or a redirect it was to follow, was refused before any request
    was sent there (refused_host, EntryFetchGuard)."""


def _ascii_host(host: str) -> Optional[str]:
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def canonical_host(host: str) -> Optional[str]:
    """A host name or IP address in one spelling, so that two spellings of the
    same host compare equal.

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


def url_host(url: str) -> Optional[str]:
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
    if not yarl_host or not split_host:
        return None
    host = canonical_host(split_host)
    if host is None or host != canonical_host(yarl_host):
        return None
    return host


def refused_host(url: str) -> Optional[str]:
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


def refused_method(method: Optional[str]) -> Optional[str]:
    """Why a data update may not fetch with this method (None meaning GET), or
    None when OPAL_DATA_UPDATE_ALLOWED_METHODS is empty or lists it."""
    allowed = opal_common_config.DATA_UPDATE_ALLOWED_METHODS
    if not allowed:
        return None
    method = (method or "get").lower()
    if method in {entry.strip().lower() for entry in allowed}:
        return None
    return f"method {method!r} is not in OPAL_DATA_UPDATE_ALLOWED_METHODS"


class EntryFetchGuard:
    """Where a data source entry's fetch may not go, on top of
    OPAL_DATA_UPDATE_ALLOWED_HOSTS: a host on the client's own machine or
    link (opal_common.local_addresses), unless
    OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is on, and, whatever that says,
    the policy store's host and port.

    The data updater checks each entry's URL as written (refused_url). The
    HTTP fetch provider checks each redirect's the same way, and the
    addresses it connects to (refused_addresses), so that a host name that
    resolves to a local address is refused too. Callbacks are not checked.
    """

    def __init__(self, policy_store_url: str) -> None:
        """
        Args:
            policy_store_url: The client's OPAL_POLICY_STORE_URL.
        """
        self._store_host, self._store_port = _host_and_port(policy_store_url)

    def refused_url(self, url: str) -> Optional[str]:
        """Why a data source entry may not fetch ``url``, as written; None
        when it may.

        Each host the URL parsers involved read in it (aiohttp's and the
        standard library's) is checked, and the port each reads, a scheme's
        default included.
        """
        hosts = sorted(_hosts_read(url))
        if not opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES:
            for host in hosts:
                if is_local_host(host):
                    return f"host {host!r} is {_LOCAL_ADDRESS}"
        if self._store_port in _ports_read(url):
            for host in hosts:
                if self._is_store_host(host):
                    return (
                        f"host {host!r} and port {self._store_port} are {_POLICY_STORE}"
                    )
        return None

    def refused_addresses(
        self, host: str, port: int, addresses: Iterable[str]
    ) -> Optional[str]:
        """Why a fetch may not connect to ``addresses`` on ``port``; None when
        it may.

        Args:
            host: The host name that resolved to them, for the reason.
            port: The port the fetch connects to.
            addresses: The IP addresses ``host`` resolved to.
        """
        found = [_bare(address) for address in addresses]
        if not opal_common_config.DATA_UPDATE_ALLOW_LOCAL_ADDRESSES:
            for address in found:
                if is_local_host(address):
                    return f"host {host!r} resolves to {address}, {_LOCAL_ADDRESS}"
        if port == self._store_port:
            for address in found:
                if self._is_store_host(address):
                    return (
                        f"host {host!r} resolves to {address}, and that address "
                        f"and port {port} are {_POLICY_STORE}"
                    )
        return None

    def _is_store_host(self, host: str) -> bool:
        """Whether ``host`` is the policy store's host: the same host, or, for
        a policy store on this machine, any host on this machine or its
        link."""
        if self._store_host is None:
            return False
        if host == self._store_host:
            return True
        return is_local_host(host) and is_local_host(self._store_host)


def _bare(host: str) -> str:
    """``host`` as is_local_host takes it, in canonical_host's spelling:
    lowercased, without brackets, a zone or a trailing dot."""
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0].rstrip(".")
    return canonical_host(host) or host


def _hosts_read(url: str) -> Set[str]:
    """The hosts aiohttp's URL parser (yarl) and the standard library's read
    in ``url``, as _bare writes them."""
    hosts = set()
    try:
        hosts.add(URL(url).raw_host)
    except ValueError:
        pass
    try:
        hosts.add(urlsplit(url).hostname)
    except ValueError:
        pass
    return {_bare(host) for host in hosts if host}


def _ports_read(url: str) -> Set[int]:
    """The ports yarl and the standard library read in ``url``, a scheme's
    default port when it names none."""
    ports = set()
    try:
        ports.add(URL(url).port)
    except ValueError:
        pass
    try:
        parts = urlsplit(url)
        ports.add(parts.port or _DEFAULT_PORTS.get(parts.scheme.lower()))
    except ValueError:
        pass
    return {port for port in ports if port is not None}


def _host_and_port(url: str) -> Tuple[Optional[str], Optional[int]]:
    """The host, as _bare writes it, and the port of ``url``; None for either
    that it does not give."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None, None
    port = port or _DEFAULT_PORTS.get(parts.scheme.lower())
    return (_bare(host) if host else None), port
