"""A scope source's clone or fetch connects to the addresses its host name was checked at.

That is with SCOPES_GIT_ALLOW_LOCAL_ADDRESSES off.

Git is pinned for every remote kind: http(s) through http.curloptResolve,
ssh through HostName (the name kept for its host key, HostKeyAlias), git://
through the checked address in the URL it is given. A name that resolves to
nothing at the check is refused, not left to git.

The end-to-end tests use names that do not resolve, checked at 127.0.0.1
(the local-address refusal is lifted for them): only a pinned op reaches
the local server.
"""

import os
import pwd
import shlex
import shutil
import socket
import subprocess
import time
from typing import TYPE_CHECKING, Any, Never, TypedDict

import pygit2
import pytest
from opal_common.schemas.policy_source import SSHAuthData
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.git_clone import git_source_with as _source

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from opal_server.tests.conftest import GitHttpServer, GitOrigin, Sshd

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_NAME = "pinned.example.test"
_ADDRESS = "192.0.2.10"
_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    yield
    git_fetcher_module._source_lookups = None


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """What the check resolves a name to.

    These names resolve to the test's answers; any other, as the system resolves it.
    """
    answers = {_NAME: [_ADDRESS]}

    def _getaddrinfo(
        host: str, port: int | None, *args: Any, **kwargs: Any
    ) -> Sequence[
        tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str | int | bytes, ...]]
    ]:
        if host in answers:
            return [
                (
                    socket.AF_INET6 if ":" in a else socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (a, port or 0),
                )
                for a in answers[host]
            ]
        if host.endswith(".example.test"):
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return _real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    return answers


@pytest.fixture
def loopback_taken(
    monkeypatch: pytest.MonkeyPatch, names: dict[str, list[str]]
) -> dict[str, list[str]]:
    """The check takes 127.0.0.1, for a name answered with it."""
    names[_NAME] = ["127.0.0.1"]
    is_local = source_url._is_local_host
    monkeypatch.setattr(
        source_url,
        "_is_local_host",
        lambda host: host != "127.0.0.1" and is_local(host),
    )
    return names


class _GitStopped(git_cli.GitCliError):
    pass


class _GitRun(TypedDict):
    """How the stand-in for git was run: its arguments, ssh command and http.curloptResolve."""

    args: list[str]
    ssh: str
    pin: str | None


