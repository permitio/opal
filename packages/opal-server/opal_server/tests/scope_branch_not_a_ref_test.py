"""A scope whose branch cannot name a git ref does not stop its clone's fetch, and PUT refuses it.

A scope whose branch cannot name a git ref (an empty one, ``x~1``) does not
stop the fetch of its clone, and PUT /scopes refuses such a branch.

A sync pass fetches each clone once, in phase 1, through the first scope
it lists on it; the clone's other scopes, in phase 2, read what that
fetch brought. When that first scope's branch could not be a ref, the
check of the clone's remote-tracking ref for it raised InvalidSpecError
before the fetch, so the clone was not fetched in the pass and its other
scopes kept serving what they had. The check now takes such a branch for
one the clone does not have, as it takes a missing branch, and the pass
goes on to the fetch. So do the lookups of the branch after the fetch,
and in a phase-2 sync of a scope on it: such a scope reports a missing
branch, and the fetch made through it marks the clone for its repack.

No fetch can bring such a branch, so PUT /scopes answers 422 for one and
stores nothing; so it does for every other name ``git check-ref-format
--branch`` refuses (a revision expression such as ``x^`` or ``a..b``, a
name starting with ``-``, ``HEAD``). A scope stored with one before that
check existed is not served the commit the name would resolve to as a
revision (``x~1``, the parent of ``origin/x``): a scope's branch is looked
up by its exact ref name, so such a scope reports a missing branch, is never
notified, and its bundle requests get the 409 of a branch that does not
exist. The same lookup keeps a tag named like the remote-tracking branch
(``origin/main``) from standing in for it.
"""

import os
import shutil
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, cast

import git
import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy_source import (
    BasePolicyScopeSource,
    GitPolicyScopeSource,
    NoAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import BranchHeadNotFoundError, GitPolicyFetcher
from opal_server.scopes.api import init_scope_router, verify_branch_or_throw
from opal_server.scopes.scope_repository import ScopeNotFoundError, ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import PutNewOnPut

_AUTHOR = git.Actor("test", "test@example.com")
# Its refs/remotes/origin/ ref is 1,024 bytes, which libgit2 refuses to look
# up; git check-ref-format takes it.
_BRANCH_TOO_LONG_FOR_LIBGIT2 = "b" * 1004
_BRANCHES_THAT_CANNOT_BE_REFS = ["", "x~1", _BRANCH_TOO_LONG_FOR_LIBGIT2]
# What PUT /scopes refuses: every name `git check-ref-format --branch` refuses,
# revision expressions among them, which git would read as another commit.
_BRANCHES_PUT_REFUSES = [
    *_BRANCHES_THAT_CANNOT_BE_REFS,
    "x^",
    "^",
    "x^{commit}",
    "x:y",
    ":",
    "x@{1}",
    "@{-1}",
    "@{",
    "a..b",
    "..",
    "x.lock",
    "x/",
    "/x",
    ".x",
    "a//b",
    "x y",
    "x*",
    "x?",
    "x[",
    "x\\y",
    "x\x01",
    "-x",
    "--upload-pack=x",
    "HEAD",
]
_BRANCHES_PUT_TAKES = [
    "main",
    "release/v1.2",
    "generated/0123456789abcdef0123456789abcdef",
    "feature/a-b_c.d",
    "x@y",
    "@",
    "x-",
    "head",
    "HEADS",
    "refs/heads/x",
    "\u00e9",
]


class _Scopes(PutNewOnPut):
    def __init__(self, scopes: Iterable[Scope]) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self.scopes.values())

    async def put(self, scope: Scope) -> None:
        self.scopes[scope.scope_id] = scope


class _PubSub:
    def __init__(self) -> None:
        self.published: list[tuple[list[str], dict[str, Any] | None]] = []

    async def publish(self, topics: str | list[str], data: dict[str, Any] | None = None) -> None:
        topics = [topics] if isinstance(topics, str) else list(topics)
        self.published.append((topics, data))

    def notified_scopes(self) -> set[str]:
        return {topic.split(":", 1)[0] for topics, _ in self.published for topic in topics}


