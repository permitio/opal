"""A scope's branch is read from its remote-tracking ref, and nothing else of that name.

That ref is refs/remotes/<remote>/<branch>. git reads ``origin/<branch>`` as
refs/tags/origin/<branch> before refs/remotes/origin/<branch>, so a tag of that name in the clone
would be served, and diffs and updates computed from it, instead of the branch's head. A scope's
clone and fetches bring no tags, so one gets there only written in the clone (or by an earlier
release, whose fetches brought the tags that point into the history they fetched).

Each scope keeps the head it was last given in a branch of its own in the
clone: refs/heads/scopes/<scope id>, or, for a scope id that cannot be in a
ref name, refs/heads/scopes-hex/<the id's hex>. The two forms never name the
same branch, so no scope reads another's last head (scope ``a~b`` and scope
``617e62``, the hex of ``a~b``, shared ``scopes/617e62``).
"""

from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    GitPolicyFetcher,
    RepoInterface,
)
from opal_server.tests.git_clone import RecordedUpdates as _Updates
from opal_server.tests.git_clone import fresh_fetcher_state

if TYPE_CHECKING:
    from opal_server.tests.conftest import GitOrigin

_SIG = pygit2.Signature("t", "t@example.com")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))


def _fetcher(origin: GitOrigin, branch: str = "dev", scope_id: str = "scope-1") -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=origin.url, branch=branch, auth=NoAuthData()
    )
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), scope_id, source, callbacks=_Updates()
    )


@pytest.mark.asyncio
async def test_a_tag_named_like_the_branch_in_the_repository_is_not_served(
    git_origin: GitOrigin,
) -> None:
    """The tag is in the repository: neither the clone nor a fetch brings it."""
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
    git_origin: GitOrigin,
) -> None:
    """``dev~1`` names no ref: it is not read as the commit before dev's head."""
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


@pytest.mark.parametrize(
    ("scope_id", "name"),
    [
        ("acme", "scopes/acme"),
        ("a~b", "scopes-hex/617e62"),
        ("617e62", "scopes/617e62"),
        ("x..y", "scopes-hex/782e2e79"),
    ],
)
def test_a_scope_s_branch_name(scope_id: str, name: str, git_origin: GitOrigin) -> None:
    assert _fetcher(git_origin, scope_id=scope_id).local_branch_name == name


@pytest.mark.asyncio
async def test_a_scope_whose_id_is_another_s_hex_keeps_its_own_head(git_origin: GitOrigin) -> None:
    plain = _fetcher(git_origin, "feature/x", scope_id="617e62")
    odd = _fetcher(git_origin, scope_id="a~b")
    base = str(git_origin.repo.references["refs/heads/feature/x"].target)
    dev = str(git_origin.repo.references["refs/heads/dev"].target)

    for _ in range(2):
        await plain.fetch_and_notify_on_changes(force_fetch=True)
        await odd.fetch_and_notify_on_changes(force_fetch=True)

    assert plain.callbacks.updates == [(None, base), (base, base)]
    assert odd.callbacks.updates == [(None, dev), (dev, dev)]
