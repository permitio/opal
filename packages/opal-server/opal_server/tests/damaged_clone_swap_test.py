"""A damaged clone stays until the new clone of its source is complete, which takes its place.

The scopes of a repository share a clone. Damage that one branch's sync finds need not reach the
others: they are served from the clone for as long as its host does not answer, and only then
swapped. It goes first only where the disk has no room for two.

Each test has a leader with a scope on ``master`` and one on ``dev``, whose clone lost the commit
at the head of ``dev``. The clones and the syncs are the real ones.
"""

import errno
import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pygit2
import pytest
from git import GitCommandError, GitCommandNotFound
from opal_common.git_utils.bundle_maker import PolicyFileNotUtf8Error
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_server import git_cli, git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliLocalError, cli_clone, take_clone_lock
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    BranchHeadObjectMissingError,
    CloneNotPopulatedError,
    GitPolicyFetcher,
)
from opal_server.scopes import api as scopes_api
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import git_source
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import Leader
from opal_server.tests.scope_policy_clone_wait_test import until

_MIB = 1024 * 1024
_FLOOR = 100_000
_DELETIONS = "opal_server.scopes.clone_deletions"
_FAILURES = "opal_server.scopes.git_op_failures"

type _Emitted = list[tuple[str, dict[str, str] | None]]


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(git_cli, "_clone_sizes", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


class _Server:
    """A leader with a scope named after each of two branches, and the clone they share."""

    def __init__(self, base_dir: Path, origin: GitOrigin, url: str | None = None) -> None:
        self.origin = origin
        self.url = url or origin.url
        self.leader = Leader(
            base_dir, [git_scope(branch, self.url, branch) for branch in ("master", "dev")]
        )
        self.clone = self.leader.clone_of("dev")

    async def starts(self) -> dict[str, str]:
        """The first pass; the commit each scope is served, whose clients were told of it."""
        await self.leader.runs_pass()
        self._mark.touch()
        del self.leader.clients.notices[:]
        return {branch: self.serves(branch) for branch in ("master", "dev")}

    def loses_the_head_of_dev(self) -> None:
        """The clone's ref of ``dev`` names a commit it does not have."""
        ref = self.clone / ".git" / "refs" / "remotes" / "origin" / "dev"
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(f"{'1' * 40}\n")

    def fetcher(self, branch: str) -> GitPolicyFetcher:
        scope = self.leader.store.scopes[branch]
        return GitPolicyFetcher(self.leader.base_dir, branch, scope.policy)

    def serves(self, branch: str) -> str:
        """The commit of the bundle that a client of the scope gets."""
        return self.fetcher(branch).make_bundle().hash

    @property
    def _mark(self) -> Path:
        return self.clone / ".git" / "first-clone"

    def has_its_first_clone(self) -> bool:
        """Whether no other one took its place; that one can have the same inode."""
        return self._mark.exists()

    def clones_beside(self) -> list[str]:
        """The directories left of clones that were made, or that made room."""
        return [
            path.name
            for path in self.clone.parent.iterdir()
            if path.name.startswith(f".{self.clone.name}{git_cli._CLONE_DIR_MARK}")
        ]


@pytest.fixture
def server(tmp_path: Path, git_origin: GitOrigin) -> _Server:
    return _Server(tmp_path / "base", git_origin)


@pytest.fixture
def http_server(
    tmp_path: Path, git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]
) -> _Server:
    """Its origin is behind ``git_http``, which can hold a download."""
    origin = make_origin(git_http.root / "repo.git")
    return _Server(tmp_path / "base", origin, git_http.url("repo.git"))


def _tags(emitted: _Emitted, counted: str) -> list[dict[str, str] | None]:
    return [tags for metric, tags in emitted if metric == counted]


def _warnings(logs: CapturedRecords) -> list[str]:
    """All but the one that says why the clone is damaged."""
    warnings = [r["message"] for r in logs.emitted if r["level"].name == "WARNING"]
    return [line for line in warnings if not line.endswith("treating as invalid")]


