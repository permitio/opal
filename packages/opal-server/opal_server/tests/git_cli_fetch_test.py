"""The scopes fetcher's git clones and fetches under run_git_cli_op's bookkeeping.

The scopes fetcher's clones and fetches: git (``opal_server.git_cli``)
under run_git_cli_op's bookkeeping (in-flight key, SCOPES_GIT_MAX_WORKERS
slot, hung-op marker, metrics, backoff), and a fetch that hangs is stopped,
so it does not keep its clone from syncing.

Real git against local remotes only (see git_cli_test).
"""

import asyncio
import errno
import math
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx
import opal_common.logger as opal_common_logger
import opal_server.scopes.task as task_module
import pygit2
import pytest
from fastapi import FastAPI
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.logger import logger
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server import server as server_module
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, GitCliTimeoutError, OnGone, cli_clone, cli_fetch
from opal_server.git_fetcher import (
    CloneNotPopulatedError,
    GitConcurrencyLimitExceededError,
    GitPolicyFetcher,
    git_op_in_flight,
    hung_marker_dir,
    run_git_cli_op,
)
from opal_server.scopes import api as api_module
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests import git_cli_spawn_test
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_cli_spawn_test import _sh_wait_fails
from opal_server.tests.git_clone import RecordedUpdates as _Recorder
from opal_server.tests.git_clone import (
    fresh_fetcher_state,
    ignore_sigterm,
    on_path,
    out_of_reach,
    sigterm_seen,
    updates_of,
)
from opal_server.tests.git_clone import git_op_failures as _failures
from opal_server.tests.git_clone import remote_refs as _refs
from opal_server.tests.git_repack_test import _flock_fails_with
from opal_server.tests.scope_fakes import NO_PUBSUB_ENDPOINT

if TYPE_CHECKING:
    from loguru import Record


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# git_cli_spawn_test's fixture, which one case below asks for by name.
sh_starts = git_cli_spawn_test.sh_starts

_Auth = NoAuthData | SSHAuthData | GitHubTokenAuthData | UserPassAuthData


def _source(url: str, auth: _Auth | None = None, branch: str = "master") -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch=branch,
        auth=auth or NoAuthData(auth_type="none"),
    )


def _fetcher(
    base: Path, source: GitPolicyScopeSource, scope_id: str = "scope-1"
) -> GitPolicyFetcher:
    return GitPolicyFetcher(base, scope_id, source, callbacks=_Recorder())


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh fetcher state per test, and a short kill grace."""
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


async def _clone_at(path: Path, origin_url: str, url: str) -> None:
    """A clone of ``origin_url`` at ``path`` whose remote is ``url``.

    That is where a fetcher of a source at ``url`` finds its clone.
    """
    await cli_clone(origin_url, path, _source(origin_url), remote="origin", timeout=60)
    repo = pygit2.Repository(str(path))
    try:
        repo.remotes.set_url("origin", url)
    finally:
        repo.free()


def _ssh_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Put an ``ssh`` that runs ``body`` (sh) first on PATH; return the file it creates.

    It creates that file first thing, to tell that it ran.
    """
    shims = tmp_path / "bin"
    shims.mkdir(exist_ok=True)
    ssh = shims / "ssh"
    started = shims / "ssh.started"
    ssh.write_text(f"#!/bin/sh\n: > '{started}'\n{body}\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    return started


# The timeout of an op that must not end by itself: it ends when the test moves
# the loop's clock (LoopClock) on by as much.
_AN_HOUR = 3600.0


async def _until(predicate: Callable[[], object], wall_limit: float = 30.0) -> None:
    """Wait until ``predicate()`` holds; fail once ``wall_limit`` seconds of real time passed.

    The limit is on the wall clock, not on the loop's, which LoopClock moves.
    """
    deadline = time.monotonic() + wall_limit
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.02)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


@pytest.mark.asyncio
async def test_git_clones_and_fetches(git_origin: GitOrigin, tmp_path: Path) -> None:
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url))
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", _source(git_origin.url))
    first = str(git_origin.repo.references["refs/heads/master"].target)

    await fetcher.fetch_and_notify_on_changes()
    second = git_origin.commit("master", {"policy.rego": "package p\n# two\n"})
    fetch_head = clone / ".git" / "FETCH_HEAD"
    # Dated at the epoch: the fetch's rewrite moves it, however soon it comes.
    os.utime(fetch_head, ns=(0, 0))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert updates_of(fetcher) == [(None, first), (first, second)]
    assert fetch_head.stat().st_mtime_ns > 0
    assert fetcher.clone_source_id in GitPolicyFetcher.repos_last_fetched
    bundle = fetcher.make_bundle()
    assert bundle.hash == second
    assert "# two" in bundle.policy_modules[0].rego
    assert not git_op_in_flight(fetcher.clone_source_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["index", "count"])
