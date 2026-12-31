from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any, Never, Self, cast

import pytest
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import cleared_fetcher_caches, land_git_op
from pygit2 import Repository


def _make_fetcher(base_dir: Path, scope_id: str, url: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    return GitPolicyFetcher(base_dir=base_dir, scope_id=scope_id, source=source)


def _made_here(fetcher: GitPolicyFetcher) -> None:
    """Give the fetcher's clone path the CLONE_ID_MARKER of a clone this release made.

    The tests stand in for its repository.
    """
    git_dir = fetcher._repo_path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    write_clone_id_marker(git_dir, fetcher._repo_path.name)


@pytest.fixture(autouse=True)
def _reset_class_state() -> Iterator[None]:
    yield from cleared_fetcher_caches()


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted_first", [True, False], ids=["deleted first", "replaced"])
async def test_an_invalid_clone_gone_before_its_delete_is_cloned_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git_origin: GitOrigin, *, deleted_first: bool
) -> None:
    """A clone gone before it is deleted, or before the new one takes its place, is cloned again.

    The sync found the clone, which is gone by the time its delete runs
    (deleted meanwhile): the FileNotFoundError is the end it was after, not
    a failed delete, and the sync clones the source again. Without
    SCOPES_GIT_CLONE_PER_CREDENTIALS a clone that is not there says nothing
    about whose it was, and is one to replace.
    """
    git_origin.branch("main")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", deleted_first)
    fetcher = _make_fetcher(tmp_path, "s", git_origin.url)
    monkeypatch.setattr(fetcher, "_discover_repository", lambda _p: True)
    assert not fetcher._repo_path.exists()
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
    try:
        await fetcher.fetch_and_notify_on_changes()
    finally:
        logger.remove(sink)

    failed = [w for w in warnings if w.startswith("Failed to remove clone dir")]
    assert failed == [], "a clone dir already gone was reported as a failed delete"
    assert fetcher.has_branch_ref(), "the sync made no clone after the delete"
    head = git_origin.repo.references["refs/heads/main"].target
    assert fetcher._get_current_branch_head() == str(head)


@pytest.mark.asyncio
async def test_clone_caches_the_fresh_handle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fetcher = _make_fetcher(tmp_path, "s", "https://example.com/r.git")

    async def _clone(op: partial[object], **_kwargs: Any) -> None:
        land_git_op(op)

    monkeypatch.setattr("opal_server.git_fetcher.run_git_cli_op", _clone)
    checked: list[Repository] = []

    async def _no_notify(repo: Repository) -> None:
        checked.append(repo)

    monkeypatch.setattr(fetcher, "_notify_on_changes", _no_notify)

    await fetcher._clone()

    [fresh] = checked
    assert GitPolicyFetcher.repos.get(str(fetcher._repo_path)) is fresh, (
        "fresh clone's handle not cached — _get_repo would reopen (or worse, "
        "return a stale entry) on the next sync"
    )


class _RemoteStub:
    def __init__(self, url: str) -> None:
        self.url = url
        self.name = "origin"


class _Ref:
    target = "deadbeef" * 5

    def resolve(self) -> Self:
        return self


class _WarmHandle:
    """Cached handle over a gutted clone, through which the repo looks perfectly healthy.

    Its open mmaps keep the deleted pack files readable (unlink does not
    invalidate them), so through THIS handle the repo looks perfectly healthy.
    """

    def __init__(self, url: str) -> None:
        self.remotes = [_RemoteStub(url)]
        self.freed = False

    def lookup_reference(self, _name: str) -> _Ref:
        return _Ref()

    def get(self, _oid: str) -> object:
        return object()  # mmap still serves the object

    def free(self) -> None:
        self.freed = True


class _GuttedProbe:
    """What a fresh on-disk handle sees: refs intact, head object missing."""

    def __init__(self, _path: str) -> None:
        self.freed = False

    def lookup_reference(self, _name: str) -> _Ref:
        return _Ref()

    def get(self, _oid: str) -> None:
        return None  # object store gutted on disk

    def free(self) -> None:
        self.freed = True