@pytest.mark.asyncio
async def test_its_other_branches_are_served_until_the_host_is_back(
    server: _Server, tmp_path: Path, emitted: _Emitted
) -> None:
    """Deleted first, the clone leaves no scope a policy until the host answers."""
    heads = await server.starts()
    server.loses_the_head_of_dev()
    host = server.origin.path
    away = host.rename(tmp_path / "away")

    await server.leader.refresh("dev")

    assert [tags and tags["op"] for tags in _tags(emitted, _FAILURES)] == ["clone"]
    assert server.serves("master") == heads["master"]
    with pytest.raises(BranchHeadObjectMissingError):
        server.serves("dev")
    assert server.has_its_first_clone()
    assert _tags(emitted, _DELETIONS) == []

    away.rename(host)
    pushed = server.origin.commit("master")
    with capture_records() as logs:
        await server.leader.refresh("dev")

    assert {b: server.serves(b) for b in heads} == {"master": pushed, "dev": heads["dev"]}
    assert not server.has_its_first_clone()
    assert server.clones_beside() == []
    assert _tags(emitted, _DELETIONS) == [{"reason": "missing_object"}]
    assert len(starting_with(logs.emitted, f"Replacing invalid repo: {server.clone} ")) == 1
    assert _warnings(logs) == []


