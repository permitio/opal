"""Which URLs a scope's policy source may have.

A scope's source comes from PUT /scopes, which refuses a URL these rules
refuse (422), and every clone or fetch of a stored scope checks its URL
again, before git runs:

- a local source, a file:// URL or a path on the server's own disk, is
  refused unless SCOPES_GIT_ALLOW_LOCAL_SOURCES is on;
- a remote source on this server or its link (a loopback, link-local or
  unspecified address, a cloud metadata address, or the name localhost) is
  refused unless SCOPES_GIT_ALLOW_LOCAL_ADDRESSES is on;
- with SCOPES_GIT_ALLOWED_HOSTS set, a remote source whose host is not in
  that list is refused, and so is one whose host the URL parsers involved
  (git's, curl's, Python's) could read differently;
- with that list empty, a remote source on a private network address or
  another that the internet does not route, or on another address of this
  server's own, is refused unless SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES is on,
  when OpalServer logs a WARNING at start that says any host is taken;
- a URL git would not fetch as a remote (a remote helper's
  ``transport::address``, a scheme other than http, https, ssh and git, no
  host) is refused whatever the settings, and so is one whose host or user
  starts with ``-``, whose host holds a comma, whitespace or a character
  ssh's known_hosts reads as a pattern (HOST_PATTERN_PROBLEM), whose host is
  not ASCII, raw or percent-encoded (an internationalized name is written in
  its xn-- form), or, for an ssh:// or git:// URL, whose host git reads
  differently from the server.

Local and remote are told apart as git tells them (connect.c and
transport.c): a URL with a scheme is local when the scheme is file (in any
case), and a string with no scheme is a local path
when it has no colon, or a slash before its first colon (/srv/repo,
./a:b), and git's scp-like ``[user@]host:path`` otherwise. OPAL runs on
Linux and macOS, where git reads ``C:/repo`` as the scp-like host ``C``,
not as a drive.
"""

import contextlib
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit, urlunsplit

from opal_common.local_addresses import host_address, is_own_address, is_private_address
from opal_common.local_addresses import is_local_host as _is_local_host
from opal_server.config import opal_server_config

if TYPE_CHECKING:
    from collections.abc import Mapping

ALLOW_LOCAL_SOURCES_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES"
ALLOWED_HOSTS_SETTING = "OPAL_SCOPES_GIT_ALLOWED_HOSTS"
ALLOW_LOCAL_ADDRESSES_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"
ALLOW_PRIVATE_ADDRESSES_SETTING = "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES"

# The schemes git fetches a remote over; git+ssh and ssh+git are ssh's old
# names, which git still takes.
_REMOTE_SCHEMES = frozenset({"http", "https", "ssh", "git", "git+ssh", "ssh+git"})
# The ports ssh and git connect to for a URL of each of the other remote
# schemes that names none.
_CONNECT_PORTS = {"ssh": 22, "git+ssh": 22, "ssh+git": 22, "git": 9418}
_ASCII_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_SCHEME_CHARS = _ASCII_ALNUM | frozenset("+.-")
# The host part of a URL whose host every parser reads the same way, with
# SCOPES_GIT_ALLOWED_HOSTS set: an optional user (and password), then a host
# name or an IP address, then an optional port. No percent sign (git
# percent-decodes an ssh:// or git:// URL before it finds the host), no
# backslash, no second @ (ssh splits a user from a host at the last @, curl
# at the first).
_USERINFO = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:-]*")
_SCP_USER = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=-]+")
_HOST_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_PORT = re.compile(r"[0-9]*")
# The first port number past the last one there is.
_PORT_END = 65536
# The ASCII control characters: those below a space, and DEL.
_FIRST_PRINTABLE = 0x20
_DEL = 0x7F
# What ssh's known_hosts reads in a host field as a list of hosts (a comma), a
# pattern (* ? !), a host and port ([ ]), a hashed name (|), a comment (#), or
# the end of the field (whitespace). No host name holds one, and ssh records a
# host key under the host it is given, so the line would name other hosts too.
_HOST_PATTERN_CHARS = frozenset(",*?![]|#")
HOST_PATTERN_PROBLEM = (
    "names a host holding a comma, whitespace or one of * ? ! [ ] | #, which ssh's "
    "known_hosts reads as a list of hosts or a pattern: a scope's source names one "
    "host"
)


class SourceKind(Enum):
    """Where git reads a source URL from."""

    REMOTE = "remote"
    LOCAL = "local"
    # Neither: git would not fetch it as a remote (a remote helper, another
    # scheme, no host, no path).
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class SourceUrl:
    """How git reads a scope source's URL.

    Attributes:
        kind: Where git reads it from.
        host: For a remote URL, the host git connects to,
            lowercased, an IPv6 address without its brackets and every IP
            address in its usual form; None when the parsers involved could
            read the host differently (see _strict_host).
        problem: For an unsupported URL, why, to follow "policy.url".
    """

    kind: SourceKind
    host: str | None = None
    problem: str | None = None


@dataclass(frozen=True)
class ResolvedHosts:
    """What the host names of a source's URL resolved to when its clone or fetch checked it.

    As check_stored_source found them, for the op to connect to them
    (pinned_http_addresses) instead of resolving them again.

    Attributes:
        addresses: Each name looked up (_hosts_connected), and its
            addresses; None for one that did not resolve.
    """

    addresses: Mapping[str, tuple[str, ...] | None] = field(default_factory=dict)


