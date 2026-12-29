"""A scope clone outlives a branch that becomes a folder of branches, or the other way round.

git cannot hold a ref ``release`` beside a ref ``release/1.0``. When a remote
deletes one and makes the other, the fetch that brings the new one into a
clone that holds the old one fails; the server then fetches once more, as the
same op, and removes the old one. What the second fetch must leave as it was:
a branch deleted on the remote that clashes with nothing is served on, and a
second fetch that fails, or is stopped, leaves every ref the clone had.

Real git: through the scope syncs against a local ``git http-backend``, and
through cli_fetch against a repository on disk.
"""

import asyncio
import datetime as dt
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Never, cast

import pygit2
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli, git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, GitCliTimeoutError, clone_lock_path
from opal_server.git_fetcher import BranchHeadNotFoundError, GitPolicyFetcher
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import (
    git_op_failures,
    git_source,
    on_path,
    remote_refs,
    unpack_refs,
)
from opal_server.tests.scope_fakes import NullPubSub, WritableScopeStore

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_WAIT = 30.0
# The timeout of an op that must not end by itself: it ends when the test moves
# the loop's clock (LoopClock) on by as much.
_AN_HOUR = 3600.0
_HEALED = "opal_server.scopes.git_ref_clashes_healed"
_HEALED_LINE = "Healed the scope clone "
_MISSING_LINE = "Did not find target branch on remote: "
_PREFIX = "refs/remotes/origin/"

type _Emitted = list[tuple[str, dict[str, str] | None]]


class _Runs:
    """Each git fetch the server ran: its arguments and its timeout.

    ``before`` and ``after``: the index of a run, and what the test does as
    that run starts, or once it has ended.
    """

    def __init__(self) -> None:
        self.args: list[list[str]] = []
        self.timeouts: list[float] = []
        self.before: dict[int, Callable[[], None]] = {}
        self.after: dict[int, Callable[[], None]] = {}

    @property
    def pruned(self) -> list[bool]:
        return ["--prune" in args for args in self.args]

    @property
    def asked(self) -> list[list[str]]:
        """The branches, or patterns of branches, each run asked for."""
        return [
            [
                refspec.partition(":")[0].removeprefix("+refs/heads/")
                for refspec in args[args.index("--") + 2 :]
            ]
            for args in self.args
        ]

    def forget(self) -> None:
        self.args.clear()
        self.timeouts.clear()


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> _Runs:
    recorded = _Runs()
    real = git_cli._run_git

    async def run(args: list[str], **kwargs: Any) -> None:
        if "fetch" not in args:
            await real(args, **kwargs)
            return
        index = len(recorded.args)
        recorded.args.append(list(args))
        recorded.timeouts.append(kwargs["timeout"])
        if index in recorded.before:
            recorded.before[index]()
        try:
            await real(args, **kwargs)
        finally:
            if index in recorded.after:
                recorded.after[index]()

    monkeypatch.setattr(git_cli, "_run_git", run)
    return recorded


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 1000)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def log() -> Iterator[CapturedRecords]:
    with capture_records() as captured:
        yield captured


def _lines(log: CapturedRecords, start: str) -> list[tuple[str, str]]:
    """The level and the message of each line a deployed server logs that starts with ``start``."""
    return [(r["level"].name, r["message"]) for r in starting_with(log.deployed, start)]


def _rename(origin: GitOrigin, old: tuple[str, ...], new: str) -> str:
    """Delete the branches ``old`` of the origin and make ``new``; its head, a new commit."""
    for branch in old:
        origin.delete(branch)
    origin.branch(new)
    return origin.commit(new)


def _head(origin: GitOrigin, branch: str) -> str:
    return str(origin.repo.references[f"refs/heads/{branch}"].target)


def _origin_refs(origin: GitOrigin) -> dict[str, str]:
    """The refs of a clone that holds the origin's branches and no other."""
    return {
        name.replace("refs/heads/", _PREFIX, 1): str(origin.repo.references[name].target)
        for name in origin.repo.references
        if name.startswith("refs/heads/")
    }