async def test_a_scope_on_a_branch_named_like_a_list_attribute_syncs(
    git_origin: GitOrigin, tmp_path: Path, branch: str
) -> None:
    """A scope on a branch named like a method of Python's list syncs that branch.

    The scope's branch is looked up by its ref name, so a branch named like
    a method of Python's list (``index``) is that branch.
    """
    git_origin.branch(branch)
    first = git_origin.commit(branch, {"policy.rego": "package p\n# one\n"})
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url, branch=branch))

    await fetcher.fetch_and_notify_on_changes()
    second = git_origin.commit(branch, {"policy.rego": "package p\n# two\n"})
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert updates_of(fetcher) == [(None, first), (first, second)]
    assert fetcher.make_bundle().hash == second


@pytest.mark.asyncio
async def test_a_hung_fetch_does_not_keep_its_clone_from_syncing(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """A hung fetch is stopped, and does not keep its clone from syncing.

    The server stalls in the middle of a pack: the op is stopped and gone at
    timeout + grace, and once the server recovers the next sync fetches.

    The stopped fetch fetched nothing: the clone's last-fetch time stays
    that of the fetch before (a forced refresh a webhook asks for is not
    taken as done), and no update goes out.
    """
    origin = make_origin(git_http.root / "repo.git")
    source = _source(git_http.url("repo.git"))
    fetcher = _fetcher(tmp_path / "base", source)
    await fetcher.fetch_and_notify_on_changes()
    fetched = GitPolicyFetcher.repos_last_fetched[fetcher.clone_source_id]
    updates = list(updates_of(fetcher))
    big = origin.commit("master", {"big.bin": os.urandom(2 * 1024 * 1024)})
    git_http.stall_after = 1024
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    clock = LoopClock()

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await _until(git_http.stalled.is_set)
    clock.advance(_AN_HOUR)
    async with asyncio.timeout(30):  # the server stays stalled: only the stop ends it
        await sync

    assert GitPolicyFetcher.repos_last_fetched[fetcher.clone_source_id] == fetched
    assert updates_of(fetcher) == updates
    assert {"op": "fetch", "reason": "timeout"} in _failures(emitted)
    assert GitPolicyFetcher.source_backoff[fetcher.clone_source_id].consecutive_failures == 1
    assert not git_op_in_flight(fetcher.clone_source_id)
    git_http.stall_after = None
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert updates_of(fetcher)[-1][1] == big
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff


@pytest.mark.asyncio
async def test_a_member_that_outlives_sigkill_holds_no_max_workers_slot(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SCOPES_GIT_MAX_WORKERS bounds live ops.

    An op that returned at its stop, while a member that outlived
    SIGKILL keeps its clone in flight, no longer counts against it.
    """
    started, release = tmp_path / "ssh.moved", tmp_path / "ssh.release"
    _ssh_shim(tmp_path, monkeypatch, out_of_reach(started, release))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.3)
    hung, free = tmp_path / "hung", tmp_path / "free"
    await _clone_at(hung, git_origin.url, "ssh://git@127.0.0.1:1/survivor.git")
    await _clone_at(free, git_origin.url, git_origin.url)
    source = _source(git_origin.url)
    survivor = f"survivor-{uuid.uuid4().hex}"
    clock = LoopClock()

    op = asyncio.ensure_future(
        run_git_cli_op(
            partial(cli_fetch, hung, "origin", source, prune=False, timeout=_AN_HOUR),
            timeout=_AN_HOUR,
            busy_key=survivor,
        )
    )
    try:
        await _until(started.exists)
        clock.advance(_AN_HOUR)
        with pytest.raises(GitCliTimeoutError):
            async with asyncio.timeout(30):
                await op
        new = git_origin.commit("master")
        async with asyncio.timeout(30):  # the survivor stays until it is released
            await run_git_cli_op(
                partial(cli_fetch, free, "origin", source, prune=False, timeout=60),
                timeout=60,
                busy_key=f"free-{uuid.uuid4().hex}",
            )

        assert git_op_in_flight(survivor)
        assert _refs(free)["refs/remotes/origin/master"] == new
    finally:
        release.touch()
    await _until(lambda: not git_op_in_flight(survivor))


@pytest.mark.asyncio
async def test_stalled_clones_hold_a_healthy_clone_one_fetch_timeout_a_round(
    blackhole: int,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """Stalled clones hold up a healthy clone for one fetch timeout per round of slots.

    Clones of remotes that never answer, begun first, keep a healthy
    source's clone waiting one fetch timeout per round of slots.

    A clone holds its SCOPES_GIT_MAX_WORKERS slot for
    SCOPES_GIT_FETCH_TIMEOUT at most and runs on outside it, to
    SCOPES_GIT_CLONE_TIMEOUT, so a round is not one clone timeout.
    """
    fetch_timeout, clone_timeout = _AN_HOUR, 8 * _AN_HOUR
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 2)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch_timeout)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", clone_timeout)
    marker = f"stalled-{uuid.uuid4().hex}"
    base = tmp_path / "base"
    # A scope of its own each: a scope has one git op at a time.
    stalled = [
        _fetcher(
            base,
            _source(f"http://127.0.0.1:{blackhole}/{marker}-{i}.git"),
            f"stalled-{i}",
        )
        for i in range(4)
    ]
    clock = LoopClock()
    syncs = [asyncio.ensure_future(f.fetch_and_notify_on_changes()) for f in stalled]
    await _until(lambda: _in_flight(stalled) == 2 and _waiting_for_a_slot() == 2)
    healthy = _fetcher(base, _source(git_origin.url))
    head = str(git_origin.repo.references["refs/heads/master"].target)
    synced = asyncio.ensure_future(healthy.fetch_and_notify_on_changes())
    await _until(lambda: _waiting_for_a_slot() == 3)

    clock.advance(fetch_timeout)  # the first round gives its slots to the second
    await _until(lambda: _in_flight(stalled) == 4)
    assert _waiting_for_a_slot() == 1
    assert not synced.done()
    clock.advance(fetch_timeout)  # and the second round gives its slots back
    async with asyncio.timeout(30):
        await synced

    assert updates_of(healthy) == [(None, head)]
    assert _in_flight(stalled) == 4
    assert not any(sync.done() for sync in syncs)
    await _until(lambda: all(processes_with(f"{marker}-{i}.git") for i in range(len(stalled))))
    clock.advance(clone_timeout)
    async with asyncio.timeout(30):
        await asyncio.gather(*syncs)
    await _until(lambda: processes_with(marker) == [])


def _in_flight(fetchers: Iterable[GitPolicyFetcher]) -> int:
    """How many of ``fetchers`` have a git op in flight."""
    return sum(git_op_in_flight(f.clone_source_id) for f in fetchers)


def _waiting_for_a_slot() -> int:
    """How many ops wait for a SCOPES_GIT_MAX_WORKERS slot."""
    return len(git_fetcher_module._get_live_ops_semaphore()._waiting)


def _stalled_clone(
    blackhole: int, path: Path, timeout: float, slot_timeout: float | None
) -> tuple[asyncio.Task[None], str]:
    """Start a clone from a remote that never answers; return its task and in-flight key.

    The clone is run by run_git_cli_op as a task; the key is the op's
    in-flight key.
    """
    key = f"stalled-{uuid.uuid4().hex}"
    url = f"http://127.0.0.1:{blackhole}/{key}.git"
    op = run_git_cli_op(
        partial(cli_clone, url, path, _source(url), remote="origin", timeout=timeout),
        timeout=timeout,
        busy_key=key,
        slot_timeout=slot_timeout,
    )
    return asyncio.ensure_future(op), key


async def _clone_on_a_slot(origin_url: str, path: Path) -> None:
    """Clone ``origin_url`` with the git command line, once it has a worker slot.

    A git command-line clone of ``origin_url``, which first waits for a
    SCOPES_GIT_MAX_WORKERS slot.
    """
    await run_git_cli_op(
        partial(
            cli_clone,
            origin_url,
            path,
            _source(origin_url),
            remote="origin",
            timeout=60,
        ),
        timeout=60,
        busy_key=f"healthy-{uuid.uuid4().hex}",
    )


@pytest.mark.asyncio
async def test_an_op_gives_its_slot_back_at_its_slot_timeout_and_runs_on(
    blackhole: int,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    slot_timeout, timeout = _AN_HOUR, 4 * _AN_HOUR
    clock = LoopClock()
    stalled, key = _stalled_clone(blackhole, tmp_path / "stalled", timeout, slot_timeout)
    await _until(lambda: processes_with(key))
    healthy = asyncio.ensure_future(_clone_on_a_slot(git_origin.url, tmp_path / "healthy"))
    await _until(lambda: _waiting_for_a_slot() == 1)

    clock.advance(slot_timeout)
    async with asyncio.timeout(30):
        await healthy

    assert git_op_in_flight(key)
    assert not stalled.done()
    clock.advance(timeout)
    with pytest.raises(GitCliTimeoutError):
        async with asyncio.timeout(30):
            await stalled
    await _until(lambda: not git_op_in_flight(key))
    assert processes_with(key) == []
    # Given back once: the one slot is free, and taking it leaves none.
    slots = git_fetcher_module._get_live_ops_semaphore()
    async with asyncio.timeout(30):
        await slots.acquire()
    assert slots.locked()
    slots.release()


@pytest.mark.parametrize("slot_timeout", [None, 0.0, -1.0, math.nan, math.inf])
@pytest.mark.asyncio
async def test_without_a_positive_finite_slot_timeout_an_op_holds_its_slot(
    *,
    slot_timeout: float | None,
    blackhole: int,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    """It gives its slot back as it returns, at its own timeout."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    timeout = 2 * _AN_HOUR
    clock = LoopClock()
    stalled, key = _stalled_clone(blackhole, tmp_path / "stalled", timeout, slot_timeout)
    await _until(lambda: processes_with(key))
    healthy = asyncio.ensure_future(_clone_on_a_slot(git_origin.url, tmp_path / "healthy"))
    ended: list[str] = []
    stalled.add_done_callback(lambda _: ended.append("stalled"))
    healthy.add_done_callback(lambda _: ended.append("healthy"))
    await _until(lambda: _waiting_for_a_slot() == 1)

    clock.advance(_AN_HOUR)  # short of the op's timeout
    await loop_turns()  # for a slot given back by then to be taken
    assert _waiting_for_a_slot() == 1
    clock.advance(_AN_HOUR)
    with pytest.raises(GitCliTimeoutError):
        async with asyncio.timeout(30):
            await stalled
    async with asyncio.timeout(30):
        await healthy

    assert ended == ["stalled", "healthy"]


@pytest.mark.asyncio
async def test_a_hung_op_s_marker_is_written_at_its_timeout_and_removed_once_git_is_gone(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SCOPES_GIT_RECLONE_HUNG_ON_START: the marker says an op is past its timeout and not over.

    Here ssh ignores SIGTERM, so the op stays in its kill grace, holding the marker, until SIGKILL
    ends it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", _AN_HOUR)
    started = tmp_path / "ssh.ignores"
    _ssh_shim(tmp_path, monkeypatch, ignore_sigterm(started))
    source = _source(f"ssh://git@127.0.0.1:1/hung-{uuid.uuid4().hex}.git")
    base = tmp_path / "base"
    clone = GitPolicyFetcher.repo_clone_path(base, source)
    await _clone_at(clone, git_origin.url, source.url)
    fetcher = _fetcher(base, source)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    clock = LoopClock()

    def _marked() -> bool:
        markers = hung_marker_dir(clone)
        return markers.is_dir() and any(markers.iterdir())

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    await _until(started.exists)
    assert not _marked()
    clock.advance(_AN_HOUR)  # the timeout
    await _until(lambda: _marked() and sigterm_seen(started).exists())
    assert git_op_in_flight(fetcher.clone_source_id)
    assert not sync.done()
    clock.advance(_AN_HOUR)  # the kill grace
    async with asyncio.timeout(30):
        await sync

    await _until(lambda: not _marked())  # removed on a thread of its own
    assert not git_op_in_flight(fetcher.clone_source_id)


@pytest.mark.asyncio
async def test_a_member_that_outlives_sigkill_keeps_its_clone_in_flight_until_it_exits(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member that outlives SIGKILL keeps its clone in flight until it exits.

    The op returns at timeout + grace + kill wait, but the clone stays in
    flight (a later sync skips it, and waits for it to be gone) until the last
    process of the op has exited.
    """
    started, release = tmp_path / "ssh.moved", tmp_path / "ssh.release"
    _ssh_shim(tmp_path, monkeypatch, out_of_reach(started, release))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 0.3)
    source = _source(f"ssh://git@127.0.0.1:1/survivor-{uuid.uuid4().hex}.git")
    base = tmp_path / "base"
    clone = GitPolicyFetcher.repo_clone_path(base, source)
    await _clone_at(clone, git_origin.url, source.url)
    fetcher = _fetcher(base, source)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    clock = LoopClock()

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    try:
        await _until(started.exists)
        clock.advance(_AN_HOUR)
        async with asyncio.timeout(30):
            await sync

        assert git_op_in_flight(fetcher.clone_source_id)
        later = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes(force_fetch=True))
        await _until(lambda: fetcher.clone_source_id in git_fetcher_module._op_gone_waiters)
        assert git_op_in_flight(fetcher.clone_source_id)
        assert not later.done()
    finally:
        release.touch()
    with pytest.raises(GitCliError):  # its ssh, released, exits at once
        async with asyncio.timeout(30):
            await later
    await _until(lambda: not git_op_in_flight(fetcher.clone_source_id))


@pytest.mark.asyncio
async def test_a_git_error_is_counted_and_backed_off(
    git_origin: GitOrigin, tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    source = _source(git_origin.url)
    fetcher = _fetcher(tmp_path / "base", source)
    await fetcher.fetch_and_notify_on_changes()
    shutil.move(str(git_origin.path), str(tmp_path / "moved.git"))

    with pytest.raises(GitCliError):
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    # git: "'<path>' does not appear to be a git repository".
    assert _failures(emitted) == [{"op": "fetch", "reason": "git_error", "cause": "repo_not_found"}]
    entry = GitPolicyFetcher.source_backoff[fetcher.clone_source_id]
    assert entry.consecutive_failures == 1
    assert "GitCliError" in entry.last_error

    missing = _fetcher(tmp_path / "base2", _source(f"file://{tmp_path / 'none.git'}"))
    await missing.fetch_and_notify_on_changes()  # logged, not raised
    assert _failures(emitted)[-1] == {
        "op": "clone",
        "reason": "git_error",
        "cause": "repo_not_found",
    }
    assert missing.clone_source_id in GitPolicyFetcher.source_backoff
    assert updates_of(missing) == []


@pytest.mark.asyncio
async def test_a_failed_sync_logs_no_credential(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    make_origin(git_http.root / "repo.git")
    token = f"tok{uuid.uuid4().hex}"
    url = git_http.url("repo.git", userinfo=f"alice:pw{token}")
    source = _source(url, GitHubTokenAuthData(token=token))
    git_http.authorization = "Basic bm9ib2R5Om5vdGhpbmc="
    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level="DEBUG")
    try:
        await _fetcher(tmp_path / "base", source).fetch_and_notify_on_changes()
    finally:
        logger.remove(sink)

    text = "".join(records)
    assert "Could not clone repo" in text
    assert token not in text


class _Scopes:
    def __init__(self, scope: Scope) -> None:
        self._scope = scope

    async def get(self, scope_id: str) -> Scope:
        if scope_id != self._scope.scope_id:
            raise ScopeNotFoundError(scope_id)
        return self._scope


class _NoAuth:
    enabled = False

    def __call__(self) -> dict[str, Any]:
        return {}


@pytest.mark.asyncio
async def test_a_bundle_request_during_a_cli_clone_is_held_until_the_clone_lands(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundle request during a git clone is held until the clone lands.

    GET /scopes/:id/policy while git clones the scope's repository, with the
    longest clone wait honoured, and no branch refresh interval.

    git clones beside the clone's path and renames the clone into place,
    so that path is not there meanwhile. The request is held, and gets
    the bundle once the clone is in place, rather than a 503 at once.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(
        opal_server_config,
        "SCOPES_POLICY_CLONE_WAIT_SECONDS",
        api_module._CLONE_WAIT_MAX_SECONDS,
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 0.0)
    source = _source(git_origin.url)
    scope = Scope(scope_id="scope-1", policy=source, data={"entries": []})
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    shims = tmp_path / "bin"
    shims.mkdir()
    started, gate = shims / "clone.started", shims / "clone.gate"
    (shims / "git").write_text(
        "#!/bin/sh\n"
        f'case " $* " in *" clone "*) : > \'{started}\'; '
        f"while [ ! -e '{gate}' ]; do sleep 0.05; done;; esac\n"
        f"exec '{shutil.which('git')}' \"$@\"\n"
    )
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    attempts: list[tuple[Any, ...]] = []
    missed: list[tuple[Any, ...]] = []
    shared_bundle = api_module._shared_bundle

    async def _counted(*args: Any) -> PolicyBundle:
        attempts.append(args)
        try:
            return await shared_bundle(*args)
        except CloneNotPopulatedError:
            # The request goes on to sleep for its next poll with no await
            # in between: once a miss is counted, it sleeps.
            missed.append(args)
            raise

    monkeypatch.setattr(api_module, "_shared_bundle", _counted)
    clock = LoopClock()
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, _Scopes(scope)),
            cast(JWTAuthenticator, _NoAuth()),
            NO_PUBSUB_ENDPOINT,
            ScopesService(
                base_dir=tmp_path,
                scopes=cast(ScopeRepository, _Scopes(scope)),
                pubsub_endpoint=None,
            ),
        ),
        prefix="/scopes",
    )

    cloning = asyncio.ensure_future(
        cli_clone(git_origin.url, clone, source, remote="origin", timeout=60)
    )
    try:
        await _until(started.exists)
        assert not clone.exists()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            asked = asyncio.ensure_future(client.get("/scopes/scope-1/policy"))
            # The request's own attempt, and two more while it is held, a poll apart.
            await _until(lambda: asked.done() or len(missed) >= 1)
            clock.advance(api_module._CLONE_WAIT_POLL_SECONDS)
            await _until(lambda: asked.done() or len(missed) >= 2)
            clock.advance(api_module._CLONE_WAIT_POLL_SECONDS)
            await _until(lambda: asked.done() or len(missed) >= 3)
            assert not asked.done(), asked.result()
            gate.touch()
            await cloning
            # No attempt from before the clone landed is under way: the next poll serves.
            await _until(lambda: asked.done() or len(missed) == len(attempts))
            clock.advance(api_module._CLONE_WAIT_POLL_SECONDS)
            answer = await asyncio.wait_for(asked, 30)
    finally:
        gate.touch()
        await asyncio.wait({cloning}, timeout=30)

    assert answer.status_code == 200, answer.text
    assert answer.json()["hash"] == str(git_origin.repo.references["refs/heads/master"].target)


@pytest.mark.asyncio
async def test_scopes_git_fetch_timeout_zero_syncs_with_the_cli(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0)
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url))
    await fetcher.fetch_and_notify_on_changes()
    new = git_origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert updates_of(fetcher)[-1][1] == new


@pytest.mark.asyncio
async def test_a_cli_fetch_that_succeeds_clears_the_hung_markers_of_earlier_ops(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    source = _source(git_origin.url)
    fetcher = _fetcher(tmp_path / "base", source)
    await fetcher.fetch_and_notify_on_changes()
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", source)
    markers = hung_marker_dir(clone)
    markers.mkdir(parents=True, exist_ok=True)
    (markers / "otherhost-1-0-deadbeef").touch()
    git_origin.commit("master")

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    await _until(lambda: not markers.exists())


@pytest.mark.parametrize("prune", [True, False])
@pytest.mark.asyncio
async def test_a_cli_sync_prunes_exactly_when_scopes_git_fetch_prune_is_on(
    *, prune: bool, git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync prunes exactly when SCOPES_GIT_FETCH_PRUNE is on, and only its own branch.

    A sync's fetch asks for its scope's branch, and prunes only that
    branch's refs: a branch deleted on the remote that it did not ask for
    stays.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", prune)
    source = _source(git_origin.url)
    fetcher = _fetcher(tmp_path / "base", source)
    await fetcher.fetch_and_notify_on_changes()
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", source)
    git_origin.delete("dev")
    git_origin.delete("feature/x")
    on_dev = GitPolicyFetcher(
        tmp_path / "base",
        "scope-dev",
        source.model_copy(update={"branch": "dev"}),
        callbacks=_Recorder(),
    )

    await on_dev.fetch_and_notify_on_changes(force_fetch=True)

    assert ("refs/remotes/origin/dev" in _refs(clone)) is (not prune)
    assert "refs/remotes/origin/feature/x" in _refs(clone)


@pytest.mark.asyncio
async def test_a_cli_clone_that_times_out_is_counted_as_a_timeout_and_backed_off(
    blackhole: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
    processes_with: Callable[[str], list[tuple[int, int, str]]],
) -> None:
    marker = f"hung-{uuid.uuid4().hex}"
    source = _source(f"http://127.0.0.1:{blackhole}/{marker}.git")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", _AN_HOUR)
    fetcher = _fetcher(tmp_path / "base", source)
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", source)
    clock = LoopClock()

    sync = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes())
    await _until(lambda: processes_with(marker))
    clock.advance(_AN_HOUR)
    async with asyncio.timeout(30):
        await sync

    assert _failures(emitted) == [{"op": "clone", "reason": "timeout"}]
    entry = GitPolicyFetcher.source_backoff[fetcher.clone_source_id]
    assert entry.consecutive_failures == 1
    assert "GitCliTimeoutError" in entry.last_error
    assert not clone.exists()
    assert [p.name for p in clone.parent.iterdir() if ".clone-" in p.name] == []
    assert not git_op_in_flight(fetcher.clone_source_id)
    assert processes_with(marker) == []


@pytest.mark.asyncio
async def test_a_cli_op_is_refused_at_the_zombie_cap_before_git_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_ZOMBIES", 1)
    monkeypatch.setattr(git_fetcher_module, "git_busy_count", lambda: 1)
    ran: list[bool] = []

    async def _op(on_gone: OnGone, on_started: Callable[[], None]) -> None:
        del on_gone, on_started  # passed by keyword, as run_git_cli_op passes them; not called
        ran.append(True)

    with pytest.raises(GitConcurrencyLimitExceededError):
        await run_git_cli_op(_op, timeout=5, busy_key="cap-key")
    assert ran == []
    assert not git_op_in_flight("cap-key")


@pytest.mark.parametrize(
    ("op", "problem"),
    [
        ("fetch", "no git"),
        ("fetch", "unreadable known_hosts"),
        ("fetch", "flock fails"),
        ("fetch", "sh wait fails"),
        ("clone", "no git"),
        ("clone", "flock fails"),
        ("clone", "sh wait fails"),
    ],
)
@pytest.mark.asyncio
async def test_a_failure_on_the_server_s_own_side_is_counted_as_local(
    *,
    op: str,
    problem: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
    request: pytest.FixtureRequest,
) -> None:
    """Nothing the remote did: counted with reason ``local`` and logged at ERROR.

    No backoff (it is for a remote that fails), so the next pass tries again. A source git cannot be
    given is no failure of the server's (scope_source_refused_log_test).

    Where the filesystem holding the clones refuses an flock (ENOLCK, as
    NFS without local_lock=flock answers), the fd opened for the clone's
    lock is closed: none is left for the preload to find in the gunicorn
    master.

    The sh git runs under, which cannot be waited for (the wait raises, on
    the reaper's thread or as its pidfd is read), is such a failure too:
    what sh reported is not the op's outcome (git_cli_spawn_test).

    Mutation: git_cli raising a plain GitCliError for a failed wait for sh
    counts it with reason ``git_error`` and backs the source off.
    """
    url = git_origin.url
    if problem == "unreadable known_hosts":
        url = "ssh://git@127.0.0.1:1/repo.git"
        monkeypatch.setattr(
            opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing")
        )
    source = _source(url)
    base = tmp_path / "base"
    if op == "fetch":
        clone = GitPolicyFetcher.repo_clone_path(base, source)
        await _clone_at(clone, git_origin.url, url)
    made: list[subprocess.Popen[bytes]] = []
    waits_back = None
    if problem == "no git":
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    elif problem == "flock fails":
        _flock_fails_with(monkeypatch, errno.ENOLCK)
    elif problem == "sh wait fails":
        made, _ = cast(
            tuple[list[subprocess.Popen[bytes]], list[str]],
            request.getfixturevalue("sh_starts"),
        )
        waits_back = _sh_wait_fails(monkeypatch, made, after=lambda _sh: None)
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="ERROR")
    fetcher = _fetcher(base, source)
    try:
        for _ in range(2):
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        logger.remove(sink)
        if waits_back is not None:
            waits_back()
            for sh in made:
                sh.wait(30)

    assert _failures(emitted) == [{"op": op, "reason": "local"}] * 2
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff
    assert any("a problem on this server" in r["message"] for r in records)
    assert any("scope-1" in r["message"] for r in records)
    assert not git_op_in_flight(fetcher.clone_source_id)
    assert git_cli._lock_fds == {}
    if problem == "sh wait fails":
        assert len(made) == 2, "the premise: each sync's op started sh once"


_A_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nbm90IGEga2V5\n-----END OPENSSH PRIVATE KEY-----"


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.parametrize(
    "problem",
    [
        "userpass on file://",
        "userpass on git://",
        "ssh username",
        "token on ssh://",
        "token on scp-like",
    ],
)
@pytest.mark.asyncio
async def test_auth_a_source_cannot_use_is_refused(
    *,
    op: str,
    problem: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """Auth a source cannot use is refused, before anything runs.

    A user and password for a URL that is not http(s), a token for an SSH
    URL, or an SSH username ssh would read as something else for a URL that
    names no user: the sync fails before anything runs, ssh included, as a
    source that cannot be given to git (reason ``source_refused``, a WARNING,
    backed off).
    """
    ssh_started = _ssh_shim(tmp_path, monkeypatch, "exit 255")
    if problem == "ssh username":
        url = "ssh://127.0.0.1:1/repo.git"
        auth = SSHAuthData(username="a b", private_key=_A_KEY)
        message = "name the user in the URL instead"
    elif problem.startswith("token on"):
        url = (
            "ssh://git@127.0.0.1:1/repo.git"
            if problem == "token on ssh://"
            else "git@127.0.0.1:repo.git"
        )
        auth = GitHubTokenAuthData(token="the-token")
        message = "github_token auth needs an http(s) URL"
    else:
        url = git_origin.url if problem == "userpass on file://" else "git://127.0.0.1:1/repo.git"
        auth = UserPassAuthData(username="alice", password="pw")
        message = "userpass auth needs an http(s) URL"
    source = _source(url, auth)
    base = tmp_path / "base"
    clone = GitPolicyFetcher.repo_clone_path(base, source)
    before: dict[str, str] = {}
    if op == "fetch":
        await _clone_at(clone, git_origin.url, url)
        before = _refs(clone)
        git_origin.commit("master", {"policy.rego": "package p\n# after\n"})
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    fetcher = _fetcher(base, source)
    try:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        logger.remove(sink)

    assert _failures(emitted) == [{"op": op, "reason": "source_refused"}]
    assert fetcher.clone_source_id in GitPolicyFetcher.source_backoff
    assert any(r["level"].name == "WARNING" and message in r["message"] for r in records), records
    assert not ssh_started.exists()
    if op == "clone":
        assert not clone.exists()
    else:
        assert _refs(clone) == before


@pytest.mark.usefixtures("preload_sandbox", "no_redis")
def test_the_scope_preload_fails_before_any_sync_on_an_unreadable_known_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class _StubService:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def sync_scopes(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs  # the real sync_scopes' arguments: the stub records the call only
            events.append("sync_scopes")

    class _StubGitPolicyFetcher:
        @staticmethod
        def reset_caches() -> None:
            events.append("reset_caches")

    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(task_module, "ScopesService", _StubService)
    monkeypatch.setattr(task_module, "shutdown_git_executor", lambda: None)
    monkeypatch.setattr(task_module, "GitPolicyFetcher", _StubGitPolicyFetcher)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="no readable file"):
        task_module.ScopesPolicyWatcherTask.preload_scopes()
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["fetch", "clone"])
async def test_an_op_that_fails_before_it_has_begun_still_leaves_flight(
    op: str, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """An op that fails before it has begun still leaves flight.

    An op refused before anything runs (a remote name git cannot be given)
    still calls on_gone, or its source would stay in flight, and be skipped,
    for good.
    """
    key = f"bad-remote-{uuid.uuid4().hex}"
    source = _source(git_origin.url)
    if op == "fetch":
        refused = partial(cli_fetch, tmp_path, "--upload-pack=x", source, prune=False, timeout=5)
    else:
        refused = partial(
            cli_clone,
            git_origin.url,
            tmp_path / "new",
            source,
            remote="--upload-pack=x",
            timeout=5,
        )
    with pytest.raises(ValueError, match="not a remote name git can be given"):
        await run_git_cli_op(refused, timeout=5, busy_key=key)
    assert not git_op_in_flight(key)


def test_a_worker_s_start_removes_the_ssh_key_files_of_processes_that_died(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_module, "configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(shm))
    dead = subprocess.Popen([on_path("true")])
    dead.wait()
    left = shm / f"opal-git-ssh-{dead.pid}-x1"
    left.mkdir()
    (left / "id").write_text("key")
    live, live_lock = git_cli._make_key_dir()

    try:
        server_module.OpalServer(
            init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False
        )
    finally:
        os.close(live_lock)

    assert not left.exists()
    assert Path(live).exists()


@pytest.mark.asyncio
async def test_a_fetch_whose_fetch_head_cannot_be_written_still_counts_as_one(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch whose FETCH_HEAD cannot be written still counts as a fetch.

    A fetch whose FETCH_HEAD cannot be rewritten (a full disk, say) did
    fetch: the scope is updated and the fetch recorded, and the ERROR names
    FETCH_HEAD. What reads FETCH_HEAD's age notices a disk that stays full.
    """
    source = _source(git_origin.url)
    fetcher = _fetcher(tmp_path / "base", source)
    await fetcher.fetch_and_notify_on_changes()
    before = GitPolicyFetcher.repos_last_fetched[fetcher.clone_source_id]
    new = git_origin.commit("master", {"policy.rego": "package p\n# two\n"})
    real_write = Path.write_bytes

    def _full(path: Path, data: bytes) -> int:
        if path.name == "FETCH_HEAD":
            raise OSError(28, "No space left on device")
        return real_write(path, data)

    monkeypatch.setattr(Path, "write_bytes", _full)
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="ERROR")
    try:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        logger.remove(sink)

    assert updates_of(fetcher)[-1][1] == new
    started, succeeded = GitPolicyFetcher.branch_attempts[fetcher.clone_source_id]["master"]
    assert succeeded
    assert started > before
    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff
    [record] = [r for r in records if "FETCH_HEAD" in r["message"]]
    # Every fetch logs it while the disk is full: no traceback each time.
    assert record["exception"] is None
