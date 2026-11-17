"""Which hosts and methods data updates may fetch with.

OPAL_DATA_UPDATE_ALLOWED_HOSTS and OPAL_DATA_UPDATE_ALLOWED_METHODS are
empty by default: any host, any method.
"""

from typing import Optional
from urllib.parse import urlsplit

from opal_common.config import opal_common_config
from yarl import URL


def _ascii_host(host: str) -> Optional[str]:
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def url_host(url: str) -> Optional[str]:
    """The host a URL names, in ASCII and lower case, or None.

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
    host = _ascii_host(split_host)
    if host is None or host != yarl_host.lower():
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
    if host in {_ascii_host(entry.strip()) for entry in allowed}:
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
