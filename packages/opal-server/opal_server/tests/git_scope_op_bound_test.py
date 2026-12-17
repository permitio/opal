"""One clone or fetch alive per scope, and the host share counts each address of a name.

A scope never has more than one clone or fetch alive, and the host share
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
import weakref
from typing import TYPE_CHECKING, Any, Never, cast

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import LoopClock, loop_turns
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
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.scope_fakes import NullPubSub
from opal_server.tests.scope_policy_clone_wait_test import on_idle_clock, until

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_server.git_cli import OnGone
    from opal_server.scopes.scope_repository import ScopeRepository
    from opal_server.tests.conftest import GitOrigin

# The fixture a test here uses, from the module that defines it.
__all__ = ["on_idle_clock"]

_SILENT = "192.0.2.66"
# A timeout that runs out only when a test moves the loop's clock on.
_AN_HOUR = 3600.0
# What an op tells its on_gone when its git did not succeed.
_FAILED = False


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Timeouts of an hour, so that nothing runs out by itself.

    Neither a name lookup, however slow its thread, nor
    an op, nor a sync's wait for one runs out by itself.
    """
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 8)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 10)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", 0.5)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    shutdown_git_executor()
    yield
    shutdown_git_executor()
    git_fetcher_module._source_lookups = None


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Every name under .example.test resolves to the address this maps it to.

    That is _SILENT unless the test says otherwise.
    """
    addresses: dict[str, str] = {}

    def _getaddrinfo(
        host: str, _port: object, *_args: Any, **_kwargs: Any
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int]]]:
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


looked_up: list[str] = []


class _Clones:
    """Stands in for git_cli.cli_clone: each clone is a git whose remote never answers.

    Each is stopped at its timeout (reached at once here), and its processes
    outlive the stop until the test lets them go (its ``on_gone``). Those
    taken from ``answering`` on answer at once with a git error instead.
    """

    def __init__(self, answering: int = 0) -> None:
        self.started: list[str] = []
        self.alive: list[OnGone] = []
        self._answering = answering

    async def __call__(
        self,
        url: str,
        _path: Path,
        _source: GitPolicyScopeSource,
        *,
        on_gone: OnGone,
        on_started: Callable[[], None],
        **kwargs: Any,
    ) -> Never:
        self.started.append(url)
        on_started()
        if self._answering and len(self.started) >= self._answering:
            on_gone(_FAILED)
            raise GitCliError(128, "fatal: no remote here")
        self.alive.append(on_gone)
        msg = f"git ran past its {kwargs['timeout']}s timeout"
        raise GitCliTimeoutError(msg)

    def let_go(self) -> None:
        while self.alive:
            self.alive.pop()(_FAILED)


@pytest.fixture
def silent_remote(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Clones that never get an answer, each alive until the test ends.

    Gives the URLs they were started for.
    """
    clones = _Clones()
    monkeypatch.setattr(git_fetcher_module, "cli_clone", clones)
    yield clones.started
    clones.let_go()


