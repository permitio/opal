"""Scope sources are fetched with git: start checks, one clone per repository, a clone timeout.

Scope sources are fetched with git: what a scopes server needs for it at
start, one clone per repository, and a clone's timeout of its own.
"""

import asyncio
import functools
import hashlib
import shutil
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never

import opal_server.server as server_module
import pygit2
import pytest
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import clone_timeout, validate_git_cli_settings
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.source_url import ResolvedHosts
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import RecordedUpdates as _Recorder
from opal_server.tests.git_clone import fresh_fetcher_state, updates_of
from opal_server.tests.git_clone import git_op_failures as _failures
from opal_server.tests.scope_policy_clone_wait_test import until

if TYPE_CHECKING:
    from loguru import Record


_needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _source(url: str, branch: str = "master") -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch=branch, auth=NoAuthData(auth_type="none")
    )


def _branch_on_shard(index: int, shards: int) -> str:
    """A branch name an earlier release's libgit2 mapped to clone ``index`` of ``shards``.

    A branch name an earlier release's libgit2 mapped to clone ``index`` of
    ``shards`` (SCOPES_REPO_CLONES_SHARDS).
    """
    i = 0
    while hashlib.sha256(f"env-{i}".encode()).digest()[0] % shards != index:
        i += 1
    return f"env-{i}"


def _remote_ref(clone: Path, branch: str) -> str:
    repo = pygit2.Repository(str(clone))
    try:
        return str(repo.references[f"refs/remotes/origin/{branch}"].target)
    finally:
        repo.free()


