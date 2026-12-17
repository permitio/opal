"""Notifications are built on a pool of threads, and one host's builds hold at most its share.

Change notifications are built on a pool of threads sized from the CPU
count, and the builds of one source host hold at most SCOPES_GIT_HOST_SHARE
of them.

A scope's change notification is built on a pool of threads of its own
(scope_notification_off_loop_test.py): a build walks or diffs the scope's
clone for as long as its tree or diff is large. With a pool of a fixed 2
threads, two slow builds of one source host held both, and every other
scope's notification waited for them. The pool has a thread per CPU the
process may run on, at least 2 and at most 8, and once builds of more than
one host were asked, one host's builds hold at most SCOPES_GIT_HOST_SHARE of
the threads (rounded down, and at least one). A host is counted as the git
ops count it. Its further builds wait, holding no thread, and start in the
order they asked.

Here a build blocks in its walk of the clone's tree until the test opens
the clone's gate, which stands in for the size of the tree.
"""

import asyncio
import math
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import git
import pytest
import pytest_asyncio
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.scopes import service
from opal_server.scopes.service import NewCommitsCallbacks
from opal_server.tests.scope_fakes import RecordingPubSub

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable, Iterator

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_common.git_utils.commit_viewer import VersionedFile

type _Cpus = Callable[[int | None], None]

AUTHOR = git.Actor("test", "test@example.com")
# The guard of a wait for a build: it only turns a hang into a failure.
START_WITHIN_SECONDS = 30.0


class Builds:
    """Scope clones whose notification builds block in their tree walk until their gate opens.

    It records which builds started their walk, and which ended it, in order.
    """

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.pubsub = RecordingPubSub()
        self.started: list[str] = []
        self.built: list[str] = []
        self._gates: dict[str, threading.Event] = {}
        self._by_clone_dir: dict[str, str] = {}
        self._heads: dict[str, tuple[GitPolicyScopeSource, str]] = {}
        self._syncs: list[asyncio.Task[None]] = []
        self._lock = threading.Lock()

    def clone(self, name: str, url: str, *, blocked: bool = True) -> None:
        """A clone of ``url`` with one commit, for the scope ``name``."""
        source = GitPolicyScopeSource(source_type="git", url=url, auth=NoAuthData())
        path = GitPolicyFetcher.repo_clone_path(self.base_dir, source)
        with git.Repo.init(path) as repo:
            assert repo.working_tree_dir is not None
            policy = Path(repo.working_tree_dir) / "policy" / "a.rego"
            policy.parent.mkdir(parents=True)
            policy.write_text("package a\n")
            repo.index.add(["policy/a.rego"])
            head = repo.index.commit("policy", author=AUTHOR, committer=AUTHOR)
        gate = threading.Event()
        if not blocked:
            gate.set()
        self._gates[name] = gate
        self._by_clone_dir[path.name] = name
        self._heads[name] = (source, head.hexsha)

    def ask(self, name: str) -> asyncio.Task[None]:
        """The first sync of scope ``name`` builds its notification."""
        source, head = self._heads[name]
        callbacks = self._callbacks(name, source)
        sync = asyncio.ensure_future(callbacks.on_update(None, head))
        self._syncs.append(sync)
        return sync

    def _callbacks(self, name: str, source: GitPolicyScopeSource) -> PolicyFetcherCallbacks:
        """The scope's NewCommitsCallbacks, as the scope's fetcher holds them."""
        return NewCommitsCallbacks(self.base_dir, name, source, cast("PubSubEndpoint", self.pubsub))

    async def end(self) -> None:
        """Open every gate and wait for every sync.

        A test that failed with gates closed leaves no sync waiting and no
        pool thread blocked.
        """
        self.open()
        await asyncio.gather(*self._syncs, return_exceptions=True)

    def open(self, *names: str) -> None:
        for name in names or tuple(self._gates):
            self._gates[name].set()

    def held_back(self) -> int:
        """How many of the builds asked wait for a slot, holding no thread."""
        return len(service._notification_builds_of_process().slots()._waiting)

    def published_scopes(self) -> list[str]:
        return sorted(
            {topic.split(":", 1)[0] for topics, _ in self.pubsub.published for topic in topics}
        )

    def walk(
        self,
        files: Callable[..., Iterable[VersionedFile]],
        viewer: CommitViewer,
        *args: Any,
        **kwargs: Any,
    ) -> Iterator[VersionedFile]:
        """CommitViewer.files, once the clone's gate opens."""
        name = self._by_clone_dir[Path(viewer._repo.working_dir).name]
        with self._lock:
            self.started.append(name)
        self._gates[name].wait()  # end() opens every gate
        found = list(files(viewer, *args, **kwargs))
        with self._lock:
            self.built.append(name)
        return iter(found)


