"""GET /scopes/{scope_id}/policy when the clone dir vanishes.

Record missing -> default scope bundle (unchanged contract). Record
PRESENT but the clone is transiently broken -> 503 + Retry-After: a live
tenant must never be served another tenant's policy (PR3 flip of the
PR2-era regression lock).
"""

import asyncio
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from git import NoSuchPathError
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_cli import write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService


class FakeScopeRepository:
    def __init__(self, scopes):
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self):
        return list(self._scopes.values())

    async def delete(self, scope_id):
        self._scopes.pop(scope_id, None)


class FakeAuthenticator:
    """Mimics a JWTAuthenticator whose verifier is disabled (no public key)."""

    enabled = False

    def __call__(self):
        return {}


def _scope(scope_id, url, branch="main", auth=None):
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


def _client(repo, base_dir):
    service = ScopesService(base_dir=base_dir, scopes=repo, pubsub_endpoint=None)
    app = FastAPI()
    app.include_router(
        init_scope_router(repo, FakeAuthenticator(), None, service),
        prefix="/scopes",
    )
    return TestClient(app)


def _default_bundle():
    return PolicyBundle(
        manifest=[], hash="default-head", data_modules=[], policy_modules=[]
    )


def test_live_scope_clone_vanish_returns_retryable_503(tmp_path, monkeypatch):
    live = _scope("live", "https://git/live.git")
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([live, default])

    def fake_make_bundle(self, base_hash):
        if self._scope_id == "live":
            raise NoSuchPathError(str(tmp_path / "gone"))
        return _default_bundle()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )

    resp = _client(repo, tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


def test_live_scope_oserror_returns_retryable_503(tmp_path, monkeypatch):
    """make_bundle's tree-walk can raise raw OSError if the dir vanishes mid-
    walk — an unhandled 500 before PR3."""
    live = _scope("live", "https://git/live.git")
    repo = FakeScopeRepository([live])

    def fake_make_bundle(self, base_hash):
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )

    resp = _client(repo, tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


def test_missing_scope_still_falls_back_to_default_bundle(tmp_path, monkeypatch):
    """Pre-existing behaviour, pinned as CHARACTERIZATION — not endorsed.

    A missing record serves the `default` scope's policy modules at HTTP 200,
    while `_allowed_scoped_authenticator` authorized the caller for `scope_id`
    only and says nothing about "default". A PDP holding
    `allowed_scopes: ["acme"]` therefore loads another tenant's bundle into OPA
    whenever `acme` is deleted or the store briefly raises ScopeNotFoundError —
    no 4xx, no alert.

    That is the same cross-tenant hand-off the 503 introduced below exists to
    prevent ("Serving the default scope's bundle here would hand a live tenant
    another tenant's policy"), and it is inconsistent with `get_scope` and
    `refresh_scope`, which 404 the identical condition. It is left unchanged
    here only to keep PR3 scoped to the git-resilience work; the fix (404, or
    gating the fallback on the caller being authorized for "default") needs its
    own compatibility discussion.

    So this pins WHAT HAPPENS TODAY, so a change is deliberate — it does not
    say the behaviour is right.
    """
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([default])

    monkeypatch.setattr(
        GitPolicyFetcher, "make_bundle", lambda self, base_hash: _default_bundle()
    )
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 200
    assert resp.json()["hash"] == "default-head"


from opal_server.git_fetcher import BranchHeadNotFoundError


def test_wrong_branch_returns_non_retryable_409(tmp_path, monkeypatch):
    """Deliberately runs with the clone wait at its DEFAULT, unlike the two
    tests below that pin it at 0.

    BranchHeadNotFoundError and CloneNotPopulatedError are both
    ValueError subclasses, so widening the exception the wait catches by
    a single level would swallow this permanent misconfiguration into a
    20s hold — still a 409, just twenty seconds late, on every poll of
    every affected PDP. The wall-clock assertion is what makes that
    visible here.
    """
    live = _scope("live", "https://git/live.git", branch="does-not-exist")
    repo = FakeScopeRepository([live])

    def fake_make_bundle(self, base_hash):
        raise BranchHeadNotFoundError("Could not find current branch head")

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
    started = time.monotonic()
    resp = _client(repo, tmp_path).get("/scopes/live/policy")
    elapsed = time.monotonic() - started
    assert resp.status_code == 409
    assert "retry-after" not in resp.headers
    assert elapsed < 5.0, (
        f"a permanent misconfiguration was held for {elapsed:.1f}s by the "
        "clone wait, which only an unpopulated clone should enter"
    )


# --- F17/F7: _get_current_branch_head must distinguish a PERMANENT missing
# branch (KeyError -> BranchHeadNotFoundError -> 409) from a TRANSIENT object-
# store failure (pygit2.GitError -> propagates -> retryable 503). Previously
# RepoInterface.get_commit_hash collapsed both to None, so a self-healing scope
# got a non-retryable 409. These exercise the REAL method (not a mock of
# make_bundle) so the raise path is actually covered. ---
import pygit2  # noqa: E402
from opal_server.git_fetcher import GitPolicyFetcher as _Fetcher  # noqa: E402
from opal_server.tests.git_clone import git_clone, unpack_refs  # noqa: E402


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
        resolve,
        refs=("refs/remotes/origin/some-other-branch",),
        path=None,
        landed=True,
    ):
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

    def lookup_reference(self, name):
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

    def free(self):  # _get_current_branch_head free()s the handle in finally
        pass


