"""A scope's change notification is built off the event loop.

When a scope's branch moved, or on its first sync or a repoint, the leader
opens the scope's clone with GitPython and diffs the two heads, or walks
the whole tree of the head to name every policy directory. That reads the
clone through git processes for as long as the diff or the tree is large:
a walk of a 20,000-file tree took 120-160 ms. On the event loop it stalls
every request the worker serves, the scope's own bundle requests included,
for that long. The thread that walks or diffs the clone is recorded: it
must not be the loop's.
"""

import asyncio
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never, cast

import git
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.git_utils.commit_viewer import CommitViewer, VersionedFile
from opal_common.git_utils.diff_viewer import DiffViewer
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import NewCommitsCallbacks, NoticeNotSentError, ScopesService
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.scope_fakes import RecordingPubSub

if TYPE_CHECKING:
    from loguru import Record


type _Clone = tuple[GitPolicyScopeSource, str, str]

SCOPE_ID = "s1"
AUTHOR = git.Actor("test", "test@example.com")


def _commit(repo: git.Repo, relpath: str, contents: str) -> git.Commit:
    assert repo.working_tree_dir is not None
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    return repo.index.commit(f"update {relpath}", author=AUTHOR, committer=AUTHOR)


@pytest.fixture
def scope_clone(tmp_path: Path) -> _Clone:
    """The scope's clone, with two commits that change one policy file.

    It is where NewCommitsCallbacks looks for it.
    """
    source = GitPolicyScopeSource(
        source_type="git",
        url="https://git.example.com/org/policy.git",
        auth=NoAuthData(),
    )
    with git.Repo.init(GitPolicyFetcher.repo_clone_path(tmp_path, source)) as repo:
        old = _commit(repo, "policy/a.rego", "package a\n")
        new = _commit(repo, "policy/a.rego", "package a\n\ndefault allow := false\n")
        return source, old.hexsha, new.hexsha


@pytest.fixture
def build_threads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The thread of each walk and each diff of a clone."""
    threads: list[int] = []
    files = CommitViewer.files
    diff_viewer_init = DiffViewer.__init__

    def _files(self: CommitViewer, *args: Any, **kwargs: Any) -> Iterator[VersionedFile]:
        threads.append(threading.get_ident())
        return files(self, *args, **kwargs)

    def _diff(self: DiffViewer, *args: Any, **kwargs: Any) -> None:
        threads.append(threading.get_ident())
        diff_viewer_init(self, *args, **kwargs)

    monkeypatch.setattr(CommitViewer, "files", _files)
    monkeypatch.setattr(DiffViewer, "__init__", _diff)
    return threads


def _callbacks(
    tmp_path: Path,
    source: GitPolicyScopeSource,
    pubsub: RecordingPubSub,
    *,
    notify_all: bool = False,
) -> PolicyFetcherCallbacks:
    """The scope's NewCommitsCallbacks, as the scope's fetcher holds them."""
    return NewCommitsCallbacks(
        tmp_path, SCOPE_ID, source, cast(PubSubEndpoint, pubsub), notify_all=notify_all
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["first sync", "moved branch", "repoint"], ids=lambda c: c)
async def test_building_the_notification_never_stalls_the_event_loop(
    tmp_path: Path, scope_clone: _Clone, build_threads: list[int], change: str
) -> None:
    """Mutation: building the notification on the loop fails here.

    On the loop means no run_in_executor in on_update.
    """
    source, old, new = scope_clone
    pubsub = RecordingPubSub()
    callbacks = _callbacks(tmp_path, source, pubsub, notify_all=change == "repoint")
    previous = {"first sync": None, "moved branch": old, "repoint": new}[change]

    await callbacks.on_update(previous, new)

    [(topics, update)] = pubsub.published
    assert sorted(topics) == [f"{SCOPE_ID}:policy:.", f"{SCOPE_ID}:policy:policy"]
    assert update.new_policy_hash == new
    assert build_threads
    assert threading.get_ident() not in build_threads, "built on the event loop"


@pytest.mark.asyncio
async def test_an_unmoved_head_builds_nothing(
    tmp_path: Path, scope_clone: _Clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope whose head did not move opens no clone and publishes nothing.

    Every pass checks every scope.
    """
    source, _, new = scope_clone
    pubsub = RecordingPubSub()
    callbacks = _callbacks(tmp_path, source, pubsub)

    def _no_repo(*_args: object, **_kwargs: object) -> Never:
        msg = "the clone was opened for a head that did not move"
        raise AssertionError(msg)

    monkeypatch.setattr(git, "Repo", _no_repo)

    await callbacks.on_update(new, new)

    assert pubsub.published == []


@pytest.mark.asyncio
async def test_a_clone_that_cannot_be_read_is_not_told(tmp_path: Path, scope_clone: _Clone) -> None:
    """A repoint's notification is owed until it is told: the sync logs why, without a traceback."""
    source, _, new = scope_clone
    head = GitPolicyFetcher.repo_clone_path(tmp_path, source) / ".git" / "HEAD"
    head.rename(head.with_name("HEAD.lost"))
    pubsub = RecordingPubSub()
    callbacks = _callbacks(tmp_path, source, pubsub, notify_all=True)

    with pytest.raises(NoticeNotSentError, match="cannot read the clone at"):
        await callbacks.on_update(new, new)

    assert pubsub.published == []