@pytest.mark.parametrize("compared", [False, True], ids=["", "compared during the clone"])
@pytest.mark.asyncio
async def test_every_scope_is_told_again_once_the_new_clone_is_there(
    server: _Server, monkeypatch: pytest.MonkeyPatch, *, compared: bool
) -> None:
    """The clients that were refused meanwhile wait for a notice, though no head moved.

    A comparison that runs during the clone reads the clone that is on its way out. Mutation: what
    it noted is kept, and the scopes of a branch at the same head are not looked at again.
    """
    heads = await server.starts()
    server.loses_the_head_of_dev()
    clone = git_fetcher.cli_clone

    async def _compared_first(*args: Any, **kwargs: Any) -> None:
        if compared:
            await server.leader.service._owe_scopes_behind(
                server.clone.name, server.url, line="{count} {branches} {url}"
            )
        await clone(*args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_clone", _compared_first)

    async with server.leader.telling_owed_scopes():
        await server.leader.refresh("dev")
        await until(lambda: not server.leader.service.owed)

    assert set(server.leader.clients.notices) == set(heads.items())
    assert {scope: server.leader.told_ref(scope) for scope in heads} == heads


@pytest.mark.parametrize("complete", [False, True], ids=["stopped", "complete"])
@pytest.mark.asyncio
async def test_a_new_clone_past_the_limit_of_one_clone_leaves_the_damaged_one(
    http_server: _Server,
    git_http: GitHttpServer,
    monkeypatch: pytest.MonkeyPatch,
    emitted: _Emitted,
    *,
    complete: bool,
) -> None:
    """It is stopped half way, or read once complete: git was faster than the watch.

    Mutation: a complete clone that is measured only once in its place is removed from there, and
    nothing is left.
    """
    server = http_server
    heads = await server.starts()
    server.loses_the_head_of_dev()
    server.origin.commit("dev", {"big.bin": os.urandom(4 * _MIB)})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", _MIB)
    problem = git_cli._DiskWatch.problem
    if not complete:
        git_http.stall_after = 3 * _MIB
    monkeypatch.setattr(
        git_cli._DiskWatch,
        "problem",
        lambda watch: problem(watch) if git_http.stalled.is_set() else None,
    )

    await server.leader.refresh("dev")

    assert _tags(emitted, _FAILURES) == [{"op": "clone", "reason": "too_large"}]
    assert git_http.stalled.is_set() is not complete
    assert server.has_its_first_clone()
    assert server.serves("master") == heads["master"]
    assert server.clones_beside() == []
    assert _tags(emitted, _DELETIONS) == []


class _Disk:
    """The clones' filesystem: what they take of its ``size`` is not free."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clones: Path) -> None:
        self.clones = clones
        self.size = 0
        monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MIN_FREE_BYTES", _FLOOR)
        monkeypatch.setattr(git_cli, "free_bytes", lambda _path: self.size - self.taken())

    def taken(self) -> int:
        clones = [path for path in self.clones.iterdir() if path.is_dir()]
        return sum(git_cli.git_dir_bytes(clone / ".git") for clone in clones)


def _went_first(server: _Server, logs: CapturedRecords, limit: str) -> None:
    """The damaged clone made room for the new one, and one WARNING says why."""
    [warning] = _warnings(logs)
    assert warning.startswith(
        f"Deleting invalid repo: {server.clone}, as the disk has no room for a second clone "
        "beside it: "
    )
    assert limit in warning


@pytest.mark.parametrize("limit", ["SCOPES_GIT_MIN_FREE_BYTES", "SCOPES_GIT_MAX_TOTAL_CLONE_BYTES"])
@pytest.mark.asyncio
async def test_without_room_for_two_the_damaged_clone_goes_first(
    server: _Server, limit: str, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """There is room for one and a half of it. Mutation: it is asked as for any other op."""
    heads = await server.starts()
    server.loses_the_head_of_dev()
    size = git_cli.git_dir_bytes(server.clone / ".git")
    if limit == "SCOPES_GIT_MIN_FREE_BYTES":
        _Disk(monkeypatch, server.clone.parent).size = _FLOOR + size * 3 // 2
    else:
        monkeypatch.setattr(opal_server_config, limit, size * 3 // 2)

    with capture_records() as logs:
        await server.leader.refresh("dev")

    _went_first(server, logs, limit)
    assert starting_with(logs.deployed, "Replacing") == []
    assert {branch: server.serves(branch) for branch in heads} == heads
    assert not server.has_its_first_clone()
    assert _tags(emitted, _DELETIONS) == [{"reason": "missing_object"}]
    assert _tags(emitted, _FAILURES) == []


@pytest.mark.asyncio
async def test_a_clone_stopped_for_want_of_room_is_made_once_the_damaged_one_is_gone(
    http_server: _Server,
    git_http: GitHttpServer,
    monkeypatch: pytest.MonkeyPatch,
    emitted: _Emitted,
) -> None:
    """The repository grew: two clones of the damaged one's size had room."""
    server = http_server
    server.origin.commit("master", {"big.bin": os.urandom(2 * _MIB)})
    heads = await server.starts()
    server.loses_the_head_of_dev()
    heads["dev"] = server.origin.commit("dev", {"big.bin": os.urandom(3 * _MIB)})
    disk = _Disk(monkeypatch, server.clone.parent)
    disk.size = _FLOOR + 5 * _MIB + _MIB * 6 // 10
    git_http.stall_after = 4 * _MIB
    problem = git_cli._DiskWatch.problem

    def _once_stalled(watch: git_cli._DiskWatch) -> Exception | None:
        if not git_http.stalled.is_set():
            return None
        git_http.stall_after = None  # for the clone that follows
        return problem(watch)

    monkeypatch.setattr(git_cli._DiskWatch, "problem", _once_stalled)

    with capture_records() as logs:
        await server.leader.refresh("dev")

    assert git_http.stalled.is_set()
    _went_first(server, logs, "SCOPES_GIT_MIN_FREE_BYTES")
    assert {branch: server.serves(branch) for branch in heads} == heads
    assert not server.has_its_first_clone()
    assert server.clones_beside() == []
    assert _tags(emitted, _DELETIONS) == [{"reason": "missing_object"}]
    assert _tags(emitted, _FAILURES) == []


@pytest.mark.asyncio
async def test_on_a_disk_too_full_for_any_clone_the_damaged_one_stays(
    server: _Server, monkeypatch: pytest.MonkeyPatch, emitted: _Emitted
) -> None:
    """Its room is not enough for a new one: without it no scope has a policy, and none comes."""
    heads = await server.starts()
    server.loses_the_head_of_dev()
    _Disk(monkeypatch, server.clone.parent).size = _FLOOR - 1

    await server.leader.refresh("dev")

    assert server.has_its_first_clone()
    assert server.serves("master") == heads["master"]
    assert _tags(emitted, _DELETIONS) == []
    assert _tags(emitted, _FAILURES) == [{"op": "clone", "reason": "local"}]


@pytest.mark.parametrize("fails", [False, True], ids=["", "the second fails"])
@pytest.mark.asyncio
async def test_between_the_two_renames_a_request_is_held_and_a_failure_undoes_the_first(
    server: _Server, monkeypatch: pytest.MonkeyPatch, *, fails: bool
) -> None:
    """The path is empty for that moment. Mutation: without the undo no clone is left."""
    await server.starts()
    rename = Path.rename
    held: list[bool] = []

    def _rename(path: Path, target: Path) -> Path:
        if target == server.clone and not held:
            assert not server.clone.exists()
            with pytest.raises(CloneNotPopulatedError, match="under way"):
                scopes_api._make_bundle(server.fetcher("master"), None)
            held.append(True)
            if fails:
                raise OSError(errno.EIO, "Input/output error")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", _rename)
    cloned = cli_clone(
        server.url,
        server.clone,
        git_source(server.url),
        remote="origin",
        timeout=60,
        replace=True,
    )

    if fails:
        with pytest.raises(GitCliLocalError, match="could not put the clone in place"):
            await cloned
    else:
        await cloned

    assert held == [True]
    assert server.has_its_first_clone() is fails
    assert server.clones_beside() == []
    pygit2.Repository(str(server.clone)).free()


@pytest.mark.parametrize(
    "gone",
    [
        pygit2.GitError("object not found"),
        ValueError("SHA is empty, possible dubious ownership in the repository"),
        GitCommandError(["git", "diff-tree"], 128),
        GitCommandNotFound("git", FileNotFoundError(errno.ENOENT, "No such file or directory")),
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
    ],
    ids=["libgit2", "cat-file says nothing", "git fails", "no directory for git", "a read"],
)
@pytest.mark.asyncio
async def test_a_request_that_read_the_damaged_clone_reads_the_new_one_with_the_same_inode(
    server: _Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: Exception
) -> None:
    """A filesystem can give a clone the number of the one that was removed for it.

    ``gone`` is what a build gets whose clone is swapped under it, by what it was reading with.

    Mutations: told apart by the inode alone, the request fails on the clone that is gone; with
    GitPython's errors left out, it fails on three of them.
    """
    heads = await server.starts()
    git_dir = server.clone / ".git"
    shutil.copytree(git_dir, tmp_path / "new")
    make_bundle = GitPolicyFetcher.make_bundle
    reads: list[object] = []

    def _replaced_meanwhile(fetcher: GitPolicyFetcher, *args: Any, **kwargs: Any) -> PolicyBundle:
        reads.append(fetcher)
        if len(reads) == 1:
            git_dir.rename(tmp_path / "old")
            (tmp_path / "new").rename(git_dir)
            raise gone
        return make_bundle(fetcher, *args, **kwargs)

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", _replaced_meanwhile)
    inode = server.clone.stat().st_ino

    bundle = scopes_api._make_bundle(server.fetcher("master"), None)

    assert bundle.hash == heads["master"]
    assert server.clone.stat().st_ino == inode
    assert len(reads) == 2


@pytest.mark.parametrize(
    "error",
    [
        BranchHeadNotFoundError("master"),
        PolicyFileNotUtf8Error("0" * 40, "a.rego", "its contents are not UTF-8"),
        ValueError("not about the clone"),
        GitCommandError(["git", "diff-tree"], 128),
    ],
    ids=["no such branch", "not UTF-8", "a ValueError", "git fails"],
)
@pytest.mark.asyncio
async def test_an_error_on_a_clone_that_stayed_is_raised_and_builds_no_second_time(
    server: _Server, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Only a clone that was replaced is worth a second build."""
    await server.starts()
    builds: list[object] = []

    def _fails(fetcher: GitPolicyFetcher, *_args: Any, **_kwargs: Any) -> PolicyBundle:
        builds.append(fetcher)
        raise error

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", _fails)

    with pytest.raises(type(error)) as raised:
        scopes_api._make_bundle(server.fetcher("master"), None)

    assert raised.value is error
    assert len(builds) == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a directory it cannot read")
@pytest.mark.asyncio
async def test_a_damaged_clone_that_cannot_be_removed_does_not_keep_the_new_one_from_its_place(
    server: _Server, emitted: _Emitted
) -> None:
    """What is left of it is removed by the next op on the clone, as after a process that died."""
    heads = await server.starts()
    server.loses_the_head_of_dev()
    stuck = server.clone / ".git" / "not-git-s"
    stuck.mkdir()
    (stuck / "kept").write_text("")
    stuck.chmod(0)

    await server.leader.refresh("dev")

    assert {branch: server.serves(branch) for branch in heads} == heads
    assert not server.has_its_first_clone()
    assert _tags(emitted, _FAILURES) == []
    [left] = server.clones_beside()
    (server.clone.parent / left / ".git" / stuck.name).chmod(0o755)

    await server.leader.refresh("dev")

    assert server.clones_beside() == []


@pytest.mark.asyncio
async def test_a_damaged_clone_another_process_works_on_is_left_to_it(
    server: _Server, emitted: _Emitted
) -> None:
    await server.starts()
    server.loses_the_head_of_dev()
    held = take_clone_lock(server.clone)
    assert held is not None
    try:
        await server.leader.refresh("dev")
    finally:
        git_cli.drop_clone_lock(held)

    assert server.has_its_first_clone()
    assert server.clones_beside() == []
    assert _tags(emitted, _DELETIONS) == _tags(emitted, _FAILURES) == []
