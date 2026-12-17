"""A source URL's credentials are not written into the clone's .git/config.

A clone's remote keeps the source's URL without its password, and, for
an http(s) URL, without its user, which can be a token. The credentials
reach git from the stored scope, as a scope's token does (git's
credential helper). A clone made before keeps working, and loses the
credentials in its config at its next fetch.

Earlier releases cloned with libgit2, which writes ``clone: from <the URL>``
into the clone's reflogs as well as the URL into its config. The sync that
rewrites the remote URL without its credentials also removes the clone's
reflogs (OPAL reads none, and clones made now have them off) and turns them
off. With SCOPES_GIT_CLONE_PER_CREDENTIALS on, such a clone, which has no
CLONE_ID_MARKER, is cloned again anyway; with it off it is kept.
"""

import base64
import os
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
import pytest
from opal_common.git_utils.url_credentials import stored_remote_url
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.git_clone import RecordedUpdates as _Updates
from opal_server.tests.git_clone import fresh_fetcher_state, git_clone, updates_of
from opal_server.tests.scope_policy_clone_wait_test import until

if TYPE_CHECKING:
    from collections.abc import Callable

    from opal_server.tests.conftest import GitHttpServer, GitOrigin

_TOKEN = "ghp_reflogTOKENvalue0123"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _fetcher(url: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=NoAuthData())
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", source, callbacks=_Updates()
    )


def _config_url(clone: Path) -> str | None:
    repo = pygit2.Repository(str(clone))
    try:
        return repo.remotes["origin"].url
    finally:
        repo.free()


def _files_with_token(root: Path) -> list[str]:
    hits: list[str] = []
    for directory, _, names in os.walk(root):
        for name in names:
            path = Path(directory) / name
            try:
                if _TOKEN.encode() in path.read_bytes():
                    hits.append(str(path.relative_to(root)))
            except OSError:
                pass
    return sorted(hits)


def _clone_as_libgit2_did(url: str, clone: Path) -> None:
    """A clone of ``url`` as earlier releases made it with libgit2, credentials in its config.

    The URL, token and all, is in its config and in the ``clone: from`` of its
    reflogs (git writes the URL there without its credentials).
    """
    git_clone(url, clone)
    without = url.replace(f"x-access-token:{_TOKEN}@", "")
    for log in (clone / ".git" / "logs").rglob("*"):
        if log.is_file():
            log.write_text(log.read_text().replace(without, url))


@pytest.mark.parametrize(
    ("url", "stored"),
    [
        (
            "https://alice:s3cret@git.example.test/r.git",
            "https://git.example.test/r.git",
        ),
        ("https://tok3n@git.example.test/r.git", "https://git.example.test/r.git"),
        (
            "http://alice:s3cret@git.example.test:8080/r.git",
            "http://git.example.test:8080/r.git",
        ),
        ("ssh://git:s3cret@git.example.test/r.git", "ssh://git@git.example.test/r.git"),
        ("ssh://git@git.example.test/r.git", "ssh://git@git.example.test/r.git"),
        ("git@git.example.test:org/r.git", "git@git.example.test:org/r.git"),
        ("https://git.example.test/r.git", "https://git.example.test/r.git"),
    ],
)
def test_the_url_a_clone_keeps(url: str, stored: str) -> None:
    assert stored_remote_url(url) == stored


@pytest.mark.parametrize("userinfo", ["alice:s3cret", "tok3n"])
@pytest.mark.asyncio
async def test_a_clone_keeps_no_credential_of_its_url_and_still_fetches(
    userinfo: str, git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]
) -> None:
    origin = make_origin(git_http.root / "repo.git")
    user, _, password = userinfo.partition(":")
    git_http.authorization = _basic(user, password)
    url = git_http.url("repo.git", userinfo=userinfo)
    fetcher = _fetcher(url)

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    head = origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert updates_of(fetcher)[-1][1] == head
    config = (fetcher._repo_path / ".git" / "config").read_text()
    assert "s3cret" not in config
    assert "tok3n" not in config
    assert _config_url(fetcher._repo_path) == git_http.url("repo.git")


@pytest.mark.parametrize("per_credentials", [False, True])
@pytest.mark.asyncio
async def test_an_earlier_release_s_clone_keeps_no_token_after_a_sync(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    per_credentials: bool,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", per_credentials)
    origin = make_origin(git_http.root / "repo.git")
    git_http.authorization = _basic("x-access-token", _TOKEN)
    url = git_http.url("repo.git", userinfo=f"x-access-token:{_TOKEN}")
    fetcher = _fetcher(url)
    clone = fetcher._repo_path
    clone.parent.mkdir(parents=True)
    _clone_as_libgit2_did(url, clone)
    assert ".git/config" in _files_with_token(clone)  # the premise
    assert any(hit.startswith(".git/logs/") for hit in _files_with_token(clone))
    head = origin.commit("master")

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert updates_of(fetcher)[0][1] == head
    assert _config_url(clone) == git_http.url("repo.git")
    # The reflogs set aside are removed on a thread of their own.
    await until(lambda: _files_with_token(clone) == [])
    repo = pygit2.Repository(str(clone))
    try:
        assert repo.config.get_bool("core.logAllRefUpdates") is False
    finally:
        repo.free()


def test_a_clone_whose_config_cannot_be_written_keeps_its_url_until_the_next_try() -> None:
    """A clone whose config is locked keeps its URL's credentials until the next try.

    A clone whose config another git is writing (its config.lock held)
    keeps the URL with its credentials for now: a WARNING names the clone and
    not the credentials, and the next try, once the lock is gone, takes them
    out.
    """
    url = "https://alice:s3cret@git.example.test/r.git"
    fetcher = _fetcher(url)
    repo = pygit2.init_repository(str(fetcher._repo_path))
    repo.remotes.create("origin", url)
    repo.free()
    lock = fetcher._repo_path / ".git" / "config.lock"
    lock.touch()

    with capture_records() as logs:
        fetcher._forget_url_credentials()

    warnings = [r["message"] for r in logs.emitted if r["level"].name == "WARNING"]
    assert len(warnings) == 1, warnings
    assert str(fetcher._repo_path) in warnings[0]
    assert "s3cret" not in warnings[0]
    assert _config_url(fetcher._repo_path) == url
    lock.unlink()
    fetcher._forget_url_credentials()
    assert _config_url(fetcher._repo_path) == "https://git.example.test/r.git"
