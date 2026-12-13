"""A scope never has more than one clone or fetch alive, and the host share
(SCOPES_GIT_HOST_SHARE) counts an op for each address its host name was checked
at as well as for the name.

So many names of one address that does not answer share one share, and a
token held to a few scopes holds at most that many timed-out ops,
whatever names and addresses its sources name. A new op of a scope whose
previous op is still running, past its timeout or not, is refused
(GitScopeOpInFlight, a GitConcurrencyLimitExceeded): a pass's sync is
retried by the next pass, which meanwhile fetches its clone through the
clone's other scopes, and a sync outside a pass waits for that op and syncs
once more (skipped_sync_retry_test).
"""

import asyncio
import socket
import threading

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, GitCliTimeoutError
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceeded,
    GitHostShareExceeded,
    GitPolicyFetcher,
    git_op_in_flight,
    shutdown_git_executor,
)
from opal_server.scopes import source_url
from opal_server.scopes.service import ScopesService

_SILENT = "192.0.2.66"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    """Short timeouts, and an op's bound (cli_op_bound), which a sync outside
    a pass waits for it, is its timeout: no kill grace, kill wait or slack."""
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.2)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 0.2)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(git_fetcher_module, "_CLI_OP_BOUND_SLACK_SECONDS", 0.0)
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
    _SILENT unless the test says otherwise."""
    addresses = {}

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
    return addresses


looked_up = []


class _Clones:
    """Stands in for git_cli.cli_clone: each clone is a git whose remote never
    answers, stopped at its timeout, whose processes outlive the stop until
    the test lets them go (its ``on_gone``). Those taken from ``answering``
    on answer at once with a git error instead."""

    def __init__(self, answering: int = 0) -> None:
        self.started = []
        self.alive = []
        self._answering = answering

    async def __call__(
        self, url, path, source, *, timeout, on_gone, on_started, **kwargs
    ):
        self.started.append(url)
        on_started()
        if self._answering and len(self.started) >= self._answering:
            on_gone(False)
            raise GitCliError(128, "fatal: no remote here")
        await asyncio.sleep(timeout)
        self.alive.append(on_gone)
        raise GitCliTimeoutError(f"git ran past its {timeout}s timeout")

    def let_go(self) -> None:
        while self.alive:
            self.alive.pop()(False)


@pytest.fixture
def silent_remote(monkeypatch):
    """Clones that never get an answer, each alive until the test ends; the
    URLs they were started for."""
    clones = _Clones()
    monkeypatch.setattr(git_fetcher_module, "cli_clone", clones)
    yield clones.started
    clones.let_go()


def _fetcher(tmp_path, scope_id, name, names):
    source = GitPolicyScopeSource(
        source_type="git",
        url=f"https://{name}/org/r.git",
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    return GitPolicyFetcher(tmp_path / "base", scope_id, source)


async def _hang(fetcher):
    with pytest.raises(TimeoutError):
        await fetcher._clone_measured()


@pytest.mark.asyncio
async def test_names_of_one_address_share_one_share(names, silent_remote, tmp_path):
    """Four names of one silent address take the share (4 of 8); the fifth name
    is refused, though no name has an op of its own."""
    for n in range(4):
        await _hang(_fetcher(tmp_path, f"scope-{n}", f"n{n}.example.test", names))

    with pytest.raises(GitHostShareExceeded, match=_SILENT):
        await _fetcher(tmp_path, "scope-4", "n4.example.test", names)._clone_measured()

    assert len(silent_remote) == 4


@pytest.mark.asyncio
async def test_names_of_other_addresses_keep_their_own_shares(
    names, silent_remote, tmp_path
):
    addresses = names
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
    addresses = names
    await _hang(_fetcher(tmp_path, "scope-a", "a0.example.test", names))

    for n in range(1, 6):
        addresses[f"a{n}.example.test"] = f"192.0.2.{100 + n}"
        with pytest.raises(GitConcurrencyLimitExceeded, match="scope-a"):
            await _fetcher(
                tmp_path, "scope-a", f"a{n}.example.test", names
            )._clone_measured()

    assert silent_remote == ["https://a0.example.test/org/r.git"]


@pytest.mark.asyncio
async def test_a_token_held_to_a_few_scopes_holds_that_many_hung_ops(
    names, silent_remote, tmp_path
):
    addresses = names
    for round_ in range(4):
        for scope in ("scope-a", "scope-b"):
            name = f"{scope}-{round_}.example.test"
            addresses[name] = (
                f"192.0.2.{10 * round_ + (1 if scope == 'scope-a' else 2)}"
            )
            fetcher = _fetcher(tmp_path, scope, name, names)
            try:
                await fetcher._clone_measured()
            except TimeoutError, GitConcurrencyLimitExceeded:
                pass

    assert len(silent_remote) == 2


@pytest.mark.asyncio
async def test_once_its_op_is_gone_the_scope_runs_again(names, tmp_path, monkeypatch):
    clones = _Clones(answering=2)
    monkeypatch.setattr(git_fetcher_module, "cli_clone", clones)
    first = _fetcher(tmp_path, "scope-a", "a.example.test", names)
    await _hang(first)
    with pytest.raises(GitConcurrencyLimitExceeded):
        await _fetcher(tmp_path, "scope-a", "b.example.test", names)._clone_measured()

    clones.let_go()

    assert not git_op_in_flight(first._source_id)
    with pytest.raises(GitCliError, match="no remote here"):
        await _fetcher(tmp_path, "scope-a", "b.example.test", names)._clone_measured()
    assert len(clones.started) == 2


@pytest.mark.asyncio
async def test_a_forked_worker_does_not_wait_for_the_master_s_op(
    names, silent_remote, tmp_path, monkeypatch
):
    """The master's hung op is a git the forked worker did not start: the
    worker starts the scope's op. The fork handler runs here on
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
        await _fetcher(tmp_path, "scope-a", "b.example.test", names)._clone_measured()

    assert looked_up == []