@pytest.mark.asyncio
async def test_gutted_object_store_triggers_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Refs intact + objects missing on disk are treated as invalid.

    They must be, even though the warm cached handle still reads everything
    via its mmaps: fetch would negotiate "up to date" and the scope would
    serve 500s forever otherwise.
    """
    url = "https://example.com/r.git"
    fetcher = _make_fetcher(tmp_path, "s", url)
    _made_here(fetcher)
    path = str(fetcher._repo_path)
    warm = _WarmHandle(url)
    GitPolicyFetcher.repos[path] = cast(Repository, warm)
    probes: list[_GuttedProbe] = []

    def fake_repository(p: str) -> _GuttedProbe:
        probe = _GuttedProbe(p)
        probes.append(probe)
        return probe

    monkeypatch.setattr("opal_server.git_fetcher.Repository", fake_repository)
    monkeypatch.setattr(fetcher, "_discover_repository", lambda _p: True)
    clone_calls: list[bool] = []

    async def fake_clone(*, replace: bool = False) -> Never:
        clone_calls.append(replace)
        raise GitCliError(128, "fatal: unable to access the remote")

    monkeypatch.setattr(fetcher, "_clone_measured", fake_clone)

    await fetcher.fetch_and_notify_on_changes()

    assert clone_calls == [True], "gutted clone was not routed to recovery"
    assert path not in GitPolicyFetcher.repos
    assert warm.freed is True, "recovery evicted the warm handle without free()"
    assert probes, "disk probe handle leaked"
    assert all(p.freed for p in probes), "disk probe handle leaked"


class _PoisonRepo:
    """Any attribute access means the shared cached handle was touched."""

    def __getattr__(self, name: str) -> Never:
        msg = "shared cached handle was read outside lock_source (UAF hazard)"
        raise AssertionError(msg)


def test_branch_head_does_not_touch_shared_handle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fetcher = _make_fetcher(tmp_path, "s", "https://example.com/r.git")
    _made_here(fetcher)
    path = str(fetcher._repo_path)
    GitPolicyFetcher.repos[path] = cast(Repository, _PoisonRepo())

    # _get_current_branch_head must open a FRESH handle (Repository(self._repo_path))
    # and resolve off it — never the poisoned shared cache handle above.
    class _FreshCommit:
        id = "abc123"

    class _FreshRef:
        def peel(self, _kind: type) -> _FreshCommit:
            return _FreshCommit()

    class _FreshRepo:
        def lookup_reference(self, _name: str) -> _FreshRef:
            return _FreshRef()

        def free(self) -> None:
            pass

    monkeypatch.setattr("opal_server.git_fetcher.Repository", lambda _p: _FreshRepo())

    assert fetcher._get_current_branch_head() == "abc123"


class _HealthyCachedRepo:
    """The warm cached handle _get_valid_repo returns when the disk probe finds nothing wrong."""

    def __init__(self, url: str) -> None:
        self.remotes = [_RemoteStub(url)]
        self.freed = False

    def free(self) -> None:
        self.freed = True


class _BranchNotFetchedProbe:
    """Fresh on-disk probe when the tracked branch has never been fetched.

    For example, right after a scope's remote branch config changed.
    """

    def __init__(self, _path: str) -> None:
        self.freed = False

    def lookup_reference(self, name: str) -> Never:
        raise KeyError(name)

    def free(self) -> None:
        self.freed = True


def test_get_valid_repo_tolerates_branch_not_yet_fetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The probe does not treat a branch not yet fetched as corruption.

    The fetch path is responsible for missing branches -- the probe must not
    treat that as corruption and must still return the cached repo.
    """
    url = "https://example.com/r.git"
    fetcher = _make_fetcher(tmp_path, "s", url)
    _made_here(fetcher)
    path = str(fetcher._repo_path)
    cached = _HealthyCachedRepo(url)
    GitPolicyFetcher.repos[path] = cast(Repository, cached)
    probes: list[_BranchNotFetchedProbe] = []

    def fake_repository(p: str) -> _BranchNotFetchedProbe:
        probe = _BranchNotFetchedProbe(p)
        probes.append(probe)
        return probe

    monkeypatch.setattr("opal_server.git_fetcher.Repository", fake_repository)

    result = fetcher._get_valid_repo()

    assert result is cached
    assert probes, "disk probe handle leaked"
    assert all(p.freed for p in probes), "disk probe handle leaked"
