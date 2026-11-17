"""Which hosts and methods data updates may fetch with.

OPAL_DATA_UPDATE_ALLOWED_HOSTS and OPAL_DATA_UPDATE_ALLOWED_METHODS are
empty by default: any host, any method.
"""

import ipaddress
from typing import Optional
from urllib.parse import urlsplit

from opal_common.config import opal_common_config
from yarl import URL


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