class ScopeSourceRefusedError(Exception):
    """A scope's policy source URL is refused by this server's settings.

    See source_url_refusal; nothing was cloned or fetched.
    """


class PrivateAddressRefusedError(ScopeSourceRefusedError):
    """A scope's policy source is refused for its address alone, which is private.

    That is, SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES would allow it.
    """


class HostLookupError(Exception):
    """A host name of a scope's source could not be looked up.

    The resolver did not answer or failed (EAI_AGAIN, EAI_FAIL, a system
    error). That says nothing of the name, so the source is not refused: nothing was cloned or
    fetched, and the next op looks the name up again.

    The message names no host: a name git reads in a URL can hold a piece of
    its user, and the op's log line names the source's URL, redacted.

    Attributes:
        host: The name.
        error: What the lookup raised, as it prints.
    """

    def __init__(self, host: str, error: str) -> None:
        super().__init__(
            f"a host name of the source could not be looked up ({error}), so "
            "nothing was fetched; check the server's DNS resolver"
        )
        self.host = host
        self.error = error


def classify_source_url(url: str) -> SourceUrl:
    """How git reads ``url``, a scope's policy source URL (see the module's docstring).

    A remote URL whose host or user starts with ``-``, as any parser
    involved reads it, is unsupported: ssh would take it for an option, and
    git refuses one for ssh (connect.c's "strange hostname"). So is one whose
    host, as any parser involved reads it, is not ASCII: Python looks such a
    name up in IDNA 2003 (ß as ss), curl in its own encoding (xn--zca) or as
    written, and curl matches an http(s) source's pinned address
    (pinned_http_addresses) on the name lowercased in ASCII alone, so git
    would resolve the name again, unchecked. And so is one with a scheme
    other than http and https whose host git reads differently from the
    server (_git_reads_another_host): git would connect to another host than
    the one the server checks and has it connect to.
    """
    source = _classify(url)
    if source.kind is SourceKind.REMOTE and _names_an_option(url):
        return _unsupported(
            "names a host or a user starting with -, which ssh and git would read as an option"
        )
    if source.kind is SourceKind.REMOTE and any(
        holds_host_pattern(host) for host in _hosts_written(url)
    ):
        return _unsupported(HOST_PATTERN_PROBLEM)
    if source.kind is SourceKind.REMOTE and not all(host.isascii() for host in _hosts_written(url)):
        return _unsupported(
            "names a host that is not ASCII, which git and the server could look "
            "up as different names: write an internationalized name in its xn-- "
            "(punycode) form"
        )
    if source.kind is SourceKind.REMOTE and _git_reads_another_host(url):
        return _unsupported(
            "writes its host in a way git reads differently from the server (such "
            "as a / or [ in the user name once percent-decoded, a ? or # before the "
            "path, an @[ after the host, a percent-encoded character in the host, "
            "or a host in brackets that is not an IP address), which no setting "
            "allows"
        )
    return source


def _git_reads_another_host(url: str) -> bool:
    """Whether git may connect to another host than the one the server checks for ``url``.

    The one the server looks up and has it connect to (connect_address);
    ``url`` is a remote URL with a scheme other than http and https.

    git percent-decodes all of such a URL before it reads the host, knows no
    query or fragment, and reads the host in brackets after the first ``@[``
    or a leading ``[`` (connect.c's host_end). It may when its readings of
    the host (_hosts_connected) differ, when the user it is given holds a
    ``[`` once percent-decoded, when what it hands ssh, or connects to for
    git://, is not the URL's own user and host as the server reads them, for
    an IPv6 address the address before its zone (_hands_over_another), or when
    the host is in brackets and is not an IP address: Python reads one, but
    once the server has put the checked address in a git:// URL's host
    (git_cli), the brackets are gone and git reads the host out of the user.
    Not an http(s) URL, whose host alone git is given, nor an scp-like one,
    which git does not decode.
    """
    scheme_length = _scheme_length(url)
    if not (scheme_length and url.startswith("://", scheme_length)):
        return False
    scheme = url[:scheme_length].lower()
    if scheme in ("http", "https"):
        return False
    if len(_hosts_connected(url)) > 1:
        return True
    parts = urlsplit(url)
    user = parts.username
    if user is not None and "[" in unquote(user):
        return True
    host_part = parts.netloc.rpartition("@")[2]
    if host_part.startswith("[") and not _is_address(parts.hostname or ""):
        return True
    return _hands_over_another(url, ssh=scheme != "git")


def _hands_over_another(url: str, *, ssh: bool) -> bool:
    """Whether git hands over anything but the URL's own user and host for ``url``.

    That is, whether what git hands ssh as its destination for ``url``, an
    ssh:// URL (``ssh``), or connects to for a git:// one, is anything but
    the URL's own user (percent-decoded, with its @) and host as Python
    reads them, lowercased.

    git is given the URL without its password (git_cli._remote_for_git),
    percent-decodes all of it, finds its host part as connect.c's
    parse_connect_url does (_git_host_part), and hands over what
    _git_destination reads there. A host name is compared whole, not cut at
    a %. For an IPv6 address with a zone, Python reads all that follows the
    first % as the zone, and the server checks the address before it: that
    address is compared as written, and the zone with its % percent-decoded,
    as git hands it over. So the URL is refused when the zone, decoded, no
    longer starts with a % (it is written %25... or with a % that starts no
    escape, which git keeps): git would decode the escape into the address.
    unquote decodes a %00, which git keeps: in a user both sides read it
    alike, and a host that holds one is refused.
    """
    parts = urlsplit(url)
    host_part = parts.netloc.rpartition("@")[2]
    user = parts.username
    given = url
    if parts.password is not None:
        # git is given the user alone, and no user for an empty one.
        user = user or None
        netloc = f"{user}@{host_part}" if user is not None else host_part
        given = urlunsplit(parts._replace(netloc=netloc))
    rest = unquote(given[_scheme_length(given) + 3 :])
    handed = _git_destination(_git_host_part(rest, "/"), ssh=ssh)
    host = parts.hostname or ""
    if _is_address(host) and "%" in host:
        address, _, zone = host.partition("%")
        zone = unquote(f"%{zone}")
        if not zone.startswith("%"):
            return True
        host = f"{address}{zone}"
    expected = host if user is None else f"{unquote(user)}@{host}"
    return handed.lower() != expected.lower()


