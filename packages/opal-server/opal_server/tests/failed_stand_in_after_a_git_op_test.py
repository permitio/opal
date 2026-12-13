"""A refresh that waited for a git op on its clone, and whose fetch another
refresh's fetch then stood in for and failed at the remote, fetches once more
when the source's backoff allows.

Two refreshes come in while a git op runs on the clone: both skip and wait for
it. Once it ends, the first to take the clone's lock fetches both branches,
and the remote refuses that fetch. The other refresh does not fetch for
itself (a fetch that started after its request asked for its branch), so
without a retry its scope would stay on its old head until its next refresh.

Real git against a local ``git http-backend`` (conftest's git_http).
"""

import asyncio
import datetime
import shutil
from pathlib import Path
from typing import Dict

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    _mark_git_op_done,
    _mark_git_op_started,
)
from opal_server.scopes.service import ScopesService

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_WAIT = 10.0


class _Scopes:
    def __init__(self, scopes) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        return self.scopes[scope_id]

    async def all(self):
        return list(self.scopes.values())


class _PubSub:
    async def publish(self, topics, data=None):
        pass


def _source(url: str, branch: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch=branch, auth=NoAuthData()
    )


def _scope_heads(clone: Path) -> Dict[str, str]:
    """Scope id -> the head its last change check told its clients."""
    repo = pygit2.Repository(str(clone))
    try:
        prefix = "refs/heads/scopes/"
        return {
            name[len(prefix) :]: str(repo.references[name].target)
            for name in repo.references
            if name.startswith(prefix)
        }
    finally:
        repo.free()


async def _until(condition) -> None:
    deadline = asyncio.get_running_loop().time() + _WAIT
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.2)
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 1000
    )
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    monkeypatch.setattr(git_fetcher, "_op_gone_waiters", {})
    monkeypatch.setattr(git_fetcher, "_git_op_bounds", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.mark.asyncio
async def test_a_refresh_that_waited_for_a_git_op_retries_its_failed_stand_in(
    tmp_path, git_http, make_origin, monkeypatch
):
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    branches = ("b1", "b2")
    scopes = [
        Scope(scope_id=f"s-{b}", policy=_source(url, b)) for b in ("master", *branches)
    ]
    service = ScopesService(
        base_dir=tmp_path / "base", scopes=_Scopes(scopes), pubsub_endpoint=_PubSub()
    )
    for branch in branches:
        origin.branch(branch)
    await service.sync_scope(scope_id="s-master")
    pushed = {branch: origin.commit(branch) for branch in branches}

    fetches = []
    real = git_fetcher.cli_fetch

    async def _fetch(*args, **kwargs):
        fetches.append(kwargs)
        git_http.error = "refused for the test" if len(fetches) == 1 else None
        try:
            return await real(*args, **kwargs)
        finally:
            git_http.error = None

    monkeypatch.setattr(git_fetcher, "cli_fetch", _fetch)
    source_id = GitPolicyFetcher.source_id(_source(url, "master"))
    _mark_git_op_started(source_id)
    try:
        refreshes = [
            asyncio.create_task(
                service.sync_scope(
                    scope_id=f"s-{b}",
                    force_fetch=True,
                    req_time=datetime.datetime.now(),
                )
            )
            for b in branches
        ]
        await _until(lambda: len(git_fetcher._op_gone_waiters.get(source_id, [])) == 2)
    finally:
        _mark_git_op_done(source_id)
    await asyncio.wait_for(asyncio.gather(*refreshes), _WAIT)

    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", _source(url, "master"))
    heads = _scope_heads(clone)
    assert len(fetches) == 2, "the refresh whose stand-in failed did not fetch again"
    assert [b for b in branches if heads.get(f"s-{b}") == pushed[b]], (
        "neither scope got its new commit"
    )