@pytest_asyncio.fixture
async def builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Builds]:
    builds = Builds(tmp_path / "opal")
    files = CommitViewer.files
    monkeypatch.setattr(
        CommitViewer,
        "files",
        lambda viewer, *args, **kwargs: builds.walk(files, viewer, *args, **kwargs),
    )
    yield builds
    await builds.end()


@pytest.fixture
def cpus(monkeypatch: pytest.MonkeyPatch) -> _Cpus:
    """The process may run on this many CPUs (None: unknown), for a pool made afresh."""

    def _cpus(count: int | None) -> None:
        monkeypatch.setattr(os, "process_cpu_count", lambda: count)
        monkeypatch.setattr(service, "_notification_builds", None)

    return _cpus


async def _until(condition: Callable[[], object], within: float = START_WITHIN_SECONDS) -> bool:
    deadline = time.monotonic() + within
    while not condition():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.005)
    return True


async def _end[T](sync: asyncio.Task[T]) -> T:
    """What ``sync`` returns once it ends; a sync that never ends fails the test.

    It fails the test rather than hang it.
    """
    assert await _until(sync.done), f"{sync} never ended"
    return await sync


def _started_of(builds: Builds, prefix: str) -> list[str]:
    return [name for name in builds.started if name.startswith(prefix)]


@pytest.mark.asyncio
async def test_another_host_s_build_starts_while_one_host_s_builds_hold_its_share(
    builds: Builds, cpus: _Cpus
) -> None:
    """Two blocked builds of host A hold A's share; host B builds at once, and A's third waits.

    With a pool of 4, two blocked builds of host A hold A's share (half the
    threads): a build of host B starts at once, and a third build of A waits,
    holding no thread, until one of A's ends.

    Fails before: the pool had 2 threads, A's two builds held both, and
    B's build waited for them.
    """
    cpus(4)
    for name in ("a1", "a2", "a3"):
        builds.clone(name, f"https://a.example.com/org/{name}.git")
    for name in ("b1", "b2"):
        builds.clone(name, f"https://b.example.com/org/{name}.git")
    a1, a2 = builds.ask("a1"), builds.ask("a2")
    assert await _until(lambda: {"a1", "a2"} <= set(builds.started)), builds.started

    b1 = builds.ask("b1")

    assert await _until(lambda: "b1" in builds.started), (
        f"host B's build waited for host A's: started {builds.started}"
    )
    a3 = builds.ask("a3")
    b2 = builds.ask("b2")
    # b2 takes the pool's last thread, which a3, asked first, would have
    # taken had it not been held back.
    assert await _until(lambda: "b2" in builds.started), builds.started
    assert "a3" not in builds.started

    builds.open("a1")
    await _end(a1)
    assert await _until(lambda: "a3" in builds.started), builds.started
    builds.open()
    await asyncio.gather(a2, a3, b1, b2)
    assert builds.published_scopes() == ["a1", "a2", "a3", "b1", "b2"]


