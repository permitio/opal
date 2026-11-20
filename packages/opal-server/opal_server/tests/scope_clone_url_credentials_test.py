"""A source URL's credentials are not written into the clone's .git/config.

A clone's remote keeps the source's URL without its password, and, for
an http(s) URL, without its user, which can be a token. The credentials
reach git from the stored scope, as a scope's token does (the git
command line's credential helper), whichever backend the server uses: an
http(s) source with a user or password in its URL is fetched with git. A
clone made before keeps working, and loses the credentials in its config
at its next fetch.
"""

import base64
from pathlib import Path

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.git_cli import stored_remote_url
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

pytestmark = pytest.mark.fetch_backend("both")


class _Updates(PolicyFetcherCallbacks):
    def __init__(self):
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _fetcher(url: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", source, callbacks=_Updates()
    )


def _config_url(clone: Path) -> str:
    repo = pygit2.Repository(str(clone))
    try:
        return repo.remotes["origin"].url
    finally:
        repo.free()


@pytest.mark.parametrize(
    "url, stored",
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
def test_the_url_a_clone_keeps(url, stored):
    assert stored_remote_url(url) == stored


@pytest.mark.parametrize("userinfo", ["alice:s3cret", "tok3n"])
@pytest.mark.asyncio
async def test_a_clone_keeps_no_credential_of_its_url_and_still_fetches(
    userinfo, fetch_backend, git_http, make_origin
):
    origin = make_origin(git_http.root / "repo.git")
    user, _, password = userinfo.partition(":")
    git_http.authorization = _basic(user, password)
    url = git_http.url("repo.git", userinfo=userinfo)
    fetcher = _fetcher(url)

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    head = origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetcher.callbacks.updates[-1][1] == head
    config = (fetcher._repo_path / ".git" / "config").read_text()
    assert "s3cret" not in config and "tok3n" not in config
    assert _config_url(fetcher._repo_path) == git_http.url("repo.git")


@pytest.mark.asyncio
async def test_a_clone_made_with_the_credentials_in_its_config_loses_them(
    fetch_backend, git_http, make_origin
):
    origin = make_origin(git_http.root / "repo.git")
    git_http.authorization = _basic("alice", "s3cret")
    url = git_http.url("repo.git", userinfo="alice:s3cret")
    fetcher = _fetcher(url)
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    repo = pygit2.Repository(str(fetcher._repo_path))
    repo.remotes.set_url("origin", url)
    repo.free()
    GitPolicyFetcher.forget_repo(str(fetcher._repo_path))
    head = origin.commit("master")

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetcher.callbacks.updates[-1][1] == head
    assert _config_url(fetcher._repo_path) == git_http.url("repo.git")


def test_a_clone_whose_config_cannot_be_written_keeps_its_url_until_the_next_try():
    """A clone whose config another git is writing (its config.lock held)
    keeps the URL with its credentials for now: a WARNING names the clone and
    not the credentials, and the next try, once the lock is gone, takes them
    out."""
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
    assert str(fetcher._repo_path) in warnings[0] and "s3cret" not in warnings[0]
    assert _config_url(fetcher._repo_path) == url
    lock.unlink()
    fetcher._forget_url_credentials()
    assert _config_url(fetcher._repo_path) == "https://git.example.test/r.git"
