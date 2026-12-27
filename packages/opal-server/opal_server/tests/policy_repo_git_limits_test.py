"""The policy repository outside scopes mode: git runs off the event loop, and can be stopped.

Real git, against an HTTP server on localhost that can stop answering in the
middle of a fetch, under the watcher that the server's factory makes. A fetch
or a clone that goes past its limit, a server that stops and a server that is
killed each end git with every process it started, and leave a clone that the
next check, or the next server, goes on with. Polls, webhooks and the first
clone use the clone one at a time.

Time limits run on a clock that stands still until the test moves it.
"""

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Never

import httpx
import pygit2
import pytest
import tenacity
from fastapi_websocket_pubsub import PubSubEndpoint
from git import Repo
from git.objects.commit import Commit
from opal_common.git_utils import clone_git
from opal_common.git_utils.branch_tracker import BranchTracker
from opal_common.git_utils.clone_git import CloneGit, GitStoppedError
from opal_common.git_utils.process_group import live_members
from opal_common.git_utils.repo_cloner import RepoClonePathFinder, RepoCloner
from opal_common.retry_waits import FIRST_RETRY_WAIT_SECONDS
from opal_common.sources.git_policy_source import GitPolicySource
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_common.tests.loop_clock import LoopClock
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.watcher import task as watcher_task_module
from opal_server.policy.watcher.factory import setup_watcher_task
from opal_server.policy.watcher.task import PolicyWatcherTask
from opal_server.server import OpalServer
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import ManualClock, TimeWith
from tenacity import stop_after_attempt, wait_fixed, wait_none

_AN_HOUR = 3600.0
#: More than git needs to send the answer to a fetch in one go.
_BIG = 2 * 1024 * 1024


async def _until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.02)


def _errors(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.deployed if r["level"].name == "ERROR"]


@dataclass
class _PolicyRepo:
    """A policy repository, the server it is fetched from, and where its clone goes."""

    origin: GitOrigin
    server: GitHttpServer
    base: Path
    processes_with: Callable[[str], list[tuple[int, int, str]]]
    #: OPAL_POLICY_REPO_MAIN_BRANCH of the server that starts next.
    branch: str = "master"
    #: The updates a watcher reported, as (old head, head).
    updates: list[tuple[str, str]] = field(default_factory=list)
    #: The checks of the policy repository that ended.
    checks: int = 0
    #: The signals a watcher that failed stopped its worker with.
    shutdowns: list[int] = field(default_factory=list)

    @property
    def url(self) -> str:
        return self.server.url("repo.git")

    @property
    def clone(self) -> Path:
        return self.base / "clone"

    @property
    def origin_head(self) -> str:
        return str(self.origin.repo.references[f"refs/heads/{self.branch}"].target)

    def git_groups(self) -> set[int]:
        """The process groups of the gits that talk to the server now."""
        return {group for _, group, _ in self.processes_with(self.url)}

    def head(self) -> str | None:
        """The commit the clone's branch is at; None without a clone."""
        if not (self.clone / ".git").exists():
            return None
        repo = pygit2.Repository(str(self.clone))
        try:
            return str(repo.references[f"refs/heads/{self.branch}"].target)
        finally:
            repo.free()

    def announced(self) -> str:
        """The commit that the next server takes as the last one the clients were told of."""
        with Repo(self.clone) as repo:
            return str(repo.git.rev_parse("--verify", "refs/opal/announced"))

    def hang(self) -> str:
        """Commit, and have the server stop in the middle of its next fetch; the commit."""
        self.server.stalled.clear()
        self.server.stall_after = 1024
        return self.origin.commit(self.branch, {"big.bin": os.urandom(_BIG)})

    def recover(self) -> None:
        self.server.stall_after = None

    def watcher(self, polling_interval: int = 0) -> PolicyWatcherTask:
        """The watcher that the server's leader runs."""
        endpoint = PubSubEndpoint()
        task = setup_watcher_task(
            publisher=ServerSideTopicPublisher(endpoint),
            pubsub_endpoint=endpoint,
            source_type=PolicySourceTypes.Git,
            remote_source_url=self.url,
            clone_path_finder=RepoClonePathFinder(
                base_clone_path=str(self.base),
                clone_subdirectory_prefix="clone",
                use_fixed_path=True,
            ),
            branch_name=self.branch,
            polling_interval=polling_interval,
        )
        assert isinstance(task, PolicyWatcherTask)
        task._watcher.add_on_new_policy_callback(self._record)
        return task

    async def _record(self, old: Commit, new: Commit) -> None:
        self.updates.append((old.hexsha, new.hexsha))


