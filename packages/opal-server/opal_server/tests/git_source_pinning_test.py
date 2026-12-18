"""A scope source's clone or fetch connects to the addresses its host name was
checked at (SCOPES_GIT_ALLOW_LOCAL_ADDRESSES off), with either backend.

The git command line is pinned for every remote kind: http(s) through
http.curloptResolve, ssh through HostName (the name kept for its host key,
HostKeyAlias), git:// through the checked address in the URL it is given.
With libgit2 configured, http(s), ssh and git:// sources on a host name
that SCOPES_GIT_ALLOWED_HOSTS does not list go through the git command line
when it can be pinned here; libgit2 resolves the name again itself. A name
that resolves to nothing at the check is refused, not left to git.

The end-to-end tests use names that do not resolve, checked at 127.0.0.1
(the local-address refusal is lifted for them): only a pinned op reaches
the local server.
"""

import asyncio
import shlex
import shutil
import socket
import subprocess
import time

import pytest
from opal_common.schemas.policy_source import (
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
)
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import source_url

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_NAME = "pinned.example.test"
_ADDRESS = "192.0.2.10"
_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    yield
    git_fetcher_module._source_lookups = None


@pytest.fixture
def names(monkeypatch):
    """What the check resolves a name to: these names, the test's answers;
    any other, as the system does."""
    answers = {_NAME: [_ADDRESS]}

    def _getaddrinfo(host, port, *args, **kwargs):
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
def loopback_taken(monkeypatch, names):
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


@pytest.fixture
def git_runs(monkeypatch):
    """Git as the command line would run it, stopped before it starts: its
    arguments, its ssh command and its http.curloptResolve."""
    runs = []

    async def _run_git(args, *, env, timeout, redact, op):
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        config = {
            env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(count)
        }
        runs.append(
            {
                "args": list(args),
                "ssh": env.get("GIT_SSH_COMMAND", ""),
                "pin": config.get("http.curloptResolve"),
            }
        )
        await op.not_started()
        raise _GitStopped(128, "fatal: stopped by the test")

    async def _no_redirect(url, remote, resolved, limit, **kwargs):
        return None

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    # git stands in for itself: OPAL's request for the source's redirects
    # asks nothing of the network either (see git_source_redirect_test).
    monkeypatch.setattr(git_cli, "_redirect_of", _no_redirect)
    return runs


@pytest.fixture
def libgit2_runs(monkeypatch):
    """The libgit2 ops run, stopped before they start."""
    runs = []

    async def _run_in_git_executor(func, *args, **kwargs):
        runs.append(func)
        raise _GitStopped(128, "fatal: stopped by the test")

    monkeypatch.setattr(git_fetcher_module, "run_in_git_executor", _run_in_git_executor)
    return runs


def _source(url: str, auth=None) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=auth or NoAuthData(auth_type="none"),
    )


def _fetcher(tmp_path, url, auth=None) -> GitPolicyFetcher:
    return GitPolicyFetcher(tmp_path / "base", "scope-a", _source(url, auth))


def _ssh_options(command: str) -> list:
    words = shlex.split(command)
    return [words[i + 1] for i, word in enumerate(words) if word == "-o"]


@pytest.mark.parametrize(
    "url, alias",
    [
        (f"ssh://git@{_NAME}/org/r.git", _NAME),
        ("ssh://git@Pinned.Example.Test:2222/org/r.git", f"[{_NAME}]:2222"),
        (f"git@{_NAME}:org/r.git", _NAME),
        (f"git+ssh://git@{_NAME}/org/r.git", _NAME),
    ],
)
@pytest.mark.fetch_backend("cli")
@pytest.mark.asyncio
async def test_ssh_connects_to_the_checked_address_keeping_the_name_for_its_key(
    url, alias, names, git_runs, tmp_path
):
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_repository()

    options = _ssh_options(git_runs[0]["ssh"])
    assert f"HostName={_ADDRESS}" in options
    assert f"HostKeyAlias={alias}" in options
    assert "CheckHostIP=no" in options
    assert any(
        _NAME in arg or "Pinned.Example.Test" in arg for arg in git_runs[0]["args"]
    )


@pytest.mark.parametrize(
    "url, given",
    [
        (f"git://{_NAME}/org/r.git", f"git://{_ADDRESS}/org/r.git"),
        (f"git://{_NAME}:9419/org/r.git", f"git://{_ADDRESS}:9419/org/r.git"),
    ],
)
@pytest.mark.fetch_backend("cli")
@pytest.mark.asyncio
async def test_git_protocol_connects_to_the_checked_address(
    url, given, names, git_runs, tmp_path
):
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_repository()

    assert given in git_runs[0]["args"]
    assert url not in git_runs[0]["args"]


@pytest.mark.fetch_backend("cli")
@pytest.mark.asyncio
async def test_an_ipv6_address_is_written_in_brackets(names, git_runs, tmp_path):
    names[_NAME] = ["2001:db8::5"]

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, f"git://{_NAME}/r.git")._clone_repository()
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, f"git@{_NAME}:r.git")._clone_repository()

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
@pytest.mark.fetch_backend("cli")
@pytest.mark.asyncio
async def test_a_name_that_resolves_to_nothing_is_refused_not_left_to_git(
    url, names, git_runs, tmp_path
):
    with pytest.raises(git_cli.GitCliRefusedSourceError, match="does not resolve"):
        await _fetcher(tmp_path, url)._clone_repository()

    assert git_runs == []