def _fetcher(tmp_path: Path, scope_id: str, name: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git",
        url=f"https://{name}/org/r.git",
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    return GitPolicyFetcher(tmp_path / "base", scope_id, source)


async def _hang(fetcher: GitPolicyFetcher) -> None:
    with pytest.raises(TimeoutError):
        await fetcher._clone_measured()


@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_names_of_one_address_share_one_share(
    silent_remote: list[str], tmp_path: Path
) -> None:
    """Four names of one silent address take the share (4 of 8).

    The fifth name is refused, though no name has an op of its own.
    """
    for n in range(4):
        await _hang(_fetcher(tmp_path, f"scope-{n}", f"n{n}.example.test"))

    with pytest.raises(GitHostShareExceeded, match=_SILENT):
        await _fetcher(tmp_path, "scope-4", "n4.example.test")._clone_measured()

    assert len(silent_remote) == 4


@pytest.mark.asyncio
async def test_names_of_other_addresses_keep_their_own_shares(
    names: dict[str, str], silent_remote: list[str], tmp_path: Path
) -> None:
    addresses = names
    for n in range(4):
        await _hang(_fetcher(tmp_path, f"scope-{n}", f"n{n}.example.test"))
    addresses["other.example.test"] = "192.0.2.77"

    await _hang(_fetcher(tmp_path, "scope-x", "other.example.test"))

    assert len(silent_remote) == 5


@pytest.mark.usefixtures("on_idle_clock", "names")
@pytest.mark.asyncio
async def test_a_scope_s_repeated_passes_start_one_op(
    silent_remote: list[str], tmp_path: Path
) -> None:
    fetcher = _fetcher(tmp_path, "scope-a", "a.example.test")
    await fetcher.fetch_and_notify_on_changes()
    assert git_op_in_flight(fetcher._source_id)

    for _ in range(5):
        await _fetcher(tmp_path, "scope-a", "a.example.test").fetch_and_notify_on_changes()

    assert len(silent_remote) == 1


@pytest.mark.asyncio
async def test_a_scope_pointed_at_new_names_gets_no_new_op_while_one_hangs(
    names: dict[str, str], silent_remote: list[str], tmp_path: Path
) -> None:
    """Each new name a new address too: no share is reached.

    The scope still has one op alive.
    """
    addresses = names
    await _hang(_fetcher(tmp_path, "scope-a", "a0.example.test"))

    for n in range(1, 6):
        addresses[f"a{n}.example.test"] = f"192.0.2.{100 + n}"
        with pytest.raises(GitConcurrencyLimitExceeded, match="scope-a"):
            await _fetcher(tmp_path, "scope-a", f"a{n}.example.test")._clone_measured()

    assert silent_remote == ["https://a0.example.test/org/r.git"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_once_its_op_is_gone_the_scope_runs_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clones = _Clones(answering=2)
    monkeypatch.setattr(git_fetcher_module, "cli_clone", clones)
    first = _fetcher(tmp_path, "scope-a", "a.example.test")
    await _hang(first)
    with pytest.raises(GitConcurrencyLimitExceeded):
        await _fetcher(tmp_path, "scope-a", "b.example.test")._clone_measured()

    clones.let_go()

    assert not git_op_in_flight(first._source_id)
    with pytest.raises(GitCliError, match="no remote here"):
        await _fetcher(tmp_path, "scope-a", "b.example.test")._clone_measured()
    assert len(clones.started) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("names")
async def test_a_forked_worker_does_not_wait_for_the_master_s_op(
    silent_remote: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forked worker does not wait for the master's op of the scope.

    The master's hung op is a git the forked worker did not start: the
    worker starts the scope's op. The fork handler runs here on
    stand-ins for the globals it resets that belong to the whole
    session.
    """
    await _hang(_fetcher(tmp_path, "scope-a", "a.example.test"))
    for name, value in (
        ("_git_busy_lock", threading.Lock()),
        ("_live_ops_semaphores", weakref.WeakKeyDictionary()),
        ("_git_busy", set()),
        ("_repack_lock_fds", set()),
        ("_repack_lock", threading.Lock()),
    ):
        monkeypatch.setattr(git_fetcher_module, name, value)

    git_fetcher_module._reset_git_executor_after_fork()

    await _hang(_fetcher(tmp_path, "scope-a", "b.example.test"))
    assert len(silent_remote) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("silent_remote", "names")
async def test_a_busy_scope_is_refused_before_its_name_is_looked_up(tmp_path: Path) -> None:
    await _hang(_fetcher(tmp_path, "scope-a", "a.example.test"))
    looked_up.clear()

    with pytest.raises(GitConcurrencyLimitExceeded):
        await _fetcher(tmp_path, "scope-a", "b.example.test")._clone_measured()

    assert looked_up == []


@pytest.mark.asyncio
async def test_a_sync_waits_for_its_scope_s_op_queued_for_a_slot(
    names: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync waits for its scope's op queued for a slot, then syncs once more.

    The scope's op waits for the only git slot, which a repack holds for
    longer than that op may run (its bound, a little over its timeout of an
    hour). A sync of the scope outside a pass, refused for that op, waits
    until the op has taken the slot and ended, then syncs once more: the
    bound counts from when the op took its slot, not from when it was
    queued.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    addresses = names
    addresses["moved.example.test"] = "192.0.2.77"
    clones = _Clones(answering=1)
    monkeypatch.setattr(git_fetcher_module, "cli_clone", clones)
    clock = LoopClock()
    gate = threading.Event()
    repack = asyncio.create_task(git_fetcher_module.run_in_git_executor(gate.wait, timeout=0))
    await until(git_fetcher_module._get_live_ops_semaphore().locked)
    queued = asyncio.create_task(_fetcher(tmp_path, "scope-s", "s.example.test")._clone_measured())
    await until(lambda: git_fetcher_module.scope_op_bound("scope-s") is not None)
    assert clones.started == [], "the scope's op did not wait for the slot"

    moved = _fetcher(tmp_path, "scope-s", "moved.example.test")
    sync = asyncio.create_task(moved.fetch_and_notify_on_changes(force_fetch=True))
    await until(lambda: "scope-s" in git_fetcher_module._scope_op_gone_waiters)
    clock.advance(2 * _AN_HOUR)
    await loop_turns()
    assert not sync.done(), "the sync gave up on an op still queued"
    gate.set()
    async with asyncio.timeout(30):
        await repack
        with pytest.raises(GitCliError):
            await queued
        await sync

    assert clones.started == [
        "https://s.example.test/org/r.git",
        "https://moved.example.test/org/r.git",
    ]


class _Store:
    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {scope.scope_id: scope for scope in scopes}

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())

    async def get(self, scope_id: str) -> Scope:
        return self._scopes[scope_id]


def _on(scope_id: str, url: str, branch: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData()),
    )


def _tracking_head(clone: Path, branch: str) -> str:
    repo = pygit2.Repository(str(clone))
    try:
        return str(repo.references[f"refs/remotes/origin/{branch}"].target)
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_pass_fetches_a_clone_whose_first_scope_has_an_op_elsewhere(
    git_origin: GitOrigin,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass fetches a clone whose first scope is refused for an op elsewhere.

    A scope moved onto a shared clone while its op on its old source still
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

    async def _clone(
        url: str, path: Path, source: GitPolicyScopeSource, *, on_gone: OnGone, **kwargs: Any
    ) -> None:
        if url != old_origin.url:
            await real_clone(url, path, source, on_gone=on_gone, **kwargs)
            return
        await held.wait()
        on_gone(_FAILED)
        raise GitCliError(128, "fatal: the remote went away")

    monkeypatch.setattr(git_fetcher_module, "cli_clone", _clone)
    service = ScopesService(
        base_dir=base,
        scopes=cast(
            "ScopeRepository",
            _Store(
                [
                    _on("moved", git_origin.url, "master"),
                    _on("sibling", git_origin.url, "dev"),
                ]
            ),
        ),
        pubsub_endpoint=cast("PubSubEndpoint", NullPubSub()),
    )
    await service.sync_scopes(notify_on_changes=False, run_due_repacks=False)
    clone = GitPolicyFetcher.repo_clone_path(base, (await service._scopes.get("sibling")).policy)
    pushed = git_origin.commit("dev")

    old = GitPolicyFetcher(base, "moved", _on("moved", old_origin.url, "master").policy)
    old_sync = asyncio.create_task(old.fetch_and_notify_on_changes())
    try:
        await until(lambda: git_fetcher_module.scope_op_bound("moved") is not None)

        await service.sync_scopes(notify_on_changes=False, run_due_repacks=False)
    finally:
        held.set()
        await old_sync

    assert _tracking_head(clone, "dev") == pushed
