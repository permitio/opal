"""A scope source whose host name resolves to a local address.

PUT /scopes resolves no name. Before each clone and fetch of a stored
scope the source's host name is resolved, and a name that resolves to a
loopback, link-local, unspecified or cloud metadata address is refused as
such an address is, unless SCOPES_GIT_ALLOW_LOCAL_ADDRESSES is on. An
http(s) source is then fetched from the addresses that were checked (git's
http.curloptResolve), not from what the name resolves to by the time git
connects. An ssh or git:// source connects to the first address checked
too: ssh gets it as its HostName, and git:// in the host's place
(git_source_pinning_test.py).
"""

import shutil
import socket
import subprocess
from typing import TYPE_CHECKING

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.scopes import source_url
from opal_server.scopes.source_url import (
    ScopeSourceRefusedError,
    check_stored_source,
    source_url_refusal,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from opal_common.tests.log_capture import CapturedRecords
    from opal_server.tests.conftest import GitHttpServer, GitOrigin

_SETTING = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"

# The addresses each name resolves to, and the names asked for, in order.
type _Resolver = tuple[dict[str, list[str]], list[str]]
type _AddressInfo = list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int]]]


@pytest.fixture(autouse=True)
def _refuse_local_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> _Resolver:
    """Names resolve to what the test says; any other name does not resolve."""
    answers: dict[str, list[str]] = {}
    asked: list[str] = []

    def _getaddrinfo(
        host: str, port: int | None, *_args: object, **_kwargs: object
    ) -> _AddressInfo:
        asked.append(host)
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port or 0),
            )
            for address in answers[host]
        ]

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    return answers, asked


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["100.100.100.200"],
        ["168.63.129.16"],
        ["fd00:ec2::254"],
        ["fd00:ec2::23"],
        ["::1"],
        # A DNS64 resolver's answer for a name whose address is 169.254.169.254.
        ["64:ff9b::a9fe:a9fe"],
        ["10.0.0.5", "127.0.0.1"],
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        "https://repo.example.test/org/r.git",
        "ssh://git@repo.example.test/org/r.git",
        "git@repo.example.test:org/r.git",
    ],
)
def test_a_name_that_resolves_to_a_local_address_is_refused(
    url: str, addresses: list[str], resolver: _Resolver
) -> None:
    answers, _ = resolver
    answers["repo.example.test"] = addresses

    assert source_url_refusal(url) is None
    with pytest.raises(ScopeSourceRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.mark.parametrize(
    "url",
    [
        # curl decodes the host it is given; Python does not.
        "https://repo%2Eexample.test/org/r.git",
        # The same, with a user info that, decoded, holds a /: read whole, the
        # URL's host part ends there. git is given the host alone.
        "https://alice:pa%2Fss@repo%2Eexample.test/org/r.git",
    ],
)
def test_the_host_git_reads_is_checked_where_python_reads_another(
    url: str, resolver: _Resolver
) -> None:
    """The name curl connects to resolves to a local address, and the one Python reads elsewhere."""
    answers, _ = resolver
    answers["repo.example.test"] = ["127.0.0.1"]
    answers["repo"] = ["93.184.216.34"]

    with pytest.raises(ScopeSourceRefusedError, match=_SETTING):
        check_stored_source(url)


@pytest.mark.parametrize("addresses", [["10.0.0.5"], ["93.184.216.34", "2001:db8::1"]])
def test_a_name_that_resolves_elsewhere_is_taken(addresses: list[str], resolver: _Resolver) -> None:
    answers, _ = resolver
    answers["repo.example.test"] = addresses

    check_stored_source("https://repo.example.test/org/r.git")


def test_with_the_setting_on_no_name_is_resolved(
    resolver: _Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers, asked = resolver
    answers["repo.example.test"] = ["127.0.0.1"]
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)

    check_stored_source("https://repo.example.test/org/r.git")

    assert asked == []


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData())


def _config(env: dict[str, str]) -> list[tuple[str, str]]:
    count = int(env["GIT_CONFIG_COUNT"])
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)]