def _service(base_dir: Path, store: _Scopes, pubsub: _PubSub) -> ScopesService:
    """A ScopesService on the fake scope store and pub/sub."""
    return ScopesService(
        base_dir=base_dir,
        scopes=cast(ScopeRepository, store),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )


@pytest.fixture(autouse=True)
def _clean_fetcher_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # One clone per URL whatever the environment says, and no repack at the
    # end of a pass.
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    # No wait for a fresh fetch of a request without base_hash: these requests
    # are about the branch name (scope_policy_fresh_fetch_test).
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


def _working_tree(repo: git.Repo) -> str:
    """The repository's working tree, which is the URL of the scopes on it."""
    working_tree = repo.working_tree_dir
    assert working_tree is not None
    return os.fspath(working_tree)


def _commit(repo: git.Repo, relpath: str, contents: str) -> None:
    path = Path(_working_tree(repo)) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    repo.index.commit(f"update {relpath}", author=_AUTHOR, committer=_AUTHOR)


def _origin(path: Path) -> git.Repo:
    repo = git.Repo.init(path, initial_branch="main")
    _commit(repo, "policy/a.rego", "package a\n")
    return repo


def _scope(scope_id: str, url: str, branch: str = "main") -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData()),
    )


def _remote_tracking_head(base_dir: Path, scope: Scope) -> str:
    clone = pygit2.Repository(str(GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)))
    try:
        return str(clone.lookup_reference("refs/remotes/origin/main").target)
    finally:
        clone.free()


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", _BRANCHES_THAT_CANNOT_BE_REFS)
async def test_a_branch_that_cannot_be_a_ref_does_not_stop_the_fetch_of_its_clone(
    tmp_path: Path, branch: str
) -> None:
    """The scope on such a branch is listed first; its sibling on main must see the new commit.

    The scope on such a branch is listed first, so phase 1 syncs the clone
    through it; its sibling on main must see the commit pushed since the last
    sync.

    Mutation: without the InvalidSpecError at the lookup in
    _get_valid_repo, the clone is not fetched and main stays behind.
    """
    origin = _origin(tmp_path / "origin")
    url = _working_tree(origin)
    bad, sibling = _scope("s-bad", url, branch), _scope("s-sibling", url)
    base_dir = tmp_path / "opal"
    pubsub = _PubSub()
    svc = _service(base_dir, _Scopes([bad, sibling]), pubsub)
    await svc.sync_scope(scope_id="s-sibling")
    _commit(origin, "policy/b.rego", "package b\n")
    pubsub.published.clear()

    await svc.sync_scopes()

    assert _remote_tracking_head(base_dir, sibling) == origin.head.commit.hexsha
    assert "s-sibling" in pubsub.notified_scopes()


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", _BRANCHES_THAT_CANNOT_BE_REFS)
async def test_scopes_on_a_branch_that_cannot_be_a_ref_report_it_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    """Two scopes on such a branch: the clone is fetched, marked for repack, and no sync fails.

    Two scopes on such a branch: the first listed, through which phase 1
    fetches the clone, and one synced in phase 2. The fetch marks the clone
    due for its repack, and the pass logs one missing-branch line for the
    branch and no failed sync.

    Mutation: InvalidSpecError raised by RepoInterface.has_remote_branch
    fails the phase-2 sync, and raised by RepoInterface.get_commit_hash the
    phase-1 sync of an empty branch.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 2)
    origin = _origin(tmp_path / "origin")
    url = _working_tree(origin)
    sibling = _scope("s-sibling", url)
    scopes = _Scopes([_scope("s-bad", url, branch), sibling, _scope("s-bad-2", url, branch)])
    svc = _service(tmp_path / "opal", scopes, _PubSub())
    await svc.sync_scope(scope_id="s-sibling")
    # A pack of a fetch before the pass's, so that the pass's fetch takes the
    # clone to the pack limit.
    _commit(origin, "policy/b.rego", "package b\n")
    await svc.sync_scope(scope_id="s-sibling", force_fetch=True)
    _commit(origin, "policy/c.rego", "package c\n")
    git_fetcher._repacks_due.clear()

    with capture_records() as logs:
        await svc.sync_scopes(run_due_repacks=False)

    assert set(git_fetcher._repacks_due) == {GitPolicyFetcher.source_id(sibling.policy)}
    assert [r["message"] for r in logs.emitted if r["level"].name == "ERROR"] == [
        f"Did not find target branch on remote: {branch} ({url})"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("in_a_pass", [True, False], ids=["pass", "refresh"])
async def test_a_stored_scope_on_head_follows_the_default_branch_in_the_clone_it_has(
    tmp_path: Path, *, in_a_pass: bool
) -> None:
    """PUT refuses the name now; a scope stored with it is served the remote's default branch.

    No scope is on that branch by its name, so only the fetch for this one can bring it.

    Mutation: without the ref's resolve() in _get_valid_repo the clone is taken for damaged, and
    made again by each sync. Asked for by the name HEAD in _requested_branches, the fetch brings
    nothing, and the scope stays at the old commit.
    """
    origin = _origin(tmp_path / "origin")
    scope = _scope("s-head", _working_tree(origin), "HEAD")
    base_dir = tmp_path / "opal"
    pubsub = _PubSub()
    svc = _service(base_dir, _Scopes([scope]), pubsub)
    await svc.sync_scopes()
    kept = GitPolicyFetcher.repo_clone_path(base_dir, scope.policy) / "kept"
    kept.touch()
    _commit(origin, "policy/b.rego", "package b\n")
    pubsub.published.clear()

    with capture_records() as logs:
        if in_a_pass:
            await svc.sync_scopes()
        else:
            await svc.sync_scope(scope_id="s-head", force_fetch=True)

    assert kept.exists()
    assert _remote_tracking_head(base_dir, scope) == origin.head.commit.hexsha
    assert GitPolicyFetcher(base_dir, "s-head", scope.policy).make_bundle().hash == (
        origin.head.commit.hexsha
    )
    assert "s-head" in pubsub.notified_scopes()
    asked = [r["message"] for r in logs.emitted if "Sync pass fetching" in r["message"]]
    assert ["every branch (a scope is on HEAD)" in line for line in asked] == [True] * in_a_pass


def _client(store: _Scopes, pubsub: _PubSub, base_dir: Path) -> TestClient:
    service = _service(base_dir, store, pubsub)
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, store),
            cast(JWTAuthenticator, _Authenticator()),
            cast(PubSubEndpoint, pubsub),
            service,
        ),
        prefix="/scopes",
    )
    return TestClient(app)


@pytest.mark.parametrize("branch", _BRANCHES_PUT_REFUSES)
def test_put_scope_refuses_a_branch_that_cannot_be_a_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    """PUT refuses such a branch with 422, for a new scope and for an update of a stored one.

    For a new scope and for an update of a stored one: 422, the stored
    record is unchanged and no sync is asked for.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    url = "https://git.example.com/org/policy.git"
    stored = _scope("s-stored", url)
    store = _Scopes([stored])
    pubsub = _PubSub()
    client = _client(store, pubsub, tmp_path)

    for scope_id in ("s-new", "s-stored"):
        response = client.put("/scopes", json=_scope(scope_id, url, branch).model_dump())

        assert response.status_code == 422, response.text
        assert response.json() == {
            "detail": {"error": f"policy.branch {branch!r} cannot be a git branch name"}
        }
    assert store.scopes == {"s-stored": stored}
    assert pubsub.published == []