def _drop_refs(clone: Path, *branches: str) -> None:
    """Remove the clone's refs of ``branches``, as a git that has pruned them does."""
    repo = pygit2.Repository(str(clone))
    try:
        for branch in branches:
            repo.references.delete(f"{_PREFIX}{branch}")
    finally:
        repo.free()


async def _until(condition: Callable[[], object]) -> None:
    """Wait until ``condition()`` holds, on the wall clock, which LoopClock does not move."""
    deadline = time.monotonic() + _WAIT
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.02)
    await asyncio.sleep(0)  # the wait for git, queued as git started, sets its limit


# --- through the scope syncs ----------------------------------------------------


@pytest.fixture
def origin(git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]) -> GitOrigin:
    """The served origin: master, dev and feature/x."""
    return make_origin(git_http.root / "repo.git")


@pytest.fixture
def url(git_http: GitHttpServer, origin: GitOrigin) -> str:
    del origin  # asked for so that the served origin exists
    return git_http.url("repo.git")


class _Scopes:
    """The scopes of one repository, one for each branch, and the server that syncs them."""

    def __init__(self, base_dir: Path, url: str) -> None:
        self._base_dir = base_dir
        self._url = url
        self._store = WritableScopeStore()
        self._service = ScopesService(
            base_dir=base_dir,
            scopes=cast(ScopeRepository, self._store),
            pubsub_endpoint=cast(PubSubEndpoint, NullPubSub()),
        )

    def _source(self, branch: str) -> GitPolicyScopeSource:
        return GitPolicyScopeSource(
            source_type="git", url=self._url, branch=branch, auth=NoAuthData()
        )

    @staticmethod
    def _id(branch: str) -> str:
        return "scope-" + branch.replace("/", "-").replace(".", "-")

    @property
    def clone(self) -> Path:
        return GitPolicyFetcher.repo_clone_path(self._base_dir, self._source("master"))

    @property
    def backed_off(self) -> bool:
        return GitPolicyFetcher.source_id(self._source("master")) in GitPolicyFetcher.source_backoff

    async def put(self, *branches: str) -> None:
        for branch in branches:
            await self._store.put(Scope(scope_id=self._id(branch), policy=self._source(branch)))

    async def sync_all(self) -> None:
        """One sync pass over every scope."""
        await self._service.sync_scopes(run_due_repacks=False, honor_backoff=False)

    async def refresh(self, branch: str) -> None:
        """What a PUT or a refresh of the branch's scope has the server do."""
        await self._service.sync_scope(
            scope_id=self._id(branch), force_fetch=True, req_time=dt.datetime.now(dt.UTC)
        )

    def served(self, branch: str) -> str:
        """The commit of the policy bundle the clients of the branch's scope get."""
        fetcher = GitPolicyFetcher(self._base_dir, self._id(branch), self._source(branch))
        return fetcher.make_bundle().hash


@pytest.fixture
def scopes(tmp_path: Path, url: str) -> _Scopes:
    return _Scopes(tmp_path / "base", url)


_BOTH_WAYS = pytest.mark.parametrize(
    ("old", "new"),
    [(("release",), "release/1.0"), (("hotfix/1", "hotfix/2"), "hotfix")],
    ids=["branch-to-folder", "folder-to-branch"],
)