@pytest.mark.parametrize(
    ("url", "port"),
    [
        ("https://repo.example.test/org/r.git", 443),
        ("http://repo.example.test/org/r.git", 80),
        ("https://Repo.Example.Test:8443/org/r.git", 8443),
    ],
)
def test_git_fetches_an_http_source_from_the_addresses_checked(
    url: str, port: int, resolver: _Resolver, tmp_path: Path
) -> None:
    answers, _ = resolver
    answers["repo.example.test"] = ["93.184.216.34", "2001:db8::1"]
    source = _source(url)

    with git_cli._git_env(
        source,
        git_cli._remote_for_git(url, source),
        tmp_path / "clone",
        git_cli.pinned_resolve(url),
    ) as (env, _):
        pairs = _config(env)

    assert (
        "http.curloptResolve",
        f"repo.example.test:{port}:93.184.216.34,[2001:db8::1]",
    ) in pairs


_ENCODED_URL = "https://repo%2Eexample.test/org/r.git"


def _two_names(resolver: _Resolver) -> None:
    """The encoded host's name before its first %, and the name curl decodes, differ.

    The name before the first % of the encoded host, and the name curl
    decodes it to, resolve to different addresses.
    """
    answers, _ = resolver
    answers["repo"] = ["93.184.216.34"]
    answers["repo.example.test"] = ["93.184.216.35"]


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        (_ENCODED_URL, "repo.example.test", 443),
        ("http://Repo%2EExample%2ETest:8080/org/r.git", "repo.example.test", 8080),
        # curl matches a pin on the name with its trailing dot.
        ("https://repo%2Eexample.test%2E/org/r.git", "repo.example.test.", 443),
    ],
)
def test_an_http_source_is_pinned_on_its_host_name_as_curl_decodes_it(
    url: str, host: str, port: int, resolver: _Resolver
) -> None:
    """An http source is pinned on its host name as curl decodes it.

    Curl percent-decodes the host it is given and connects to that name:
    git is given the addresses that name was checked at, under that name.
    """
    _two_names(resolver)

    pinned = source_url.pinned_http_addresses(url, check_stored_source(url))

    assert pinned == (host, port, ["93.184.216.35"])


def test_an_encoded_http_name_is_looked_up_as_curl_decodes_it(resolver: _Resolver) -> None:
    """Without the op's check, the name curl connects to is looked up."""
    _two_names(resolver)

    pinned = source_url.pinned_http_addresses(_ENCODED_URL)

    assert pinned == ("repo.example.test", 443, ["93.184.216.35"])


@pytest.mark.parametrize(
    "url",
    [
        "https://[2001:db8::1%25eth0]/org/r.git",
        "https://93%2E184%2E216%2E34/org/r.git",
    ],
)
def test_an_http_source_on_an_address_gets_no_pin(url: str, resolver: _Resolver) -> None:
    """An http source on an address gets no pin and looks no name up.

    An IPv6 address with a zone, or a host that decodes to an address:
    curl connects to the address itself, so there is no name to pin or look
    up.
    """
    _two_names(resolver)
    _, asked = resolver

    assert source_url.pinned_http_addresses(url) is None
    assert asked == []


