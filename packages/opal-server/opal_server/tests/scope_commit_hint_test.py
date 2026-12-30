"""A refresh that names a commit fetches, unless the scope's own branch has that commit."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import Leader


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


@pytest.mark.asyncio
async def test_a_commit_that_only_another_branch_brought_is_fetched_and_told(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """A merge that fast-forwards: both branches are at one commit.

    Looked for in the whole clone, the commit is found, and nothing is fetched or told.
    """
    leader = Leader(
        tmp_path / "base",
        [git_scope("s", git_origin.url, "master"), git_scope("on-dev", git_origin.url, "dev")],
    )
    await leader.service.sync_scopes()
    del leader.clients.notices[:]
    merged = str(git_origin.repo.references["refs/heads/dev"].target)
    git_origin.repo.references["refs/heads/master"].set_target(merged)

    await leader.refresh("s", force_fetch=False, hinted_hash=merged)

    assert leader.clients.notices == [("s", merged)]


@pytest.mark.asyncio
async def test_a_commit_the_branch_has_is_not_fetched_again(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Compared with the branch's head alone, an older commit of it costs a fetch."""
    older = git_origin.commit()
    head = git_origin.commit()
    leader = Leader(tmp_path / "base", [git_scope("s", git_origin.url, "master")])
    await leader.service.sync_scopes()
    del leader.clients.notices[:]
    git_origin.commit()

    await leader.refresh("s", force_fetch=False, hinted_hash=head)
    await leader.refresh("s", force_fetch=False, hinted_hash=older)

    assert leader.clients.notices == [], "a fetch brought the commit pushed since"