def _git_destination(host_part: str, *, ssh: bool) -> str:
    """What git hands ssh as its destination, or connects to for git://, for ``host_part``.

    For ssh with ``ssh``; ``host_part`` is git's host part of a URL,
    percent-decoded (connect.c's get_host_and_port, then get_port for ssh).

    With a ``[`` that starts it or follows its first ``@[``, and its closing
    bracket: what precedes the ``[`` and what the brackets hold; what follows
    them is dropped, and can hold the port. Without: all of it, but a ``:``
    and what follows it when that is empty or a port (_is_port). For ssh,
    unless a port followed the brackets, a port after the first ``:`` is cut
    off as well.
    """
    at_bracket = host_part.find("@[")
    start = at_bracket + 1 if at_bracket != -1 else 0
    closing = host_part.find("]", start + 1) if host_part.startswith("[", start) else -1
    if closing != -1:
        destination = host_part[:start] + host_part[start + 1 : closing]
        port_part = host_part[closing + 1 :]
    else:
        destination = port_part = host_part
    _, colon, port = port_part.partition(":")
    has_port = bool(colon) and _is_port(port)
    if closing == -1 and colon and (has_port or not port):
        destination = destination.partition(":")[0]
    if ssh and not has_port:
        head, colon, port = destination.partition(":")
        if colon and _is_port(port):
            destination = head
    return destination


def _text_problem(url: str) -> str | None:
    """Why ``url`` cannot be a source URL whatever its form; None when it can."""
    if not url.strip():
        return "is empty"
    if any(ord(c) < _FIRST_PRINTABLE or ord(c) == _DEL for c in url):
        # git reads a C string up to its NUL, and Python's URL parser drops
        # tabs and newlines that git keeps.
        return "holds a control character"
    return None


def _classify(url: str) -> SourceUrl:
    problem = _text_problem(url)
    if problem is not None:
        return _unsupported(problem)
    scheme_length = _scheme_length(url)
    if scheme_length and url.startswith("::", scheme_length):
        return _unsupported("names a git remote helper (transport::address)")
    if scheme_length and url.startswith("://", scheme_length):
        return _classify_with_scheme(url, scheme_length)
    colon, slash = url.find(":"), url.find("/")
    if colon == -1 or (slash != -1 and slash < colon):
        return SourceUrl(SourceKind.LOCAL)
    if "://" in url:
        return _unsupported("does not start with a scheme git reads")
    return _classify_scp_like(url)


def _classify_with_scheme(url: str, scheme_length: int) -> SourceUrl:
    """How git reads ``url``, which starts with a scheme of ``scheme_length`` and ``://``."""
    scheme = url[:scheme_length].lower()
    if scheme == "file":
        return SourceUrl(SourceKind.LOCAL)
    if scheme not in _REMOTE_SCHEMES:
        return _unsupported(
            "has a scheme other than https, http, ssh and git, nor is it "
            "git's scp-like [user@]host:path"
        )
    return _classify_scheme_url(url, scheme_length)


def source_url_refusal(url: str) -> str | None:
    """Why a scope's policy source may not be ``url`` on this server; None when it may.

    The reason is worded to follow "policy.url" in an error. Reads
    SCOPES_GIT_ALLOW_LOCAL_SOURCES, SCOPES_GIT_ALLOW_LOCAL_ADDRESSES,
    SCOPES_GIT_ALLOWED_HOSTS and SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES as they
    are now. No host name is looked up: check_stored_source does that.

    Args:
        url: The policy source's URL.

    Returns:
        Why the source may not be ``url``, or None.

    Raises:
        OSError: whether a public address in ``url`` is this server's own
            could not be told (_is_on_private_network).
    """
    source = classify_source_url(url)
    if source.kind is SourceKind.UNSUPPORTED:
        return source.problem
    if source.kind is SourceKind.LOCAL:
        return _local_source_refusal()
    hosts = _hosts_read(url)
    if not opal_server_config.SCOPES_GIT_ALLOW_LOCAL_ADDRESSES and any(map(_is_local_host, hosts)):
        return (
            "names a host on the server itself or its link (a loopback, "
            "link-local, unspecified or cloud metadata address, or localhost), "
            "which a scope's source may be only with "
            f"{ALLOW_LOCAL_ADDRESSES_SETTING}=true on the server"
        )
    reason = _allowed_hosts_refusal(source)
    if reason is not None:
        return reason
    if _refuses_private_addresses() and any(map(_is_on_private_network, hosts)):
        return _ON_PRIVATE_ADDRESS
    return None