@pytest.mark.asyncio
async def test_a_sync_waits_for_its_scope_s_op_queued_for_a_slot(
    names, tmp_path, monkeypatch
):
    """The scope's op waits for the only git slot, which a repack holds for
    longer than that op may run (its bound, here its 0.2s timeout). A sync of
    the scope outside a pass, refused for that op, waits until the op has
    taken the slot and ended, then syncs once more: the bound counts from
    when the op took its slot, not from when it was queued."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    addresses = names
    addresses["moved.example.test"] = "192.0.2.77"
    clones = _Clones(answering=1)
    monkeypatch.setattr(git_fetcher_module, "cli_clone", clones)
    gate = threading.Event()
    repack = asyncio.create_task(
        git_fetcher_module.run_in_git_executor(gate.wait, timeout=5)
    )
    await asyncio.sleep(0.05)
    queued = asyncio.create_task(
        _fetcher(tmp_path, "scope-s", "s.example.test", names)._clone_measured()
    )
    await asyncio.sleep(0.05)
    assert git_fetcher_module.scope_op_bound("scope-s") is not None
    assert clones.started == [], "the scope's op did not wait for the slot"

    moved = _fetcher(tmp_path, "scope-s", "moved.example.test", names)
    sync = asyncio.create_task(moved.fetch_and_notify_on_changes(force_fetch=True))
    await asyncio.sleep(0.5)
    gate.set()
    await repack
    with pytest.raises(GitCliError):
        await queued
    await asyncio.wait_for(sync, 5)

    assert clones.started == [
        "https://s.example.test/org/r.git",
        "https://moved.example.test/org/r.git",
    ]


class _Store:
    def __init__(self, scopes) -> None:
        self._scopes = {scope.scope_id: scope for scope in scopes}

    async def all(self):
        return list(self._scopes.values())

    async def get(self, scope_id):
        return self._scopes[scope_id]


def _on(scope_id: str, url: str, branch: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git", url=url, branch=branch, auth=NoAuthData()
        ),
    )


def _tracking_head(clone, branch: str) -> str:
    repo = pygit2.Repository(str(clone))
    try:
        return str(repo.references[f"refs/remotes/origin/{branch}"].target)
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_pass_fetches_a_clone_whose_first_scope_has_an_op_elsewhere(
    git_origin, make_origin, tmp_path, monkeypatch
):
    """A scope moved onto a shared clone while its op on its old source still
    runs is the clone's first scope in the pass, and is refused for that op.
    The clone's other scope fetches it in its place, so the pass still brings
    the clone's new commits.

    Mutation: recording the refused scope's try as the clone's leaves the
    clone unfetched until the next pass.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 30.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 30.0)
    base = tmp_path / "base"
    old_origin = make_origin(tmp_path / "old.git")
    held = asyncio.Event()
    real_clone = git_fetcher_module.cli_clone

    async def _clone(url, path, source, *, on_gone, **kwargs):
        if url != old_origin.url:
            return await real_clone(url, path, source, on_gone=on_gone, **kwargs)
        await held.wait()
        on_gone(False)
        raise GitCliError(128, "fatal: the remote went away")

    monkeypatch.setattr(git_fetcher_module, "cli_clone", _clone)
    service = ScopesService(
        base_dir=base,
        scopes=_Store(
            [
                _on("moved", git_origin.url, "master"),
                _on("sibling", git_origin.url, "dev"),
            ]
        ),
        pubsub_endpoint=None,
    )
    await service.sync_scopes(notify_on_changes=False, run_due_repacks=False)
    clone = GitPolicyFetcher.repo_clone_path(
        base, (await service._scopes.get("sibling")).policy
    )
    pushed = git_origin.commit("dev")

    old = GitPolicyFetcher(base, "moved", _on("moved", old_origin.url, "master").policy)
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    try:
        for _ in range(500):
            if git_fetcher_module.scope_op_bound("moved") is not None:
                break
            await asyncio.sleep(0.01)
        assert git_fetcher_module.scope_op_bound("moved") is not None

        await service.sync_scopes(notify_on_changes=False, run_due_repacks=False)
    finally:
        held.set()
        await old_sync

    assert _tracking_head(clone, "dev") == pushed