@pytest.mark.parametrize("host", ["pinned%2Einvalid", "Pinned%2EInvalid%2E"])
@pytest.mark.usefixtures("resolver")
def test_the_git_on_path_connects_where_an_encoded_name_is_pinned(
    host: str, git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """The git on PATH connects to the addresses pinned for a percent-encoded host name.

    What git does with the pin given for a percent-encoded host name: it
    connects to the addresses pinned, never resolving the name itself. The
    addresses are the test server's, given as the op's check found them (the
    check itself refuses a local address).
    """
    make_origin(git_http.root / "repo.git")
    port = git_http.server_address[1]
    url = f"http://{host}:{port}/repo.git"
    checked = source_url.ResolvedHosts({"pinned.invalid": ("127.0.0.1",)})
    pinned = source_url.pinned_http_addresses(url, checked)
    assert pinned is not None
    name, pinned_port, addresses = pinned
    git = shutil.which("git")
    assert git is not None

    done = subprocess.run(  # noqa: S603  # the git on PATH, on the test's own server
        [
            git,
            "-c",
            f"http.curloptResolve={name}:{pinned_port}:{','.join(addresses)}",
            "ls-remote",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "refs/heads/master" in done.stdout


@pytest.mark.asyncio
async def test_opal_s_own_request_of_an_encoded_name_asks_no_other_name_s_address(
    resolver: _Resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPAL's own request for an encoded name asks no address of another name.

    OPAL asks an http(s) source for its redirects itself before git runs
    (_follow_redirects): for a percent-encoded host name it asks no address
    of the name before the first %. It refuses the source there, before git
    runs.
    """
    _two_names(resolver)
    asked: list[str] = []

    async def _ask(
        addresses: list[str], _port: int, _host: str, _scheme: str, _request: bytes
    ) -> bytes:
        asked.extend(addresses)
        return b"HTTP/1.1 200 OK\r\n\r\n"

    monkeypatch.setattr(git_cli, "_ask", _ask)

    with pytest.raises(git_cli.GitCliRefusedSourceError, match="was not checked"):
        await git_cli.cli_clone(
            _ENCODED_URL,
            tmp_path / "clone",
            _source(_ENCODED_URL),
            remote="origin",
            timeout=30,
            resolved=check_stored_source(_ENCODED_URL),
        )

    assert asked == []
    assert not (tmp_path / "clone").exists()


def test_git_is_given_no_addresses_with_the_setting_on(
    resolver: _Resolver, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers, asked = resolver
    answers["repo.example.test"] = ["93.184.216.34"]
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    url = "https://repo.example.test/org/r.git"
    source = _source(url)

    with git_cli._git_env(
        source,
        git_cli._remote_for_git(url, source),
        tmp_path / "clone",
        git_cli.pinned_resolve(url),
    ) as (env, _):
        pairs = _config(env)

    assert [k for k, _ in pairs if k == "http.curloptResolve"] == []
    assert asked == []


@pytest.mark.asyncio
async def test_git_refuses_an_http_source_whose_name_resolves_to_a_local_address_now(
    resolver: _Resolver, tmp_path: Path
) -> None:
    """A name that resolves to a local address by the time git is set up is refused.

    The name was checked before the op, and resolves to a local address by
    the time the op sets git up: refused, before git runs, and the clone's
    lock released.
    """
    answers, _ = resolver
    answers["repo.example.test"] = ["127.0.0.1"]
    url = "https://repo.example.test/org/r.git"
    source = _source(url)

    with pytest.raises(git_cli.GitCliRefusedSourceError, match=_SETTING):
        await git_cli.cli_clone(url, tmp_path / "clone", source, remote="origin", timeout=30)

    assert not (tmp_path / "clone").exists()
    fd = git_cli.take_clone_lock(tmp_path / "clone")
    assert fd is not None
    git_cli.drop_clone_lock(fd)


def _git_of_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """A git first on PATH that says it is ``version``."""
    shims = tmp_path / f"git-{version}"
    shims.mkdir()
    (shims / "git").write_text(f"#!/bin/sh\necho 'git version {version}'\n")
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}:{__import__('os').environ['PATH']}")
    monkeypatch.setattr(git_cli, "_pin_warned", False)


def _warnings(logs: CapturedRecords) -> list[str]:
    return [str(r["message"]) for r in logs.emitted if r["level"].name == "WARNING"]


@pytest.mark.parametrize(("version", "pins"), [("2.36.6", False), ("2.37.0", True)])
def test_only_a_git_that_takes_curlopt_resolve_is_given_the_addresses(
    *,
    version: str,
    pins: bool,
    resolver: _Resolver,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a git that takes http.curloptResolve is given the addresses.

    Git before 2.37 takes http.curloptResolve and ignores it: the addresses
    are not given to it, and a WARNING says, once, that its own resolution is
    not checked.
    """
    answers, _ = resolver
    answers["repo.example.test"] = ["93.184.216.34"]
    _git_of_version(tmp_path, monkeypatch, version)
    url = "https://repo.example.test/org/r.git"

    with capture_records() as logs:
        first = git_cli.pinned_resolve(url)
        second = git_cli.pinned_resolve(url)

    if pins:
        assert first == second == ("repo.example.test", 443, ["93.184.216.34"])
        assert [w for w in _warnings(logs) if "2.37" in w] == []
    else:
        assert first is None
        assert second is None
        warned = [w for w in _warnings(logs) if "2.37" in w]
        assert len(warned) == 1, _warnings(logs)
        assert version in warned[0], _warnings(logs)


@pytest.mark.parametrize("allow", [False, True])
def test_a_scopes_server_with_a_git_that_cannot_pin_warns_at_start(
    *, allow: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_of_version(tmp_path, monkeypatch, "2.34.1")
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", allow)

    with capture_records() as logs:
        git_cli.validate_git_cli_settings()

    warned = [w for w in _warnings(logs) if "2.37" in w]
    assert len(warned) == (0 if allow else 1), _warnings(logs)