def _local_source_refusal() -> str | None:
    """Why a scope's policy source may not be a local one; None when it may."""
    if opal_server_config.SCOPES_GIT_ALLOW_LOCAL_SOURCES:
        return None
    return (
        "is a file:// URL or a path on the server's disk, which a scope's "
        f"source may be only with {ALLOW_LOCAL_SOURCES_SETTING}=true on the "
        "server"
    )


def _allowed_hosts_refusal(source: SourceUrl) -> str | None:
    """Why SCOPES_GIT_ALLOWED_HOSTS refuses ``source``, a remote one; None when it may be."""
    allowed = allowed_hosts()
    if allowed is None:
        return None
    if source.host is None:
        return (
            "writes its host in a way URL parsers can read differently (a percent "
            "sign, a backslash, a second @, a ? or # before the path, or a host "
            "that is not a plain name or IP address), which a scope's source may "
            f"not while the server sets {ALLOWED_HOSTS_SETTING}"
        )
    if source.host not in allowed:
        return f"names a host that is not in the server's {ALLOWED_HOSTS_SETTING}"
    return None


def check_stored_source(url: str, *, redirected: bool = False) -> ResolvedHosts:
    """Check a stored scope's source at ``url`` before a clone or fetch of it.

    Refuses what source_url_refusal refuses, such as a source
    stored before these settings did, and, while addresses are checked
    (checks_addresses), a host name that the op may connect to
    (_hosts_connected) and that resolves to a refused address now, alone or
    among others (_addresses_refusal): PUT looks no name up, and a name's DNS
    can change after it. One that has no address
    is refused where the op connects (pinned_http_addresses and
    connect_address). POLICY_REPO_URL is not checked (is_policy_repo_url),
    but where a redirect leads to it: the operator chose it for the scope that
    names it, not for a source whose host answers with a redirect.
    Each name is looked up once; what it resolved to is returned, for the
    op to connect to.

    Args:
        url: The stored scope's policy source URL.
        redirected: Whether ``url`` is where a redirect of that source leads.

    Returns:
        What each host name the op may connect to resolved to.

    Raises:
        ScopeSourceRefusedError: the source's URL is refused, with why
            (PrivateAddressRefusedError for a private address).
        HostLookupError: a host name could not be looked up (the resolver
            did not answer or failed); the source is not refused.
        OSError: as source_url_refusal says, also of an address a host name
            resolves to.
    """
    if is_policy_repo_url(url) and not redirected:
        return ResolvedHosts()
    reason = source_url_refusal(url)
    if reason is not None:
        raise _refused(reason)
    resolved = ResolvedHosts()
    if checks_addresses():
        found = {host: _resolved(host, None) for host in sorted(_hosts_connected(url))}
        reason = _addresses_refusal(
            [address for addresses in found.values() for address in addresses or ()]
        )
        if reason is not None:
            raise _refused(reason)
        resolved = ResolvedHosts(
            {
                host: tuple(addresses) if addresses is not None else None
                for host, addresses in found.items()
            }
        )
    return resolved


def checks_addresses() -> bool:
    """Whether a scope's source can be refused for the address it is on.

    Its host name is then looked up before each op, and git connects to the
    addresses checked. False only with SCOPES_GIT_ALLOW_LOCAL_ADDRESSES on and
    private addresses taken (SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES on, or
    SCOPES_GIT_ALLOWED_HOSTS set).

    Returns:
        Whether addresses are checked.
    """
    return not opal_server_config.SCOPES_GIT_ALLOW_LOCAL_ADDRESSES or _refuses_private_addresses()


def _refuses_private_addresses() -> bool:
    """Whether a source on a private address is refused for it.

    Not with SCOPES_GIT_ALLOWED_HOSTS set: every source it takes is on a host
    the operator named, which may be on a private network.
    """
    return not opal_server_config.SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES and allowed_hosts() is None


def source_host(url: str) -> str | None:
    """The host a remote ``url`` connects to, which SCOPES_GIT_HOST_SHARE counts git ops for.

    Lowercased, without brackets, a port, a zone or a trailing dot (the
    first in sorted order when the parsers involved read it differently,
    _hosts_connected); None for a local or unsupported URL.

    Args:
        url: A policy source URL.

    Returns:
        The host, or None.
    """
    if classify_source_url(url).kind is not SourceKind.REMOTE:
        return None
    return min(_hosts_connected(url), default=None)


def is_policy_repo_url(url: str) -> bool:
    """Whether ``url`` is POLICY_REPO_URL, the default scope's source.

    The operator sets it and scopes mode stores it as the default scope's
    source: its clones and fetches are not checked, git may read it from
    local disk, and it follows redirects as before.

    PUT /scopes checks it as any other URL. An empty POLICY_REPO_URL is an
    unset one: no source is it.

    Args:
        url: A policy source URL.

    Returns:
        Whether it is POLICY_REPO_URL.
    """
    return url != "" and url == opal_server_config.POLICY_REPO_URL


def local_source_allowed(url: str) -> bool:
    """Whether git may read the source at ``url`` from local disk.

    It may with SCOPES_GIT_ALLOW_LOCAL_SOURCES on, or for POLICY_REPO_URL.

    Args:
        url: A policy source URL.

    Returns:
        Whether git may read it from local disk.
    """
    return bool(opal_server_config.SCOPES_GIT_ALLOW_LOCAL_SOURCES) or (is_policy_repo_url(url))