@pytest.fixture
def policy_repo(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    processes_with: Callable[[str], list[tuple[int, int, str]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _PolicyRepo:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_FETCH_TIMEOUT", _AN_HOUR)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_TIMEOUT", None)
    base = tmp_path / "clones"
    base.mkdir()
    repo = _PolicyRepo(make_origin(git_http.root / "repo.git"), git_http, base, processes_with)
    check = GitPolicySource.check_for_changes

    async def _check(source: GitPolicySource) -> None:
        try:
            await check(source)
        finally:
            repo.checks += 1

    monkeypatch.setattr(GitPolicySource, "check_for_changes", _check)
    # A watcher that fails stops its worker with a SIGTERM: here, the test run.
    process = SimpleNamespace(getpid=os.getpid, kill=lambda _pid, sig: repo.shutdowns.append(sig))
    monkeypatch.setattr(watcher_task_module, "os", process)
    return repo


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock of git's time limits."""
    clock = ManualClock()
    monkeypatch.setattr(clone_git, "time", TimeWith(clock))
    return clock


@asynccontextmanager
async def _running(
    repo: _PolicyRepo, polling_interval: int = 0
) -> AsyncGenerator[PolicyWatcherTask]:
    """A watcher of ``repo`` that has loaded the policy and made its first check."""
    checks = repo.checks
    async with repo.watcher(polling_interval) as watcher:
        await _until(lambda: repo.checks > checks)
        yield watcher


async def _webhook(watcher: PolicyWatcherTask) -> None:
    await watcher._on_webhook(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, None)


async def _webhooks_done(watcher: PolicyWatcherTask) -> None:
    async with asyncio.timeout(30):
        await asyncio.wait(watcher._webhook_tasks)


@pytest.mark.usefixtures("keep_log_sinks")
@pytest.mark.asyncio
async def test_the_server_answers_while_a_fetch_hangs_and_the_next_poll_fetches_again(
    policy_repo: _PolicyRepo, clock: ManualClock
) -> None:
    """The fetch ends at its limit, with one ERROR that names the setting, and no git is left."""
    app = OpalServer(init_policy_watcher=True, broadcaster_uri=None, enable_jwks_endpoint=False).app
    transport = httpx.ASGITransport(app=app)

    with capture_records() as logs:
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://opal") as client,
            _running(policy_repo, polling_interval=3600),
        ):
            loop_clock = LoopClock()
            pushed = policy_repo.hang()
            loop_clock.advance(_AN_HOUR)  # the next poll
            await _until(policy_repo.server.stalled.is_set)
            git = policy_repo.git_groups()

            answer = await client.get("/healthcheck")

            still_fetching = policy_repo.git_groups()
            policy_repo.recover()
            checks = policy_repo.checks
            clock.now += _AN_HOUR
            await _until(lambda: policy_repo.checks > checks)
            loop_clock.advance(_AN_HOUR)  # the poll after the one that failed
            await _until(lambda: policy_repo.head() == pushed)

    assert answer.status_code == 200, answer.text
    assert git
    assert still_fetching == git
    assert not any(live_members(group) for group in git)
    errors = _errors(logs)
    assert len(errors) == 1, errors
    assert "OPAL_POLICY_REPO_FETCH_TIMEOUT" in errors[0], errors


@pytest.mark.asyncio
async def test_webhooks_during_a_fetch_that_hangs_get_one_fetch_after_it(
    policy_repo: _PolicyRepo, clock: ManualClock
) -> None:
    """The push they tell of is fetched, though the fetch under way is stopped."""
    before = policy_repo.origin_head
    async with _running(policy_repo) as watcher:
        with capture_records() as logs:
            pushed = policy_repo.hang()
            await _webhook(watcher)
            await _until(policy_repo.server.stalled.is_set)
            for _ in range(20):
                await _webhook(watcher)
            policy_repo.recover()
            clock.now += _AN_HOUR
            await _webhooks_done(watcher)

    assert policy_repo.updates == [(before, pushed)]
    fetches = [r for r in logs.deployed if r["message"].startswith("Pulling changes")]
    assert len(fetches) == 2
    errors = _errors(logs)
    assert len(errors) == 1, errors
    assert "OPAL_POLICY_REPO_FETCH_TIMEOUT" in errors[0], errors


_PULL = BranchTracker.pull


class _HeldPulls:
    """Holds every pull of the clone until the test lets them go on, and counts them."""

    def __init__(self) -> None:
        self.pulls = 0
        self.at_once = 0
        self.most_at_once = 0
        self.go_on = threading.Event()
        self._count = threading.Lock()

    def pull(self, tracker: BranchTracker) -> tuple[bool, Commit, Commit]:
        with self._count:
            self.pulls += 1
            self.at_once += 1
            self.most_at_once = max(self.most_at_once, self.at_once)
        try:
            assert self.go_on.wait(30), "the test never let the pulls go on"
            return _PULL(tracker)
        finally:
            with self._count:
                self.at_once -= 1


@pytest.mark.asyncio
async def test_a_poll_and_webhooks_never_pull_at_once(
    policy_repo: _PolicyRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many webhooks come during the poll's pull, one more follows it."""
    held = _HeldPulls()

    def _pull(tracker: BranchTracker) -> tuple[bool, Commit, Commit]:
        return held.pull(tracker)

    monkeypatch.setattr(BranchTracker, "pull", _pull)
    async with policy_repo.watcher(polling_interval=3600) as watcher:
        await _until(lambda: held.pulls == 1)
        for _ in range(20):
            await _webhook(watcher)
        held.go_on.set()
        await _webhooks_done(watcher)

    assert held.most_at_once == 1
    assert held.pulls == 2


@pytest.mark.asyncio
async def test_a_push_during_an_update_is_not_lost(policy_repo: _PolicyRepo) -> None:
    """Its webhook comes after the fetch of the update under way, which does not bring it."""
    first = policy_repo.origin_head
    updating, go_on = asyncio.Event(), asyncio.Event()

    async def _slow_client_update(_old: Commit, _new: Commit) -> None:
        updating.set()
        await go_on.wait()

    async with _running(policy_repo) as watcher:
        watcher._watcher.add_on_new_policy_callback(_slow_client_update)
        second = policy_repo.origin.commit("master")
        await _webhook(watcher)
        await asyncio.wait_for(updating.wait(), 30)
        third = policy_repo.origin.commit("master")
        await _webhook(watcher)
        go_on.set()
        await _webhooks_done(watcher)

    assert policy_repo.updates == [(first, second), (second, third)]
    assert policy_repo.head() == third


@pytest.mark.asyncio
async def test_a_commit_that_cannot_be_told_does_not_keep_the_next_from_the_clients(
    policy_repo: _PolicyRepo,
) -> None:
    """It is served, and what is pushed after it is fetched, and told with it."""
    first = policy_repo.origin_head
    updates: list[tuple[str, str]] = []
    async with _running(policy_repo) as watcher:
        second = policy_repo.origin.commit("master")

        async def _tell(old: Commit, new: Commit) -> None:
            if new.hexsha == second:
                msg = "no update can be made of this commit"
                raise ValueError(msg)
            updates.append((old.hexsha, new.hexsha))

        watcher._watcher.add_on_new_policy_callback(_tell)
        for _ in range(2):
            await _webhook(watcher)
            await _webhooks_done(watcher)
        served = policy_repo.head()
        third = policy_repo.origin.commit("master")
        await _webhook(watcher)
        await _webhooks_done(watcher)

    assert served == second
    assert updates == [(first, third)]


@pytest.mark.parametrize("pushed", [True, False])
@pytest.mark.asyncio
async def test_a_webhook_during_a_repack_of_the_clone_does_not_wait_for_it(
    policy_repo: _PolicyRepo, monkeypatch: pytest.MonkeyPatch, *, pushed: bool
) -> None:
    """The repack is stopped, and made after the webhook's check, whatever that finds.

    A server that ends during a repack leaves nothing for the next one to tell.
    """
    repacks: list[str] = []
    untold_at_a_repack: list[str] = []
    run = CloneGit.run

    def _run(git: CloneGit, command: str, *args: str, **kwargs: Any) -> None:
        if command != "gc":
            run(git, command, *args, **kwargs)
            return
        if policy_repo.announced() != policy_repo.head():
            untold_at_a_repack.append(policy_repo.announced())
        if not repacks:
            repacks.append("under way")
            if git.stopping.wait(30):
                repacks[0] = "stopped"
                msg = "stopped"
                raise GitStoppedError(msg)
        else:
            repacks.append("done")

    monkeypatch.setattr(CloneGit, "run", _run)
    with capture_records() as logs:
        async with _running(policy_repo) as watcher:
            policy_repo.origin.commit("master")
            await _webhook(watcher)
            await _until(lambda: repacks)
            if pushed:
                policy_repo.origin.commit("master")
            await _webhook(watcher)
            await _webhooks_done(watcher)

            assert repacks == ["stopped", "done"]
            assert policy_repo.head() == policy_repo.origin_head
            assert len(policy_repo.updates) == 1 + pushed

            # Nothing came since the repack that was made.
            await _webhook(watcher)
            await _webhooks_done(watcher)

    assert repacks == ["stopped", "done"]
    assert untold_at_a_repack == []
    assert _errors(logs) == []


@pytest.mark.asyncio
async def test_a_webhook_during_the_first_clone_waits_for_it(
    policy_repo: _PolicyRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloning, go_on = threading.Event(), threading.Event()
    run = CloneGit.run

    def _held_clone(git: CloneGit, command: str, *args: str, **kwargs: Any) -> None:
        if command == "clone":
            cloning.set()
            assert go_on.wait(30), "the test never let the clone go on"
        run(git, command, *args, **kwargs)

    monkeypatch.setattr(CloneGit, "run", _held_clone)
    with capture_records() as logs:
        async with policy_repo.watcher() as watcher:
            await _until(cloning.is_set)
            await _webhook(watcher)
            await asyncio.sleep(0)
            go_on.set()
            await _webhooks_done(watcher)

    assert _errors(logs) == []
    assert policy_repo.head() == policy_repo.origin_head


@pytest.mark.parametrize("during", ["clone", "fetch"])
@pytest.mark.asyncio
async def test_a_server_that_stops_during_git_takes_it_along(
    policy_repo: _PolicyRepo, during: str
) -> None:
    """It ends git at once, not at git's limit hours later, and the next one goes on."""
    pushed = policy_repo.hang() if during == "clone" else None
    with capture_records() as logs:
        watcher = policy_repo.watcher(polling_interval=3600)
        await watcher.start()
        if during == "fetch":
            await _until(lambda: policy_repo.checks == 1)
            pushed = policy_repo.hang()
            LoopClock().advance(_AN_HOUR)  # the next poll
        await _until(policy_repo.server.stalled.is_set)
        git = policy_repo.git_groups()

        async with asyncio.timeout(30):
            await watcher.stop()

    assert git
    assert not any(live_members(group) for group in git)
    assert _errors(logs) == []

    policy_repo.recover()
    async with _running(policy_repo):
        await _until(lambda: policy_repo.head() == pushed)


@pytest.mark.asyncio
async def test_a_server_that_stops_between_two_tries_of_a_fetch_does_not_wait_for_the_second(
    policy_repo: _PolicyRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        BranchTracker,
        "DEFAULT_RETRY_CONFIG",
        {"wait": wait_fixed(_AN_HOUR), "stop": stop_after_attempt(2), "reraise": True},
    )
    failed = threading.Event()
    run = CloneGit.run

    def _run(git: CloneGit, command: str, *args: str, **kwargs: Any) -> None:
        try:
            run(git, command, *args, **kwargs)
        except Exception:
            failed.set()
            raise

    async with _running(policy_repo) as watcher:
        monkeypatch.setattr(CloneGit, "run", _run)
        policy_repo.server.error = "try again later"
        await _webhook(watcher)
        await _until(failed.is_set)
        async with asyncio.timeout(30):
            await watcher.stop()

    assert policy_repo.git_groups() == set()


_SERVER = """
import asyncio, os, sys
from opal_common.sources.git_policy_source import GitPolicySource

async def main():
    source = GitPolicySource(os.environ["THE_URL"], os.environ["THE_CLONE"])
    await source.run()
    await asyncio.to_thread(sys.stdin.readline)
    await source.check_for_changes()
    await asyncio.sleep(3600)

asyncio.run(main())
"""


def _server_process(repo: _PolicyRepo) -> subprocess.Popen[bytes]:
    """A process that clones ``repo``, as the server's leader does, and checks it again.

    It checks again once its stdin is closed. The URL is not in its command
    line, by which git_groups finds the gits.
    """
    script = repo.base.parent / "server.py"
    script.write_text(_SERVER)
    return subprocess.Popen(
        [sys.executable, str(script)],
        env={**os.environ, "THE_URL": repo.url, "THE_CLONE": str(repo.clone)},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("during", ["clone", "fetch"])
@pytest.mark.asyncio
async def test_a_server_that_is_killed_during_git_takes_it_along(
    policy_repo: _PolicyRepo, during: str
) -> None:
    """The next server makes the clone again, or fetches in the one that is there."""
    pushed = policy_repo.hang() if during == "clone" else None
    server = _server_process(policy_repo)
    assert server.stdin is not None
    try:
        if during == "fetch":
            await _until((policy_repo.clone / "policy.rego").exists)
            pushed = policy_repo.hang()
            server.stdin.close()
        await _until(policy_repo.server.stalled.is_set)
        git = policy_repo.git_groups()
    finally:
        server.kill()
        server.wait()
        server.stdin.close()

    assert git
    await _until(lambda: not any(live_members(group) for group in git))
    assert (policy_repo.clone / ".git").exists() == (during == "fetch")

    policy_repo.recover()
    async with _running(policy_repo):
        await _until(lambda: policy_repo.head() == pushed)


@pytest.mark.asyncio
async def test_a_restarted_server_repairs_the_clone_a_killed_checkout_left(
    policy_repo: _PolicyRepo,
) -> None:
    """A lock nobody holds, and half of the files."""
    async with _running(policy_repo):
        pass
    git_dir = policy_repo.clone / ".git"
    locks = [git_dir / "index.lock", git_dir / "HEAD.lock"]
    for lock in locks:
        lock.touch()
    (policy_repo.clone / "policy.rego").unlink()
    pushed = policy_repo.origin.commit("master", {"new.rego": "package new\n"})

    with capture_records() as logs:
        async with _running(policy_repo) as watcher:
            repaired = (policy_repo.clone / "policy.rego").exists()
            await _webhook(watcher)
            await _webhooks_done(watcher)

    assert repaired
    assert _errors(logs) == []
    assert policy_repo.head() == pushed
    assert (policy_repo.clone / "new.rego").read_text() == "package new\n"


@pytest.mark.parametrize(("old", "new"), [("release", "release/1.0"), ("release/1.0", "release")])
@pytest.mark.asyncio
async def test_a_restarted_server_tracks_the_branch_that_replaced_its_last_one(
    policy_repo: _PolicyRepo, old: str, new: str
) -> None:
    """The restart keeps the clone, and git cannot hold the two in one."""
    first = policy_repo.origin_head
    policy_repo.origin.branch(old)
    policy_repo.branch = old
    async with _running(policy_repo):
        pass
    policy_repo.origin.delete(old)
    policy_repo.origin.branch(new)
    replaced = policy_repo.origin.commit(new, {"new.rego": "package new\n"})
    policy_repo.branch = new

    with capture_records() as logs:
        async with _running(policy_repo) as watcher:
            tracked = policy_repo.head()
            pushed = policy_repo.origin.commit(new)
            await _webhook(watcher)
            await _webhooks_done(watcher)

    assert _errors(logs) == []
    assert tracked == replaced
    assert policy_repo.updates == [(first, replaced), (replaced, pushed)]
    assert policy_repo.head() == pushed
    assert (policy_repo.clone / "new.rego").read_text() == "package new\n"


@pytest.mark.parametrize("an_earlier_release", [False, True])
@pytest.mark.parametrize("branch", ["master", "other"])
@pytest.mark.asyncio
async def test_a_push_while_the_server_was_down_is_fetched_when_it_starts(
    policy_repo: _PolicyRepo, branch: str, *, an_earlier_release: bool
) -> None:
    """Polling is off, and the push's webhook found no server.

    The clone holds each branch as it was at the last fetch, the one that the
    server now starts to track included. One that an earlier release made does
    not say which commit the clients were told of.
    """
    first = policy_repo.origin_head
    policy_repo.origin.branch("other")
    async with _running(policy_repo):
        pass
    assert policy_repo.announced() == first
    if an_earlier_release:
        with Repo(policy_repo.clone) as repo:
            repo.git.update_ref("-d", "refs/opal/announced")
    pushed = policy_repo.origin.commit(branch)
    policy_repo.branch = branch

    with capture_records() as logs:
        async with _running(policy_repo):
            pass

    assert _errors(logs) == []
    assert policy_repo.head() == pushed
    assert policy_repo.updates == [(first, pushed)]


@pytest.mark.asyncio
async def test_a_watcher_that_stopped_has_ended_the_git_it_kept_running(
    policy_repo: _PolicyRepo, process_table: Callable[[], list[tuple[int, int, int, str]]]
) -> None:
    """GitPython keeps a git cat-file for each clone it has open."""

    def _kept() -> set[int]:
        return {
            pid
            for pid, parent, _group, command in process_table()
            if parent == os.getpid() and "cat-file" in command
        }

    before = _kept()
    async with _running(policy_repo) as watcher:
        while_it_ran = _kept() - before

    assert while_it_ran
    assert _kept() & while_it_ran == set()
    assert watcher._watcher is not None  # held until here: not ended by the garbage collector


@pytest.mark.asyncio
async def test_a_fetch_that_failed_after_a_webhook_is_made_again(
    policy_repo: _PolicyRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Polling is off, and no other webhook comes."""
    retries = {**BranchTracker.DEFAULT_RETRY_CONFIG, "wait": wait_none()}
    monkeypatch.setattr(BranchTracker, "DEFAULT_RETRY_CONFIG", retries)
    first = policy_repo.origin_head
    async with _running(policy_repo) as watcher:
        clock = LoopClock()
        pushed = policy_repo.origin.commit("master")
        policy_repo.server.error = "try again later"
        with capture_records() as logs:
            await _webhook(watcher)
            await _webhooks_done(watcher)
            told_while_down = list(policy_repo.updates)
            policy_repo.server.error = None
            checks = policy_repo.checks
            clock.advance(FIRST_RETRY_WAIT_SECONDS)
            await _until(lambda: policy_repo.checks > checks)

    assert told_while_down == []
    assert policy_repo.updates == [(first, pushed)]
    assert len(_errors(logs)) == 1, _errors(logs)


@pytest.mark.asyncio
async def test_an_update_that_a_stop_left_untold_is_told_by_the_next_server(
    policy_repo: _PolicyRepo,
) -> None:
    """The clone is at the new commit already: no fetch finds it again."""
    first = policy_repo.origin_head
    telling = asyncio.Event()

    async def _never_told(_old: Commit, _new: Commit) -> None:
        telling.set()
        await asyncio.Event().wait()

    async with _running(policy_repo) as watcher:
        watcher._watcher.add_on_new_policy_callback(_never_told)
        pushed = policy_repo.origin.commit("master")
        await _webhook(watcher)
        await asyncio.wait_for(telling.wait(), 30)
    policy_repo.updates.clear()

    async with _running(policy_repo):
        pass

    assert policy_repo.updates == [(first, pushed)]


@pytest.mark.asyncio
async def test_a_first_clone_that_hangs_is_stopped_and_made_again(
    policy_repo: _PolicyRepo, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each try has 5 times a fetch's limit, while OPAL_POLICY_REPO_CLONE_TIMEOUT is unset."""
    monkeypatch.setattr(RepoCloner, "DEFAULT_RETRY_CONFIG", {"wait": wait_none()})
    pushed = policy_repo.hang()
    with capture_records() as logs:
        async with policy_repo.watcher():
            await _until(policy_repo.server.stalled.is_set)
            policy_repo.recover()
            clock.now += 5 * _AN_HOUR
            await _until(lambda: policy_repo.head() == pushed)

    errors = _errors(logs)
    assert len(errors) == 1, errors
    assert "5 times OPAL_POLICY_REPO_FETCH_TIMEOUT" in errors[0], errors
    assert "OPAL_POLICY_REPO_CLONE_TIMEOUT is unset" in errors[0], errors


@pytest.mark.asyncio
async def test_a_first_clone_past_the_clone_timeout_stops_the_server(
    policy_repo: _PolicyRepo, monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """The limit ends a clone that hangs, where nothing but its retries had one."""
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_TIMEOUT", _AN_HOUR)
    # The retries' clock: no try starts once the limit is over.
    monkeypatch.setattr(tenacity, "time", TimeWith(clock))
    policy_repo.hang()

    with capture_records() as logs:
        async with policy_repo.watcher() as watcher:
            await _until(policy_repo.server.stalled.is_set)
            clock.now += _AN_HOUR
            async with asyncio.timeout(30):
                await watcher.wait_until_should_stop()

    assert policy_repo.shutdowns == [signal.SIGTERM]
    (stopped, *_) = _errors(logs)
    assert "OPAL_POLICY_REPO_CLONE_TIMEOUT" in stopped
    assert "OPAL_POLICY_REPO_FETCH_TIMEOUT" not in stopped
    assert policy_repo.git_groups() == set()
    assert list(policy_repo.clone.iterdir()) == []


@pytest.mark.parametrize(
    ("clone_timeout", "fetch_timeout", "limit"),
    [(None, 120.0, 600.0), (None, 0.0, 0.0), (0.0, 120.0, 0.0), (900.0, 120.0, 900.0)],
)
@pytest.mark.asyncio
async def test_the_limit_of_a_first_clone(
    policy_repo: _PolicyRepo,
    monkeypatch: pytest.MonkeyPatch,
    clone_timeout: float | None,
    fetch_timeout: float,
    limit: float,
) -> None:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_TIMEOUT", clone_timeout)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_FETCH_TIMEOUT", fetch_timeout)
    limits: list[tuple[str, float]] = []

    def _run(_git: CloneGit, command: str, *_args: str, **kwargs: Any) -> Never:
        limits.append((command, kwargs["timeout"]))
        msg = "one try is enough"
        raise GitStoppedError(msg)

    monkeypatch.setattr(CloneGit, "run", _run)

    with pytest.raises(GitStoppedError):
        await policy_repo.watcher()._watcher.run()

    assert limits == [("clone", pytest.approx(limit, rel=0.05))]
