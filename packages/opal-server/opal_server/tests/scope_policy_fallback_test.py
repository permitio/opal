"""GET /scopes/{scope_id}/policy when the clone dir vanishes.

Record missing -> default scope bundle (unchanged contract). Record
PRESENT but the clone is transiently broken -> 503 + Retry-After: a live
tenant must never be served another tenant's policy (PR3 flip of the
PR2-era regression lock).
"""

import asyncio
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Never, cast, override

import httpx
import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from git import GitCommandError, NoSuchPathError
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import write_clone_id_marker
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    CloneNotPopulatedError,
    GitPolicyFetcher,
    clone_landed,
)
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import git_clone, unpack_refs
from opal_server.tests.scope_fakes import NO_PUBSUB_ENDPOINT
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import ReadOnlyScopeStore as FakeScopeRepository
from opal_server.tests.scope_policy_clone_wait_test import until
from redis.exceptions import ConnectionError as RedisConnectionError

type _Auth = NoAuthData | GitHubTokenAuthData | UserPassAuthData | SSHAuthData


def _scope(scope_id: str, url: str, branch: str = "main", auth: _Auth | None = None) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch=branch,
            auth=auth or NoAuthData(auth_type="none"),
        ),
        data={"entries": []},
    )


def _app(repo: FakeScopeRepository, base_dir: Path) -> tuple[FastAPI, ScopesService]:
    """The scopes routes on ``repo``, with authentication off and no pub/sub."""
    scopes = cast(ScopeRepository, repo)
    service = ScopesService(base_dir=base_dir, scopes=scopes, pubsub_endpoint=None)
    app = FastAPI()
    app.include_router(
        init_scope_router(
            scopes, cast(JWTAuthenticator, FakeAuthenticator()), NO_PUBSUB_ENDPOINT, service
        ),
        prefix="/scopes",
    )
    return app, service


def _client(repo: FakeScopeRepository, base_dir: Path) -> TestClient:
    app, _ = _app(repo, base_dir)
    return TestClient(app)


def _default_bundle() -> PolicyBundle:
    return PolicyBundle(manifest=[], hash="default-head", data_modules=[], policy_modules=[])


