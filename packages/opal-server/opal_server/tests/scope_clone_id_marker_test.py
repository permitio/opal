"""Each scope clone says how its id was derived, and a clone that does not is not used.

A clone that does not is neither served nor fetched into.

Earlier releases named the clone of every source of a URL
sha256(url)-SHARD, whatever its credentials. That is this release's id
for the URL's sources without credentials, so after an upgrade on a
persistent BASE_DIR a clone that one scope's credentials made would be
served to any scope with that URL and no credentials. Each clone made
now holds CLONE_ID_MARKER; one without it (with
SCOPES_GIT_CLONE_PER_CREDENTIALS on) is removed and cloned again, as an
invalid clone is, and the policy route answers as for a clone not made
yet.
"""

import errno
import hashlib
import json
import os
import pathlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from git.exc import NoSuchPathError
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server import git_cli, git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import CLONE_ID_MARKER, clone_id_problem
from opal_server.git_fetcher import (
    CloneNotPopulatedError,
    GitPolicyFetcher,
)
from opal_server.scopes.api import init_scope_router
from opal_server.tests.git_clone import RecordedUpdates as _Recorder
from opal_server.tests.git_clone import fresh_fetcher_state, updates_of
from opal_server.tests.git_clone import run_git as _git
from opal_server.tests.scope_fakes import UNUSED_SCOPES_SERVICE
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import EmptyScopeStore as _Scopes
from opal_server.tests.scope_fakes import NullPubSub as _PubSub

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_common.authentication.deps import JWTAuthenticator
    from opal_server.scopes.scope_repository import ScopeRepository
    from opal_server.tests.conftest import GitOrigin


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0.0)
    # No wait for a fresh fetch of a request without base_hash: these requests
    # are about the clone id marker (scope_policy_fresh_fetch_test).
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    calls: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(metrics, "increment", lambda m, tags=None: calls.append((m, tags)))
    return calls


def _base() -> pathlib.Path:
    return pathlib.Path(opal_server_config.BASE_DIR)


def _source(url: str, auth: GitHubTokenAuthData | None = None) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=auth or NoAuthData()
    )


def _rc69_id(url: str) -> str:
    """The id rc.6.9 and earlier gave every source of ``url``.

    That is with one clone per repository, their default.
    """
    return f"{hashlib.sha256(url.encode('utf-8')).hexdigest()}-0"


def _earlier_release_clone(origin: GitOrigin, url: str) -> pathlib.Path:
    """A clone where rc.6.9 put every source of ``url``, made with another scope's credentials.

    It is a clone of ``origin``, with no marker, and a file only that scope
    could read.
    """
    clone = GitPolicyFetcher.base_dir(_base()) / _rc69_id(url)
    clone.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "-q", "--no-checkout", str(origin.path), str(clone))
    _git("remote", "set-url", "origin", url, cwd=clone)
    return clone


async def _sync(source: GitPolicyScopeSource, scope_id: str = "tenant-a") -> GitPolicyFetcher:
    fetcher = GitPolicyFetcher(_base(), scope_id, source, callbacks=_Recorder())
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    return fetcher


def _marker(clone: pathlib.Path) -> dict[str, Any]:
    return json.loads((clone / ".git" / CLONE_ID_MARKER).read_text())


