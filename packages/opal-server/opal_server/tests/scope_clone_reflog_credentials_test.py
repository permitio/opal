"""A clone an earlier release made from a URL with a token in it keeps the
token nowhere once a sync has taken it out of the clone's config.

Earlier releases cloned such a URL with libgit2, which writes ``clone: from
<the URL>`` into the clone's reflogs as well as the URL into its config. The
sync that rewrites the remote URL without its credentials also removes the
clone's reflogs (OPAL reads none, and clones made now have them off) and
turns them off. With SCOPES_GIT_CLONE_PER_CREDENTIALS on, such a clone, which
has no CLONE_ID_MARKER, is cloned again anyway; with it off it is kept.
"""

import base64
import os
import time
from pathlib import Path

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.tests.git_clone import git_clone

_TOKEN = "ghp_reflogTOKENvalue0123"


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


def _files_with_token(root: Path):
    hits = []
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
    """A clone of ``url`` as earlier releases made it with libgit2: the URL,
    token and all, in its config and in the ``clone: from`` of its reflogs
    (git writes the URL there without its credentials)."""
    git_clone(url, clone)
    without = url.replace(f"x-access-token:{_TOKEN}@", "")
    for log in (clone / ".git" / "logs").rglob("*"):
        if log.is_file():
            log.write_text(log.read_text().replace(without, url))


@pytest.mark.parametrize("per_credentials", [False, True])
@pytest.mark.asyncio
async def test_an_earlier_release_s_clone_keeps_no_token_after_a_sync(
    per_credentials, git_http, make_origin, monkeypatch
):
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", per_credentials
    )
    origin = make_origin(git_http.root / "repo.git")
    git_http.authorization = (
        "Basic " + base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()
    )
    url = git_http.url("repo.git", userinfo=f"x-access-token:{_TOKEN}")
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )
    clone = GitPolicyFetcher.repo_clone_path(Path(opal_server_config.BASE_DIR), source)
    clone.parent.mkdir(parents=True)
    _clone_as_libgit2_did(url, clone)
    assert ".git/config" in _files_with_token(clone)  # the premise
    assert any(hit.startswith(".git/logs/") for hit in _files_with_token(clone))
    head = origin.commit("master")
    fetcher = GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "s", source, callbacks=_Updates()
    )

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert fetcher.callbacks.updates[0][1] == head
    # The reflogs set aside are removed on a thread of their own.
    deadline = time.monotonic() + 10
    while _files_with_token(clone) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _files_with_token(clone) == []
    repo = pygit2.Repository(str(clone))
    try:
        assert repo.config.get_bool("core.logAllRefUpdates") is False
    finally:
        repo.free()