@pytest.mark.parametrize(
    "url",
    [
        f"https://{_NAME}/org/r.git",
        f"ssh://git@{_NAME}/org/r.git",
        f"git@{_NAME}:org/r.git",
        f"git://{_NAME}/org/r.git",
    ],
)
@pytest.mark.asyncio
async def test_with_libgit2_configured_a_source_on_a_name_goes_through_git(
    url, names, git_runs, libgit2_runs, tmp_path
):
    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_repository()

    assert len(git_runs) == 1 and libgit2_runs == []


@pytest.mark.parametrize(
    "case",
    ["listed", "local addresses allowed", "policy repo", "address", "local"],
)
@pytest.mark.asyncio
async def test_with_libgit2_configured_these_sources_stay_on_libgit2(
    case, names, git_runs, libgit2_runs, tmp_path, monkeypatch, git_origin
):
    url = f"https://{_NAME}/org/r.git"
    if case == "listed":
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [_NAME])
    elif case == "local addresses allowed":
        monkeypatch.setattr(
            opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True
        )
    elif case == "policy repo":
        monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    elif case == "address":
        url = "https://192.0.2.10/org/r.git"
    else:
        url = git_origin.url

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_repository()

    assert git_runs == [] and len(libgit2_runs) == 1


@pytest.mark.asyncio
async def test_an_http_source_stays_on_libgit2_with_a_git_that_cannot_be_pinned(
    names, git_runs, libgit2_runs, tmp_path, monkeypatch
):
    monkeypatch.setattr(git_cli, "_git_pins", lambda: False)

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, f"https://{_NAME}/org/r.git")._clone_repository()

    assert git_runs == [] and len(libgit2_runs) == 1


@pytest.mark.asyncio
async def test_an_ssh_source_stays_on_libgit2_where_ssh_cannot_run(
    names, git_runs, libgit2_runs, tmp_path, monkeypatch
):
    def _no_entry(uid):
        raise KeyError(uid)

    async def _no_key_scan(self):
        pass

    monkeypatch.setattr(git_cli.pwd, "getpwuid", _no_entry)
    monkeypatch.setattr(GitPolicyFetcher, "_prepare_libgit2_ssh", _no_key_scan)

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, f"git@{_NAME}:org/r.git")._clone_repository()

    assert git_runs == [] and len(libgit2_runs) == 1


@pytest.mark.parametrize("cli", [False, True])
def test_a_libgit2_server_warns_at_start_of_what_it_cannot_pin(cli, monkeypatch):
    from opal_common.tests.log_capture import capture_records

    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", cli)

    def _no_entry(uid):
        raise KeyError(uid)

    monkeypatch.setattr(git_cli.pwd, "getpwuid", _no_entry)

    with capture_records() as logs:
        try:
            git_cli.validate_git_cli_settings()
        except ValueError:
            pass

    warned = [
        r["message"]
        for r in logs.emitted
        if r["level"].name == "WARNING"
        and "libgit2" in r["message"]
        and "ssh" in r["message"].lower()
    ]
    assert len(warned) == (0 if cli else 1), warned


@pytest.mark.parametrize("backend", ["cli", "libgit2"])
@pytest.mark.asyncio
async def test_an_http_source_is_fetched_from_the_checked_address(
    backend, loopback_taken, git_http, make_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", backend == "cli"
    )
    make_origin(git_http.root / "repo.git")
    url = f"http://{_NAME}:{git_http.server_address[1]}/repo.git"
    fetcher = _fetcher(tmp_path, url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


@pytest.mark.parametrize("backend", ["cli", "libgit2"])
@pytest.mark.asyncio
async def test_an_ssh_source_is_fetched_from_the_checked_address(
    backend, loopback_taken, sshd, git_origin, tmp_path, monkeypatch
):
    """Ssh reaches the local sshd only through the checked address, and records
    its key under the source's own name and port."""
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", backend == "cli"
    )
    user = subprocess.run(
        ["id", "-un"], capture_output=True, text=True, check=True
    ).stdout.strip()
    url = f"ssh://{user}@{_NAME}:{sshd.port}{git_origin.path}"
    auth = SSHAuthData(username="git", private_key=sshd.client_key)
    fetcher = _fetcher(tmp_path, url, auth)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)
    record = git_cli.host_key_record(
        fetcher._repo_path.parent, _NAME, sshd.port
    ).read_text()
    assert record.startswith(f"[{_NAME}]:{sshd.port} ")


@pytest.fixture
def git_daemon(tmp_path):
    """``git daemon`` on 127.0.0.1, exporting the repositories under its
    root."""
    root = tmp_path / "daemon"
    root.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen(
        [
            "git",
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


@pytest.mark.parametrize("backend", ["cli", "libgit2"])
@pytest.mark.asyncio
async def test_a_git_protocol_source_is_fetched_from_the_checked_address(
    backend, loopback_taken, git_daemon, make_origin, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", backend == "cli"
    )
    root, port = git_daemon
    make_origin(root / "repo.git")
    url = f"git://{_NAME}:{port}/repo.git"
    fetcher = _fetcher(tmp_path, url)

    await fetcher.fetch_and_notify_on_changes()

    assert fetcher._discover_repository(fetcher._repo_path)


def test_the_clone_keeps_the_source_s_url_not_the_address(
    loopback_taken, git_daemon, make_origin, tmp_path, monkeypatch
):
    import pygit2

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", True)
    root, port = git_daemon
    make_origin(root / "repo.git")
    url = f"git://{_NAME}:{port}/repo.git"
    fetcher = _fetcher(tmp_path, url)

    asyncio.run(fetcher.fetch_and_notify_on_changes())

    repo = pygit2.Repository(str(fetcher._repo_path))
    try:
        assert repo.remotes["origin"].url == url
    finally:
        repo.free()