@pytest.mark.parametrize(
    "branch", [*_BRANCHES_PUT_TAKES, pytest.param("b" * 1003, id="1003 characters")]
)
def test_put_scope_takes_a_branch_git_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes([])
    scope = _scope("s1", "https://git.example.com/org/policy.git", branch)

    response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}


@pytest.fixture
def stretched_passwords(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The salts of the userpass passwords this process stretched for a clone id.

    The salts of the userpass passwords this process stretched for a clone
    id (a PBKDF2 of 7 to 50 ms, run on the event loop in a PUT), with one
    clone per set of credentials.
    """
    salts: list[str] = []
    real = git_fetcher.hashlib.pbkdf2_hmac

    def _noting(name: str, password: bytes, salt: bytes, *args: Any, **kwargs: Any) -> bytes:
        salts.append(salt.decode("utf-8"))
        return real(name, password, salt, *args, **kwargs)

    monkeypatch.setattr(git_fetcher.hashlib, "pbkdf2_hmac", _noting)
    monkeypatch.setattr(git_fetcher, "_stretched_passwords", {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", True)
    return salts


def _userpass_scope(url: str, branch: str) -> Scope:
    return Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch=branch,
            auth=UserPassAuthData(username="u", password="p"),
        ),
    )


def test_put_scope_refuses_a_branch_without_hashing_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stretched_passwords: list[str]
) -> None:
    """A PUT refused for its branch computes no clone id of its source.

    The branch check reads the name alone: a PUT refused for its branch
    computes no clone id of its source.

    Mutation: checking the name through a GitPolicyFetcher of the source
    stretches the password of a scope that is never stored.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes([])
    scope = _userpass_scope("https://git.example.com/org/policy.git", _BRANCH_TOO_LONG_FOR_LIBGIT2)

    response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())

    assert response.status_code == 422, response.text
    assert stretched_passwords == []
    assert store.scopes == {}