@pytest.fixture
def git_runs(monkeypatch: pytest.MonkeyPatch) -> list[_GitRun]:
    """Git as the command line would run it, stopped before it starts.

    Gives its arguments, its ssh command and its http.curloptResolve.
    """
    runs: list[_GitRun] = []

    async def _run_git(
        args: list[str], *, env: dict[str, str], op: git_cli._Op, **_kwargs: Any
    ) -> Never:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)}
        runs.append(
            {
                "args": list(args),
                "ssh": env.get("GIT_SSH_COMMAND", ""),
                "pin": config.get("http.curloptResolve"),
            }
        )
        await op.not_started()
        raise _GitStopped(128, "fatal: stopped by the test")

    async def _no_redirect(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    # git stands in for itself: OPAL's request for the source's redirects
    # asks nothing of the network either (see git_source_redirect_test).
    monkeypatch.setattr(git_cli, "_redirect_of", _no_redirect)
    return runs


def _fetcher(tmp_path: Path, url: str, auth: SSHAuthData | None = None) -> GitPolicyFetcher:
    return GitPolicyFetcher(tmp_path / "base", "scope-a", _source(url, auth))


def _ssh_options(command: str) -> list[str]:
    words = shlex.split(command)
    return [words[i + 1] for i, word in enumerate(words) if word == "-o"]


@pytest.mark.parametrize(
    ("url", "alias"),
    [
        (f"ssh://git@{_NAME}/org/r.git", _NAME),
        ("ssh://git@Pinned.Example.Test:2222/org/r.git", f"[{_NAME}]:2222"),
        (f"git@{_NAME}:org/r.git", _NAME),
        (f"git+ssh://git@{_NAME}/org/r.git", _NAME),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_ssh_connects_to_the_checked_address_keeping_the_name_for_its_key(
    url: str, alias: str, git_runs: list[_GitRun], tmp_path: Path
) -> None:
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_measured()

    options = _ssh_options(git_runs[0]["ssh"])
    assert f"HostName={_ADDRESS}" in options
    assert f"HostKeyAlias={alias}" in options
    assert "CheckHostIP=no" in options
    assert any(_NAME in arg or "Pinned.Example.Test" in arg for arg in git_runs[0]["args"])


@pytest.mark.parametrize(
    ("url", "given"),
    [
        (f"git://{_NAME}/org/r.git", f"git://{_ADDRESS}/org/r.git"),
        (f"git://{_NAME}:9419/org/r.git", f"git://{_ADDRESS}:9419/org/r.git"),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_git_protocol_connects_to_the_checked_address(
    url: str, given: str, git_runs: list[_GitRun], tmp_path: Path
) -> None:
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_measured()

    assert given in git_runs[0]["args"]
    assert url not in git_runs[0]["args"]


@pytest.mark.asyncio
async def test_an_ipv6_address_is_written_in_brackets(
    names: dict[str, list[str]], git_runs: list[_GitRun], tmp_path: Path
) -> None:
    names[_NAME] = ["2001:db8::5"]

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, f"git://{_NAME}/r.git")._clone_measured()
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, f"git@{_NAME}:r.git")._clone_measured()

    assert "git://[2001:db8::5]/r.git" in git_runs[0]["args"]
    assert "HostName=2001:db8::5" in _ssh_options(git_runs[1]["ssh"])


@pytest.mark.parametrize(
    "url",
    [
        "https://nowhere.example.test/org/r.git",
        "ssh://git@nowhere.example.test/org/r.git",
        "git@nowhere.example.test:org/r.git",
        "git://nowhere.example.test/org/r.git",
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_a_name_that_resolves_to_nothing_is_refused_not_left_to_git(
    url: str, git_runs: list[_GitRun], tmp_path: Path
) -> None:
    with pytest.raises(git_cli.GitCliRefusedSourceError, match="does not resolve"):
        await _fetcher(tmp_path, url)._clone_measured()

    assert git_runs == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("loopback_taken")
async def test_an_http_source_is_fetched_from_the_checked_address(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    make_origin(git_http.root / "repo.git")
    url = f"http://{_NAME}:{git_http.server_address[1]}/repo.git"
    fetcher = _fetcher(tmp_path, url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.asyncio
@pytest.mark.usefixtures("loopback_taken")
async def test_an_ssh_source_is_fetched_from_the_checked_address(
    sshd: Sshd, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """Ssh reaches the local sshd only through the checked address.

    It records the sshd's key under the source's own name and port.
    """
    user = pwd.getpwuid(os.geteuid()).pw_name
    url = f"ssh://{user}@{_NAME}:{sshd.port}{git_origin.path}"
    auth = SSHAuthData(username="git", private_key=sshd.client_key)
    fetcher = _fetcher(tmp_path, url, auth)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)
    record = git_cli.host_key_record(fetcher._repo_path.parent, _NAME, sshd.port).read_text()
    assert record.startswith(f"[{_NAME}]:{sshd.port} ")


@pytest.fixture
def git_daemon(tmp_path: Path) -> Iterator[tuple[Path, int]]:
    """``git daemon`` on 127.0.0.1, exporting the repositories under its root."""
    root = tmp_path / "daemon"
    root.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    git = shutil.which("git")
    assert git is not None
    proc = subprocess.Popen(  # noqa: S603  # the test's own git daemon, no outside input
        [
            git,
            "daemon",
            "--export-all",
            "--reuseaddr",
            f"--base-path={root}",
            "--listen=127.0.0.1",
            f"--port={port}",
            str(root),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 15
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            if time.monotonic() > deadline or proc.poll() is not None:
                proc.kill()
                pytest.skip("git daemon did not start")
            time.sleep(0.05)
    yield root, port
    proc.terminate()
    proc.wait(5)


@pytest.mark.asyncio
@pytest.mark.usefixtures("loopback_taken")
async def test_a_git_protocol_source_is_fetched_from_the_checked_address(
    git_daemon: tuple[Path, int], make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    root, port = git_daemon
    make_origin(root / "repo.git")
    url = f"git://{_NAME}:{port}/repo.git"
    fetcher = _fetcher(tmp_path, url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)
    repo = pygit2.Repository(str(fetcher._repo_path))
    try:
        assert repo.remotes["origin"].url == url, (
            "the clone must keep the source's URL, not the checked address"
        )
    finally:
        repo.free()