_FETCHED = "0" * 40 + "\tnot-for-merge\tbranch 'some-other-branch' of origin\n"


class _FakeRef:
    """A remote-tracking ref whose peel to a commit gives _FakeRepo's
    outcome."""

    def __init__(self, resolve):
        self._resolve = resolve

    def peel(self, kind):
        return self._resolve()


class _FakeCommit:
    def __init__(self, id_):
        self.id = id_


def _raise(exc):
    def _f():
        raise exc

    return _f


def _branch_head_fetcher(tmp_path, branch="main"):
    """A fetcher whose clone this release made (its CLONE_ID_MARKER is there);
    the tests stand in for its repository."""
    src = GitPolicyScopeSource(
        source_type="git",
        url="https://git/live.git",
        branch=branch,
        auth=NoAuthData(auth_type="none"),
    )
    fetcher = _Fetcher(tmp_path, "s1", src)
    git_dir = fetcher._repo_path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    write_clone_id_marker(git_dir, fetcher._repo_path.name)
    return fetcher


def test_branch_head_missing_ref_is_permanent_branchheadnotfound(tmp_path, monkeypatch):
    # The branch lookup raises KeyError AND the remote namespace has other refs:
    # the clone is populated, our branch simply is not there -> permanent.
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda path: _FakeRepo(_raise(KeyError("no such ref")), path=tmp_path / "g"),
    )
    with pytest.raises(BranchHeadNotFoundError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_branch_head_transient_giterror_propagates(tmp_path, monkeypatch):
    # The branch lookup raises pygit2.GitError: ref present, object store gutted.
    # Must propagate (route -> 503), NOT become BranchHeadNotFoundError (409).
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda path: _FakeRepo(
            _raise(pygit2.GitError("odb: object not found")), path=tmp_path / "g"
        ),
    )
    with pytest.raises(pygit2.GitError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def _clone_as_the_server_does(url, path):
    """A git clone with the CLONE_ID_MARKER the server writes in its clones,
    so the bundle route serves it."""
    git_clone(url, path)
    write_clone_id_marker(path / ".git", path.name)


def _as_an_earlier_release_left_it_mid_clone(git_dir):
    """What an earlier release, which cloned in place, left before its clone
    finished: loose remote-tracking refs, an empty FETCH_HEAD, and neither
    packed-refs nor an index."""
    unpack_refs(git_dir)
    (git_dir / "FETCH_HEAD").write_text("")


def _gut_object_store(git_dir):
    """What a crash mid-gc or a corrupt disk leaves: refs intact, objects gone."""
    (git_dir / "objects").rename(git_dir.parent.parent / "objects-moved-away")
    (git_dir / "objects" / "pack").mkdir(parents=True)


def test_branch_head_with_its_commit_object_gone_propagates(tmp_path, monkeypatch):
    """A real clone whose refs/remotes/origin/main is there while the commit
    it names is gone. pygit2 raises NotFoundError, both a GitError and a
    KeyError: it must propagate (the route's retryable 503), not become
    BranchHeadNotFoundError (the 409 for a branch that does not exist).

    Mutation: dropping the ref check from the KeyError arm fails here.
    """
    _local_origin(tmp_path / "origin", ["main"])
    src = GitPolicyScopeSource(
        source_type="git",
        url=str(tmp_path / "origin"),
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    fetcher = _Fetcher(tmp_path / "base", "s1", src)
    _clone_as_the_server_does(src.url, fetcher._repo_path)
    _gut_object_store(fetcher._repo_path / ".git")

    with pytest.raises(pygit2.GitError):
        fetcher._get_current_branch_head()


def test_route_answers_503_for_a_branch_whose_commit_object_is_gone(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
    _local_origin(tmp_path / "origin", ["main"])
    live = _scope("live", str(tmp_path / "origin"), branch="main")
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, live.policy)
    _clone_as_the_server_does(live.policy.url, clone)
    _gut_object_store(clone / ".git")

    resp = _client(FakeScopeRepository([live]), tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503, resp.text
    assert resp.headers["retry-after"] == "5"


def test_branch_head_success_returns_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda path: _FakeRepo(
            lambda: _FakeCommit("deadbeef"),
            refs=("refs/remotes/origin/main",),
            path=tmp_path / "g",
        ),
    )
    assert _branch_head_fetcher(tmp_path)._get_current_branch_head() == "deadbeef"


def test_transient_object_store_giterror_returns_retryable_503(tmp_path, monkeypatch):
    """End-to-end: a transient pygit2.GitError out of make_bundle -> 503, not 409."""
    live = _scope("live", "https://git/live.git")
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([live, default])

    def fake_make_bundle(self, base_hash):
        if self._scope_id == "live":
            raise pygit2.GitError("odb: object not found")
        return _default_bundle()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
    resp = _client(repo, tmp_path).get("/scopes/live/policy")
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


def test_route_splits_clone_in_progress_from_wrong_branch(tmp_path, monkeypatch):
    """End-to-end, both verdicts, on the SAME route.

    Replaces an earlier version of this test that drove the split with the
    in-flight marker (`_mark_git_op_started`). That mechanism was wrong: the
    marker is per-process and leader-only, so it produced the right answer on
    one worker and the wrong one on the rest. The split is now disk-derived, so
    a test that fakes the marker would prove nothing.
    """
    from opal_server.git_fetcher import CloneNotPopulatedError

    live = _scope("live", "https://git/live.git")
    repo = FakeScopeRepository([live])
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
    # The wait is off here on purpose: what this test pins is the VERDICT the
    # route reaches for each condition, and the wait only decides how long the
    # 503 verdict takes to arrive. Leaving it on would hold this test for the
    # full SCOPES_POLICY_CLONE_WAIT_SECONDS budget while asserting nothing
    # about it (scope_policy_clone_wait_test owns the hold itself).
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    client = _client(repo, tmp_path)

    # clone still being populated: no refs/remotes/<remote>/* on disk yet
    monkeypatch.setattr(
        GitPolicyFetcher,
        "make_bundle",
        lambda self, base_hash: (_ for _ in ()).throw(
            CloneNotPopulatedError("No refs/remotes/origin/* yet")
        ),
    )
    populating = client.get("/scopes/live/policy")

    # namespace populated, our branch simply absent: a real misconfiguration
    monkeypatch.setattr(
        GitPolicyFetcher,
        "make_bundle",
        lambda self, base_hash: (_ for _ in ()).throw(
            BranchHeadNotFoundError("Could not find current branch head")
        ),
    )
    misconfigured = client.get("/scopes/live/policy")

    assert populating.status_code == 503, "a clone in progress is not a config error"
    assert populating.headers["retry-after"] == "30"
    assert misconfigured.status_code == 409, "a wrong branch is not transient"
    assert "retry-after" not in {k.lower() for k in misconfigured.headers}


def test_branch_head_with_no_remote_refs_is_transient_not_permanent(
    tmp_path, monkeypatch
):
    """_clone() rmtree's the destination and clones INTO the final path, so for
    the whole duration of a recovery re-clone the dir exists with NO
    refs/remotes/<remote>/* at all. That is indistinguishable from a wrong
    branch by the branch lookup alone, and it is the opposite verdict.

    Mutation: dropping the remote-tracking refs check raises
    BranchHeadNotFoundError (the 409 path) and fails here.
    """
    from opal_server.git_fetcher import CloneNotPopulatedError

    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda path: _FakeRepo(
            _raise(KeyError("no such ref")), refs=[], path=tmp_path / "g"
        ),
    )
    with pytest.raises(CloneNotPopulatedError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_packed_remote_refs_count_as_a_populated_clone(tmp_path, monkeypatch):
    """The split reads the loose ref directory first and falls back to
    packed-refs: a clone whose refs were packed is populated, so its missing
    branch is the 409, not a clone in progress."""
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
        lambda path: _FakeRepo(_raise(KeyError("no such ref")), refs=[], path=git_dir),
    )
    with pytest.raises(BranchHeadNotFoundError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_missing_branch_before_the_first_fetch_lands_is_a_clone_in_progress(
    tmp_path, monkeypatch
):
    """Remote-tracking refs on disk do not make a clone populated: an earlier
    release cloned in place and wrote them one at a time, so until its first
    clone or fetch had finished a missing branch is a clone in progress
    (503), not a misconfiguration (409).

    It created FETCH_HEAD, empty, before it wrote the first ref, so an
    empty FETCH_HEAD with no checkout yet is still a clone in progress.

    Mutation: dropping the clone_landed check from the split raises
    BranchHeadNotFoundError on the first two and fails here.
    """
    from opal_server.git_fetcher import CloneNotPopulatedError

    git_dir = tmp_path / "g"
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda path: _FakeRepo(
            _raise(KeyError("no such ref")), path=git_dir, landed=False
        ),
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
    tmp_path, monkeypatch, landed_by, fetch_head
):
    """An earlier release's clone left FETCH_HEAD empty and checked out its
    branch last; a git clone has its refs packed, and an empty FETCH_HEAD when
    the server made it (none when made by hand).

    Either is populated: its
    missing branch is the 409.
    """
    git_dir = tmp_path / "g"
    monkeypatch.setattr(
        "opal_server.git_fetcher.Repository",
        lambda path: _FakeRepo(
            _raise(KeyError("no such ref")), path=git_dir, landed=False
        ),
    )
    git_dir.mkdir()
    if fetch_head is not None:
        (git_dir / "FETCH_HEAD").write_text(fetch_head)
    (git_dir / landed_by).write_text("")
    with pytest.raises(BranchHeadNotFoundError):
        _branch_head_fetcher(tmp_path)._get_current_branch_head()


def test_clone_landed_reads_what_it_cannot_read_as_not_landed(tmp_path):
    from opal_server.git_fetcher import clone_landed

    assert clone_landed(tmp_path / "missing") is False
    # Directories where the files belong: nothing says the clone finished.
    for name in ("FETCH_HEAD", "index", "packed-refs"):
        (tmp_path / name).mkdir()
    assert clone_landed(tmp_path) is False


def _local_origin(path, branches, rego=b"package p\n"):
    origin = pygit2.init_repository(str(path), bare=True)
    sig = pygit2.Signature("opal-test", "opal-test@example.com")
    builder = origin.TreeBuilder()
    builder.insert("policy.rego", origin.create_blob(rego), pygit2.GIT_FILEMODE_BLOB)
    tree = builder.write()
    for branch in branches:
        origin.create_commit(f"refs/heads/{branch}", sig, sig, branch, tree, [])
    origin.set_head(f"refs/heads/{branches[-1]}")
    return origin


def _origin_whose_head_names_no_branch(path):
    """A bare remote whose HEAD names master while only main and dev were
    pushed: a clone of it checks nothing out."""
    origin = _local_origin(path, ["dev", "main"])
    (path / "HEAD").write_text("ref: refs/heads/master\n")
    return origin


@pytest.mark.parametrize("remote", ["head-names-no-branch", "empty"])
@pytest.mark.asyncio
async def test_a_finished_clone_lacking_the_branch_is_the_409(
    tmp_path, monkeypatch, remote
):
    """A clone this server made says so in its config once the clone call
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
    fetcher = _Fetcher(tmp_path / "base", "s1", src)

    await fetcher.fetch_and_notify_on_changes()

    assert (fetcher._repo_path / ".git").is_dir(), "the clone failed"
    with pytest.raises(BranchHeadNotFoundError):
        fetcher._get_current_branch_head()


def test_route_answers_503_for_a_missing_branch_before_the_first_fetch(
    tmp_path, monkeypatch
):
    """End to end on a real clone whose origin lacks the scope's branch: as
    an earlier release left it mid-clone, the route answers 503 Retry-After
    30; once it finished (its checkout written), the 409."""
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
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

    assert mid_clone.status_code == 503, mid_clone.text
    assert mid_clone.headers["retry-after"] == "30"
    assert landed.status_code == 409, landed.text


@pytest.mark.asyncio
async def test_a_cli_clone_in_progress_never_answers_409(
    tmp_path, monkeypatch, git_http, make_origin
):
    """With the git command line the clone is made beside its path and renamed
    into place complete, so the route polled through a real clone answers only
    503 (in progress) or 200 (landed)."""
    import httpx

    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": b"x" * (512 * 1024)})
    live = _scope("live", git_http.url("repo.git"), branch="master")
    store = FakeScopeRepository([live])
    service = ScopesService(base_dir=tmp_path, scopes=store, pubsub_endpoint=None)
    app = FastAPI()
    app.include_router(
        init_scope_router(store, FakeAuthenticator(), None, service),
        prefix="/scopes",
    )
    git_http.stall_after = 1024
    statuses = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        sync = asyncio.create_task(service.sync_scope(scope_id="live"))
        for _ in range(500):
            if git_http.stalled.is_set():
                break
            await asyncio.sleep(0.01)
        assert git_http.stalled.is_set(), "the clone never reached the server"
        for _ in range(3):
            statuses.append((await client.get("/scopes/live/policy")).status_code)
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


def test_mid_clone_503_is_identical_on_a_non_leader_worker(tmp_path, monkeypatch):
    """The 503/409 split must not depend on the in-flight marker.

    That marker is a per-process module global, written only by a git op
    (run_git_cli_op) via fetch_and_notify_on_changes, whose only caller is
    sync_scope — and the watcher that drives sync is constructed under the
    leadership lock. GET /scopes/{id}/policy has no leader affinity, so on every
    NON-leader worker the marker is permanently empty. Keying the split on it
    answered 409 "not retryable" on N-1 of N workers throughout a recovery
    re-clone: the exact inversion the split exists to prevent.

    This test never sets the marker, so it IS the non-leader case.

    Mutation: reinstating `if git_op_in_flight(...)` as the discriminator in
    api.py returns 409 and fails here.
    """
    from opal_server.git_fetcher import CloneNotPopulatedError, git_op_in_flight

    live = _scope("live", "https://git/live.git")
    repo = FakeScopeRepository([live])
    sid = GitPolicyFetcher.source_id(live.policy)

    def fake_make_bundle(self, base_hash):
        raise CloneNotPopulatedError("No refs/remotes/origin/* yet")

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )
    # See the note in test_route_splits_clone_in_progress_from_wrong_branch:
    # the claim here is about WHICH verdict a non-leader reaches, not how long
    # it holds the request first.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)

    assert not git_op_in_flight(sid), "this test must run as a non-leader"
    resp = _client(repo, tmp_path).get("/scopes/live/policy")

    assert resp.status_code == 503, "non-leader worker answered the wrong verdict"
    assert resp.headers["retry-after"] == "30"


def test_unknown_scope_without_a_default_is_404_not_500(tmp_path, monkeypatch):
    """A deployment with no "default" scope is ordinary — the git-leak bed is
    one. Asking for an unknown scope there re-raised ScopeNotFoundError out of
    the route, and nothing registers a handler for it, so it surfaced as an
    unhandled 500. get_scope and refresh_scope already answer 404.

    Mutation: restoring `raise ScopeNotFoundError(scope_id)` fails here.
    """
    repo = FakeScopeRepository([])  # no scopes at all, "default" included
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 404, "unknown scope surfaced as a server error"
    assert "ghost" in resp.json()["detail"]


def test_default_bundle_build_does_not_block_the_event_loop(tmp_path, monkeypatch):
    """_generate_default_scope_bundle builds a full bundle: open the repo, walk
    the tree, read and encode every file. On the loop that stalls every other
    request this worker is serving.

    Asserts it is dispatched off-loop by checking make_bundle does not run on
    the loop's thread. Mutation: dropping run_sync fails here.
    """
    default = _scope("default", "https://git/default.git")
    repo = FakeScopeRepository([default])
    seen = {}

    def fake_make_bundle(self, base_hash):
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
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 200
    assert seen["on_loop"] is False, (
        "the default bundle was built ON the event loop — every other request "
        "this worker is serving stalls for the whole build"
    )


def test_transient_fault_building_the_default_bundle_is_503_not_404(
    tmp_path, monkeypatch
):
    """A "default" scope that EXISTS but whose clone is momentarily unavailable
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

    def fake_make_bundle(self, base_hash):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake_make_bundle)
    monkeypatch.setattr(
        "opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path)
    )

    resp = _client(repo, tmp_path).get("/scopes/ghost/policy")

    assert resp.status_code == 503, "a transient fault was reported as permanent"
    assert resp.headers["retry-after"] == "5"


