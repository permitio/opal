"""The list of a remote's branches (``cli_list_branches``), with real git.

A branch that is not in the list counts as gone from the remote, so a list is
returned only when git ended well and every line of it was read. Real git against
``file://`` origins and a ``git http-backend`` on localhost; a ``git`` first on
PATH stands in where the answer must be one no git gives. The timeouts are of an
hour, and run out only when a test moves the loop's clock (LoopClock).
"""

import asyncio
import base64
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pygit2
import pytest
from opal_common.schemas.policy_source import GitHubTokenAuthData, GitPolicyScopeSource
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli, git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliBusyError,
    GitCliError,
    GitCliTimeoutError,
    OnGone,
    UnusableBranchListError,
    cli_list_branches,
    clone_lock_path,
    drop_clone_lock,
    take_clone_lock,
)
from opal_server.git_fetcher import GitPolicyFetcher, branch_list_key, git_op_in_flight
from opal_server.scopes.source_url import ScopeSourceRefusedError
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import (
    RecordedUpdates,
    fresh_fetcher_state,
    git_op_failures,
    git_source,
    git_source_with,
    on_path,
    open_pipes_and_files,
    updates_of,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_AN_HOUR = 3600.0
_REAL_GIT = shutil.which("git") or "git"
_COMMIT = "0123456789" * 4


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", _AN_HOUR)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(git_cli, "KILL_WAIT_SECONDS", 30.0)


@pytest.fixture
def lane(tmp_path: Path) -> Path:
    return tmp_path / "clones" / "remote-check-1"


async def _list(
    source: GitPolicyScopeSource, lane: Path, on_started: Callable[[], None] | None = None
) -> dict[str, str]:
    return await cli_list_branches(source, lane, timeout=_AN_HOUR, on_started=on_started)


def _heads(origin: GitOrigin) -> dict[str, str]:
    """The commit of each branch of ``origin``."""
    prefix = "refs/heads/"
    return {
        name.removeprefix(prefix): str(origin.repo.references[name].target)
        for name in origin.repo.references
        if name.startswith(prefix)
    }


def _git_that(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Put a ``git`` that runs ``body`` (sh) for a list first on PATH; the directory it runs in.

    Every other command, and a ``body`` that ends, goes to the real git.
    """
    shims = tmp_path / "bin"
    shims.mkdir()
    shim = shims / "git"
    shim.write_text(
        f'#!/bin/sh\ncase " $* " in *" ls-remote "*)\n{body}\n;; esac\nexec \'{_REAL_GIT}\' "$@"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    return shims


async def _until(predicate: Callable[[], object]) -> None:
    """Wait for what another process or the loop does; the limit only ends a test that hangs."""
    deadline = time.monotonic() + 30
    while not predicate():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.01)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


def _nothing_left_of(lane: Path) -> bool:
    """Whether the lane's lock is free and its file is all that is in the clones' directory."""
    lock = clone_lock_path(lane)
    fd = take_clone_lock(lane)
    if fd is None:
        return False
    drop_clone_lock(fd)
    return [path.name for path in lane.parent.iterdir()] == [lock.name] and not lock.stat().st_size


@pytest.mark.asyncio
async def test_every_branch_is_listed_with_its_commit(git_origin: GitOrigin, lane: Path) -> None:
    """A tag, or a repository's HEAD, is no branch."""
    for i in range(300):
        git_origin.branch(f"env/{i}", "dev" if i % 2 else "master")
    git_origin.repo.references.create(
        "refs/tags/v1", git_origin.repo.references["refs/heads/dev"].target
    )
    open_before = open_pipes_and_files()

    branches = await _list(git_source(git_origin.url), lane)

    assert len(branches) == 303
    assert branches == _heads(git_origin)
    assert _nothing_left_of(lane)
    assert open_pipes_and_files() <= open_before


@pytest.mark.asyncio
async def test_a_remote_without_branches_has_an_empty_list(tmp_path: Path, lane: Path) -> None:
    pygit2.init_repository(str(tmp_path / "empty.git"), bare=True)

    assert await _list(git_source(f"file://{tmp_path / 'empty.git'}"), lane) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rest",
    [
        f"{_COMMIT}\\trefs/heads/de",
        f"{_COMMIT}\\n",
        f"{_COMMIT[:20]}\\trefs/heads/dev\\n",
        f"{_COMMIT}\\trefs/heads/\\n",
        "\\n",
        f"{_COMMIT}\\trefs/tags/v1\\n",
    ],
    ids=["no-line-end", "no-name", "short-commit", "empty-name", "empty-line", "no-branch"],
)
async def test_a_list_that_is_not_whole_is_an_error(
    rest: str,
    git_origin: GitOrigin,
    tmp_path: Path,
    lane: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even with git's exit status 0: read as a list, it would lack the branches after the cut."""
    _git_that(tmp_path, monkeypatch, f"printf '{_COMMIT}\\trefs/heads/master\\n{rest}'; exit 0")

    with pytest.raises(UnusableBranchListError, match="after 1 branches"):
        await _list(git_source(git_origin.url), lane)

    assert _nothing_left_of(lane)


@pytest.mark.asyncio
async def test_a_whole_list_of_a_git_that_failed_is_an_error(
    git_origin: GitOrigin, tmp_path: Path, lane: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_that(
        tmp_path,
        monkeypatch,
        f"printf '{_COMMIT}\\trefs/heads/master\\n'; "
        "echo 'fatal: the remote end hung up unexpectedly' >&2; exit 128",
    )

    with pytest.raises(GitCliError, match="hung up unexpectedly") as failed:
        await _list(git_source(git_origin.url), lane)

    assert type(failed.value) is GitCliError
    assert failed.value.returncode == 128
    assert _nothing_left_of(lane)


@pytest.mark.asyncio
async def test_a_list_over_the_limit_is_an_error_of_its_own(
    git_origin: GitOrigin, lane: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git stops at the limit, and what it wrote by then is not taken for the list."""
    for i in range(300):
        git_origin.branch(f"env/{i}")
    source = git_source(git_origin.url)
    with monkeypatch.context() as small:
        small.setattr(git_cli, "MAX_BRANCH_LIST_BYTES", 1024)
        with pytest.raises(UnusableBranchListError, match="more than 1024 bytes"):
            await _list(source, lane)
        assert _nothing_left_of(lane)

    assert await _list(source, lane) == _heads(git_origin)


@pytest.mark.asyncio
async def test_a_list_that_reaches_the_limit_is_an_error_though_git_ended_well(
    git_origin: GitOrigin, tmp_path: Path, lane: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell's ulimit may count in larger blocks, and let git write past the limit."""
    line = f"{_COMMIT}\\trefs/heads/{'b' * 459}\\n"  # 512 bytes
    _git_that(tmp_path, monkeypatch, f"printf '{line}'; exit 0")
    monkeypatch.setattr(git_cli, "MAX_BRANCH_LIST_BYTES", 512)

    with pytest.raises(UnusableBranchListError, match="more than 512 bytes"):
        await _list(git_source(git_origin.url), lane)


@pytest.mark.asyncio
async def test_a_remote_that_never_answers_is_stopped_at_the_timeout(
    blackhole: int, lane: Path
) -> None:
    """Nothing is left of the op: no git, no lock, no file in the clones' directory, no fd.

    The remote check asks a host that is down each half minute, and logs what
    came of it: that git was stopped is no line of a deployed server.

    Mutation: logging the stop as that of a fetch, at INFO.
    """
    open_before = open_pipes_and_files()
    clock = LoopClock()
    started: list[bool] = []
    source = git_source(f"http://127.0.0.1:{blackhole}/repo.git")

    task = asyncio.ensure_future(_list(source, lane, lambda: started.append(True)))
    await _until(lambda: started or task.done())
    assert not task.done(), "the list ended before its timeout"
    clock.advance(_AN_HOUR)
    with (
        capture_records() as logs,
        pytest.raises(GitCliTimeoutError, match=f"list of the branches of {re.escape(source.url)}"),
    ):
        async with asyncio.timeout(30):
            await task

    [stop] = starting_with(logs.emitted, "Stopped git list of the branches ")
    assert stop["level"].name == "DEBUG"
    assert _nothing_left_of(lane)
    assert open_pipes_and_files() <= open_before


@pytest.mark.asyncio
async def test_a_list_that_is_cancelled_leaves_nothing(blackhole: int, lane: Path) -> None:
    open_before = open_pipes_and_files()
    started: list[bool] = []
    source = git_source(f"http://127.0.0.1:{blackhole}/repo.git")

    task = asyncio.ensure_future(_list(source, lane, lambda: started.append(True)))
    await _until(lambda: started or task.done())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(30):
            await task

    assert _nothing_left_of(lane)
    assert open_pipes_and_files() <= open_before


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["token", "url"])
async def test_the_credentials_reach_the_remote_and_no_command_line_or_error(
    kind: str,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    lane: Path,
    git_groups: list[git_cli._Group],
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    secret = f"secret-{uuid.uuid4().hex}"
    if kind == "token":
        source = git_source_with(git_http.url("repo.git"), GitHubTokenAuthData(token=secret))
        git_http.authorization = _basic("git", secret)
    else:
        source = git_source(git_http.url("repo.git", userinfo=f"alice:{secret}"))
        git_http.authorization = _basic("alice", secret)

    assert await _list(source, lane) == _heads(origin)

    git_http.authorization = _basic("alice", "changed")
    with pytest.raises(GitCliError) as refused:
        await _list(source, lane)

    assert type(refused.value) is GitCliError
    assert git_fetcher._git_error_cause(refused.value) == "key_rejected"
    assert secret not in str(refused.value)
    assert len(git_groups) == 2
    for group in git_groups:
        assert secret not in repr(group._proc.args)
    assert _nothing_left_of(lane)


@pytest.mark.asyncio
async def test_a_remote_that_speaks_protocol_v2_is_asked_for_its_branches_alone(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], lane: Path
) -> None:
    """Its other refs, of which a git host may keep one per pull request, are not sent."""
    make_origin(git_http.root / "repo.git")

    await _list(git_source(git_http.url("repo.git")), lane)

    [asked] = [body for body in git_http.bodies if b"command=ls-refs" in body]
    assert re.findall(rb"ref-prefix (\S+)", asked) == [b"refs/heads/"]


@pytest.mark.asyncio
async def test_the_config_of_a_repository_around_the_clones_is_not_read(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """A plain git in the clones' directory takes that repository for its own."""
    around = tmp_path / "around"
    pygit2.init_repository(str(around))
    with (around / ".git" / "config").open("a") as config:
        config.write('[url "file:///nowhere/"]\n\tinsteadOf = file://\n')
    lane = around / "opal" / "clones" / "remote-check-1"
    lane.parent.mkdir(parents=True)
    plain = await asyncio.to_thread(
        subprocess.run,
        [on_path("git"), "-C", str(lane.parent), "ls-remote", git_origin.url],
        capture_output=True,
        check=False,
    )
    assert plain.returncode != 0

    assert await _list(git_source(git_origin.url), lane) == _heads(git_origin)


@pytest.mark.asyncio
async def test_one_lane_runs_one_list_and_another_runs_beside_it(
    git_origin: GitOrigin, lane: Path
) -> None:
    lane.parent.mkdir()
    held = take_clone_lock(lane)
    assert held is not None
    try:
        with pytest.raises(GitCliBusyError):
            await _list(git_source(git_origin.url), lane)
        beside = await _list(git_source(git_origin.url), lane.with_name("remote-check-2"))
    finally:
        drop_clone_lock(held)

    assert beside == _heads(git_origin)


# --- the fetcher's: within the limits of its git ops, beside its clone's ----------------


def _fetcher(
    base: Path, source: GitPolicyScopeSource, scope_id: str = "scope-1"
) -> GitPolicyFetcher:
    return GitPolicyFetcher(base, scope_id, source, callbacks=RecordedUpdates())


@pytest.mark.asyncio
async def test_a_sync_is_not_kept_back_by_a_list_under_way(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first sync of the same scope and source clones, and tells, while a list of it runs."""
    shims = _git_that(
        tmp_path,
        monkeypatch,
        'here="${0%/*}"\n: > "$here/started"\nwhile [ ! -e "$here/release" ]; do sleep 0.05; done',
    )
    fetcher = _fetcher(tmp_path / "base", git_source(git_origin.url))

    listing = asyncio.ensure_future(fetcher.list_remote_branches(1))
    try:
        await _until(lambda: (shims / "started").exists() or listing.done())
        async with asyncio.timeout(30):
            await fetcher.fetch_and_notify_on_changes()

        assert not listing.done()
        assert git_op_in_flight(branch_list_key(1))
        assert updates_of(fetcher) == [(None, _heads(git_origin)["master"])]
    finally:
        (shims / "release").touch()
    async with asyncio.timeout(30):
        assert await listing == _heads(git_origin)
    assert not git_op_in_flight(branch_list_key(1))


@pytest.mark.asyncio
async def test_a_list_is_not_kept_back_by_the_scope_s_own_op_or_its_clone_s_lock(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    fetcher = _fetcher(tmp_path / "base", git_source(git_origin.url))
    clone = fetcher._repo_path
    clone.parent.mkdir(parents=True, exist_ok=True)
    of_the_scope = git_fetcher._HostOp((), "scope-1")
    of_the_scope.admit()
    held = take_clone_lock(clone)
    assert held is not None
    try:
        assert await fetcher.list_remote_branches(1) == _heads(git_origin)
    finally:
        drop_clone_lock(held)
        of_the_scope.gone()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fetch_timeout", "limit"),
    [(300.0, 60.0), (20.0, 20.0), (0.0, 60.0)],
    ids=["longer", "shorter", "none"],
)
async def test_a_list_that_hangs_is_stopped_at_a_limit_of_its_own_after_one_try(
    *,
    fetch_timeout: float,
    limit: float,
    blackhole: int,
    tmp_path: Path,
    git_groups: list[git_cli._Group],
    emitted: list[tuple[str, dict[str, str] | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a fetch's timeout and first try, one failed check could take many minutes."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch_timeout)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.25)
    fetcher = _fetcher(tmp_path / "base", git_source(f"git://127.0.0.1:{blackhole}/repo.git"))
    clock = LoopClock()
    began = time.monotonic()

    listing = asyncio.ensure_future(fetcher.list_remote_branches(1))
    await _until(lambda: git_groups or listing.done())
    before_git = time.monotonic() - began
    clock.advance(limit)
    with pytest.raises(GitCliTimeoutError) as stopped:
        async with asyncio.timeout(30):
            await listing

    ran_for = re.search(r"exceeded ([\d.]+)s$", str(stopped.value))
    assert ran_for is not None, stopped.value
    assert limit - before_git <= float(ran_for[1]) <= limit
    assert len(git_groups) == 1
    assert ("opal_server.scopes.git_ops_started_over", {"op": "list"}) not in emitted


@pytest.mark.asyncio
async def test_a_failed_list_does_not_back_the_source_off(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    fetcher = _fetcher(tmp_path / "base", git_source(f"file://{tmp_path / 'gone.git'}"))

    with pytest.raises(GitCliError):
        await fetcher.list_remote_branches(1)

    assert GitPolicyFetcher.source_backoff == {}
    assert git_op_failures(emitted) == []
    assert not git_op_in_flight(branch_list_key(1))


@pytest.mark.asyncio
async def test_a_list_waits_for_a_slot_of_the_git_ops(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SCOPES_GIT_MAX_WORKERS bounds the lists too."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    release = asyncio.Event()

    async def _op(*, on_gone: OnGone, **_: Any) -> None:
        await release.wait()
        on_gone(True)  # noqa: FBT003  # git_cli's OnGone takes the outcome positionally

    holding = asyncio.ensure_future(
        git_fetcher.run_git_cli_op(_op, timeout=_AN_HOUR, busy_key=f"holds-{uuid.uuid4().hex}")
    )
    fetcher = _fetcher(tmp_path / "base", git_source(git_origin.url))
    slots = git_fetcher._get_live_ops_semaphore()
    await _until(slots.locked)
    listing = asyncio.ensure_future(fetcher.list_remote_branches(1))
    await _until(lambda: slots._waiting or listing.done())
    assert not listing.done()
    assert not git_op_in_flight(branch_list_key(1))

    release.set()
    async with asyncio.timeout(30):
        await holding
        assert await listing == _heads(git_origin)


@pytest.mark.asyncio
async def test_a_source_the_settings_refuse_is_not_asked(
    git_http: GitHttpServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["git.example.com"])
    fetcher = _fetcher(tmp_path / "base", git_source(git_http.url("repo.git")))

    with pytest.raises(ScopeSourceRefusedError):
        await fetcher.list_remote_branches(1)

    assert git_http.requests == []