def test_put_scope_refuses_a_url_without_hashing_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stretched_passwords: list[str]
) -> None:
    """A PUT refused for its URL, on a branch git takes, computes no clone id of its source.

    A PUT whose URL this server refuses, on a branch git takes: 422 for the
    URL, and no clone id of its source is computed.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["git.example.com"])
    store = _Scopes([])
    scope = _userpass_scope("https://elsewhere.example.org/org/policy.git", "main")

    response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"].startswith("policy.url ")
    assert stretched_passwords == []
    assert store.scopes == {}


def test_put_scope_takes_a_userpass_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stretched_passwords: list[str]
) -> None:
    """A PUT that is stored computes its source's clone id.

    A PUT that is stored computes its source's clone id: the two tests
    above would pass with a fixture that saw no PBKDF2 at all.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes([])
    scope = _userpass_scope("https://git.example.com/org/policy.git", "main")

    response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}
    assert stretched_passwords == ["opal-scope-clone:https://git.example.com/org/policy.git"]


def test_the_branch_check_passes_a_policy_that_is_not_on_git() -> None:
    """The check is for git sources only.

    Scope.policy admits only GitPolicyScopeSource today, and its source_type is free-form, so no PUT
    /scopes body carries another source; model_construct builds a scope on the base source type, as
    one of a later non-git type would be.

    Mutation: making the non-git early return in verify_branch_or_throw
    raise, or dropping it, fails here.
    """
    policy = BasePolicyScopeSource(
        source_type="bundle", url="https://bundles.example.com/p", auth=NoAuthData()
    )
    scope = Scope.model_construct(scope_id="s-other", policy=policy, data={"entries": []})

    assert verify_branch_or_throw(scope) is None


@pytest.mark.parametrize(
    ("branch", "refused"),
    [(b, True) for b in _BRANCHES_PUT_REFUSES if b != _BRANCH_TOO_LONG_FOR_LIBGIT2]
    + [(b, False) for b in [*_BRANCHES_PUT_TAKES, _BRANCH_TOO_LONG_FOR_LIBGIT2]],
)
def test_put_scope_refuses_what_git_refuses_for_a_branch(
    tmp_path: Path, *, branch: str, refused: bool
) -> None:
    """The branch names above are the ones ``git check-ref-format --branch`` refuses and takes.

    The names above are the ones ``git check-ref-format --branch`` refuses
    and takes, outside any repository (where ``@{-1}`` names no branch); git
    takes the one too long for libgit2, which PUT /scopes refuses.
    """
    git_path = shutil.which("git")
    if git_path is None:
        pytest.skip("no git on PATH")

    done = subprocess.run(
        [git_path, "check-ref-format", "--branch", branch],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        env={"PATH": os.environ.get("PATH", ""), "GIT_CEILING_DIRECTORIES": "/"},
    )

    assert (done.returncode != 0) == refused, done.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("hinted_hash", ["a..b", "^{tree}"])