@pytest.mark.asyncio
async def test_a_host_s_builds_held_back_end_in_the_order_they_asked(
    builds: Builds, cpus: _Cpus
) -> None:
    """A's held builds start in the order they asked, and another host's build passes them.

    A's builds held back start one by one as A's threads come free, in
    the order they asked, while another host's build asked among them passes
    them.
    """
    cpus(4)
    for name in ("a1", "a2"):
        builds.clone(name, f"https://a.example.com/org/{name}.git")
    for name in ("a3", "a4", "a5"):
        builds.clone(name, f"https://a.example.com/org/{name}.git", blocked=False)
    for name in ("b1", "b2"):
        builds.clone(name, f"https://b.example.com/org/{name}.git", blocked=False)
    a1, a2 = builds.ask("a1"), builds.ask("a2")
    assert await _until(lambda: {"a1", "a2"} <= set(builds.started)), builds.started
    await _end(builds.ask("b1"))

    a3, b2, a4, a5 = (builds.ask(name) for name in ("a3", "b2", "a4", "a5"))

    await _end(b2)
    assert sorted(_started_of(builds, "a")) == ["a1", "a2"], builds.started
    builds.open("a1")
    for sync in (a1, a3, a4, a5):
        await _end(sync)
    assert [name for name in builds.built if name in ("a3", "a4", "a5")] == [
        "a3",
        "a4",
        "a5",
    ]
    builds.open()
    await a2
    assert builds.published_scopes() == ["a1", "a2", "a3", "a4", "a5", "b1", "b2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cpu_count", "threads"),
    [(1, 2), (32, 8), (None, 2)],
    ids=["1 CPU: 2 threads", "32 CPUs: 8 threads", "CPU count unknown: 2 threads"],
)
async def test_the_pool_has_a_thread_per_cpu_from_2_to_8(
    builds: Builds, cpus: _Cpus, cpu_count: int | None, threads: int
) -> None:
    """Blocked builds of ten hosts: as many run at once as the pool has threads.

    Builds of ten hosts, each blocked: as many run at once as the pool
    has threads, and the others wait for one.

    Fails before for 32 CPUs: the pool had 2 threads whatever the CPU
    count.
    """
    cpus(cpu_count)
    names = [f"h{i}" for i in range(10)]
    for name in names:
        builds.clone(name, f"https://{name}.example.com/org/policy.git")

    syncs = [builds.ask(name) for name in names]

    assert await _until(lambda: len(builds.started) + builds.held_back() == len(names)), (
        f"{builds.started} run and {builds.held_back()} wait"
    )
    assert len(builds.started) == threads, builds.started
    builds.open()
    await asyncio.gather(*syncs)
    assert builds.published_scopes() == sorted(names)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("share", "held"),
    [(0.5, 4), (0.3, 2), (0.1, 1), (1.0, 7), (0.0, 7), (math.nan, 7)],
    ids=[
        "half: 4 of 8",
        "rounded down: 2 of 8",
        "at least one",
        "1: no limit",
        "0: no limit",
        "nan: no limit",
    ],
)
async def test_one_host_s_builds_hold_at_most_its_share_of_the_threads(
    builds: Builds, cpus: _Cpus, monkeypatch: pytest.MonkeyPatch, share: float, held: int
) -> None:
    """SCOPES_GIT_HOST_SHARE sets how many of the pool's threads one host's builds hold.

    With a pool of 8, once a build of host B was asked, host A's seven
    blocked builds run ``held`` at once: SCOPES_GIT_HOST_SHARE of the
    threads, rounded down and at least one; every thread with a share that
    sets no limit per host.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_HOST_SHARE", share)
    cpus(8)
    builds.clone("b1", "https://b.example.com/org/b1.git", blocked=False)
    names = [f"a{i}" for i in range(1, 8)]
    for name in names:
        builds.clone(name, f"https://a.example.com/org/{name}.git")
    await builds.ask("b1")

    syncs = [builds.ask(name) for name in names]

    assert await _until(lambda: len(_started_of(builds, "a")) + builds.held_back() == len(names)), (
        f"{builds.started} run and {builds.held_back()} wait"
    )
    assert len(_started_of(builds, "a")) == held, builds.started
    builds.open()
    await asyncio.gather(*syncs)
    assert builds.published_scopes() == sorted(["b1", *names])


@pytest.mark.asyncio
async def test_a_host_takes_every_thread_until_another_host_s_build_is_asked(
    builds: Builds, cpus: _Cpus
) -> None:
    """The share holds only once builds of more than one host were asked.

    As for the git slots (SCOPES_GIT_MAX_WORKERS), the share holds once
    builds of more than one host were asked: until then nothing is kept for
    hosts that never build. Once one is asked, A's further builds wait for
    A's share, and B's build passes them.
    """
    cpus(4)
    names = [f"a{i}" for i in range(1, 6)]
    for name in names:
        builds.clone(name, f"https://a.example.com/org/{name}.git")
    builds.clone("b1", "https://b.example.com/org/b1.git")
    syncs = [builds.ask(name) for name in names]
    assert await _until(lambda: len(builds.started) >= 4), builds.started
    assert sorted(_started_of(builds, "a")) == ["a1", "a2", "a3", "a4"]

    b1 = builds.ask("b1")
    builds.open("a1")

    assert await _until(lambda: "b1" in builds.started), builds.started
    assert "a5" not in builds.started
    builds.open()
    await asyncio.gather(b1, *syncs)
    assert builds.published_scopes() == sorted(["b1", *names])


@pytest.mark.asyncio
async def test_builds_of_policy_repo_url_s_source_count_for_no_host(
    builds: Builds, cpus: _Cpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLICY_REPO_URL's builds count for no host.

    POLICY_REPO_URL's clones and fetches count for no host (share_host),
    and so do its builds: one starts while the builds of its URL's host
    hold their share.
    """
    default_url = "https://a.example.com/org/default.git"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", default_url)
    cpus(4)
    builds.clone("b1", "https://b.example.com/org/b1.git", blocked=False)
    for name in ("a1", "a2"):
        builds.clone(name, f"https://a.example.com/org/{name}.git")
    builds.clone("default", default_url)
    await builds.ask("b1")
    a1, a2 = builds.ask("a1"), builds.ask("a2")
    assert await _until(lambda: {"a1", "a2"} <= set(builds.started)), builds.started

    default = builds.ask("default")

    assert await _until(lambda: "default" in builds.started), builds.started
    builds.open()
    await asyncio.gather(a1, a2, default)
    assert builds.published_scopes() == ["a1", "a2", "b1", "default"]