@_BOTH_WAYS
@pytest.mark.parametrize("most_asked", [1000, 0], ids=["tracked-branches", "every-branch"])
@pytest.mark.asyncio
async def test_a_renamed_branch_does_not_stop_the_scopes_of_its_repository(
    *,
    old: tuple[str, ...],
    new: str,
    most_asked: int,
    origin: GitOrigin,
    scopes: _Scopes,
    runs: _Runs,
    emitted: _Emitted,
    log: CapturedRecords,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass after the rename serves the new branch, and the other scopes' new commits.

    The pass after that one needs one git run again, and heals nothing.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", most_asked)
    for branch in old:
        origin.branch(branch)
    await scopes.put("dev", *old)
    await scopes.sync_all()
    runs.forget()
    renamed = _rename(origin, old, new)
    dev = origin.commit("dev")
    await scopes.put(new)

    await scopes.sync_all()

    assert (scopes.served(new), scopes.served("dev")) == (renamed, dev)
    assert runs.pruned == [False, True]
    assert not scopes.backed_off
    assert git_op_failures(emitted) == []
    assert [tags for metric, tags in emitted if metric == _HEALED] == [None]
    ((level, line),) = _lines(log, _HEALED_LINE)
    assert level == "WARNING"
    assert f": {', '.join(old)}. " in line

    runs.forget()
    renamed, dev = origin.commit(new), origin.commit("dev")
    await scopes.sync_all()

    assert (scopes.served(new), scopes.served("dev")) == (renamed, dev)
    assert runs.pruned == [False]
    assert len(_lines(log, _HEALED_LINE)) == 1


@_BOTH_WAYS
@pytest.mark.asyncio
async def test_a_scope_put_on_the_new_branch_gets_it_at_its_own_sync(
    *, old: tuple[str, ...], new: str, origin: GitOrigin, scopes: _Scopes, runs: _Runs
) -> None:
    """A scope put on the new branch after the rename gets it at its own sync.

    That sync asks for the new branch alone. The old one is asked for as
    well where the new one's pattern does not match it, so that git can
    remove it; no other branch is.
    """
    for branch in old:
        origin.branch(branch)
    await scopes.put("dev")
    await scopes.sync_all()
    runs.forget()
    dev = _head(origin, "dev")
    renamed = _rename(origin, old, new)
    origin.commit("dev")
    await scopes.put(new)

    await scopes.refresh(new)

    assert scopes.served(new) == renamed
    assert scopes.served("dev") == dev  # not asked for
    wider = ["release*"] if new == "release/1.0" else []
    assert runs.asked == [[f"{new}*"], [f"{new}*", *wider]]


@pytest.mark.asyncio
async def test_a_scope_left_on_the_old_branch_finds_it_missing_and_stops_no_other(
    origin: GitOrigin,
    scopes: _Scopes,
    runs: _Runs,
    emitted: _Emitted,
    log: CapturedRecords,
) -> None:
    """One scope still names ``release`` when another follows ``release/1.0``.

    The one left behind is told that its branch is missing, at each sync,
    and its syncs do not bring the old branch back.
    """
    origin.branch("release")
    await scopes.put("release", "release/1.0")
    await scopes.sync_all()
    assert scopes.served("release") == _head(origin, "release")
    renamed = _rename(origin, ("release",), "release/1.0")
    log.deployed.clear()

    await scopes.sync_all()

    assert scopes.served("release/1.0") == renamed
    with pytest.raises(BranchHeadNotFoundError):
        scopes.served("release")
    ((_, missing),) = _lines(log, _MISSING_LINE)
    assert missing.startswith(f"{_MISSING_LINE}release (")

    runs.forget()
    renamed = origin.commit("release/1.0")
    await scopes.refresh("release")

    assert runs.pruned == [False]
    assert scopes.served("release/1.0") == renamed
    assert [metric for metric, _ in emitted if metric == _HEALED] == [_HEALED]
    assert git_op_failures(emitted) == []


@pytest.mark.parametrize("most_asked", [1000, 0], ids=["tracked-branches", "every-branch"])
@pytest.mark.asyncio
async def test_only_the_branch_in_the_way_leaves_the_clone(
    *,
    most_asked: int,
    origin: GitOrigin,
    scopes: _Scopes,
    emitted: _Emitted,
    log: CapturedRecords,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second fetch prunes, and every other branch the clone held is still there.

    ``release-gone`` is deleted on the remote too, and its scope is served
    its last head, as without a rename (SCOPES_GIT_FETCH_PRUNE is off);
    ``release-kept`` is on the remote, and its scope gets its new commit.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", most_asked)
    for branch in ("release", "release-gone", "release-kept", "untracked"):
        origin.branch(branch)
    await scopes.put("release-gone", "release-kept", "release/1.0")
    await scopes.sync_all()
    gone, untracked = _head(origin, "release-gone"), _head(origin, "untracked")
    origin.delete("release-gone")
    origin.delete("untracked")
    kept = origin.commit("release-kept")
    renamed = _rename(origin, ("release",), "release/1.0")

    await scopes.sync_all()

    assert scopes.served("release/1.0") == renamed
    assert scopes.served("release-gone") == gone
    assert scopes.served("release-kept") == kept
    refs = remote_refs(scopes.clone)
    assert refs[f"{_PREFIX}untracked"] == untracked
    assert f"{_PREFIX}release" not in refs
    ((_, line),) = _lines(log, _HEALED_LINE)
    assert ": release. " in line
    assert [metric for metric, _ in emitted if metric == _HEALED] == [_HEALED]


@pytest.mark.asyncio
async def test_a_second_fetch_that_fails_is_one_failed_fetch(
    *,
    origin: GitOrigin,
    scopes: _Scopes,
    git_http: GitHttpServer,
    runs: _Runs,
    emitted: _Emitted,
    log: CapturedRecords,
) -> None:
    """The remote refuses the second fetch: one failure counted, and nothing healed.

    The clone is as it was, so that its scopes are served on, and the next
    pass heals it.
    """
    origin.branch("release")
    await scopes.put("release", "dev")
    await scopes.sync_all()
    before = remote_refs(scopes.clone)
    runs.forget()
    renamed = _rename(origin, ("release",), "release/1.0")
    await scopes.put("release/1.0")
    runs.before[1] = lambda: setattr(git_http, "error", "refused for the test")

    await scopes.sync_all()

    assert runs.pruned == [False, True]
    assert git_op_failures(emitted) == [{"op": "fetch", "reason": "git_error", "cause": "other"}]
    assert scopes.backed_off
    assert _lines(log, _HEALED_LINE) == []
    assert remote_refs(scopes.clone) == before
    assert scopes.served("release") == before[f"{_PREFIX}release"]

    git_http.error = None
    runs.before.clear()
    await scopes.sync_all()

    assert scopes.served("release/1.0") == renamed
    assert not scopes.backed_off


@pytest.mark.asyncio
async def test_a_pruning_fetch_does_not_run_twice_for_what_it_prunes_itself(
    *,
    origin: GitOrigin,
    scopes: _Scopes,
    runs: _Runs,
    emitted: _Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With SCOPES_GIT_FETCH_PRUNE on, the pass's one fetch removes the old branch itself."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", True)
    for branch in ("release", "hotfix/1"):
        origin.branch(branch)
    await scopes.put("release", "release/1.0", "hotfix")
    await scopes.sync_all()
    runs.forget()
    renamed = _rename(origin, ("release",), "release/1.0")
    hotfix = _rename(origin, ("hotfix/1",), "hotfix")

    await scopes.sync_all()

    assert runs.pruned == [True]
    assert (scopes.served("release/1.0"), scopes.served("hotfix")) == (renamed, hotfix)
    assert [metric for metric, _ in emitted if metric == _HEALED] == []


@pytest.mark.asyncio
async def test_a_pruning_fetch_runs_again_for_a_branch_its_patterns_do_not_match(
    *,
    origin: GitOrigin,
    scopes: _Scopes,
    runs: _Runs,
    emitted: _Emitted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With SCOPES_GIT_FETCH_PRUNE on, a sync of ``release/1.0`` alone does not match ``release``.

    Its second fetch does, and what that one prunes stays away, as the
    setting asks.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", True)
    for branch in ("release", "release-gone"):
        origin.branch(branch)
    await scopes.put("dev")
    await scopes.sync_all()
    runs.forget()
    origin.delete("release-gone")
    renamed = _rename(origin, ("release",), "release/1.0")
    await scopes.put("release/1.0")

    await scopes.refresh("release/1.0")

    assert runs.pruned == [True, True]
    assert scopes.served("release/1.0") == renamed
    assert remote_refs(scopes.clone) == _origin_refs(origin)
    assert [metric for metric, _ in emitted if metric == _HEALED] == [_HEALED]


# --- the op itself ----------------------------------------------------------------


async def _clone(origin: GitOrigin, tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    source = git_source(origin.url)
    await git_cli.cli_clone(origin.url, clone, source, remote="origin", timeout=60)
    return clone


async def _fetch(
    clone: Path,
    url: str,
    *branches: str,
    op_timeout: float = 60,
    on_gone: git_cli.OnGone | None = None,
    on_started: Callable[[], None] | None = None,
) -> None:
    """Fetch ``branches`` as a scope's sync asks for them, or every branch for none."""
    await git_cli.cli_fetch(
        clone,
        "origin",
        git_source(url),
        prune=False,
        timeout=op_timeout,
        refspecs=[f"+refs/heads/{b}*:{_PREFIX}{b}*" for b in branches] or None,
        on_gone=on_gone,
        on_started=on_started,
    )


async def _clone_before_a_rename(origin: GitOrigin, tmp_path: Path) -> Path:
    """A clone that holds ``release``, which its origin has made ``release/1.0`` since."""
    origin.branch("release")
    clone = await _clone(origin, tmp_path)
    _rename(origin, ("release",), "release/1.0")
    return clone


@pytest.mark.parametrize("loose", [False, True], ids=["packed", "loose"])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        (("release",), "release/1.0"),
        (("hotfix/1", "hotfix/2"), "hotfix"),
        (("team",), "team/a/b"),
        (("team/a/b",), "team"),
        (("team/a",), "team/a/b/c"),
    ],
    ids=lambda names: names if isinstance(names, str) else "+".join(names),
)
@pytest.mark.asyncio
async def test_a_branch_is_renamed_there_and_back(
    *, old: tuple[str, ...], new: str, loose: bool, git_origin: GitOrigin, tmp_path: Path
) -> None:
    """However deep the new branch is, and wherever git keeps the clone's refs.

    In packed-refs, as a clone made by git has them, or in files of their
    own, where the folder of the old branch stays behind, empty.
    """
    for branch in old:
        git_origin.branch(branch)
    clone = await _clone(git_origin, tmp_path)
    if loose:
        unpack_refs(clone / ".git")
    _rename(git_origin, old, new)

    await _fetch(clone, git_origin.url, new)
    there = remote_refs(clone)
    _rename(git_origin, (new,), old[0])
    await _fetch(clone, git_origin.url, old[0])

    assert there[f"{_PREFIX}{new}"] != ""
    assert not {f"{_PREFIX}{branch}" for branch in old} & there.keys()
    assert remote_refs(clone) == _origin_refs(git_origin)


@pytest.mark.asyncio
async def test_both_fetches_are_one_op(git_origin: GitOrigin, tmp_path: Path, runs: _Runs) -> None:
    """The clone stays locked from one git to the next, and the caller hears of one op."""
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    heard: list[str] = []
    runs.before[0] = lambda: heard.append("first git")
    runs.after[0] = lambda: heard.append(f"locked: {git_cli.take_clone_lock(clone) is None}")
    runs.before[1] = lambda: heard.append("second git")

    await _fetch(
        clone,
        git_origin.url,
        "release/1.0",
        on_started=lambda: heard.append("started"),
        on_gone=lambda succeeded: heard.append(f"gone: {succeeded}"),
    )

    assert heard == ["first git", "started", "locked: True", "second git", "gone: True"]
    assert clone_lock_path(clone).read_bytes() == b""
    assert remote_refs(clone) == _origin_refs(git_origin)


@pytest.mark.asyncio
async def test_the_log_names_the_clone_s_remote_without_its_credentials(
    *,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    log: CapturedRecords,
) -> None:
    """The remote's URL is in the line, its password in none; at most ten branches are named."""
    origin = make_origin(git_http.root / "repo.git")
    old = tuple(f"hotfix/{n:02}" for n in range(12))
    for branch in old:
        origin.branch(branch)
    clone = await _clone(origin, tmp_path)
    _rename(origin, old, "hotfix")

    await _fetch(clone, git_http.url("repo.git", userinfo="user:hunter2"), "hotfix")

    ((_, line),) = _lines(log, _HEALED_LINE)
    assert "/repo.git" in line
    assert f": {', '.join(old[:10])} and 2 more. " in line
    assert not [r for r in log.emitted if "hunter2" in r["message"]]


@pytest.mark.asyncio
async def test_the_second_fetch_gets_what_the_first_left_of_the_timeout(
    git_origin: GitOrigin, tmp_path: Path, runs: _Runs
) -> None:
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    clock = LoopClock()
    runs.after[0] = lambda: clock.advance(_AN_HOUR)

    await _fetch(clone, git_origin.url, "release/1.0", op_timeout=3 * _AN_HOUR)

    first, second = runs.timeouts
    assert first == 3 * _AN_HOUR
    assert _AN_HOUR < second <= 2 * _AN_HOUR
    assert remote_refs(clone) == _origin_refs(git_origin)


@pytest.mark.asyncio
async def test_there_is_no_second_fetch_once_the_timeout_is_used_up(
    git_origin: GitOrigin, tmp_path: Path, runs: _Runs
) -> None:
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    before = remote_refs(clone)
    clock = LoopClock()
    runs.after[0] = lambda: clock.advance(_AN_HOUR)
    gone: list[bool | None] = []

    with pytest.raises(GitCliTimeoutError, match=r"exceeded 3600\.0s"):
        await _fetch(clone, git_origin.url, "release/1.0", op_timeout=_AN_HOUR, on_gone=gone.append)

    assert len(runs.args) == 1
    assert gone == [False]
    assert clone_lock_path(clone).read_bytes() == b""
    assert remote_refs(clone) == before


@pytest.mark.asyncio
async def test_a_second_fetch_stopped_at_the_timeout_leaves_every_ref(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git that hangs once it pruned is stopped, and what it pruned is put back.

    The stand-in runs as the pruning git: it removes ``release`` and takes
    the lock of that ref, as a git in the middle of its work holds it. That
    lock goes first, for the ref could not be written with it there.
    """
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    before = remote_refs(clone)
    git = on_path("git")
    hung = tmp_path / "hung"
    held = clone / ".git" / "refs" / "remotes" / "origin" / "release.lock"
    stand_in = tmp_path / "bin" / "git"
    stand_in.parent.mkdir()
    stand_in.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" --prune "*)\n'
        f"  '{git}' -C '{clone}' update-ref -d {_PREFIX}release\n"
        f"  : > '{held}'\n"
        f"  : > '{hung}'\n"
        "  exec sleep 3600;;\n"
        "esac\n"
        f"exec '{git}' \"$@\"\n"
    )
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")
    clock = LoopClock()
    gone: list[bool | None] = []

    fetching = asyncio.ensure_future(
        _fetch(clone, git_origin.url, "release/1.0", op_timeout=_AN_HOUR, on_gone=gone.append)
    )
    await _until(hung.exists)
    pruned = remote_refs(clone)
    clock.advance(_AN_HOUR)
    with pytest.raises(GitCliTimeoutError):
        async with asyncio.timeout(_WAIT):
            await fetching

    assert f"{_PREFIX}release" not in pruned
    assert remote_refs(clone) == before
    assert not held.exists()
    assert gone == [False]
    assert clone_lock_path(clone).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_second_fetch_that_fails_once_it_pruned_leaves_every_ref(
    git_origin: GitOrigin, tmp_path: Path, runs: _Runs, emitted: _Emitted
) -> None:
    """The remote goes away after git pruned and before it wrote the new branch."""
    git_origin.branch("release-2")
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    git_origin.delete("release-2")
    before = remote_refs(clone)
    away = git_origin.path.with_name("away.git")

    def _prune_and_lose_the_remote() -> None:
        _drop_refs(clone, "release", "release-2")
        git_origin.path.rename(away)

    runs.before[1] = _prune_and_lose_the_remote

    with pytest.raises(GitCliError) as info:
        await _fetch(clone, git_origin.url, "release/1.0")

    assert info.value.returncode == 128
    assert remote_refs(clone) == before
    assert [metric for metric, _ in emitted if metric == _HEALED] == []


@pytest.mark.asyncio
async def test_a_ref_that_cannot_be_put_back_is_named_and_the_op_still_ends(
    git_origin: GitOrigin, tmp_path: Path, runs: _Runs, log: CapturedRecords
) -> None:
    """Another process's lock on ``release-2`` keeps it from being put back."""
    git_origin.branch("release-2")
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    git_origin.delete("release-2")
    held = clone / ".git" / "refs" / "remotes" / "origin" / "release-2.lock"
    gone: list[bool | None] = []
    runs.after[1] = held.touch  # once the second git has pruned it

    await _fetch(clone, git_origin.url, "release/1.0", on_gone=gone.append)

    ((level, line),) = _lines(log, "Could not put back ")
    assert level == "WARNING"
    assert f"{_PREFIX}release-2 " in line
    assert gone == [True]
    assert clone_lock_path(clone).read_bytes() == b""
    assert remote_refs(clone) == _origin_refs(git_origin)


@pytest.mark.parametrize(
    ("branch", "gits"),
    [("dev", 2), ("feature/new", 1)],
    ids=["the-clone-has-the-branch", "no-ref-in-the-way"],
)
@pytest.mark.asyncio
async def test_a_ref_git_cannot_write_for_another_reason_fails_the_fetch(
    *,
    branch: str,
    gits: int,
    git_origin: GitOrigin,
    tmp_path: Path,
    runs: _Runs,
    emitted: _Emitted,
) -> None:
    """The ref's lock is held, which no second fetch helps: one more git at most, not a loop.

    None at all when the clone has no ref that could be in the way.
    """
    clone = await _clone(git_origin, tmp_path)
    before = remote_refs(clone)
    if branch != "dev":
        git_origin.branch(branch)
    git_origin.commit(branch)
    held = clone / ".git" / "refs" / "remotes" / "origin" / f"{branch}.lock"
    held.parent.mkdir(parents=True, exist_ok=True)
    held.touch()
    gone: list[bool | None] = []

    with pytest.raises(GitCliError, match="cannot lock ref") as info:
        await _fetch(clone, git_origin.url, branch, on_gone=gone.append)

    assert info.value.returncode == 1
    assert len(runs.args) == gits
    assert gone == [False]
    assert remote_refs(clone) == before
    assert held.exists()  # another process's, for all the server knows
    assert [metric for metric, _ in emitted if metric == _HEALED] == []


@pytest.mark.asyncio
async def test_a_fetch_the_remote_fails_is_not_made_again(
    git_origin: GitOrigin, tmp_path: Path, runs: _Runs
) -> None:
    """The origin is gone: git fails before it writes any ref, whatever the clone holds."""
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    git_origin.path.rename(tmp_path / "elsewhere.git")

    with pytest.raises(GitCliError) as info:
        await _fetch(clone, git_origin.url, "release/1.0")

    assert info.value.returncode == 128
    assert len(runs.args) == 1


@pytest.mark.asyncio
async def test_a_clone_whose_refs_cannot_be_read_fails_as_its_fetch_did(
    *,
    git_origin: GitOrigin,
    tmp_path: Path,
    runs: _Runs,
    log: CapturedRecords,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server is out of file descriptors, say: git's own error is raised, once."""
    clone = await _clone_before_a_rename(git_origin, tmp_path)
    gone: list[bool | None] = []

    def _unreadable(_path: Path) -> Never:
        msg = "Too many open files"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(git_cli, "_direct_refs", _unreadable)
        with pytest.raises(GitCliError) as info:
            await _fetch(clone, git_origin.url, "release/1.0", on_gone=gone.append)

    assert info.value.returncode == 1
    assert len(runs.args) == 1
    assert gone == [False]
    ((level, _),) = _lines(log, "Could not read the refs of ")
    assert level == "WARNING"
