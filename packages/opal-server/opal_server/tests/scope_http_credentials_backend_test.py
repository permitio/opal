"""An http(s) scope source with credentials is fetched with the git command
line, whatever SCOPES_GIT_FETCH_WITH_CLI says.

git asks its credential helper per protocol, host and port, and the
helper answers only for the source's own. A source without credentials,
and an SSH source, are fetched as SCOPES_GIT_FETCH_WITH_CLI says.
"""

import base64
from pathlib import Path

import pytest
from opal_common.logger import logger
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    UserPassAuthData,
)
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, validate_git_cli_settings
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

_AUTHS = {
    "token": (GitHubTokenAuthData(token="the-token"), ("git", "the-token")),
    "userpass": (
        UserPassAuthData(username="the-user", password="the-password"),
        ("the-user", "the-password"),
    ),
}


class _Updates(PolicyFetcherCallbacks):
    def __init__(self):
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_WITH_CLI", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)


@pytest.fixture
def libgit2_clones(monkeypatch):
    """The URLs libgit2 was asked to clone."""
    urls = []
    real = git_fetcher_module.clone_repository

    def _recording(url, *args, **kwargs):
        urls.append(url)
        return real(url, *args, **kwargs)

    monkeypatch.setattr(git_fetcher_module, "clone_repository", _recording)
    return urls


async def _sync(source: GitPolicyScopeSource) -> GitPolicyFetcher:
    fetcher = GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", source, callbacks=_Updates()
    )
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    return fetcher


def _source(url: str, auth) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch="master", auth=auth)


@pytest.mark.parametrize("auth", sorted(_AUTHS))
@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.asyncio
async def test_a_redirect_to_another_port_of_the_host_gets_no_credentials(
    op, auth, git_http, make_git_http, make_origin, tmp_path
):
    """The source's server redirects to another port of its host, whose
    server asks for credentials: it never gets them, on a clone and on a
    fetch of a clone made before. The clone fails, logged; the fetch fails
    with git's error, which the sync's caller logs."""
    origin = make_origin(git_http.root / "repo.git")
    data, (user, password) = _AUTHS[auth]
    source = _source(git_http.url("repo.git"), data)
    if op == "fetch":
        first = await _sync(source)
        assert first.callbacks.updates
        origin.commit("master")
    other = make_git_http(tmp_path / "other")
    make_origin(other.root / "repo.git")
    git_http.redirect_to = f"http://127.0.0.1:{other.server_address[1]}"
    other.authorization = _basic(user, password)

    if op == "fetch":
        with pytest.raises(GitCliError, match="could not read Username"):
            await _sync(source)
    else:
        await _sync(source)

    assert other.requests
    assert {h.get("Authorization") for _, _, h in other.requests} == {None}


@pytest.mark.parametrize("auth", sorted(_AUTHS))
@pytest.mark.asyncio
async def test_a_source_with_credentials_is_cloned_by_git_and_served(
    auth, git_http, make_origin, libgit2_clones
):
    """With SCOPES_GIT_FETCH_WITH_CLI off, git clones and fetches it, with its
    credentials, and the scope gets its head."""
    origin = make_origin(git_http.root / "repo.git")
    data, (user, password) = _AUTHS[auth]
    git_http.authorization = _basic(user, password)
    source = _source(git_http.url("repo.git"), data)

    first = await _sync(source)
    head = origin.commit("master")
    second = await _sync(source)

    assert libgit2_clones == []
    assert first.callbacks.updates
    assert second.callbacks.updates[-1][1] == head


@pytest.mark.asyncio
async def test_a_source_without_credentials_is_cloned_by_libgit2(
    git_http, make_origin, libgit2_clones
):
    make_origin(git_http.root / "repo.git")
    source = _source(git_http.url("repo.git"), NoAuthData())

    fetcher = await _sync(source)

    assert libgit2_clones == [source.url]
    assert fetcher.callbacks.updates


@pytest.mark.parametrize("auth", sorted(_AUTHS))
@pytest.mark.asyncio
async def test_a_libgit2_clone_of_a_source_with_credentials_is_fetched_by_git(
    auth, git_http, make_origin
):
    """A clone libgit2 made before the upgrade is kept, and fetched by git."""
    origin = make_origin(git_http.root / "repo.git")
    data, (user, password) = _AUTHS[auth]
    git_http.authorization = _basic(user, password)
    source = _source(git_http.url("repo.git"), data)
    clone = GitPolicyFetcher.repo_clone_path(Path(opal_server_config.BASE_DIR), source)
    clone.parent.mkdir(parents=True)
    git_fetcher_module.clone_repository(
        source.url,
        str(clone),
        callbacks=git_fetcher_module.GitCallback(source),
    ).free()
    git_http.requests.clear()
    head = origin.commit("master")

    fetcher = await _sync(source)

    assert fetcher.callbacks.updates[-1][1] == head
    agents = {h.get("User-Agent", "") for _, _, h in git_http.requests}
    assert agents and all(agent.startswith("git/") for agent in agents), agents


@pytest.mark.parametrize("scopes", [True, False], ids=["scopes", "no-scopes"])
@pytest.mark.parametrize("git", [True, False], ids=["git", "no-git"])
def test_without_git_a_scopes_server_says_which_sources_fail(
    scopes, git, tmp_path, monkeypatch
):
    """With SCOPES_GIT_FETCH_WITH_CLI off the server starts without git, as
    before, but in scopes mode logs an ERROR naming the sources that need
    it."""
    monkeypatch.setattr(opal_server_config, "SCOPES", scopes)
    if not git:
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    errors = []
    sink = logger.add(lambda m: errors.append(m.record["message"]), level="ERROR")
    try:
        validate_git_cli_settings()
    finally:
        logger.remove(sink)

    named = [e for e in errors if "with a token or a user and password" in e]
    assert len(named) == (1 if scopes and not git else 0), errors
    if named:
        assert "no git on PATH" in named[0]