@pytest.mark.parametrize("per_credentials", [True, False])
@pytest.mark.asyncio
async def test_a_clone_made_now_says_how_its_id_was_derived(
    git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch, *, per_credentials: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", per_credentials)
    source = _source(git_origin.url)
    head = git_origin.commit("master")

    fetcher = await _sync(source)

    clone = GitPolicyFetcher.repo_clone_path(_base(), source)
    assert _marker(clone) == {
        "id_scheme": "url-and-credentials-1" if per_credentials else "url-1",
        "source_id": clone.name,
    }
    assert clone_id_problem(clone) is None
    assert updates_of(fetcher)
    assert fetcher.make_bundle().hash == head


@pytest.mark.asyncio
async def test_an_earlier_release_s_clone_is_not_served(git_origin: GitOrigin) -> None:
    source = _source(git_origin.url)
    clone = _earlier_release_clone(git_origin, git_origin.url)
    assert clone == GitPolicyFetcher.repo_clone_path(_base(), source)
    fetcher = GitPolicyFetcher(_base(), "tenant-a", source, callbacks=_Recorder())

    problem = clone_id_problem(clone)
    assert problem is not None
    assert "an earlier release made it" in problem
    with pytest.raises(CloneNotPopulatedError):
        fetcher.make_bundle()
    assert not fetcher.has_branch_ref()


@pytest.mark.asyncio
async def test_an_earlier_release_s_clone_is_cloned_again(
    git_origin: GitOrigin, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    source = _source(git_origin.url)
    clone = _earlier_release_clone(git_origin, git_origin.url)
    left = clone / ".git" / "made-by-another-scope"
    left.write_text("x")
    head = git_origin.commit("master")

    fetcher = await _sync(source)

    assert not left.exists()
    assert _marker(clone)["source_id"] == clone.name
    assert ("opal_server.scopes.clone_deletions", {"reason": "unknown_id"}) in emitted
    assert fetcher.make_bundle().hash == head


@pytest.mark.asyncio
async def test_an_earlier_release_s_clone_is_removed_when_the_source_fails(
    git_origin: GitOrigin, tmp_path: Path
) -> None:
    """The scope's own clone fails: the old clone is removed all the same and not served.

    The repository moved, or its credentials cannot read it.
    """
    url = git_origin.url
    source = _source(url)
    clone = _earlier_release_clone(git_origin, url)
    left = clone / ".git" / "made-by-another-scope"
    left.write_text("x")
    git_origin.path.rename(tmp_path / "moved")

    fetcher = await _sync(source)

    assert not left.exists()
    with pytest.raises(NoSuchPathError):
        fetcher.make_bundle()


@pytest.mark.asyncio
async def test_a_clone_in_use_elsewhere_is_left_for_the_next_sync(
    git_origin: GitOrigin, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """A git op of another process holds the clone's lock: the clone is not removed under it.

    It stays unserved.
    """
    source = _source(git_origin.url)
    clone = _earlier_release_clone(git_origin, git_origin.url)
    fd = git_cli.take_clone_lock(clone)
    assert fd is not None
    try:
        fetcher = await _sync(source)
    finally:
        git_cli.drop_clone_lock(fd)

    assert (clone / ".git" / "HEAD").exists()
    assert not (clone / ".git" / CLONE_ID_MARKER).exists()
    assert ("opal_server.scopes.git_op_skipped", {"reason": "clone_busy"}) in emitted
    with pytest.raises(CloneNotPopulatedError):
        fetcher.make_bundle()


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("not json", "is not one this clone was made with"),
        ('{"id_scheme": "url-and-credentials-1"}', "is not one this clone"),
        (
            '{"id_scheme": "url-and-credentials-1", "source_id": "OTHER"}',
            "is not one this clone",
        ),
        ('{"id_scheme": "url-1", "source_id": "SELF"}', "made with SCOPES_GIT"),
        ('{"id_scheme": "url-2", "source_id": "SELF"}', "made with SCOPES_GIT"),
    ],
)
def test_a_marker_from_another_clone_or_scheme_is_refused(
    content: str, problem: str, tmp_path: Path
) -> None:
    clone = tmp_path / ("a" * 64 + "-0")
    (clone / ".git").mkdir(parents=True)
    (clone / ".git" / CLONE_ID_MARKER).write_text(content.replace("SELF", clone.name))

    found = clone_id_problem(clone)
    assert found is not None
    assert problem in found


def test_with_the_setting_off_an_earlier_release_s_clone_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clones are shared whatever the credentials, and a marker of either scheme is taken.

    That is with the setting off, as in earlier releases.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", False)
    clone = tmp_path / ("a" * 64 + "-0")
    (clone / ".git").mkdir(parents=True)

    assert clone_id_problem(clone) is None
    for scheme in ("url-1", "url-and-credentials-1"):
        (clone / ".git" / CLONE_ID_MARKER).write_text(
            json.dumps({"id_scheme": scheme, "source_id": clone.name})
        )
        assert clone_id_problem(clone) is None


def _clone_dir(tmp_path: Path) -> pathlib.Path:
    clone = tmp_path / ("a" * 64 + "-0")
    clone.mkdir(parents=True)
    return clone


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file it has no right to")
def test_a_marker_the_server_has_no_right_to_read_is_raised(tmp_path: Path) -> None:
    """A marker the server cannot read for a reason of its own keeps the clone for the next sync.

    The server's side, not the clone's: the sync keeps the clone for the
    next one (git_op_skipped clone_unreadable), where a problem named would
    have it deleted and cloned again.

    Mutation: answering any OSError of the read with a problem fails here.
    """
    marker = _clone_dir(tmp_path) / ".git" / CLONE_ID_MARKER
    marker.parent.mkdir()
    marker.write_text("{}")
    marker.chmod(0)
    try:
        with pytest.raises(PermissionError):
            clone_id_problem(marker.parent.parent)
    finally:
        marker.chmod(0o644)


@pytest.mark.asyncio
async def test_a_marker_the_server_cannot_read_is_served_as_a_clone_not_usable_yet(
    git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker the server cannot read for a reason of its own is answered as a clone not ready yet.

    The serving calls answer for a clone whose marker the server cannot
    read for a reason of its own (too many open files) as for a clone they
    cannot use yet.
    """
    fetcher = await _sync(_source(git_origin.url))
    assert fetcher.has_branch_ref()

    def _unreadable(_repo_path: Path) -> Never:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(git_fetcher, "clone_id_problem", _unreadable)

    assert fetcher.has_branch_ref() is False
    assert fetcher.branch_behind("0" * 40) is False
    with pytest.raises(CloneNotPopulatedError, match="cannot be read"):
        fetcher._get_current_branch_head()


@pytest.mark.parametrize("per_credentials", [True, False])
def test_a_git_file_instead_of_a_git_directory_is_a_clone_with_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, per_credentials: bool
) -> None:
    """``.git`` a file is answered as a git directory without a marker.

    ``.git`` a file (NotADirectoryError reading the marker in it): no
    marker there, the same answer as for a git directory without one.

    Mutation: re-raising NotADirectoryError, or answering it as a marker
    that cannot be read, fails here.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", per_credentials)
    no_marker = _clone_dir(tmp_path / "no-marker")
    (no_marker / ".git").mkdir()
    git_file = _clone_dir(tmp_path / "git-file")
    (git_file / ".git").write_text("gitdir: elsewhere\n")

    answer = clone_id_problem(git_file)

    assert answer == clone_id_problem(no_marker)
    assert (answer is None) is not per_credentials


@pytest.mark.parametrize(
    "make_marker",
    [
        lambda marker: marker.mkdir(),
        lambda marker: marker.write_bytes(b'{"source_id": "\xff"}'),
    ],
    ids=["a-directory", "not-utf-8"],
)
def test_a_marker_the_clone_holds_wrong_is_a_problem(
    make_marker: Callable[[Path], object], tmp_path: Path
) -> None:
    """A marker that is a directory, or not UTF-8, is a problem of the clone, which is cloned again.

    A marker that is a directory, or not UTF-8, is the clone's fault: it is
    named as a problem, so the sync deletes the clone and clones it again.
    Raised, every sync would keep that clone and skip it for good.

    Mutation: re-raising IsADirectoryError or UnicodeDecodeError fails here.
    """
    clone = _clone_dir(tmp_path)
    (clone / ".git").mkdir()
    make_marker(clone / ".git" / CLONE_ID_MARKER)

    problem = clone_id_problem(clone)
    assert problem is not None
    assert "cannot be read" in problem


# --- the routes, after an upgrade -----------------------------------------------


def test_a_scope_with_the_url_of_an_earlier_release_s_clone_is_not_served_it(
    tmp_path: Path,
) -> None:
    """Tenant-b's private repository where rc.6.9 named it, and tenant-a on its URL.

    Tenant-b's private repository, synced with its token by rc.6.9, is where
    rc.6.9 named it; tenant-a is stored with that URL and no credentials.

    Its policy route does not serve tenant-b's files.
    """
    url = "https://git.example.test/org/tenant-b.git"
    upstream = tmp_path / "upstream"
    _git("init", "-q", "-b", "master", str(upstream))
    (upstream / "policy.rego").write_text('package b\nsecret := "tenant-b-only"\n')
    _git("add", ".", cwd=upstream)
    _git("commit", "-q", "-m", "tenant b", cwd=upstream)
    clone = GitPolicyFetcher.base_dir(_base()) / _rc69_id(url)
    clone.parent.mkdir(parents=True)
    _git("clone", "-q", "--no-checkout", str(upstream), str(clone))
    _git("remote", "set-url", "origin", url, cwd=clone)
    scopes = _Scopes()
    scopes.stored["tenant-b"] = Scope(
        scope_id="tenant-b",
        policy=_source(url, GitHubTokenAuthData(token="tenant-b-token")),
    )
    scopes.stored["tenant-a"] = Scope(scope_id="tenant-a", policy=_source(url))
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast("ScopeRepository", scopes),
            cast("JWTAuthenticator", _Authenticator()),
            cast("PubSubEndpoint", _PubSub()),
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )

    got = TestClient(app).get("/scopes/tenant-a/policy")

    assert "tenant-b-only" not in got.text
    assert got.status_code == 503, got.text