async def test_a_hinted_hash_that_cannot_be_parsed_counts_as_unknown(
    tmp_path: Path, hinted_hash: str
) -> None:
    """A refresh's hinted_hash comes from whoever calls the refresh.

    One that is no revision git can parse is taken for a hash the clone does not have: the clone is
    fetched, as for an unknown one, not failed.

    Mutation: catching KeyError alone around revparse_single in
    _branch_has_commit lets InvalidSpecError out of the sync, and fails here.
    """
    origin = _origin(tmp_path / "origin")
    url = _working_tree(origin)
    scope = _scope("s1", url)
    base_dir = tmp_path / "opal"
    pubsub = _PubSub()
    svc = _service(base_dir, _Scopes([scope]), pubsub)
    await svc.sync_scope(scope_id="s1")
    _commit(origin, "policy/b.rego", "package b\n")

    await svc.sync_scope(scope_id="s1", hinted_hash=hinted_hash)

    assert _remote_tracking_head(base_dir, scope) == origin.head.commit.hexsha


def _origin_with_branch_x(path: Path) -> git.Repo:
    """An origin with main and a branch x two commits ahead of it.

    An origin with main and a branch x two commits ahead of it, so that
    ``x~1`` read as a revision names a commit: the first of the two.
    """
    repo = _origin(path)
    repo.git.checkout("-b", "x")
    _commit(repo, "policy/x1.rego", "package x1\n")
    _commit(repo, "policy/x2.rego", "package x2\n")
    repo.git.checkout("main")
    return repo


@pytest.mark.asyncio
async def test_a_stored_scope_on_a_revision_of_a_branch_is_not_served_that_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored scope on ``x~1`` is reported missing once, stays stored, and gets the 409.

    A scope stored (before PUT refused such names) with the branch ``x~1``:
    a pass reports its branch missing once and notifies only its sibling on x,
    the scope stays stored, and its bundle request gets the 409 at once.

    Mutation: resolving the branch as a revision (resolve_refish) in
    RepoInterface.get_commit_hash notifies the scope; in
    _get_current_branch_head it serves the parent of origin/x (200).
    """
    origin = _origin_with_branch_x(tmp_path / "origin")
    url = _working_tree(origin)
    base_dir = tmp_path / "opal"
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base_dir))
    bad, sibling = _scope("s-bad", url, "x~1"), _scope("s-x", url, "x")
    store = _Scopes([bad, sibling])
    pubsub = _PubSub()
    svc = _service(base_dir, store, pubsub)

    with capture_records() as logs:
        await svc.sync_scopes()

    assert [r["message"] for r in logs.emitted if r["level"].name == "ERROR"] == [
        f"Did not find target branch on remote: x~1 ({url})"
    ]
    assert pubsub.notified_scopes() == {"s-x"}
    assert set(store.scopes) == {"s-bad", "s-x"}
    response = _client(store, pubsub, base_dir).get("/scopes/s-bad/policy")
    assert response.status_code == 409, response.text
    served = _client(store, pubsub, base_dir).get("/scopes/s-x/policy")
    assert served.status_code == 200, served.text
    assert served.json()["hash"] == origin.heads.x.commit.hexsha


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", _BRANCHES_THAT_CANNOT_BE_REFS)
async def test_a_bundle_request_for_a_branch_that_cannot_be_a_ref_gets_the_409_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    """A stored scope on such a branch gets the 409 of a missing branch, and no sync is asked for.

    A scope stored on such a branch (before PUT refused them), its clone on
    disk with origin/x and the commit before it: the bundle request gets the
    409 of a branch that does not exist, with no bundle and no commit of the
    clone in it, and no server is asked to sync the scope, as one would be for
    a missing branch with SCOPES_POLICY_BRANCH_REFRESH_INTERVAL on.

    Mutation: without the route's check of the branch, the request asks for a
    sync and is held for it before its 409 (make_bundle's check, or the
    lookup of such a name with the clone on disk, still finds no branch), and
    fails here.
    """
    origin = _origin_with_branch_x(tmp_path / "origin")
    url = _working_tree(origin)
    base_dir = tmp_path / "opal"
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base_dir))
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_BRANCH_REFRESH_INTERVAL", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0.3)
    store = _Scopes([_scope("s-bad", url, branch), _scope("s-x", url, "x")])
    await _service(base_dir, store, _PubSub()).sync_scope(scope_id="s-x")
    commits = {origin.commit(rev).hexsha for rev in ("x", "x~1", "main")}
    pubsub = _PubSub()

    response = _client(store, pubsub, base_dir).get("/scopes/s-bad/policy")

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "Policy branch for scope s-bad could not be resolved (check the "
        "configured branch); not retryable"
    }
    assert not [commit for commit in commits if commit in response.text]
    assert pubsub.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cloned", [True, False], ids=["cloned", "no-clone"])
@pytest.mark.parametrize("branch", _BRANCHES_THAT_CANNOT_BE_REFS)
async def test_make_bundle_answers_a_branch_that_cannot_be_a_ref_as_a_missing_one(
    tmp_path: Path, *, branch: str, cloned: bool
) -> None:
    """make_bundle answers such a branch with the error of a missing branch.

    make_bundle itself answers such a branch with the error of a missing
    branch (the bundle route's 409), whatever the clone holds and whether it
    exists at all: never a commit, nor the error of a clone that is not there,
    which the route answers 503 for a retry.

    Mutation: without make_bundle's check, the open of a clone that is not
    there raises NoSuchPathError, and the no-clone cases fail here; with the
    clone on disk the lookup of such a name finds no branch either.
    """
    origin = _origin_with_branch_x(tmp_path / "origin")
    url = _working_tree(origin)
    base_dir = tmp_path / "opal"
    if cloned:
        await _service(base_dir, _Scopes([_scope("s-x", url, "x")]), _PubSub()).sync_scope(
            scope_id="s-x"
        )
    fetcher = GitPolicyFetcher(base_dir, "s-bad", _scope("s-bad", url, branch).policy)

    with pytest.raises(BranchHeadNotFoundError):
        fetcher.make_bundle()


def _tag_in_clone(base_dir: Path, scope: Scope, name: str, target: str) -> None:
    """A tag in the scope's clone, as a fetch that follows tags brings one from the remote."""
    clone = pygit2.Repository(str(GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)))
    try:
        clone.create_reference(f"refs/tags/{name}", pygit2.Oid(hex=target))
    finally:
        clone.free()