def allowed_hosts() -> frozenset[str] | None:
    """SCOPES_GIT_ALLOWED_HOSTS, each entry as classify_source_url writes a host.

    None when it is empty, which allows any host.

    An entry that is not a host name or an IP address (which
    validate_source_url_settings stops the server for) matches nothing.

    Returns:
        The allowed hosts, or None.
    """
    entries = opal_server_config.SCOPES_GIT_ALLOWED_HOSTS
    if not entries:
        return None
    return frozenset(host for host in map(_allowed_host_entry, entries) if host is not None)


def checks_redirects(url: str) -> bool:
    """Whether OPAL itself follows the HTTP redirects of a clone or fetch of ``url``.

    Each is checked as a stored source is, before git runs with none
    (git_cli): for an http(s) source, not POLICY_REPO_URL, while addresses
    are checked (checks_addresses) and with SCOPES_GIT_ALLOWED_HOSTS empty
    (with it set, none is followed).

    Args:
        url: A policy source URL.

    Returns:
        Whether OPAL follows the redirects.
    """
    if not checks_addresses() or is_policy_repo_url(url):
        return False
    if allowed_hosts() is not None:
        return False
    return url.partition("://")[0].lower() in ("http", "https")


def follow_no_redirects(url: str) -> bool:
    """Whether a clone or fetch of ``url`` is kept from following HTTP redirects off its host.

    It is with SCOPES_GIT_ALLOWED_HOSTS set, which the host a redirect leads
    to need not be in; not for POLICY_REPO_URL.

    Args:
        url: A policy source URL.

    Returns:
        Whether redirects off its host are refused.
    """
    return allowed_hosts() is not None and not is_policy_repo_url(url)


def validate_source_url_settings() -> None:
    """Stop a scopes server whose SCOPES_GIT_ALLOWED_HOSTS holds an entry that can match no host.

    Raises:
        ValueError: an entry is not a host name or an IP address (a URL, a
            host with a port, an empty entry).
    """
    if not opal_server_config.SCOPES:
        return
    for entry in opal_server_config.SCOPES_GIT_ALLOWED_HOSTS or ():
        if _allowed_host_entry(entry) is None:
            msg = (
                f"{ALLOWED_HOSTS_SETTING} holds {entry!r}, which is not a host name "
                "or an IP address: list hosts alone, such as github.com or "
                "10.0.0.5, comma-separated, with no scheme, user, port or path"
            )
            raise ValueError(msg)


_RESOLVES_LOCAL = (
    "names a host that resolves to an address on the server itself or its link "
    "(a loopback, link-local, unspecified or cloud metadata address), which a "
    f"scope's source may be only with {ALLOW_LOCAL_ADDRESSES_SETTING}=true on the "
    "server"
)
_PRIVATE_ADDRESSES = (
    "a private network (such as 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, "
    "100.64.0.0/10 or fc00::/7), another that the internet does not route, or "
    "another of the server's own, which a scope's "
    f"source may be only with {ALLOW_PRIVATE_ADDRESSES_SETTING}=true on the server, "
    f"or with {ALLOWED_HOSTS_SETTING} there naming the hosts of all scopes' sources: "
    "every other host is then refused, and no redirect is followed"
)
_ON_PRIVATE_ADDRESS = f"names a host on an address of {_PRIVATE_ADDRESSES}"
_RESOLVES_PRIVATE = f"names a host that resolves to an address of {_PRIVATE_ADDRESSES}"
# Documentation addresses (RFC 5737, RFC 3849), which no machine has.
_NO_MACHINES_ADDRESS = {4: "192.0.2.1", 6: "2001:db8::1"}
# What getaddrinfo answers for a name that has no address (EAI_NODATA is not on
# every platform). Any other error of its own is a lookup it could not do.
_NO_ADDRESS_ERRORS = frozenset(
    code for code in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None)) if code is not None
)


def _refused(reason: str) -> ScopeSourceRefusedError:
    """The error for a source refused for ``reason``, worded to follow "the source's URL"."""
    private = reason in (_ON_PRIVATE_ADDRESS, _RESOLVES_PRIVATE)
    error = PrivateAddressRefusedError if private else ScopeSourceRefusedError
    return error(f"the source's URL {reason}")


def _addresses_refusal(addresses: list[str]) -> str | None:
    """Why a source whose host name resolves to ``addresses`` is refused; None when it is not.

    One refused address among them is enough: git may connect to any of them.
    """
    if not opal_server_config.SCOPES_GIT_ALLOW_LOCAL_ADDRESSES and any(
        map(_is_local_host, addresses)
    ):
        return _RESOLVES_LOCAL
    if _refuses_private_addresses() and any(map(_is_on_private_network, addresses)):
        return _RESOLVES_PRIVATE
    return None


def _is_on_private_network(host: str) -> bool:
    """Whether ``host`` is a private address, or another one of this server's own.

    Not a local one (_is_local_host), which SCOPES_GIT_ALLOW_LOCAL_ADDRESSES
    decides alone, nor a host name.

    Raises:
        OSError: whether a public address is the server's own could not be told
            (is_own_address: no socket could be made, say).
    """
    if _is_local_host(host):
        return False
    address = host_address(host)
    if address is None:
        return False
    if is_private_address(address):
        return True
    # Where a socket can bind to any address (Linux's ip_nonlocal_bind), it
    # binds to one no machine has too, and says nothing of this one.
    return is_own_address(str(address)) and not is_own_address(
        _NO_MACHINES_ADDRESS[address.version]
    )


