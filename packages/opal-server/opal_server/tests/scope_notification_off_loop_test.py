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
from pathlib import Path
from typing import Any, Never, TYPE_CHECKING

import git
import pytest
from opal_common.git_utils.commit_viewer import CommitViewer
from opal_common.git_utils.diff_viewer import DiffViewer
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.service import NewCommitsCallbacks, ScopesService
from opal_server.tests.scope_fakes import RecordingPubSub

if TYPE_CHECKING:
    from opal_server.tests.conftest import GitHttpServer, GitOrigin
    from collections.abc import Callable

SCOPE_ID = "s1"
AUTHOR = git.Actor("test", "test@example.com")


def _commit(repo: git.Repo, relpath: str, contents: str) -> git.Commit:
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    return repo.index.commit(f"update {relpath}", author=AUTHOR, committer=AUTHOR)


@pytest.fixture
def scope_clone(tmp_path: Path):
    """The scope's clone, where NewCommitsCallbacks looks for it, with two
    commits that change one policy file.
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
def build_threads(monkeypatch: pytest.MonkeyPatch):
    """The thread of each walk and each diff of a clone."""
    threads = []
    files = CommitViewer.files
    diff_viewer_init = DiffViewer.__init__

    def _files(self, *args: Any, **kwargs: Any):
        threads.append(threading.get_ident())
        return files(self, *args, **kwargs)

    def _diff(self, *args: Any, **kwargs: Any) -> None:
        threads.append(threading.get_ident())
        diff_viewer_init(self, *args, **kwargs)

    monkeypatch.setattr(CommitViewer, "files", _files)
    monkeypatch.setattr(DiffViewer, "__init__", _diff)
    return threads


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["first sync", "moved branch", "repoint"], ids=lambda c: c)
async def test_building_the_notification_never_stalls_the_event_loop(
    tmp_path: Path, scope_clone, build_threads, change
) -> None:
    """Mutation: building the notification on the loop (no run_in_executor in on_update) fails here."""
    source, old, new = scope_clone
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(
        tmp_path, SCOPE_ID, source, pubsub, notify_all=change == "repoint"
    )
    previous = {"first sync": None, "moved branch": old, "repoint": new}[change]

    await callbacks.on_update(previous, new)

    [(topics, update)] = pubsub.published
    assert sorted(topics) == [f"{SCOPE_ID}:policy:.", f"{SCOPE_ID}:policy:policy"]
    assert update.new_policy_hash == new
    assert build_threads
    assert threading.get_ident() not in build_threads, "built on the event loop"


@pytest.mark.asyncio
async def test_an_unmoved_head_builds_nothing(
    tmp_path: Path, scope_clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every pass checks every scope: one whose head did not move opens no
    clone and publishes nothing.
    """
    source, _, new = scope_clone
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(tmp_path, SCOPE_ID, source, pubsub)

    def _no_repo(*args: Any, **kwargs: Any) -> Never:
        msg = "the clone was opened for a head that did not move"
        raise AssertionError(msg)

    monkeypatch.setattr(git, "Repo", _no_repo)

    await callbacks.on_update(new, new)

    assert pubsub.published == []


@pytest.mark.asyncio
async def test_a_build_that_fails_after_its_sync_was_cancelled_is_logged(
    tmp_path: Path, scope_clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync is cancelled while its build runs, and the build then fails:

    the sync still ends cancelled, and the failure is logged, not
    dropped.
    """
    source, _, new = scope_clone
    building = asyncio.Event()
    cancelled = threading.Event()
    loop = asyncio.get_running_loop()

    def _failing_files(self, *args: Any, **kwargs: Any) -> Never:
        loop.call_soon_threadsafe(building.set)
        cancelled.wait(timeout=30)
        msg = "cat-file"
        raise git.GitCommandError(msg, 128, "the object store is unreadable")

    monkeypatch.setattr(CommitViewer, "files", _failing_files)
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(tmp_path, SCOPE_ID, source, pubsub)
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
    def __init__(self, scopes) -> None:
        self.scopes = {scope.scope_id: scope for scope in scopes}

    async def get(self, scope_id):
        return self.scopes[scope_id]


@pytest.mark.asyncio
async def test_one_clone_s_builds_take_one_thread_and_leave_the_other(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clone whose notifications take long to build (a huge tree or diff)
    holds at most one of the pool's threads: its scopes' syncs hold the clone's
    lock while their notifications are built, so they build one at a time, and
    another clone's scope builds meanwhile on the other thread.

    Two scopes of one clone and a scope of another sync at once, each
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
                source_type="git", url=url, branch="master", auth=NoAuthData()
            ),
        )
        for scope_id, url in (
            ("big1", big_url),
            ("big2", big_url),
            ("small", small_url),
        )
    ]
    base_dir = tmp_path / "opal"
    big_clone = str(GitPolicyFetcher.repo_clone_path(base_dir, scopes[0].policy))
    files = CommitViewer.files
    started = {"big": threading.Event(), "small": threading.Event()}
    lock = threading.Lock()
    building = {"big": 0, "small": 0}
    most = {"big": 0, "small": 0}
    saw_the_other = {"big": [], "small": []}

    def _files(self, *args: Any, **kwargs: Any):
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
    service = ScopesService(base_dir=base_dir, scopes=_Scopes(scopes), pubsub_endpoint=pubsub)

    await asyncio.gather(*(service.sync_scope(scope_id=s.scope_id) for s in scopes))

    assert len(pubsub.published) == 3, pubsub.published
    assert saw_the_other == {"big": [True, True], "small": [True]}, saw_the_other
    assert most == {"big": 1, "small": 1}
