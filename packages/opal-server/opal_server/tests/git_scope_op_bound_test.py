"""A scope never has more than one clone or fetch alive, and the host share
(SCOPES_GIT_HOST_SHARE) counts an op for each address its host name was checked
at as well as for the name.

So many names of one address that does not answer share one share, and a
token held to a few scopes holds at most that many timed-out ops,
whatever names and addresses its sources name. A new op of a scope whose
previous op is still running, past its timeout or not, is refused
(GitScopeOpInFlight, a GitConcurrencyLimitExceeded): a pass's sync is
retried by the next pass, and a sync outside a pass waits for that op and
syncs once more (skipped_sync_retry_test).
"""

import socket
import threading

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceeded,
    GitHostShareExceeded,
    GitPolicyFetcher,
    git_op_in_flight,
    shutdown_git_executor,
)
from opal_server.scopes import source_url

_SILENT = "192.0.2.66"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.2)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 8)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 10)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", 0.5)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    shutdown_git_executor()
    yield
    shutdown_git_executor()
    git_fetcher_module._source_lookups = None


@pytest.fixture
def names(monkeypatch):
    """Every name under .example.test resolves to the address this maps it to,
    _SILENT unless the test says otherwise; and is listed in
    SCOPES_GIT_ALLOWED_HOSTS, so that libgit2 fetches it."""
    addresses = {}
    listed = []

    def _getaddrinfo(host, port, *args, **kwargs):
        looked_up.append(host)
        if not host.endswith(".example.test"):
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (addresses.get(host, _SILENT), 0),
            )
        ]

    monkeypatch.setattr(source_url.socket, "getaddrinfo", _getaddrinfo)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", listed)
    return addresses, listed


looked_up = []


@pytest.fixture
def silent_remote(monkeypatch):
    """libgit2 clones that never get an answer: each runs until the test ends.
    The URLs they were started for."""
    release = threading.Event()
    started = []

    def _clone_repository(url, path, **kwargs):
        started.append(url)
        release.wait(30)
        raise OSError("released")

    monkeypatch.setattr(git_fetcher_module, "clone_repository", _clone_repository)
    yield started
    release.set()