@pytest.mark.asyncio
async def test_a_cancel_frees_a_waiting_build_s_slot_and_waits_out_a_running_one(
    builds: Builds, cpus: _Cpus
) -> None:
    """A sync cancelled while its build waits or runs leaves no thread taken past the build.

    With a pool of 2 (one thread a host): a sync cancelled while its build
    waits for its host never builds, and leaves no thread taken; a sync
    cancelled while its build runs keeps its host's thread until the build
    ends, which no cancel stops.

    Mutation: a slot let go on the cancel, before the build ends, starts
    a3 while a1 still builds.
    """
    cpus(1)
    builds.clone("b1", "https://b.example.com/org/b1.git", blocked=False)
    builds.clone("b2", "https://b.example.com/org/b2.git", blocked=False)
    builds.clone("a1", "https://a.example.com/org/a1.git")
    builds.clone("a2", "https://a.example.com/org/a2.git")
    builds.clone("a3", "https://a.example.com/org/a3.git", blocked=False)
    await builds.ask("b1")
    a1 = builds.ask("a1")
    assert await _until(lambda: "a1" in builds.started), builds.started
    a2 = builds.ask("a2")
    assert await _until(lambda: builds.held_back() == 1), builds.started
    assert "a2" not in builds.started

    a2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _end(a2)
    a1.cancel()
    a3 = builds.ask("a3")
    # b2 takes the pool's other thread: a2 left nothing taken.
    await _end(builds.ask("b2"))

    assert not a1.done()
    assert "a3" not in builds.started
    builds.open("a1")
    with pytest.raises(asyncio.CancelledError):
        await _end(a1)
    await _end(a3)
    assert "a2" not in builds.started
    assert builds.published_scopes() == ["a3", "b1", "b2"]
