"""A scope fetch stopped at SCOPES_GIT_MAX_CLONE_BYTES reached the remote and
failed there: the refreshes whose branches it carried fetch once more, in one
fetch, when the source's backoff allows, rather than each at once.

Refreshes come in while a fetch of the clone runs, and wait in its batch. The
next fetch carries all their branches, and git_cli stops it at the size limit
(CloneTooLargeError). Each refresh it carried would otherwise download again
for itself, up to the limit, before it is stopped.

Real git against a local origin (conftest's git_origin).
"""

import asyncio
import datetime
import shutil
import time
from typing import List

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import CloneTooLargeError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.service import ScopesService

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_WAIT = 10.0
_BACKOFF = 0.4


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


async def _until(condition) -> None:
    deadline = asyncio.get_running_loop().time() + _WAIT
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", _BACKOFF)
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 1000
    )
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.mark.asyncio
async def test_refreshes_a_fetch_stopped_at_the_size_limit_carried_fetch_once_more(
    git_origin, tmp_path, monkeypatch
):
    url = git_origin.url
    waiting = ("b1", "b2", "b3")
    for branch in waiting:
        git_origin.branch(branch)
    service = ScopesService(
        base_dir=tmp_path / "base",
        scopes=_Scopes(
            [Scope(scope_id=f"s-{b}", policy=_source(url, b)) for b in ("master",)]
            + [Scope(scope_id=f"s-{b}", policy=_source(url, b)) for b in waiting]
        ),
        pubsub_endpoint=_PubSub(),
    )
    await service.sync_scope(scope_id="s-master")

    started: List[float] = []
    entered, release = asyncio.Event(), asyncio.Event()
    real = git_fetcher.cli_fetch

    async def _fetch(*args, **kwargs):
        index = len(started)
        started.append(time.monotonic())
        if index == 0:
            entered.set()
            await release.wait()
        if index == 1:
            kwargs["on_gone"](False)
            raise CloneTooLargeError(
                "git downloaded past SCOPES_GIT_MAX_CLONE_BYTES, and was stopped"
            )
        return await real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_fetch", _fetch)

    def _refresh(branch: str):
        return asyncio.create_task(
            service.sync_scope(
                scope_id=f"s-{branch}",
                force_fetch=True,
                req_time=datetime.datetime.now(),
            )
        )

    first = _refresh("master")
    await asyncio.wait_for(entered.wait(), _WAIT)
    rest = [_refresh(branch) for branch in waiting]
    source_id = GitPolicyFetcher.source_id(_source(url, "master"))
    await _until(
        lambda: (
            set(GitPolicyFetcher.pending_branches.get(source_id, {})) == set(waiting)
        )
    )
    release.set()
    await asyncio.wait_for(asyncio.gather(first, *rest), _WAIT)

    assert len(started) == 3, "each refresh the stopped fetch carried fetched again"
    assert started[2] - started[1] >= _BACKOFF / 2
