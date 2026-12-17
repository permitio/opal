"""What the git on PATH hands ssh, or a git:// proxy, for a scope source's URL.

For every ssh:// and git:// URL the server takes (scopes.source_url), git
hands ssh as its destination, or a git:// proxy as the host to connect to,
the URL's own user and the host the server looks up and has git connect to
(connect_address). For a git:// URL on a host name, an op gives git the
checked address in the host's place (git_cli), and that address is the host.
For a host that is an IP address, what git hands over is the address Python
reads, whatever zone follows it. Nothing connects: stand-ins for ssh and the
proxy print what git gave them and fail.
"""

import ipaddress
import itertools
import os
import subprocess
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import pytest
from opal_server import git_cli
from opal_server.scopes.source_url import SourceKind, classify_source_url
from opal_server.tests.git_clone import on_path
from opal_server.tests.scope_source_url_test import (
    _HOST_GIT_READS_DIFFERENTLY,
    _ORDINARY_SSH_AND_GIT_URLS,
    _SPECIAL_CHARS,
    _USER_INFO_READ_AS_A_HOST,
    _ZONED_SSH_URL,
    _password_url,
    _source,
)

if TYPE_CHECKING:
    from pathlib import Path

_FAKE_SSH = """#!/bin/sh
for arg in "$@"; do printf 'ssh-arg %s\\n' "$arg" >&2; done
exit 1
"""
_FAKE_PROXY = """#!/bin/sh
printf 'proxy-host %s\\n' "$1" >&2
exit 1
"""

# Users git decodes otherwise than Python's unquote: it keeps a %00 as it is,
# and hands over bytes that are not UTF-8 as they are.
_USERS_GIT_DECODES_ITS_WAY = [
    "ssh://a%00b@host.example/r.git",
    "ssh://a%FFb@host.example/r.git",
]
# Short URLs made of what URL parsers read specially: a scheme, one or two of
# these tokens, and one of these tails.
_TOKENS = [
    "a",
    "name.example",
    "192.0.2.10",
    "[2001:db8::1]",
    "[2001:db8::1%41]",
    "[2001:db8::1%25eth0]",
    "[v1.name.example]",
    "@",
    ":",
    "?",
    "#",
    "[",
    "]",
    "@[",
    "%40",
    "%2F",
    "%5B",
    "%5D",
    "%3A",
    "%3F",
    "%23",
    "%25",
    "%00",
    "\\",
    ".",
    "22",
]
_TAILS = [
    "/r.git",
    "",
    "?@/r.git",
    "/x@[name.example]/y",
    "/x@[name.example]@/y",
    "/x%40%5Bname.example%5D%40/y",
]
_GENERATED = [
    f"{scheme}://{''.join(body)}{tail}"
    for scheme in ("ssh", "git")
    for count in (1, 2)
    for body in itertools.product(_TOKENS, repeat=count)
    for tail in _TAILS
]
_URLS = [
    *_ORDINARY_SSH_AND_GIT_URLS,
    _ZONED_SSH_URL,
    *_HOST_GIT_READS_DIFFERENTLY,
    *(url for url, _ in _USER_INFO_READ_AS_A_HOST.values() if url.startswith("ssh")),
    *(
        _password_url(scheme, char)
        for scheme in ("ssh", "git+ssh", "git")
        for char in _SPECIAL_CHARS
    ),
    *_USERS_GIT_DECODES_ITS_WAY,
    *_GENERATED,
]


def _decoded_as_git_does(text: str) -> str:
    """``text`` percent-decoded as git decodes a URL (url.c's url_decode).

    A %00 is kept, and bytes that are not UTF-8 become surrogate escapes.
    """
    pieces = text.split("%00")
    return "%00".join(unquote(piece, errors="surrogateescape") for piece in pieces)