def _fetcher(tmp_path, scope_id, name, names):
    _, listed = names
    listed.append(name)
    source = GitPolicyScopeSource(
        source_type="git",
        url=f"https://{name}/org/r.git",
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    return GitPolicyFetcher(tmp_path / "base", scope_id, source)


async def _hang(fetcher):
    with pytest.raises(TimeoutError):
        await fetcher._clone_repository()


@pytest.mark.asyncio
async def test_names_of_one_address_share_one_share(names, silent_remote, tmp_path):
    """Four names of one silent address take the share (4 of 8); the fifth name
    is refused, though no name has an op of its own."""
    for n in range(4):
        await _hang(_fetcher(tmp_path, f"scope-{n}", f"n{n}.example.test", names))

    with pytest.raises(GitHostShareExceeded, match=_SILENT):
        await _fetcher(
            tmp_path, "scope-4", "n4.example.test", names
        )._clone_repository()

    assert len(silent_remote) == 4


@pytest.mark.asyncio
async def test_names_of_other_addresses_keep_their_own_shares(
    names, silent_remote, tmp_path
):
    addresses, _ = names
    for n in range(4):
        await _hang(_fetcher(tmp_path, f"scope-{n}", f"n{n}.example.test", names))
    addresses["other.example.test"] = "192.0.2.77"

    await _hang(_fetcher(tmp_path, "scope-x", "other.example.test", names))

    assert len(silent_remote) == 5


@pytest.mark.asyncio
async def test_a_scope_s_repeated_passes_start_one_op(names, silent_remote, tmp_path):
    fetcher = _fetcher(tmp_path, "scope-a", "a.example.test", names)
    await fetcher.fetch_and_notify_on_changes()
    assert git_op_in_flight(fetcher._source_id)

    for _ in range(5):
        await _fetcher(
            tmp_path, "scope-a", "a.example.test", names
        ).fetch_and_notify_on_changes()

    assert len(silent_remote) == 1


@pytest.mark.asyncio
async def test_a_scope_pointed_at_new_names_gets_no_new_op_while_one_hangs(
    names, silent_remote, tmp_path
):
    """Each new name a new address too: no share is reached, and the scope
    still has one op alive."""
    addresses, _ = names
    await _hang(_fetcher(tmp_path, "scope-a", "a0.example.test", names))

    for n in range(1, 6):
        addresses[f"a{n}.example.test"] = f"192.0.2.{100 + n}"
        with pytest.raises(GitConcurrencyLimitExceeded, match="scope-a"):
            await _fetcher(
                tmp_path, "scope-a", f"a{n}.example.test", names
            )._clone_repository()

    assert silent_remote == ["https://a0.example.test/org/r.git"]


@pytest.mark.asyncio
async def test_a_token_held_to_a_few_scopes_holds_that_many_hung_ops(
    names, silent_remote, tmp_path
):
    addresses, _ = names
    for round_ in range(4):
        for scope in ("scope-a", "scope-b"):
            name = f"{scope}-{round_}.example.test"
            addresses[name] = (
                f"192.0.2.{10 * round_ + (1 if scope == 'scope-a' else 2)}"
            )
            fetcher = _fetcher(tmp_path, scope, name, names)
            try:
                await fetcher._clone_repository()
            except TimeoutError, GitConcurrencyLimitExceeded:
                pass

    assert len(silent_remote) == 2


@pytest.mark.asyncio
async def test_once_its_op_returns_the_scope_runs_again(names, tmp_path, monkeypatch):
    release = threading.Event()
    calls = []

    def _clone_repository(url, path, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            release.wait(30)
        raise OSError("no remote here")

    monkeypatch.setattr(git_fetcher_module, "clone_repository", _clone_repository)
    first = _fetcher(tmp_path, "scope-a", "a.example.test", names)
    await _hang(first)
    with pytest.raises(GitConcurrencyLimitExceeded):
        await _fetcher(tmp_path, "scope-a", "b.example.test", names)._clone_repository()

    release.set()
    for _ in range(500):
        if not git_op_in_flight(first._source_id):
            break
        await __import__("asyncio").sleep(0.01)

    with pytest.raises(OSError, match="no remote here"):
        await _fetcher(tmp_path, "scope-a", "b.example.test", names)._clone_repository()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_forked_worker_does_not_wait_for_the_master_s_op(
    names, silent_remote, tmp_path, monkeypatch
):
    """The master's hung op runs on a thread the forked worker does not have:

    the worker starts the scope's op. The fork handler runs here on
    stand-ins for the globals it resets that belong to the whole
    session.
    """
    import weakref

    await _hang(_fetcher(tmp_path, "scope-a", "a.example.test", names))
    for name, value in (
        ("_git_busy_lock", threading.Lock()),
        ("_live_ops_semaphores", weakref.WeakKeyDictionary()),
        ("_git_busy", set()),
        ("_repack_lock_fds", set()),
        ("_repack_lock", threading.Lock()),
    ):
        monkeypatch.setattr(git_fetcher_module, name, value)

    git_fetcher_module._reset_git_executor_after_fork()

    await _hang(_fetcher(tmp_path, "scope-a", "b.example.test", names))
    assert len(silent_remote) == 2


@pytest.mark.asyncio
async def test_a_busy_scope_is_refused_before_its_name_is_looked_up(
    names, silent_remote, tmp_path
):
    await _hang(_fetcher(tmp_path, "scope-a", "a.example.test", names))
    looked_up.clear()

    with pytest.raises(GitConcurrencyLimitExceeded):
        await _fetcher(tmp_path, "scope-a", "b.example.test", names)._clone_repository()

    assert looked_up == []
