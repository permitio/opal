"""``GET /policy`` reads the policy repo's clone off the event loop.

A bundle is built by reading every policy file of the repo through git
processes. On the event loop that stalls every request the worker serves, and
the keepalives of its websockets, for as long as the repo is large.

Each request finds which bundle it wants through a git.Repo of its own, so
that requests can read the clone at the same time, and closes it only once
nothing reads it any more. Requests for the same bundle at the same time then
share one build of it, which reads the clone through a git.Repo of its own: a
request that is cancelled leaves it to the others. A worker reads the clone for
a few requests and builds at once, and the others wait: each open git.Repo holds
git processes, their pipes and a thread.
"""

import asyncio
import itertools
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable, Iterator
from pathlib import Path
from typing import Any, override

import git
import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from opal_common.git_utils.bundle_maker import BundleMaker
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import loop_turns
from opal_server.config import opal_server_config
from opal_server.policy.bundles import api as bundles_api
from opal_server.policy_refusals import RefusalLog
from opal_server.shared_builds import SharedBuilds
from starlette.types import ASGIApp, Message, Receive, Scope, Send

AUTHOR = git.Actor("test", "test@example.com")
# Reached only when the code under test is wrong.
_GIVE_UP_SECONDS = 30


def _commit(repo: git.Repo, relpath: str, contents: bytes) -> str:
    assert repo.working_tree_dir is not None
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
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
        first = _commit(repo, "root.rego", b"package root\n")
        _commit(repo, "team/team.rego", b"package team\n")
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
async def test_two_requests_check_their_paths_at_the_same_time_each_through_its_own(
    client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    init = CommitViewer.__init__
    both_checking = threading.Barrier(2)
    # The first two views are the two requests' checks of their paths: a
    # build starts once a request has checked them.
    views = itertools.count(1)
    repos: list[git.Repo] = []

    def _view(self: CommitViewer, commit: git.Commit) -> None:
        if next(views) <= 2:
            both_checking.wait(_GIVE_UP_SECONDS)
            repos.append(commit.repo)
        init(self, commit)

    monkeypatch.setattr(CommitViewer, "__init__", _view)

    responses = await asyncio.gather(client.get("/policy"), client.get("/policy"))

    for response in responses:
        assert _module_paths(response) == ["root.rego", "team/team.rego"]
    assert len({id(repo) for repo in repos}) == 2


class _Joined[K: Hashable, T](SharedBuilds[K, T]):
    """SharedBuilds that counts the requests that have joined a build, or started one."""

    def __init__(self, what: str) -> None:
        super().__init__(what)
        self.joined = 0

    @override
    async def run(self, key: K, build: Callable[[], Awaitable[T]]) -> T:
        # SharedBuilds.run joins before it first waits: in this step of the loop.
        self.joined += 1
        return await super().run(key, build)


class _Builds:
    """The bundles BundleMaker makes, each held until ``go`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[str] = []
        self.go = threading.Event()
        self.fail_with: Exception | None = None
        self._lock = threading.Lock()
        self._shared: _Joined[bundles_api._PolicyBuild, PolicyBundle] = _Joined("policy bundle")
        make_bundle = BundleMaker.make_bundle
        make_diff_bundle = BundleMaker.make_diff_bundle

        def made(kind: str) -> None:
            with self._lock:
                self.made.append(kind)
            assert self.go.wait(_GIVE_UP_SECONDS)
            if self.fail_with is not None:
                raise self.fail_with

        def full(maker: BundleMaker, commit: git.Commit) -> PolicyBundle:
            made("full")
            return make_bundle(maker, commit)

        def diff(maker: BundleMaker, old: git.Commit, new: git.Commit) -> PolicyBundle:
            made("diff")
            return make_diff_bundle(maker, old, new)

        monkeypatch.setattr(BundleMaker, "make_bundle", full)
        monkeypatch.setattr(BundleMaker, "make_diff_bundle", diff)
        monkeypatch.setattr(bundles_api, "_policy_builds", self._shared)

    async def all_waiting(self, count: int) -> None:
        """Wait until ``count`` requests wait for their builds."""
        await _until(lambda: self._shared.joined >= count)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Builds]:
    """The route's builds, held until the test lets them go, or ends."""
    held = _Builds(monkeypatch)
    yield held
    held.go.set()


@pytest.mark.asyncio
async def test_requests_for_one_bundle_at_once_share_one_build(
    client: httpx2.AsyncClient, builds: _Builds
) -> None:
    """One build for all the clients a worker tells of an update at once.

    Each gets the bytes a request alone gets.

    Mutation: building for each request builds once per request.
    """
    count = 3 * bundles_api._MAX_CLONE_READERS
    requests = [asyncio.create_task(client.get("/policy")) for _ in range(count)]
    await builds.all_waiting(count)
    builds.go.set()
    responses = await asyncio.gather(*requests)
    alone = await client.get("/policy")

    assert builds.made == ["full", "full"]
    assert _module_paths(alone) == ["root.rego", "team/team.rego"]
    assert {response.content for response in responses} == {alone.content}


@pytest.mark.asyncio
async def test_requests_for_different_bundles_at_once_get_each_its_own(
    client: httpx2.AsyncClient, first_commit: str, builds: _Builds
) -> None:
    """Other folders, or a diff from another commit, are another bundle.

    Mutation: leaving the folders or the commit to diff from out of what a
    build is shared by serves a request another's bundle.
    """
    asked = [{}, {"path": "team"}, {"base_hash": first_commit}, {"base_hash": "not-a-commit"}]
    requests = [asyncio.create_task(client.get("/policy", params=p)) for p in asked]
    await builds.all_waiting(len(asked))
    builds.go.set()
    whole, team, diff, unknown_base = await asyncio.gather(*requests)

    assert sorted(builds.made) == ["diff", "full", "full"]
    assert _module_paths(whole) == ["root.rego", "team/team.rego"]
    assert _module_paths(team) == ["team/team.rego"]
    assert _module_paths(diff) == ["team/team.rego"]
    assert diff.json()["old_hash"] == first_commit
    assert unknown_base.content == whole.content


@pytest.mark.asyncio
async def test_a_failed_build_fails_the_requests_that_waited_for_it_and_no_later_one(
    client: httpx2.AsyncClient, builds: _Builds
) -> None:
    """Each waiting request raises its own copy of the error; the next request builds again.

    Mutation: keeping a failed build for the requests after it fails the
    last one too.
    """
    original = OSError(5, "Input/output error")
    builds.fail_with = original
    requests = [asyncio.create_task(client.get("/policy")) for _ in range(3)]
    await builds.all_waiting(3)
    builds.go.set()
    failed = await asyncio.gather(*requests, return_exceptions=True)
    builds.fail_with = None
    later = await client.get("/policy")

    errors = [error for error in failed if isinstance(error, OSError)]
    assert len(errors) == 3
    assert len({id(error) for error in errors}) == 3
    assert all(error is not original for error in errors)
    assert _module_paths(later) == ["root.rego", "team/team.rego"]
    assert builds.made == ["full", "full"]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_diff", [False, True], ids=["full", "diff"])
async def test_every_request_that_shares_the_build_is_refused_for_a_file_that_is_not_utf8(
    client: httpx2.AsyncClient,
    first_commit: str,
    builds: _Builds,
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_diff: bool,
) -> None:
    """Each gets a 409 that names the commit, and one line in the log names the file.

    Mutation: without the route's arm for the error, each request raises it: a 500.
    """
    monkeypatch.setattr(bundles_api, "_refusals", RefusalLog())
    clone = Path(opal_server_config.POLICY_REPO_CLONE_PATH)
    with git.Repo(clone / opal_server_config.POLICY_REPO_CLONE_FOLDER_PREFIX) as repo:
        refused_commit = _commit(repo, "latin.rego", b"package latin\n# name-\xe9\n")
    params = {"base_hash": first_commit} if is_diff else {}

    with capture_records() as logs:
        requests = [asyncio.create_task(client.get("/policy", params=params)) for _ in range(3)]
        await builds.all_waiting(3)
        builds.go.set()
        refused = await asyncio.gather(*requests)

    assert [answer.status_code for answer in refused] == [409] * 3
    [detail] = {answer.json()["detail"] for answer in refused}
    assert refused_commit in detail
    assert "latin" not in detail
    [error] = [line["message"] for line in logs.emitted if line["level"].name == "ERROR"]
    assert f"'latin.rego' in commit {refused_commit}" in error
    assert builds.made == ["diff" if is_diff else "full"]


@pytest.fixture
def open_repos(monkeypatch: pytest.MonkeyPatch) -> list[git.Repo]:
    """The clones that the requests have open."""
    repos: list[git.Repo] = []

    class _Listed(git.Repo):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            repos.append(self)

        @override
        def close(self) -> None:
            super().close()
            if self in repos:
                repos.remove(self)

    monkeypatch.setattr(bundles_api, "Repo", _Listed)
    return repos


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(_GIVE_UP_SECONDS):
        while not condition():  # noqa: ASYNC110  # nothing sets an event for what is awaited
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_worker_reads_the_clone_for_a_few_requests_at_once(
    client: httpx2.AsyncClient, open_repos: list[git.Repo], monkeypatch: pytest.MonkeyPatch
) -> None:
    """All the clients of a worker ask at the same moment, when it tells them of an update."""
    most = bundles_api._MAX_CLONE_READERS
    init = CommitViewer.__init__
    read_on = threading.Event()
    open_at_reads: list[int] = []

    def _view(self: CommitViewer, commit: git.Commit) -> None:
        open_at_reads.append(len(open_repos))
        read_on.wait(_GIVE_UP_SECONDS)
        init(self, commit)

    monkeypatch.setattr(CommitViewer, "__init__", _view)
    requests = [asyncio.create_task(client.get("/policy")) for _ in range(5 * most)]

    await _until(lambda: len(open_repos) >= most)
    await loop_turns()
    waiting = len(open_repos)
    read_on.set()
    responses = await asyncio.gather(*requests)

    assert waiting == most
    assert max(open_at_reads) == most
    for response in responses:
        assert _module_paths(response) == ["root.rego", "team/team.rego"]
    assert open_repos == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("first_commit")
async def test_a_client_that_takes_its_answer_slowly_keeps_nothing_of_the_clone(
    open_repos: list[git.Repo],
) -> None:
    app = FastAPI()
    app.include_router(bundles_api.router)
    answered: list[str] = []
    take = asyncio.Event()

    async def _slow(scope: Scope, receive: Receive, send: Send) -> None:
        async def _send(message: Message) -> None:
            answered.append(message["type"])
            await take.wait()
            await send(message)

        await app(scope, receive, _send)

    async def _ask(served: ASGIApp) -> httpx2.Response:
        transport = httpx2.ASGITransport(app=served)
        async with httpx2.AsyncClient(transport=transport, base_url="http://opal") as http:
            return await http.get("/policy")

    most = bundles_api._MAX_CLONE_READERS
    slow = [asyncio.create_task(_ask(_slow)) for _ in range(most)]
    await _until(lambda: len(answered) == most)
    still_open = len(open_repos)
    async with asyncio.timeout(_GIVE_UP_SECONDS):
        another = await _ask(app)
    take.set()

    assert still_open == 0
    for response in (another, *await asyncio.gather(*slow)):
        assert _module_paths(response) == ["root.rego", "team/team.rego"]


@pytest.mark.asyncio
async def test_a_request_cancelled_as_it_checks_its_paths_closes_its_repo_once_read(
    client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel does not stop the thread that reads the repo."""
    events: list[str] = []
    reading, read_on = threading.Event(), threading.Event()
    init = CommitViewer.__init__

    class _Recorded(git.Repo):
        @override
        def close(self) -> None:
            events.append("closed")
            super().close()

    def _view(self: CommitViewer, commit: git.Commit) -> None:
        reading.set()
        assert read_on.wait(_GIVE_UP_SECONDS)
        events.append("read")
        init(self, commit)

    monkeypatch.setattr(bundles_api, "Repo", _Recorded)
    monkeypatch.setattr(CommitViewer, "__init__", _view)
    request = asyncio.create_task(client.get("/policy"))
    assert await asyncio.to_thread(reading.wait, _GIVE_UP_SECONDS)

    request.cancel()
    await loop_turns()  # the turns of the loop that closing the repo at once would take
    read_on.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert events == ["read", "closed"]


@pytest.mark.asyncio
async def test_a_request_cancelled_during_its_build_leaves_the_build_to_the_others(
    client: httpx2.AsyncClient, builds: _Builds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build goes on, serves the others, and closes its repo once done with it.

    Mutation: building through the repo of the request that started the build
    closes it under the build once that request is cancelled.
    """
    events: list[tuple[str, git.Repo]] = []

    class _Recorded(git.Repo):
        @override
        def close(self) -> None:
            events.append(("closed", self))
            super().close()

    init = CommitViewer.__init__

    def _view(self: CommitViewer, commit: git.Commit) -> None:
        events.append(("viewed", commit.repo))
        init(self, commit)

    monkeypatch.setattr(bundles_api, "Repo", _Recorded)
    monkeypatch.setattr(CommitViewer, "__init__", _view)
    first = asyncio.create_task(client.get("/policy"))
    await builds.all_waiting(1)
    second = asyncio.create_task(client.get("/policy"))
    await builds.all_waiting(2)

    first.cancel()
    await loop_turns()
    builds.go.set()
    served = await second
    with pytest.raises(asyncio.CancelledError):
        await first

    assert _module_paths(served) == ["root.rego", "team/team.rego"]
    assert builds.made == ["full"]
    # The two requests' checks of their paths, then the build's view.
    build_repo = [repo for kind, repo in events if kind == "viewed"][-1]
    of_the_build = [kind for kind, repo in events if repo is build_repo]
    assert of_the_build == ["viewed", "closed"]