def _address_python_reads(
    url: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP address Python reads as ``url``'s host; None for a host name.

    The host is cut at a %, which starts an IPv6 address's zone.
    """
    host = (urlsplit(url).hostname or "").partition("%")[0]
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _given_and_expected(url: str, address: str) -> tuple[str, str]:
    """The URL an op gives git for ``url``, and what git is to hand over for it.

    git is given ``url`` without its password (git_cli._remote_for_git), and a
    git:// URL on a host name with ``address``, the checked address, in the
    host's place (git_cli._at_address). It is to hand over the URL's user,
    decoded as git decodes it, with its @, and then that address, or else
    the host the server reads; lowercased. Read from ``url``'s own parts.
    """
    remote = git_cli._remote_for_git(url, _source(url))
    parts = urlsplit(url)
    host = parts.hostname or ""
    given = remote.url
    if _address_python_reads(url) is None and not remote.is_ssh:
        given, host = git_cli._at_address(remote.url, address), address
    user = parts.username
    if user == "" and parts.password is not None:
        # git is given an empty user with a password as no user.
        user = None
    if user is not None:
        host = f"{_decoded_as_git_does(user)}@{host}"
    return given, host.lower()


def _hands_over_expected(url: str, handed: str, expected: str) -> bool:
    """Whether ``handed``, what git hands over for ``url``, is ``expected``.

    For a host that is an IP address, the user and its @ are compared as
    text, and what follows git's last @, cut at a %, must be the address
    Python reads (_address_python_reads); the rest as text, lowercased.
    """
    address = _address_python_reads(url)
    handed = handed.lower()
    if address is None:
        return handed == expected
    user_end, expected_user_end = handed.rfind("@") + 1, expected.rfind("@") + 1
    if handed[:user_end] != expected[:expected_user_end]:
        return False
    try:
        return ipaddress.ip_address(handed[user_end:].partition("%")[0]) == address
    except ValueError:
        return False


def _handed_over(given: str, bin_dir: Path) -> str | None:
    """What the git on PATH hands ssh, or a git:// proxy, for ``given``.

    What it hands ssh as its destination, or a git:// proxy as the host to
    connect to; None when git refuses the URL before it hands anything over.
    """
    done = subprocess.run(  # noqa: S603  # the test's own git ls-remote
        [on_path("git"), "-c", f"core.gitProxy={bin_dir / 'proxy'}", "ls-remote", given],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(bin_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_SSH_COMMAND": str(bin_dir / "ssh"),
            "GIT_SSH_VARIANT": "ssh",
            "GIT_TERMINAL_PROMPT": "0",
        },
        capture_output=True,
        timeout=60,
        check=False,
    )
    lines = done.stderr.decode("utf-8", "surrogateescape").split("\n")
    proxy = [line[len("proxy-host ") :] for line in lines if line.startswith("proxy-host ")]
    ssh = [line[len("ssh-arg ") :] for line in lines if line.startswith("ssh-arg ")]
    if not proxy and not ssh:
        return None
    # ssh [options] destination command: the destination is the next to last.
    handed = proxy or ssh[-2:-1]
    assert len(handed) == 1, done.stderr
    return handed[0]


@pytest.mark.parametrize("address", ["192.0.2.99", "2001:db8::99"])
def test_git_hands_over_the_user_and_the_host_the_server_reads(
    address: str, tmp_path: Path
) -> None:
    """Git hands over the URL's user and the host the server reads, for each URL taken.

    Each URL the classifier takes is run; one git refuses before it hands
    anything over is not compared.
    """
    for name, script in (("ssh", _FAKE_SSH), ("proxy", _FAKE_PROXY)):
        (tmp_path / name).write_text(script)
        (tmp_path / name).chmod(0o755)
    taken = [url for url in _URLS if classify_source_url(url).kind is SourceKind.REMOTE]

    compared = 0
    differs: dict[str, tuple[str, str]] = {}
    for url in taken:
        given, expected = _given_and_expected(url, address)
        handed = _handed_over(given, tmp_path)
        if handed is None:
            continue
        compared += 1
        if not _hands_over_expected(url, handed, expected):
            differs[url] = (handed, expected)

    assert set(_ORDINARY_SSH_AND_GIT_URLS) | {_ZONED_SSH_URL} <= set(taken)
    assert differs == {}
    assert compared >= 100