# --- The fallback with a default scope whose source has credentials. Such a
# source's clone is where its URL and a hash of its credentials name it
# (GitPolicyFetcher.source_id, SCOPES_GIT_CLONE_PER_CREDENTIALS), not where
# the URL alone does; another scope on the same URL with other credentials,
# or none, has a clone of its own that may hold what only those can read. ---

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


def _clone_where_a_sync_puts_it(base_dir, scope, origin_path, rego):
    """A clone of a local repository holding ``rego``, made as the server makes
    it where a sync of ``scope`` keeps it; the head commit's hash."""
    origin = _local_origin(origin_path, ["main"], rego=rego)
    clone = GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)
    _clone_as_the_server_does(str(origin_path), clone)
    return str(origin.references["refs/heads/main"].target)


def _serve_clones_from(tmp_path, monkeypatch):
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    # What these pin is which clone answers, not how long a missing one is
    # waited for.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)


@pytest.mark.parametrize("credentials", ["ssh-key", "token"])
def test_an_unknown_scope_is_served_the_default_scope_s_clone_of_its_credentials(
    tmp_path, monkeypatch, credentials
):
    """Mutation: building the fallback's fetcher from the default scope's
    source without its credentials looks where the URL alone names a clone,
    finds none, and answers 503."""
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
    assert [m["package_name"] for m in resp.json()["policy_modules"]] == [
        "default_scope"
    ]


