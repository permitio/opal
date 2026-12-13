"""A scope clone's id marker that the server cannot read for a reason of its
own (too many open files, a permission, an I/O error) says nothing of the
clone: the serving calls answer as for a clone they cannot use yet, and a sync
keeps the clone for the next one rather than deleting and cloning it again.

git_cli.clone_id_problem raises such an OSError rather than naming a problem
with the clone; these tests stand in for it raising one.

Real git against a local origin (conftest's git_origin).
"""

import errno
import shutil

import pytest
import pytest_asyncio
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import CloneNotPopulatedError, GitPolicyFetcher

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest_asyncio.fixture
async def cloned(git_origin, tmp_path, monkeypatch):
    """A scope's clone, made; from then on its id marker cannot be read."""
    source = GitPolicyScopeSource(
        source_type="git", url=git_origin.url, branch="master", auth=NoAuthData()
    )
    fetcher = GitPolicyFetcher(tmp_path / "base", "s", source)
    await fetcher.fetch_and_notify_on_changes()
    assert fetcher.has_branch_ref()

    def _unreadable(repo_path):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(git_fetcher, "clone_id_problem", _unreadable)
    return fetcher


@pytest.mark.asyncio
async def test_serving_answers_as_for_a_clone_it_cannot_use_yet(cloned):
    assert cloned.has_branch_ref() is False
    assert cloned.branch_behind("0" * 40) is False
    with pytest.raises(CloneNotPopulatedError, match="cannot be read"):
        cloned._get_current_branch_head()


@pytest.mark.asyncio
async def test_a_sync_keeps_the_clone(cloned, monkeypatch):
    deleted = []
    monkeypatch.setattr(
        git_fetcher, "_rmtree_unless_locked", lambda path: deleted.append(path)
    )

    await cloned.fetch_and_notify_on_changes(force_fetch=True)

    assert deleted == []
    assert (cloned._repo_path / ".git").is_dir()
