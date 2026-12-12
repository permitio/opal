"""A scope's branch is read from its remote-tracking ref,
refs/remotes/<remote>/<branch>, and nothing else of that name.

git reads ``origin/<branch>`` as refs/tags/origin/<branch> before
refs/remotes/origin/<branch>, so a tag of that name in the clone would be
served, and diffs and updates computed from it, instead of the branch's
head. A scope's clone and fetches bring no tags, so one gets there only
written in the clone (or by an earlier release, whose fetches brought the
tags that point into the history they fetched).
"""

from pathlib import Path

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    GitPolicyFetcher,
    PolicyFetcherCallbacks,
    RepoInterface,
)

_SIG = pygit2.Signature("t", "t@example.com")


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


def _fetcher(origin, branch: str = "dev") -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=origin.url, branch=branch, auth=NoAuthData()
    )
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", source, callbacks=_Updates()
    )


def _tag_in_clone(fetcher: GitPolicyFetcher, name: str, target: str) -> None:
    clone = pygit2.Repository(str(fetcher._repo_path))
    try:
        clone.references.create(f"refs/tags/{name}", target)
    finally:
        clone.free()


@pytest.mark.asyncio
async def test_a_tag_named_like_the_branch_is_not_served(git_origin):
    old = git_origin.repo.references["refs/heads/dev"].target
    fetcher = _fetcher(git_origin)
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    head = git_origin.commit("dev")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    _tag_in_clone(fetcher, "origin/dev", old)

    bundle = fetcher.make_bundle()

    assert bundle.hash == head
    assert fetcher._get_current_branch_head() == head


@pytest.mark.asyncio
async def test_a_tag_named_like_the_branch_in_the_repository_is_not_served(
    git_origin,
):
    """The tag is in the repository: neither the clone nor a fetch brings
    it."""
    old = git_origin.repo.references["refs/heads/dev"].target
    git_origin.repo.references.create("refs/tags/origin/dev", old)
    head = git_origin.commit("dev")
    fetcher = _fetcher(git_origin)

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    newer = git_origin.commit("dev")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    updates = fetcher.callbacks.updates
    assert [new for _, new in updates] == [head, newer]
    assert fetcher.make_bundle().hash == newer
    clone = pygit2.Repository(str(fetcher._repo_path))
    try:
        assert "refs/tags/origin/dev" not in clone.references
    finally:
        clone.free()


@pytest.mark.asyncio
async def test_a_branch_written_as_a_revision_expression_is_not_resolved(
    git_origin,
):
    """``dev~1`` names no ref: it is not read as the commit before dev's
    head."""
    git_origin.commit("dev")
    fetcher = _fetcher(git_origin, branch="dev~1")
    await _fetcher(git_origin).fetch_and_notify_on_changes(force_fetch=True)

    with pytest.raises(BranchHeadNotFoundError):
        fetcher._get_current_branch_head()
    clone = pygit2.Repository(str(fetcher._repo_path))
    try:
        assert RepoInterface.get_commit_hash(clone, "dev~1", "origin") is None
    finally:
        clone.free()