@pytest.mark.asyncio
async def test_a_tag_named_like_the_remote_branch_does_not_stand_in_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tag ``origin/main`` at an old commit does not stand in for the branch's head.

    A tag ``origin/main`` at an old commit, beside refs/remotes/origin/main:
    the sync notifies the branch's new head, moves the scope's local branch
    there, and the bundle is built at the branch head, not at the tag.

    Mutation: resolving ``origin/main`` by its short name (resolve_refish,
    where refs/tags/ comes before refs/remotes/) in get_commit_hash or in
    _get_current_branch_head picks the tag.
    """
    origin = _origin(tmp_path / "origin")
    old = origin.head.commit.hexsha
    url = _working_tree(origin)
    base_dir = tmp_path / "opal"
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base_dir))
    scope = _scope("s1", url)
    store = _Scopes([scope])
    pubsub = _PubSub()
    svc = _service(base_dir, store, pubsub)
    await svc.sync_scope(scope_id="s1")
    _tag_in_clone(base_dir, scope, "origin/main", old)
    _commit(origin, "policy/b.rego", "package b\n")
    new = origin.head.commit.hexsha
    pubsub.published.clear()

    await svc.sync_scope(scope_id="s1", force_fetch=True)

    assert _remote_tracking_head(base_dir, scope) == new
    assert "s1" in pubsub.notified_scopes()
    clone = pygit2.Repository(str(GitPolicyFetcher.repo_clone_path(base_dir, scope.policy)))
    try:
        local = clone.lookup_reference("refs/heads/scopes/s1")
        assert str(local.target) == new
    finally:
        clone.free()
    response = _client(store, pubsub, base_dir).get("/scopes/s1/policy")
    assert response.status_code == 200, response.text
    assert response.json()["hash"] == new