def _clone_dirs(base: Path) -> list[str]:
    return sorted(
        p.name
        for p in GitPolicyFetcher.base_dir(base).iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


async def _sync(
    base: Path, source: GitPolicyScopeSource, scope_id: str = "scope-1"
) -> GitPolicyFetcher:
    fetcher = GitPolicyFetcher(base, scope_id, source, callbacks=_Recorder())
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    return fetcher


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh fetcher state, scopes on, and the documented defaults for what these tests read."""
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 120.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


@pytest.fixture
def log_lines() -> Iterator[Callable[[str], list[str]]]:
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")

    def _lines(level: str) -> list[str]:
        return [r["message"] for r in records if r["level"].name == level]

    yield _lines
    logger.remove(sink)


def _unset_config() -> OpalServerConfig:
    """A server config read from an environment that sets none of its keys."""
    return OpalServerConfig(prefix="OPAL_UNSET_FOR_DEFAULTS_")


def test_the_clone_timeout_is_unset_by_default() -> None:
    assert _unset_config().SCOPES_GIT_CLONE_TIMEOUT is None


def test_without_scopes_nothing_is_checked_and_no_git_is_needed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, log_lines: Callable[[str], list[str]]
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setenv("OPAL_SCOPES_GIT_FETCH_WITH_CLI", "false")
    monkeypatch.setenv("OPAL_SCOPES_REPO_CLONES_SHARDS", "3")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))
    monkeypatch.setenv("PATH", str(tmp_path))

    validate_git_cli_settings()

    assert log_lines("WARNING") == []
    assert log_lines("ERROR") == []


@pytest.mark.parametrize(
    ("git", "error"),
    [(None, "no git on PATH"), ("echo 'git version 2.31.0'", "needs git 2.32")],
    ids=["no-git", "old-git"],
)
def test_scopes_without_a_usable_git_stop_the_server(
    git: str | None, error: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shims = tmp_path / "bin"
    shims.mkdir()
    if git is not None:
        (shims / "git").write_text(f"#!/bin/sh\n{git}\n")
        (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(shims))

    with pytest.raises(ValueError, match=error) as info:
        validate_git_cli_settings()

    assert str(info.value).startswith("Scope sources are fetched with git, but ")
    assert "FETCH_WITH_CLI" not in str(info.value)


@pytest.mark.parametrize("scopes", [False, True], ids=["no-scopes", "scopes"])
def test_a_server_checks_and_cleans_up_for_git_only_in_scopes_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, scopes: bool
) -> None:
    monkeypatch.setattr(server_module, "configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    swept = []
    monkeypatch.setattr(server_module, "remove_dead_key_dirs", lambda: swept.append(1))
    monkeypatch.setenv("PATH", str(tmp_path))

    def _start() -> None:
        server_module.OpalServer(
            init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False
        )

    if scopes:
        with pytest.raises(ValueError, match="no git on PATH"):
            _start()
    else:
        _start()
    assert swept == []


def test_the_clone_timeout_defaults_to_5_times_the_fetch_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    assert clone_timeout() == 300.0
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0)
    assert clone_timeout() == 0
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 90.0)
    assert clone_timeout() == 90.0


@pytest.mark.parametrize(
    ("fetch", "clone", "starts"),
    [
        (60.0, 59.0, False),
        (60.0, 60.0, True),
        (60.0, 0.0, True),
        (0.0, 600.0, False),
        (0.0, 0.0, True),
    ],
)
def test_a_clone_timeout_below_the_fetch_timeout_stops_the_server(
    fetch: float, clone: float, monkeypatch: pytest.MonkeyPatch, *, starts: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", clone)
    if starts:
        validate_git_cli_settings()
        return
    with pytest.raises(ValueError, match="SCOPES_GIT_CLONE_TIMEOUT"):
        validate_git_cli_settings()


@_needs_git
@pytest.mark.asyncio
async def test_scopes_are_cloned_and_fetched_by_git_over_protocol_v2(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    source = _source(git_http.url("repo.git"))
    await _sync(tmp_path / "base", source)
    head = origin.commit("master")

    fetcher = await _sync(tmp_path / "base", source)

    assert updates_of(fetcher)[-1][1] == head
    agents = {headers.get("User-Agent", "") for _, _, headers in git_http.requests}
    assert agents, agents
    assert all(a.startswith("git/") for a in agents), agents
    assert not any("libgit2" in a for a in agents), agents
    protocols = {headers.get("Git-Protocol") for _, _, headers in git_http.requests}
    assert protocols == {"version=2"}


@_needs_git
@pytest.mark.asyncio
async def test_the_branches_of_a_repository_share_its_one_clone(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """Branches an earlier release spread over 3 shard clones are all in the one clone.

    Branches an earlier release's libgit2 spread over 3 shard clones are all
    in the repository's one clone.
    """
    branches = [_branch_on_shard(i, 3) for i in range(3)]
    heads = {}
    for branch in branches:
        git_origin.branch(branch)
        heads[branch] = git_origin.commit(branch)
    base = tmp_path / "base"

    served = {}
    for i, branch in enumerate(branches):
        fetcher = await _sync(base, _source(git_origin.url, branch), f"scope-{i}")
        served[branch] = updates_of(fetcher)[-1][1]

    assert served == heads
    clones = _clone_dirs(base)
    assert clones == [GitPolicyFetcher.source_id(_source(git_origin.url))]
    assert clones[0].endswith("-0")


@_needs_git
@pytest.mark.asyncio
async def test_a_shard_0_clone_is_fetched_for_every_branch_without_a_new_clone(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server on a volume with an earlier release's shard clones fetches the -0 one.

    A server restarted in place on a volume that holds an earlier release's
    shard clones (directories ending in -0, -1) fetches the -0 one for every
    scope, and leaves the others alone.
    """
    on_0, on_1 = _branch_on_shard(0, 3), _branch_on_shard(1, 3)
    base = tmp_path / "base"
    for branch in (on_0, on_1):
        git_origin.branch(branch)
    await _sync(base, _source(git_origin.url, on_0), on_0)
    clone_0 = GitPolicyFetcher.repo_clone_path(base, _source(git_origin.url, on_0))
    assert clone_0.name.endswith("-0")
    clone_1 = clone_0.with_name(clone_0.name[:-2] + "-1")
    shutil.copytree(clone_0, clone_1, symlinks=True)
    old_on_1 = _remote_ref(clone_1, on_1)
    new_on_1 = git_origin.commit(on_1)
    for name in ("repos", "repos_last_fetched", "repo_locks"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    cloned: list[tuple[object, ...]] = []

    async def _no_clone(*args: object, **_kwargs: object) -> Never:
        cloned.append(args)
        msg = "the git command line was asked to clone"
        raise AssertionError(msg)

    monkeypatch.setattr(git_fetcher_module, "cli_clone", _no_clone)

    fetcher = await _sync(base, _source(git_origin.url, on_1), on_1)

    assert cloned == []
    assert GitPolicyFetcher.repo_clone_path(base, _source(git_origin.url, on_1)) == clone_0
    assert updates_of(fetcher) == [(None, new_on_1)]
    assert _remote_ref(clone_0, on_1) == new_on_1
    assert _remote_ref(clone_1, on_1) == old_on_1


@_needs_git
@pytest.mark.parametrize(
    ("clone_setting", "lands"),
    [(None, True), (1000.0, False)],
    ids=["default", "the fetch timeout"],
)
@pytest.mark.asyncio
async def test_a_clone_slower_than_the_fetch_timeout_lands_within_the_clone_timeout(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
    *,
    clone_setting: float | None,
    lands: bool,
) -> None:
    """The server holds each pack until twice the fetch timeout has gone by.

    A clone gets the clone timeout (by default 5 times the fetch timeout)
    and lands; a fetch keeps the fetch timeout. The control sets the clone
    timeout to the fetch timeout: the clone is stopped. The time that goes
    by is the loop's clock's, which the test moves on.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 1000.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", clone_setting)
    origin = make_origin(git_http.root / "repo.git")
    head = str(origin.repo.references["refs/heads/master"].target)
    source = _source(git_http.url("repo.git"))
    clock = LoopClock()

    async def _sync_past_the_fetch_timeout() -> GitPolicyFetcher:
        git_http.hold = pack = threading.Event()
        held = git_http.held
        syncing = asyncio.ensure_future(_sync(tmp_path / "base", source))
        await until(lambda: git_http.held > held or syncing.done())
        clock.advance(2000.0)
        await loop_turns()
        pack.set()
        async with asyncio.timeout(30):
            return await syncing

    fetcher = await _sync_past_the_fetch_timeout()

    if not lands:
        assert _failures(emitted) == [{"op": "clone", "reason": "timeout"}]
        assert updates_of(fetcher) == []
        return
    assert _failures(emitted) == []
    assert updates_of(fetcher) == [(None, head)]
    origin.commit("master")
    await _sync_past_the_fetch_timeout()
    assert _failures(emitted) == [{"op": "fetch", "reason": "timeout"}]


class _CloneStartedError(Exception):
    """Stops a clone the test stubbed once its git op was asked for."""


class _Clock:
    """git_fetcher's ``time`` for a test, whose monotonic clock moves only when the test moves it.

    git_fetcher's ``time`` for a test: its monotonic clock moves only when
    the test moves it; the rest is the time module's.
    """

    def __init__(self, now: float) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)


async def _clone_limits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: GitPolicyScopeSource,
    check_seconds: float,
    left: float,
    *,
    clock: _Clock,
) -> tuple[float, float, float | None]:
    """The timeouts a clone of ``source`` gives its git op after its source check.

    The timeouts a clone of ``source`` gives its git command-line op when
    the source's check takes ``check_seconds`` (on ``clock``) and
    leaves ``left`` of the fetch timeout: the op's timeout, git's, and the
    op's slot timeout.
    """
    asked: list[tuple[float, float, float | None]] = []

    async def _check(_self: GitPolicyFetcher) -> tuple[ResolvedHosts, float]:
        clock.now += check_seconds
        return ResolvedHosts(), left

    async def _op(op: functools.partial[Awaitable[None]], **limits: Any) -> Never:
        asked.append((limits["timeout"], op.keywords["timeout"], limits["slot_timeout"]))
        raise _CloneStartedError

    monkeypatch.setattr(GitPolicyFetcher, "_check_source_allowed", _check)
    monkeypatch.setattr(git_fetcher_module, "run_git_cli_op", _op)
    fetcher = GitPolicyFetcher(tmp_path / "base", "scope-1", source, _Recorder())
    with pytest.raises(_CloneStartedError):
        await fetcher._clone_unmeasured()
    [clone_limits] = asked
    return clone_limits


@pytest.mark.asyncio
async def test_a_git_clone_gets_what_the_source_check_left_of_the_clone_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The source check counts against the clone timeout; the slot goes back at the fetch timeout.

    The check of the source (its host's lookup) counts against the clone
    timeout, as it does against a fetch's; the slot goes back at the fetch
    timeout.

    Mutation: giving git the whole clone timeout, or the fetch timeout
    the check left, fails it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 10.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 50.0)
    clock = _Clock(100.0)
    monkeypatch.setattr(git_fetcher_module, "time", clock)

    timeout, git_timeout, slot_timeout = await _clone_limits(
        monkeypatch, tmp_path, _source("https://h.example/r.git"), 0.3, 9.7, clock=clock
    )

    assert git_timeout == timeout
    assert timeout == pytest.approx(49.7)
    assert slot_timeout == 10.0


@pytest.mark.parametrize(
    ("clone_setting", "started", "check_seconds", "git_timeout"),
    [
        (50.0, 2.0, 3.0, 47.0),
        (1.0, 100.0, 0.25, 0.75),
        (0.0, 100.0, 3.0, 0.0),
        (-1.0, 100.0, 3.0, -1.0),
    ],
    ids=["a-check-longer-than-the-clock-had-run", "a-1s-limit", "0", "negative"],
)
@pytest.mark.asyncio
async def test_the_check_s_time_comes_off_a_clone_timeout_only_when_it_is_a_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    clone_setting: float,
    started: float,
    check_seconds: float,
    git_timeout: float,
) -> None:
    """The time the source check took comes off a clone timeout that is a limit.

    What the check took on the monotonic clock comes off a clone timeout
    that is a limit, however short, whatever the clock read when the clone
    began; one that is no limit (0 or less) is git's as it is.

    Mutation: a remainder for the time the check took, a floor of a second
    for a limit, or taking the check's time off no limit, fails it.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 1.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", clone_setting)
    clock = _Clock(started)
    monkeypatch.setattr(git_fetcher_module, "time", clock)

    timeout, git, _ = await _clone_limits(
        monkeypatch,
        tmp_path,
        _source("https://h.example/r.git"),
        check_seconds,
        1.0,
        clock=clock,
    )

    assert (timeout, git) == (git_timeout, git_timeout)