@pytest.mark.parametrize("neighbour", ["other-credentials", "no-credentials"])
@pytest.mark.parametrize("credentials", ["ssh-key", "token"])
def test_the_fallback_reads_the_default_scope_s_clone_not_a_neighbour_s(
    tmp_path, monkeypatch, credentials, neighbour
):
    """Another scope has the default scope's URL and other credentials, or
    none. Two local repositories stand in for what each scope's credentials
    fetched from that URL: the fallback answers with the default scope's.

    Mutation: building the fallback's fetcher from the default scope's source
    without its credentials answers 503 beside a neighbour with other
    credentials, and with the neighbour's policy beside one with none.
    """
    _serve_clones_from(tmp_path, monkeypatch)
    url, auth = _DEFAULT_SOURCES[credentials]
    default = _scope("default", url, auth=auth)
    neighbour_auth = (
        _OTHER_CREDENTIALS[credentials] if neighbour == "other-credentials" else None
    )
    other = _scope("tenant", url, auth=neighbour_auth)
    default_head = _clone_where_a_sync_puts_it(
        tmp_path, default, tmp_path / "default-origin", b"package default_scope\n"
    )
    other_head = _clone_where_a_sync_puts_it(
        tmp_path, other, tmp_path / "tenant-origin", b"package tenant_only\n"
    )
    assert default_head != other_head

    resp = _client(FakeScopeRepository([default, other]), tmp_path).get(
        "/scopes/ghost/policy"
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["hash"] == default_head
    assert [m["package_name"] for m in resp.json()["policy_modules"]] == [
        "default_scope"
    ]