def _resolved(host: str, port: int | None) -> list[str] | None:
    """The addresses host name ``host`` resolves to now, in their usual form.

    None for an IP address, a name that has no address, or one that cannot
    be looked up as written.

    Raises:
        HostLookupError: the lookup could not be done (the resolver did not
            answer or failed), which says nothing of the name.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError:
        return None
    except socket.gaierror as e:
        if e.errno in _NO_ADDRESS_ERRORS:
            return None
        raise HostLookupError(host, str(e)) from None
    except OSError as e:
        # getaddrinfo's EAI_SYSTEM, raised as the OSError of its errno.
        raise HostLookupError(host, str(e)) from None
    found = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        if address not in found:
            found.append(address)
    return found or None


def pinned_http_addresses(
    url: str, resolved: ResolvedHosts | None = None
) -> tuple[str, int, list[str]] | None:
    """The host name, port and addresses git is to connect to for an http(s) ``url``.

    For an http(s) ``url`` on a host name, while addresses are checked
    (checks_addresses) and unless it is POLICY_REPO_URL and the op's check
    looked nothing up for it: the host
    name as curl connects to it (percent-decoded, lowercased; ASCII, as
    classify_source_url refuses any other host; a trailing dot kept), the
    port, and the addresses that name resolves to, which git is to
    connect to (http.curloptResolve) instead of resolving the name again:
    those of ``resolved``, what the op's check found, or, without it, the
    name's now; None otherwise, and for a host that is an IP address as
    written or once decoded, which curl connects to itself.

    Args:
        url: A policy source URL.
        resolved: What the op's check found, if it ran.

    Returns:
        The host name, the port and the addresses, or None.

    Raises:
        ScopeSourceRefusedError: the name resolves to a refused address, or to
            none (git would resolve it again, unchecked).
        HostLookupError: without ``resolved``, the name could not be looked
            up (_resolved).
    """
    if not checks_addresses():
        return None
    if is_policy_repo_url(url) and not (resolved is not None and resolved.addresses):
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or host is None or host == "" or _is_address(host):
        return None
    # curl matches a pin on the name it connects to, which it decodes first;
    # Python's hostname is not decoded, and lowercased only up to a %.
    name = unquote(host).lower()
    if _is_address(name):
        return None
    port = port or (443 if scheme == "https" else 80)
    return name, port, _checked_addresses(name, port, resolved)


def connect_address(url: str, resolved: ResolvedHosts | None = None) -> tuple[str, int, str] | None:
    """The host, port and address ssh or git is to connect to for an ssh or git:// ``url``.

    For an ssh (ssh://, git+ssh://, ssh+git://, scp-like) or git:// ``url``
    on a host name, while addresses are checked (checks_addresses) and unless it
    is POLICY_REPO_URL: the host as git hands it over, lowercased, the port, and
    the first address the name resolved to when the op checked it
    (``resolved``), or resolves to now without it, which ssh or git is to
    connect to instead of resolving the name again; None otherwise.

    Args:
        url: A policy source URL.
        resolved: What the op's check found, if it ran.

    Returns:
        The host, the port and the address, or None.

    Raises:
        ScopeSourceRefusedError: the name resolves to a refused address, or to
            none.
        HostLookupError: without ``resolved``, the name could not be looked
            up (_resolved).
    """
    if not checks_addresses() or is_policy_repo_url(url):
        return None
    found = _connect_host_port(url)
    if found is None or _is_address(found[0]):
        return None
    host, port = found
    return host, port, _checked_addresses(host, port, resolved)[0]


def _connect_host_port(url: str) -> tuple[str, int] | None:
    """The host, lowercased, and the port git connects to for an ssh or git:// ``url``.

    None for another URL, or one with no host.
    """
    scheme_length = _scheme_length(url)
    if scheme_length and url.startswith("://", scheme_length):
        scheme = url[:scheme_length].lower()
        if scheme not in _CONNECT_PORTS:
            return None
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            return None
        return (host, port or _CONNECT_PORTS[scheme]) if host is not None and host != "" else None
    if classify_source_url(url).kind is not SourceKind.REMOTE:
        return None
    host = _ssh_user_and_host(_git_host_part(url, ":")).rpartition("@")[2]
    return (host.lower(), 22) if host else None


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _checked_addresses(host: str, port: int, resolved: ResolvedHosts | None) -> list[str]:
    """The addresses host name ``host`` resolved to at the op's check, or resolves to now.

    Those of ``resolved``, which check_stored_source found none to refuse
    among, or, without it, what it resolves to now.

    Raises:
        ScopeSourceRefusedError: one it resolves to now is refused
            (_addresses_refusal), or there are none.
        HostLookupError: it could not be looked up now (_resolved).
    """
    key = host.split("%", 1)[0].rstrip(".").lower()
    if resolved is not None and key in resolved.addresses:
        checked = resolved.addresses[key]
        if checked is None or len(checked) == 0:
            msg = (
                f"the source's host name {host} does not resolve, and git would "
                "resolve it again unchecked, so nothing was fetched"
            )
            raise ScopeSourceRefusedError(msg)
        return list(checked)
    addresses = _resolved(host, port)
    if addresses is None or len(addresses) == 0:
        msg = (
            f"the source's host name {host} does not resolve, and git would "
            "resolve it again unchecked, so nothing was fetched"
        )
        raise ScopeSourceRefusedError(msg)
    reason = _addresses_refusal(addresses)
    if reason is not None:
        raise _refused(reason)
    return addresses


def _hosts_read(url: str) -> set[str]:
    """The hosts a remote ``url`` may name, as each parser involved may read it.

    For the checks that look nothing up (source_url_refusal): those a
    clone or fetch of it may connect to (_hosts_connected), and git's
    reading of all of the URL, percent-decoded, the user split off at the
    last @ or at the first, which can be a piece of its user or password.
    Lowercased, without brackets, a port, a zone or a trailing dot.
    """
    hosts = _hosts_connected(url)
    scheme_length = _scheme_length(url)
    if scheme_length and url.startswith("://", scheme_length):
        git_reads = _git_host_part(unquote(url[scheme_length + 3 :]), "/")
        hosts |= _written(
            {
                _host_of_authority(git_reads.rpartition("@")[2]),
                _host_of_authority(git_reads.partition("@")[2]),
            }
        )
    return hosts


def _hosts_connected(url: str) -> set[str]:
    """The hosts a clone or fetch of a remote ``url`` may connect to.

    As _hosts_read writes them, which check_stored_source looks up: Python's,
    which OPAL connects to and has ssh or git:// connect to
    (connect_address), and git's for the URL git is given (git_cli),
    percent-decoded (curl decodes an http(s) URL's host, the name git is
    pinned to, pinned_http_addresses; git all of any other URL), the user
    split off at the last @, as ssh does; for an scp-like URL, the host git
    gives ssh. git is given an http(s) URL's host without its user and
    password, which go to it as a credential, and any other URL without its
    password: so no host here is read out of a password, nor out of an
    http(s) URL's user. No host for a URL Python cannot split, which
    classify_source_url refuses.
    """
    scheme_length = _scheme_length(url)
    if not (scheme_length and url.startswith("://", scheme_length)):
        user_and_host = _ssh_user_and_host(_git_host_part(url, ":"))
        return _written({user_and_host.rpartition("@")[2]})
    try:
        parts = urlsplit(url)
        hostname = parts.hostname or ""
    except ValueError:
        return set()
    userinfo, _, host_part = parts.netloc.rpartition("@")
    if parts.scheme in ("http", "https"):
        given = host_part
    else:
        user = userinfo.partition(":")[0]
        rest = url[scheme_length + 3 + len(parts.netloc) :]
        given = f"{user}@{host_part}{rest}" if user else f"{host_part}{rest}"
    git_reads = _git_host_part(unquote(given), "/")
    return _written({hostname, _host_of_authority(git_reads.rpartition("@")[2])})


def _written(hosts: set[str]) -> set[str]:
    """``hosts`` lowercased, without a zone or a trailing dot, and without an empty one."""
    return {host.split("%", 1)[0].rstrip(".").lower() for host in hosts} - {""}


def holds_host_pattern(host: str) -> bool:
    """Whether ``host`` holds a character ssh's known_hosts reads as a list or a pattern.

    A list of hosts or a pattern, as HOST_PATTERN_PROBLEM says.

    Args:
        host: A host name as a parser read it.

    Returns:
        Whether it holds such a character.
    """
    return any(c in _HOST_PATTERN_CHARS or c.isspace() for c in host)


def _hosts_written(url: str) -> set[str]:
    """The hosts of a remote ``url`` as each parser involved reads them.

    Python's, and git's, before and after it percent-decodes the URL,
    the user split off at the last @ or at the first; for an scp-like
    URL, the host git gives ssh. An IPv6 address's brackets and a port
    are taken off, but no zone, trailing dot or percent sign.
    """
    hosts: set[str] = set()
    scheme_length = _scheme_length(url)
    if scheme_length and url.startswith("://", scheme_length):
        with contextlib.suppress(ValueError):
            hosts.add(urlsplit(url).hostname or "")
        rest = url[scheme_length + 3 :]
        for reading in (rest, unquote(rest)):
            host_part = _git_host_part(reading, "/")
            for authority in (
                host_part.rpartition("@")[2],
                host_part.partition("@")[2],
            ):
                hosts.add(_host_of_authority(authority))
    else:
        hosts.add(_ssh_user_and_host(_git_host_part(url, ":")).rpartition("@")[2])
    return hosts - {""}


def _names_an_option(url: str) -> bool:
    """Whether a host or user of a remote ``url`` starts with ``-``, as Python.

    (and curl) or git (which percent-decodes the URL first) reads it,
    the user split off at the last @ or at the first; for an scp-like
    URL, as git gives them to ssh.
    """
    names = []
    scheme_length = _scheme_length(url)
    if scheme_length and url.startswith("://", scheme_length):
        try:
            parts = urlsplit(url)
            names += [parts.hostname or "", parts.username or ""]
        except ValueError:
            pass
        git_reads = _git_host_part(unquote(url[scheme_length + 3 :]), "/")
        for user, _, authority in (
            git_reads.rpartition("@"),
            git_reads.partition("@"),
        ):
            names += [user, _host_of_authority(authority)]
    else:
        user, _, host = _ssh_user_and_host(_git_host_part(url, ":")).rpartition("@")
        names += [user, host, _host_of_authority(host)]
    return any(name.startswith("-") for name in names)


def _host_of_authority(authority: str) -> str:
    """The host of host[:port] or [address][:port]."""
    if authority.startswith("["):
        return authority[1:].partition("]")[0]
    return authority.partition(":")[0]


def _unsupported(problem: str) -> SourceUrl:
    return SourceUrl(SourceKind.UNSUPPORTED, problem=problem)


def _scheme_length(url: str) -> int:
    """The length of the URL scheme ``url`` starts with, as git reads one.

    A scheme is a letter or a digit, then any of letters, digits and
    ``+-.``; 0 for none.
    """
    if not url or url[0] not in _ASCII_ALNUM:
        return 0
    length = 1
    while length < len(url) and url[length] in _SCHEME_CHARS:
        length += 1
    return length


def _classify_scheme_url(url: str, scheme_length: int) -> SourceUrl:
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        # .port raises on a port that is not a number in range.
        _ = parts.port
    except ValueError:
        return _unsupported("does not parse as a URL")
    if hostname is None or hostname == "":
        return _unsupported("names no host")
    # git percent-decodes the URL, then reads the host part as everything
    # up to the first slash (past an IPv6 address's brackets). Over git://
    # it has no user: it connects to user@host as the host's name.
    git_reads = _git_host_part(unquote(url[scheme_length + 3 :]), "/")
    host = None
    if git_reads == parts.netloc and not (parts.scheme == "git" and "@" in git_reads):
        host = _strict_host(git_reads)
    return SourceUrl(SourceKind.REMOTE, host=host)


def _classify_scp_like(url: str) -> SourceUrl:
    host_part = _git_host_part(url, ":")
    if host_part == url:
        # git: "no path specified" ([::1] alone).
        return _unsupported("names no path")
    user_and_host = _ssh_user_and_host(host_part)
    if not user_and_host.rpartition("@")[2]:
        return _unsupported("names no host")
    return SourceUrl(SourceKind.REMOTE, host=_strict_scp_host(host_part))


def _git_host_part(rest: str, separator: str) -> str:
    """The part of ``rest`` git reads as [user@]host[:port].

    As connect.c's parse_connect_url does: everything up to the first ``separator`` past the
    closing bracket of a ``[`` that starts ``rest`` or follows its first
    ``@[``; all of ``rest`` when there is no separator there.
    """
    at_bracket = rest.find("@[")
    start = at_bracket + 1 if at_bracket != -1 else 0
    end = 0
    if rest.startswith("[", start):
        closing = rest.find("]", start + 1)
        if closing != -1:
            end = closing
    found = rest.find(separator, end)
    return rest if found == -1 else rest[:found]


def _ssh_user_and_host(host_part: str) -> str:
    """What git gives ssh as [user@]host for an scp-like URL's host part.

    The brackets of the [ that starts it or follows its first @[ removed, with what
    follows them, then a :port cut off (connect.c's get_host_and_port and
    get_port).
    """
    at_bracket = host_part.find("@[")
    start = at_bracket + 1 if at_bracket != -1 else 0
    if host_part.startswith("[", start):
        closing = host_part.find("]", start + 1)
        if closing != -1:
            host_part = host_part[:start] + host_part[start + 1 : closing]
    head, colon, port = host_part.partition(":")
    if colon and _is_port(port):
        return head
    return host_part


def _strict_host(authority: str) -> str | None:
    """The host of ``authority``, as classify_source_url writes a host.

    ``authority`` is [user[:password]@]host[:port] with a host name or an IP
    address (IPv6 in brackets); None for any other authority.
    """
    userinfo, at, host_port = authority.rpartition("@")
    if at and not _USERINFO.fullmatch(userinfo):
        return None
    if host_port.startswith("["):
        closing = host_port.find("]")
        if closing == -1:
            return None
        port = host_port[closing + 1 :]
        if port and not (port.startswith(":") and _PORT.fullmatch(port[1:])):
            return None
        return _ipv6(host_port[1:closing])
    host, _, port = host_port.partition(":")
    if not _PORT.fullmatch(port):
        return None
    return _host_name(host)


def _strict_scp_host(host_part: str) -> str | None:
    """The host of an scp-like URL's host part, as classify_source_url writes a host.

    The host part is [user@]host, [user@][IPv6] or [host:port]; None for any
    other.
    """
    user, at, host = host_part.rpartition("@")
    if at and not _SCP_USER.fullmatch(user):
        return None
    if not host.startswith("["):
        return _host_name(host)
    if not host.endswith("]"):
        return None
    inner = host[1:-1]
    name, colon, port = inner.partition(":")
    if colon and _HOST_NAME.fullmatch(name) and _is_port(port):
        return _host_name(name)
    return _ipv6(inner)


def _is_port(text: str) -> bool:
    return text.isascii() and text.isdigit() and int(text) < _PORT_END


def _host_name(host: str) -> str | None:
    """``host``, a host name or an IPv4 address, as classify_source_url writes a host.

    None for anything else.
    """
    if not _HOST_NAME.fullmatch(host):
        return None
    try:
        return str(ipaddress.IPv4Address(host))
    except ValueError:
        return host.lower()


def _ipv6(address: str) -> str | None:
    """``address`` in its usual form, when it is an IPv6 address with no zone; None otherwise."""
    if "%" in address:
        return None
    try:
        return str(ipaddress.IPv6Address(address))
    except ValueError:
        return None


def _allowed_host_entry(entry: str) -> str | None:
    """An SCOPES_GIT_ALLOWED_HOSTS entry as classify_source_url writes a host.

    The entry is a host name or an IPv4 address, or an IPv6 address with or
    without its brackets; None for anything else.
    """
    entry = entry.strip()
    if entry.startswith("[") and entry.endswith("]"):
        return _ipv6(entry[1:-1])
    return _host_name(entry) or _ipv6(entry)