@pytest.mark.parametrize(
    "fault",
    [
        NoSuchPathError("/base/clone-gone"),
        OSError(2, "No such file or directory"),
        pygit2.GitError("odb: object not found"),
        GitCommandError(["git", "diff-tree"], 128),
    ],
    ids=["clone-dir-gone", "oserror-mid-tree-walk", "object-store-giterror", "git-command-fails"],
)
def test_a_live_scope_whose_clone_fails_returns_retryable_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    """A stored scope whose clone fails answers 503 Retry-After 5, never the default bundle.

    A stored scope whose clone dir is gone before the repository opens or
    during the tree walk, or whose object store fails, answers 503
    Retry-After 5: never the default scope's bundle, which is stored and
    builds.
    """
    live = _scope("live", "https://git/live.git")
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([live, default])

    def fake_make_bundle(
        self: GitPolicyFetcher, _base_hash: str | None, *, head: str | None = None
    ) -> PolicyBundle:
        del head  # the route passes it by keyword; the scope decides
        if self._scope_id == "live":
            raise fault
        return _default_bundle()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))

    resp = _client(repo, tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


@pytest.mark.parametrize("fault", [RedisConnectionError("gone"), TimeoutError("slow")])
def test_a_record_that_cannot_be_read_is_a_retryable_503(tmp_path: Path, fault: Exception) -> None:
    """The client keeps what it has and asks again: no 500, and not the default bundle."""

    class _Unreadable(FakeScopeRepository):
        @override
        async def get(self, scope_id: str) -> Scope:
            raise fault

    repo = _Unreadable([_scope("live", "https://git/live.git")])

    resp = _client(repo, tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert "live" in resp.json()["detail"]


def test_a_default_scope_whose_record_cannot_be_read_is_a_retryable_503(tmp_path: Path) -> None:
    """Redis fails after it said that the scope asked for is not stored.

    Mutation: without RedisError among the faults that pass, a 500 without Retry-After.
    """

    class _FailsNext(FakeScopeRepository):
        @override
        async def get(self, scope_id: str) -> Scope:
            if scope_id == "default":
                msg = "gone"
                raise RedisConnectionError(msg)
            return await super().get(scope_id)

    repo = _FailsNext([_scope("default", "https://git/default.git")])
    app, _ = _app(repo, tmp_path)

    resp = TestClient(app, raise_server_exceptions=False).get("/scopes/ghost/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert "ghost" in resp.json()["detail"]


# --- F17/F7: _get_current_branch_head must distinguish a PERMANENT missing
# branch (KeyError -> BranchHeadNotFoundError -> 409) from a TRANSIENT object-
# store failure (pygit2.GitError -> propagates -> retryable 503). Previously
# RepoInterface.get_commit_hash collapsed both to None, so a self-healing scope
# got a non-retryable 409. These exercise the REAL method (not a mock of
# make_bundle) so the raise path is actually covered. ---


class _FakeRepo:
    """Stand-in for pygit2.Repository whose branch lookup outcome we control.

    ``refs`` are written as loose ref files under ``path``, the git dir the
    KeyError split reads: an empty remote-tracking namespace means the clone
    is still being populated (transient), refs present but not ours means the
    branch is misconfigured (permanent). Defaults to a populated namespace so
    existing callers keep exercising the permanent case. A ref looked up
    that has no file is a KeyError, as pygit2's NotFoundError is; peeling
    one that has is ``resolve``'s outcome.
    """

    def __init__(
        self,
        resolve: Callable[[], object],
        *,
        refs: Iterable[str] = ("refs/remotes/origin/some-other-branch",),
        path: Path,
        landed: bool = True,
    ) -> None:
        self._resolve = resolve
        self.path = path
        for ref in refs:
            loose = Path(path) / ref
            loose.parent.mkdir(parents=True, exist_ok=True)
            loose.write_text("0" * 40 + "\n")
        if landed:
            # What a fetch that succeeded leaves: a FETCH_HEAD naming what it
            # fetched.
            Path(path).mkdir(parents=True, exist_ok=True)
            (Path(path) / "FETCH_HEAD").write_text(_FETCHED)

    def lookup_reference(self, name: str) -> _FakeRef:
        # A lookup outcome of KeyError is a branch ref that is not there, as
        # RepoInterface.has_remote_branch reads it too; any other outcome is
        # a ref whose peel to a commit gives it.
        try:
            self._resolve()
        except KeyError:
            raise KeyError(name) from None
        except pygit2.GitError:
            pass
        return _FakeRef(self._resolve)

    def free(self) -> None:  # _get_current_branch_head free()s the handle in finally
        pass


_FETCHED = "0" * 40 + "\tnot-for-merge\tbranch 'some-other-branch' of origin\n"


class _FakeRef:
    """A remote-tracking ref whose peel to a commit gives _FakeRepo's outcome."""

    def __init__(self, resolve: Callable[[], object]) -> None:
        self._resolve = resolve

    def peel(self, _kind: type) -> object:
        return self._resolve()


def _raise(exc: BaseException) -> Callable[[], Never]:
    def _f() -> Never:
        raise exc

    return _f


def _branch_head_fetcher(tmp_path: Path, branch: str = "main") -> GitPolicyFetcher:
    """A fetcher whose clone this release made; the tests stand in for its repository.

    A fetcher whose clone this release made (its CLONE_ID_MARKER is there);
    the tests stand in for its repository.
    """
    src = GitPolicyScopeSource(
        source_type="git",
        url="https://git/live.git",
        branch=branch,
        auth=NoAuthData(auth_type="none"),
    )
    fetcher = GitPolicyFetcher(tmp_path, "s1", src)
    git_dir = fetcher._repo_path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    write_clone_id_marker(git_dir, fetcher._repo_path.name)
    return fetcher


def test_branch_head_transient_giterror_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The branch lookup raises pygit2.GitError: ref present, object store gutted.
    # Must propagate (route -> 503), NOT become BranchHeadNotFoundError (409).
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda _path: _FakeRepo(
            _raise(pygit2.GitError("odb: object not found")), path=tmp_path / "g"
        ),
    )
    with pytest.raises(pygit2.GitError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def _clone_as_the_server_does(url: str, path: Path) -> None:
    """A git clone with the CLONE_ID_MARKER the server writes in its clones.

    A git clone with the CLONE_ID_MARKER the server writes in its clones,
    so the bundle route serves it.
    """
    git_clone(url, path)
    write_clone_id_marker(path / ".git", path.name)


def _as_an_earlier_release_left_it_mid_clone(git_dir: Path) -> None:
    """What an earlier release, which cloned in place, left before its clone finished.

    What an earlier release, which cloned in place, left before its clone
    finished: loose remote-tracking refs, an empty FETCH_HEAD, and neither
    packed-refs nor an index.
    """
    unpack_refs(git_dir)
    (git_dir / "FETCH_HEAD").write_text("")


def _gut_object_store(git_dir: Path) -> None:
    """What a crash mid-gc or a corrupt disk leaves: refs intact, objects gone."""
    (git_dir / "objects").rename(git_dir.parent.parent / "objects-moved-away")
    (git_dir / "objects" / "pack").mkdir(parents=True)


def test_route_answers_503_for_a_branch_whose_commit_object_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    _local_origin(tmp_path / "origin", ["main"])
    live = _scope("live", str(tmp_path / "origin"), branch="main")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, live.policy)
    _clone_as_the_server_does(live.policy.url, clone)
    _gut_object_store(clone / ".git")

    resp = _client(FakeScopeRepository([live]), tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503, resp.text
    assert resp.headers["retry-after"] == "5"


def test_branch_head_with_no_remote_refs_is_transient_not_permanent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone with no remote-tracking refs at all is a clone in progress, not a wrong branch.

    _clone() rmtree's the destination and clones INTO the final path, so for
    the whole duration of a recovery re-clone the dir exists with NO
    refs/remotes/<remote>/* at all. That is indistinguishable from a wrong
    branch by the branch lookup alone, and it is the opposite verdict.

    Mutation: dropping the remote-tracking refs check raises
    BranchHeadNotFoundError (the 409 path) and fails here.
    """
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda _path: _FakeRepo(_raise(KeyError("no such ref")), refs=[], path=tmp_path / "g"),
    )
    with pytest.raises(CloneNotPopulatedError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_packed_remote_refs_count_as_a_populated_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone whose refs were packed is populated, so its missing branch is the 409.

    The split reads the loose ref directory first and falls back to
    packed-refs: a clone whose refs were packed is populated, so its missing
    branch is the 409, not a clone in progress.
    """
    git_dir = tmp_path / "g"
    git_dir.mkdir()
    (git_dir / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted \n"
        + "0" * 40
        + " refs/heads/scopes/s1\n"
        + "0" * 40
        + " refs/remotes/origin/some-other-branch\n"
    )
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda _path: _FakeRepo(_raise(KeyError("no such ref")), refs=[], path=git_dir),
    )
    with pytest.raises(BranchHeadNotFoundError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_missing_branch_before_the_first_fetch_lands_is_a_clone_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remote-tracking refs on disk do not make a clone populated.

    Remote-tracking refs on disk do not make a clone populated: an earlier
    release cloned in place and wrote them one at a time, so until its first
    clone or fetch had finished a missing branch is a clone in progress
    (503), not a misconfiguration (409).

    It created FETCH_HEAD, empty, before it wrote the first ref, so an
    empty FETCH_HEAD with no checkout yet is still a clone in progress.

    Mutation: dropping the clone_landed check from the split raises
    BranchHeadNotFoundError on the first two and fails here.
    """
    git_dir = tmp_path / "g"
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda _path: _FakeRepo(_raise(KeyError("no such ref")), path=git_dir, landed=False),
    )
    with pytest.raises(CloneNotPopulatedError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()

    (git_dir / "FETCH_HEAD").touch()
    with pytest.raises(CloneNotPopulatedError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()

    (git_dir / "FETCH_HEAD").write_text(_FETCHED)
    with pytest.raises(BranchHeadNotFoundError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


@pytest.mark.parametrize("fetch_head", [None, ""], ids=["no-fetch-head", "empty"])
@pytest.mark.parametrize(
    "landed_by",
    ["index", "packed-refs"],
    ids=["earlier-release-clone-checked-out", "git-clone"],
)
def test_a_landed_clone_with_an_empty_fetch_head_is_populated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, landed_by: str, fetch_head: str | None
) -> None:
    """How an earlier release's clone and a git clone differ on disk.

    An earlier release's clone left FETCH_HEAD empty and checked out its
    branch last; a git clone has its refs packed, and an empty FETCH_HEAD when
    the server made it (none when made by hand).

    Either is populated: its
    missing branch is the 409.
    """
    git_dir = tmp_path / "g"
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda _path: _FakeRepo(_raise(KeyError("no such ref")), path=git_dir, landed=False),
    )
    git_dir.mkdir()
    if fetch_head is not None:
        (git_dir / "FETCH_HEAD").write_text(fetch_head)
    (git_dir / landed_by).write_text("")
    with pytest.raises(BranchHeadNotFoundError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_clone_landed_reads_what_it_cannot_read_as_not_landed(tmp_path: Path) -> None:
    assert clone_landed(tmp_path / "missing") is False
    # Directories where the files belong: nothing says the clone finished.
    for name in ("FETCH_HEAD", "index", "packed-refs"):
        (tmp_path / name).mkdir()
    assert clone_landed(tmp_path) is False


def _local_origin(
    path: Path, branches: list[str], rego: bytes = b"package p\n"
) -> pygit2.Repository:
    origin = pygit2.init_repository(str(path), bare=True)
    sig = pygit2.Signature("opal-test", "opal-test@example.com")
    builder = origin.TreeBuilder()
    builder.insert("policy.rego", origin.create_blob(rego), pygit2.GIT_FILEMODE_BLOB)
    tree = builder.write()
    for branch in branches:
        origin.create_commit(f"refs/heads/{branch}", sig, sig, branch, tree, [])
    origin.set_head(f"refs/heads/{branches[-1]}")
    return origin


def _origin_whose_head_names_no_branch(path: Path) -> pygit2.Repository:
    """A bare remote whose HEAD names a branch it does not have.

    A bare remote whose HEAD names master while only main and dev were
    pushed: a clone of it checks nothing out.
    """
    origin = _local_origin(path, ["dev", "main"])
    (path / "HEAD").write_text("ref: refs/heads/master\n")
    return origin


@pytest.mark.parametrize("remote", ["head-names-no-branch", "empty"])
@pytest.mark.asyncio
async def test_a_finished_clone_lacking_the_branch_is_the_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    """A clone this server made says so in its config once the clone call returned.

    A clone this server made says so in its config once the clone call
    returned, whatever it holds: no checkout and an empty FETCH_HEAD (a remote
    whose HEAD names a branch it does not have), or no refs at all (an empty
    remote). Its missing branch is the 409, not a clone in progress.

    Mutation: not recording the clone, or not reading the record, gives
    CloneNotPopulatedError for the empty remote, whose clone packs no refs.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    if remote == "empty":
        pygit2.init_repository(str(tmp_path / "origin"), bare=True)
    else:
        _origin_whose_head_names_no_branch(tmp_path / "origin")
    src = GitPolicyScopeSource(
        source_type="git",
        url=str(tmp_path / "origin"),
        branch="nope",
        auth=NoAuthData(auth_type="none"),
    )
    fetcher = GitPolicyFetcher(tmp_path / "base", "s1", src)

    await fetcher.fetch_and_notify_on_changes()

    assert (fetcher._repo_path / ".git").is_dir(), "the clone failed"
    with pytest.raises(BranchHeadNotFoundError):
        fetcher._get_current_branch_head()


def test_route_answers_503_for_a_missing_branch_before_the_first_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a real clone, mid-clone is 503 Retry-After 30, and the 409 comes after a fetch.

    End to end on a real clone whose origin lacks the scope's branch: as
    an earlier release left it mid-clone, the route answers 503 Retry-After
    30; once it finished (its checkout written), 503 Retry-After 5, for the
    branch may have been pushed since; and once a fetch from after that
    request did not bring it, the 409.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0)
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    _local_origin(tmp_path / "origin", ["aaa"])
    live = _scope("live", str(tmp_path / "origin"), branch="main")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, live.policy)
    _clone_as_the_server_does(live.policy.url, clone)
    git_dir = clone / ".git"
    _as_an_earlier_release_left_it_mid_clone(git_dir)
    client = _client(FakeScopeRepository([live]), tmp_path)

    mid_clone = client.get("/scopes/live/policy")
    (git_dir / "index").write_bytes(b"")
    landed = client.get("/scopes/live/policy")
    git_fetcher._write_fetch_marks(
        git_dir / git_fetcher._FETCH_MARKS_DIR, [git_fetcher._FETCH_MARK_ALL], time.time()
    )
    fetched = client.get("/scopes/live/policy")

    assert mid_clone.status_code == 503, mid_clone.text
    assert mid_clone.headers["retry-after"] == "30"
    assert landed.status_code == 503, landed.text
    assert landed.headers["retry-after"] == "5"
    assert fetched.status_code == 409, fetched.text


@pytest.mark.asyncio
async def test_a_cli_clone_in_progress_never_answers_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
) -> None:
    """With the git command line the route answers only 503 (in progress) or 200 (landed).

    With the git command line the clone is made beside its path and renamed
    into place complete, so the route polled through a real clone answers only
    503 (in progress) or 200 (landed).
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": b"x" * (512 * 1024)})
    live = _scope("live", git_http.url("repo.git"), branch="master")
    app, service = _app(FakeScopeRepository([live]), tmp_path)
    git_http.stall_after = 1024
    statuses: list[int] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        sync = asyncio.create_task(service.sync_scope(scope_id="live"))
        await until(git_http.stalled.is_set)
        statuses.extend([(await client.get("/scopes/live/policy")).status_code for _ in range(3)])
        # The stalled answer is cut short, which fails that clone; the next
        # sync clones in full.
        git_http.stall_after = None
        git_http.release.set()
        await asyncio.wait_for(sync, 30)
        statuses.append((await client.get("/scopes/live/policy")).status_code)
        await asyncio.wait_for(service.sync_scope(scope_id="live"), 30)
        statuses.append((await client.get("/scopes/live/policy")).status_code)

    assert 409 not in statuses, statuses
    assert set(statuses[:4]) == {503}, statuses
    assert statuses[-1] == 200, statuses


def test_unknown_scope_without_a_default_is_404_not_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment with no "default" scope is ordinary — the git-leak bed is one.

    Asking for an unknown scope there re-raised ScopeNotFoundError out of the route, and nothing
    registers a handler for it, so it surfaced as an unhandled 500. get_scope and refresh_scope
    already answer 404.

    Mutation: restoring `raise ScopeNotFoundError(scope_id)` fails here.
    """
    repo = FakeScopeRepository([])  # no scopes at all, "default" included
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 404, "unknown scope surfaced as a server error"
    assert "ghost" in resp.json()["detail"]


def test_default_bundle_build_does_not_block_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_generate_default_scope_bundle builds a full bundle off the event loop.

    _generate_default_scope_bundle builds a full bundle: open the repo, walk
    the tree, read and encode every file. On the loop that stalls every other
    request this worker is serving.

    Asserts it is dispatched off-loop by checking make_bundle does not run on
    the loop's thread. Mutation: dropping run_sync fails here.
    """
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([default])
    seen: dict[str, bool] = {}

    def fake_make_bundle(
        _self: GitPolicyFetcher, _base_hash: str | None, *, head: str | None = None
    ) -> PolicyBundle:
        del head  # the route passes it by keyword; only the thread is checked
        # asyncio.get_running_loop() succeeds ONLY on the thread running the
        # loop. In an executor thread it raises RuntimeError. That is the exact
        # discriminator; comparing thread NAMES is not — TestClient runs the
        # loop in a worker thread of its own, so "not MainThread" is true either
        # way and an earlier version of this test passed with run_sync removed.
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return _default_bundle()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 200
    assert seen["on_loop"] is False, (
        "the default bundle was built ON the event loop — every other request "
        "this worker is serving stalls for the whole build"
    )


def test_transient_fault_building_the_default_bundle_is_503_not_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A "default" scope whose clone is momentarily unavailable is a transient fault.

    A "default" scope that EXISTS but whose clone is momentarily unavailable
    is a transient fault, not "no such scope".

    These are the same exceptions the primary path answers with 503 forty lines
    up. Folding them into the 404 told a client to stop asking about a condition
    that self-heals in seconds, and §6 tells third-party consumers to act on
    these codes.

    Mutation: restoring the single wide `except (ScopeNotFoundError, ...)` tuple
    that maps everything to 404 fails here.
    """
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([default])  # "default" EXISTS

    def fake_make_bundle(
        _self: GitPolicyFetcher, _base_hash: str | None, *, head: str | None = None
    ) -> Never:
        del head  # the route passes it by keyword; it fails whatever it is given
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 503, "a transient fault was reported as permanent"
    assert resp.headers["retry-after"] == "5"


# --- The fallback with a default scope whose source has credentials. Such a
# source's clone is where its URL and a hash of its credentials name it, not
# where the URL alone does (GitPolicyFetcher.source_id,
# SCOPES_GIT_CLONE_PER_CREDENTIALS); another scope on the same URL with other
# credentials, or none, has a clone of its own that may hold what only those
# can read. ---

_DEFAULT_SOURCES = {
    "ssh-key": (
        "git@git.example.test:org/policies.git",
        SSHAuthData(username="git", private_key="the default scope's key"),
    ),
    "token": (
        "https://git.example.test/org/policies.git",
        GitHubTokenAuthData(token="the default scope's token"),
    ),
}
_OTHER_CREDENTIALS = {
    "ssh-key": SSHAuthData(username="git", private_key="another scope's key"),
    "token": GitHubTokenAuthData(token="another scope's token"),
}


def _clone_where_a_sync_puts_it(
    base_dir: Path, scope: Scope, origin_path: Path, rego: bytes
) -> str:
    """A clone of a local repository holding ``rego``, where a sync of ``scope`` keeps it.

    A clone of a local repository holding ``rego``, made as the server makes
    it where a sync of ``scope`` keeps it; the head commit's hash.
    """
    origin = _local_origin(origin_path, ["main"], rego=rego)
    clone = GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)
    _clone_as_the_server_does(str(origin_path), clone)
    return str(origin.references["refs/heads/main"].target)


def _serve_clones_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    # What these pin is which clone answers, not how long a missing one is
    # waited for.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)


@pytest.mark.parametrize("credentials", ["ssh-key", "token"])
def test_an_unknown_scope_is_served_the_default_scope_s_clone_of_its_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credentials: str
) -> None:
    """The fallback's fetcher is built from the default scope's source with its credentials.

    Mutation: building the fallback's fetcher from the default scope's
    source without its credentials looks where the URL alone names a clone,
    finds none, and answers 503.
    """
    _serve_clones_from(tmp_path, monkeypatch)
    url, auth = _DEFAULT_SOURCES[credentials]
    default = _scope("default", url, auth=auth)
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, default.policy)
    assert clone.name not in GitPolicyFetcher.repo_source_ids(url), (
        "the default scope's clone is not at a location of its credentials"
    )
    head = _clone_where_a_sync_puts_it(
        tmp_path, default, tmp_path / "origin", b"package default_scope\n"
    )

    resp = _client(FakeScopeRepository([default]), tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 200, resp.text
    assert resp.json()["hash"] == head
    assert [m["package_name"] for m in resp.json()["policy_modules"]] == ["default_scope"]


@pytest.mark.parametrize("neighbour", ["other-credentials", "no-credentials"])
@pytest.mark.parametrize("credentials", ["ssh-key", "token"])
def test_the_fallback_reads_the_default_scope_s_clone_not_a_neighbour_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credentials: str, neighbour: str
) -> None:
    """Another scope has the default scope's URL and other credentials, or none.

    Two local repositories stand in for what each scope's credentials fetched from that URL: the
    fallback answers with the default scope's.

    Mutation: building the fallback's fetcher from the default scope's source
    without its credentials answers 503 beside a neighbour with other
    credentials, and with the neighbour's policy beside one with none.
    """
    _serve_clones_from(tmp_path, monkeypatch)
    url, auth = _DEFAULT_SOURCES[credentials]
    default = _scope("default", url, auth=auth)
    neighbour_auth = _OTHER_CREDENTIALS[credentials] if neighbour == "other-credentials" else None
    other = _scope("tenant", url, auth=neighbour_auth)
    default_head = _clone_where_a_sync_puts_it(
        tmp_path, default, tmp_path / "default-origin", b"package default_scope\n"
    )
    other_head = _clone_where_a_sync_puts_it(
        tmp_path, other, tmp_path / "tenant-origin", b"package tenant_only\n"
    )
    assert default_head != other_head

    resp = _client(FakeScopeRepository([default, other]), tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 200, resp.text
    assert resp.json()["hash"] == default_head
    assert [m["package_name"] for m in resp.json()["policy_modules"]] == ["default_scope"]