@pytest.mark.asyncio
async def test_a_build_that_fails_is_not_told(
    tmp_path: Path, scope_clone: _Clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the build raised, the scope is owed the notice, and says why."""
    source, old, new = scope_clone

    def _failing_diff(*_args: object, **_kwargs: object) -> Never:
        msg = "cat-file"
        raise git.GitCommandError(msg, 128, "the object store is unreadable")

    monkeypatch.setattr(DiffViewer, "__init__", _failing_diff)
    pubsub = RecordingPubSub()
    callbacks = _callbacks(tmp_path, source, pubsub)

    with pytest.raises(NoticeNotSentError, match="the object store is unreadable") as raised:
        await callbacks.on_update(old, new)

    assert raised.value.reason == "build_failed"
    assert pubsub.published == []


@pytest.mark.asyncio
async def test_a_build_that_fails_after_its_sync_was_cancelled_is_logged(
    tmp_path: Path, scope_clone: _Clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that fails after its sync was cancelled is logged, not dropped.

    The sync is cancelled while its build runs, and the build then fails: the sync still ends
    cancelled, and the failure is logged, not dropped.
    """
    source, _, new = scope_clone
    building = asyncio.Event()
    cancelled = threading.Event()
    loop = asyncio.get_running_loop()

    def _failing_files(_self: CommitViewer, *_args: object, **_kwargs: object) -> Never:
        loop.call_soon_threadsafe(building.set)
        cancelled.wait(timeout=30)
        msg = "cat-file"
        raise git.GitCommandError(msg, 128, "the object store is unreadable")

    monkeypatch.setattr(CommitViewer, "files", _failing_files)
    records: list[Record] = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    pubsub = RecordingPubSub()
    callbacks = _callbacks(tmp_path, source, pubsub)
    sync = asyncio.ensure_future(callbacks.on_update(None, new))

    try:
        async with asyncio.timeout(30):
            await building.wait()
        sync.cancel()
        # The sync has been told before the build fails.
        loop.call_soon(cancelled.set)
        with pytest.raises(asyncio.CancelledError):
            await sync
    finally:
        logger.remove(sink)

    [record] = [r for r in records if "whose sync was cancelled" in r["message"]]
    assert record["level"].name == "WARNING"
    assert SCOPE_ID in record["message"]
    assert "the object store is unreadable" in record["message"]
    assert pubsub.published == []


class _Scopes:
    def __init__(self, scopes: list[Scope]) -> None:
        self.scopes = {scope.scope_id: scope for scope in scopes}

    async def get(self, scope_id: str) -> Scope:
        return self.scopes[scope_id]


@pytest.mark.asyncio
async def test_one_clone_s_builds_take_one_thread_and_leave_the_other(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clone whose notifications take long to build holds at most one of the pool's threads.

    A clone whose notifications take long to build (a huge tree or diff)
    holds at most one of the pool's threads: its scopes' syncs hold the clone's
    lock while their notifications are built, so they build one at a time, and
    another clone's scope builds meanwhile on the other thread.

    Two scopes of one clone, whose files differ so that each has a
    notification of its own, and a scope of another sync at once, each
    for the first time. Each clone's first build waits until the other
    clone's build has started, which only builds on two threads at once
    can do. Mutation: a pool of one thread, or builds on the event loop,
    fail here.
    """
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    make_origin(git_http.root / "big.git")
    make_origin(git_http.root / "small.git")
    big_url, small_url = git_http.url("big.git"), git_http.url("small.git")
    scopes = [
        Scope(
            scope_id=scope_id,
            policy=GitPolicyScopeSource(
                source_type="git",
                url=url,
                branch="master",
                auth=NoAuthData(),
                extensions=extensions,
            ),
        )
        for scope_id, url, extensions in (
            ("big1", big_url, [".rego", ".json"]),
            ("big2", big_url, [".rego"]),
            ("small", small_url, [".rego", ".json"]),
        )
    ]
    base_dir = tmp_path / "opal"
    big_clone = str(GitPolicyFetcher.repo_clone_path(base_dir, scopes[0].policy))
    files = CommitViewer.files
    started = {"big": threading.Event(), "small": threading.Event()}
    lock = threading.Lock()
    building = {"big": 0, "small": 0}
    most = {"big": 0, "small": 0}
    saw_the_other: dict[str, list[bool]] = {"big": [], "small": []}

    def _files(self: CommitViewer, *args: Any, **kwargs: Any) -> Iterator[VersionedFile]:
        clone = "big" if self._repo.working_dir == big_clone else "small"
        with lock:
            building[clone] += 1
            most[clone] = max(most[clone], building[clone])
        try:
            started[clone].set()
            other = "small" if clone == "big" else "big"
            saw_the_other[clone].append(started[other].wait(timeout=30))
            return files(self, *args, **kwargs)
        finally:
            with lock:
                building[clone] -= 1

    monkeypatch.setattr(CommitViewer, "files", _files)
    pubsub = RecordingPubSub()
    service = ScopesService(
        base_dir=base_dir,
        scopes=cast(ScopeRepository, _Scopes(scopes)),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )

    await asyncio.gather(*(service.sync_scope(scope_id=s.scope_id) for s in scopes))

    assert len(pubsub.notices()) == 3, pubsub.published
    assert saw_the_other == {"big": [True, True], "small": [True]}, saw_the_other
    assert most == {"big": 1, "small": 1}
