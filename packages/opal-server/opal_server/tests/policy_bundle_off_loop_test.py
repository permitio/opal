"""``GET /policy`` reads the policy repo's clone off the event loop.

A bundle is built by reading every policy file of the repo through git
processes. On the event loop that stalls every request the worker serves, and
the keepalives of its websockets, for as long as the repo is large.

Each request reads the clone through a git.Repo of its own, so that requests
for one bundle can read it at the same time, and closes it only once nothing
reads it any more.
"""

import asyncio
import itertools
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import git
import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_server.config import opal_server_config
from opal_server.policy.bundles import api as bundles_api

AUTHOR = git.Actor("test", "test@example.com")
# Reached only when the code under test is wrong.
_GIVE_UP_SECONDS = 10


def _commit(repo: git.Repo, relpath: str, contents: str) -> str:
    assert repo.working_tree_dir is not None
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    return repo.index.commit(f"update {relpath}", author=AUTHOR, committer=AUTHOR).hexsha


@pytest.fixture
def first_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The first of the two commits of the policy repo, at the configured location."""
    clone = tmp_path / "regoclone" / "opal_repo_clone"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(clone.parent))
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", clone.name)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    with git.Repo.init(clone) as repo:
        first = _commit(repo, "root.rego", "package root\n")
        _commit(repo, "team/team.rego", "package team\n")
    return first


@pytest_asyncio.fixture
async def client(first_commit: str) -> AsyncIterator[httpx2.AsyncClient]:
    """A client of the route, which runs on the test's event loop."""
    del first_commit  # requested for its repo at the configured location
    app = FastAPI()
    app.include_router(bundles_api.router)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://opal") as http:
        yield http


def _module_paths(response: httpx2.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return sorted(module["path"] for module in response.json()["policy_modules"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "modules"),
    [
        ({}, ["root.rego", "team/team.rego"]),
        ({"path": "team"}, ["team/team.rego"]),
        ({"base_hash": "first"}, ["team/team.rego"]),
    ],
    ids=["full", "path", "diff"],
)
async def test_the_repo_is_never_read_on_the_event_loop(
    client: httpx2.AsyncClient,
    first_commit: str,
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, str],
    modules: list[str],
) -> None:
    """Neither for the bundle, nor to look up the paths the request names."""
    init = CommitViewer.__init__
    threads: list[int] = []

    def _view(self: CommitViewer, *args: Any, **kwargs: Any) -> None:
        threads.append(threading.get_ident())
        init(self, *args, **kwargs)

    monkeypatch.setattr(CommitViewer, "__init__", _view)
    if "base_hash" in params:
        params = {"base_hash": first_commit}

    response = await client.get("/policy", params=params)

    assert _module_paths(response) == modules
    assert threads
    assert threading.get_ident() not in threads, "read on the event loop"


@pytest.mark.asyncio
async def test_two_requests_read_the_repo_at_the_same_time_each_through_its_own(
    client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    init = CommitViewer.__init__
    both_reading = threading.Barrier(2)
    repos: list[git.Repo] = []

    def _view(self: CommitViewer, commit: git.Commit) -> None:
        both_reading.wait(_GIVE_UP_SECONDS)
        repos.append(commit.repo)
        init(self, commit)

    monkeypatch.setattr(CommitViewer, "__init__", _view)

    responses = await asyncio.gather(client.get("/policy"), client.get("/policy"))

    for response in responses:
        assert _module_paths(response) == ["root.rego", "team/team.rego"]
    assert len({id(repo) for repo in repos}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck_read", [1, 2], ids=["paths", "bundle"])
async def test_a_cancelled_request_closes_the_repo_once_nothing_reads_it(
    client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch, stuck_read: int
) -> None:
    """A cancel does not stop the thread that reads the repo."""
    events: list[str] = []
    reading, read_on = threading.Event(), threading.Event()
    reads = itertools.count(1)
    init = CommitViewer.__init__

    class _Recorded(git.Repo):
        @override
        def close(self) -> None:
            events.append("closed")
            super().close()

    def _view(self: CommitViewer, commit: git.Commit) -> None:
        if next(reads) == stuck_read:
            reading.set()
            read_on.wait(_GIVE_UP_SECONDS)
            events.append("read")
        init(self, commit)

    monkeypatch.setattr(bundles_api, "Repo", _Recorded)
    monkeypatch.setattr(CommitViewer, "__init__", _view)
    request = asyncio.create_task(client.get("/policy"))
    assert await asyncio.to_thread(reading.wait, _GIVE_UP_SECONDS)

    request.cancel()
    for _ in range(50):  # the turns of the loop that closing the repo at once would take
        await asyncio.sleep(0)
    read_on.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert events == ["read", "closed"]
