"""The policy repo watcher's change notification is built off the event loop.

Outside scopes mode the watcher of POLICY_REPO_URL diffs the old and new
commits (or walks the tree) through git processes before it publishes.
On the event loop that stalls every request the worker serves for as
long as the diff is large.
"""

import threading
from pathlib import Path
from typing import Any, Self, cast

import git
import pytest
from fastapi_websocket_pubsub import TopicList
from opal_common.git_utils.diff_viewer import DiffViewer
from opal_common.schemas.policy import PolicyUpdateMessageNotification
from opal_common.topics.publisher import TopicPublisher
from opal_server.policy.watcher import callbacks
from opal_server.policy.watcher.callbacks import publish_changed_directories

AUTHOR = git.Actor("test", "test@example.com")


class _Publisher:
    def __init__(self) -> None:
        self.published: list[TopicList] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    async def publish(self, topics: TopicList, data: object = None) -> None:
        del data  # the watcher passes it by keyword; only the topics are recorded
        self.published.append(topics)


def _commit(repo: git.Repo, relpath: str, contents: str) -> git.Commit:
    assert repo.working_tree_dir is not None
    path = Path(repo.working_tree_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    repo.index.add([relpath])
    return repo.index.commit(f"update {relpath}", author=AUTHOR, committer=AUTHOR)


@pytest.mark.asyncio
async def test_the_diff_never_stalls_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: diffing on the loop (no run_sync) fails here."""
    init = DiffViewer.__init__
    threads: list[int] = []

    def _diff(self: DiffViewer, *args: Any, **kwargs: Any) -> None:
        threads.append(threading.get_ident())
        init(self, *args, **kwargs)

    monkeypatch.setattr(DiffViewer, "__init__", _diff)
    publisher = _Publisher()

    with git.Repo.init(tmp_path / "repo") as repo:
        old = _commit(repo, "policy/a.rego", "package a\n")
        new = _commit(repo, "policy/a.rego", "package a\n\ndefault allow := false\n")
        await publish_changed_directories(
            old,
            new,
            cast(TopicPublisher, publisher),
            [".rego"],
            source_id="team-a",
        )

    assert publisher.published == [["policy:team-a:.", "policy:team-a:policy"]]
    assert threads
    assert threading.get_ident() not in threads, "diffed on the event loop"


@pytest.mark.asyncio
async def test_the_diff_runs_on_a_repo_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread reads the clone through a Repo opened for it.

    The watcher's own Repo, which a webhook's pull may use on the loop
    meanwhile, is never touched off the loop.

    Mutation: handing the watcher's own commits to the thread fails here.
    """
    seen: list[tuple[git.Repo, git.Repo, int]] = []
    build = callbacks.create_policy_update

    def _recording(
        old: git.Commit, new: git.Commit, *args: Any, **kwargs: Any
    ) -> PolicyUpdateMessageNotification | None:
        seen.append((old.repo, new.repo, threading.get_ident()))
        return build(old, new, *args, **kwargs)

    monkeypatch.setattr(callbacks, "create_policy_update", _recording)
    publisher = _Publisher()

    with git.Repo.init(tmp_path / "repo") as repo:
        old = _commit(repo, "policy/a.rego", "package a\n")
        new = _commit(repo, "policy/a.rego", "package a\n\ndefault allow := false\n")
        await publish_changed_directories(old, new, cast(TopicPublisher, publisher), [".rego"])

    [(old_repo, new_repo, thread)] = seen
    assert old_repo is new_repo
    assert old_repo is not repo
    assert thread != threading.get_ident()
    assert publisher.published == [["policy:.", "policy:policy"]]
