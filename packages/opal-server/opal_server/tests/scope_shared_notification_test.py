"""A push is compared once for all the scopes on its branch, and logs one line.

The clients of every scope on a branch are told of the same change with the same message. Built
for each scope, a push to a branch of many scopes would read the clone, and log a line at INFO,
once for each of them.
"""

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy import PolicyUpdateMessageNotification
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.service import (
    NewCommitsCallbacks,
    NoticeNotSentError,
    _RecentNotifications,
)
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import RecordingPubSub, git_scope
from opal_server.tests.scope_leader import Leader
from opal_server.tests.scope_policy_clone_wait_test import until

TRIGGERING = "Triggering policy update for scope"


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str]]:
    """The heads each build of a notice compared."""
    made: list[tuple[str | None, str]] = []
    build = NewCommitsCallbacks._build_notification

    def _build(
        self: NewCommitsCallbacks, previous_head: str | None, head: str
    ) -> PolicyUpdateMessageNotification | None:
        made.append((previous_head, head))
        return build(self, previous_head, head)

    monkeypatch.setattr(NewCommitsCallbacks, "_build_notification", _build)
    return made


@pytest.fixture
def clone(tmp_path: Path, git_origin: GitOrigin) -> GitPolicyScopeSource:
    """The source of a scope, which the origin itself is the clone of."""
    source = git_scope("s1", git_origin.url, "master").policy
    path = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    path.parent.mkdir(parents=True)
    path.symlink_to(git_origin.path)
    return source


def _leader(tmp_path: Path, origin: GitOrigin, *scope_ids: str) -> Leader:
    return Leader(tmp_path / "base", [git_scope(s, origin.url, "master") for s in scope_ids])


def _told(pubsub: RecordingPubSub) -> list[list[str]]:
    """The topics of each notice, sorted."""
    return [sorted(topics) for topics, _ in pubsub.published]


@pytest.mark.asyncio
async def test_a_push_is_built_and_logged_once_for_the_scopes_on_its_branch(
    tmp_path: Path, git_origin: GitOrigin, builds: list[tuple[str | None, str]]
) -> None:
    leader = _leader(tmp_path, git_origin, "s1", "s2", "s3")
    await leader.service.sync_scopes()
    first = leader.told_ref("s1")
    assert builds == [(None, first)]
    del builds[:], leader.clients.notices[:]
    pushed = git_origin.commit()

    with capture_records() as logs:
        await leader.service.sync_scopes()

    assert builds == [(first, pushed)]
    assert sorted(leader.clients.notices) == [(s, pushed) for s in ("s1", "s2", "s3")]
    levels = [line["level"].name for line in starting_with(logs.emitted, TRIGGERING)]
    assert levels == ["INFO", "DEBUG", "DEBUG"]
    assert len(starting_with(logs.deployed, "Told 3 scopes of 1 new commits in ")) == 1


@pytest.mark.asyncio
async def test_a_push_to_one_scope_logs_no_summary(tmp_path: Path, git_origin: GitOrigin) -> None:
    leader = _leader(tmp_path, git_origin, "s1")
    await leader.service.sync_scopes()
    git_origin.commit()

    with capture_records() as logs:
        await leader.service.sync_scopes()

    assert len(starting_with(logs.deployed, TRIGGERING)) == 1
    assert starting_with(logs.emitted, "Told ") == []


@pytest.mark.asyncio
async def test_a_scope_at_another_commit_gets_a_notice_of_its_own(
    tmp_path: Path, git_origin: GitOrigin, builds: list[tuple[str | None, str]]
) -> None:
    """Its clients are behind by more: the other scopes' notice would leave out what changed."""
    leader = _leader(tmp_path, git_origin, "s1", "late")
    await leader.service.sync_scopes()
    first = leader.told_ref("late")
    leader.clients.refuses = lambda scope_id: scope_id == "late"
    second = git_origin.commit()
    await leader.service.sync_scopes()
    leader.clients.refuses = lambda _scope_id: False
    del builds[:]
    third = git_origin.commit()

    await leader.service.sync_scopes()

    assert sorted(builds, key=str) == sorted([(first, third), (second, third)], key=str)
    assert leader.clients.told("late") == [first, third]


@pytest.mark.asyncio
@pytest.mark.parametrize("repoint_first", [True, False])
async def test_a_repoint_and_a_first_sync_do_not_share_a_notice(
    tmp_path: Path, clone: GitPolicyScopeSource, git_origin: GitOrigin, *, repoint_first: bool
) -> None:
    """The branch holds no policy file, so only the repoint has something to tell: drop the old.

    Without notify_all in what a notice is kept by, the one that comes second gets the other's:
    the repointed scope's clients would keep the policy of their old repository.
    """
    head = git_origin.commit("docs", {"README.md": "no policy here\n"})
    recent = _RecentNotifications()
    pubsub = RecordingPubSub()

    for repoint in (repoint_first, not repoint_first):
        await NewCommitsCallbacks(
            tmp_path,
            "repointed" if repoint else "new",
            clone,
            cast(PubSubEndpoint, pubsub),
            notify_all=repoint,
            recent=recent,
        ).on_update(None, head)

    assert ["repointed:policy:."] in _told(pubsub)
    assert not any(topic.startswith("new:") for topics in _told(pubsub) for topic in topics)


@pytest.mark.asyncio
async def test_scopes_with_other_extensions_do_not_share_a_notice(
    tmp_path: Path,
    clone: GitPolicyScopeSource,
    git_origin: GitOrigin,
    builds: list[tuple[str | None, str]],
) -> None:
    """The commit changes a file that only one of the two scopes tracks."""
    old = str(git_origin.repo.references["refs/heads/master"].target)
    new = git_origin.commit("master", {"policy.cedar": "permit(principal, action, resource);\n"})
    recent = _RecentNotifications()
    pubsub = RecordingPubSub()

    for scope_id, extensions in (("rego", [".rego"]), ("cedar", [".cedar"]), ("more", [".cedar"])):
        source = clone.model_copy(update={"extensions": extensions})
        callbacks = NewCommitsCallbacks(
            tmp_path, scope_id, source, cast(PubSubEndpoint, pubsub), recent=recent
        )
        await callbacks.on_update(old, new)

    assert len(builds) == 2
    assert _told(pubsub) == [["cedar:policy:."], ["more:policy:."]]


@pytest.mark.asyncio
async def test_a_clone_that_could_not_be_read_is_read_again(
    tmp_path: Path, clone: GitPolicyScopeSource, git_origin: GitOrigin
) -> None:
    head = git_origin.commit()
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(tmp_path, "s1", clone, cast(PubSubEndpoint, pubsub))
    path = GitPolicyFetcher.repo_clone_path(tmp_path, clone)
    path.rename(path.with_name("away"))
    with pytest.raises(NoticeNotSentError):
        await callbacks.on_update(None, head)

    path.with_name("away").rename(path)
    await callbacks.on_update(None, head)

    assert len(pubsub.published) == 1


@pytest.mark.asyncio
async def test_a_commit_that_changes_no_policy_file_is_compared_and_logged_once(
    tmp_path: Path, git_origin: GitOrigin, builds: list[tuple[str | None, str]]
) -> None:
    leader = _leader(tmp_path, git_origin, "s1", "s2", "s3")
    await leader.service.sync_scopes()
    del builds[:], leader.clients.notices[:]
    pushed = git_origin.commit("master", {"README.md": "words\n"})

    with capture_records() as logs:
        await leader.service.sync_scopes()

    assert len(builds) == 1
    assert leader.clients.notices == []
    assert len(starting_with(logs.emitted, "new commits detected but no tracked files")) == 1
    assert [leader.told_ref(s) for s in ("s1", "s2", "s3")] == [pushed] * 3


@pytest.mark.asyncio
async def test_a_build_whose_sync_was_cancelled_is_not_kept(
    tmp_path: Path,
    clone: GitPolicyScopeSource,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope's clients were not told, so its next sync must build and tell them."""
    head = git_origin.commit()
    pubsub = RecordingPubSub()
    callbacks = NewCommitsCallbacks(tmp_path, "s1", clone, cast(PubSubEndpoint, pubsub))
    building, release = threading.Event(), threading.Event()
    build = NewCommitsCallbacks._build_notification
    made: list[str] = []

    def _held(
        self: NewCommitsCallbacks, previous_head: str | None, new_head: str
    ) -> PolicyUpdateMessageNotification | None:
        made.append(new_head)
        building.set()
        release.wait(30)
        return build(self, previous_head, new_head)

    monkeypatch.setattr(NewCommitsCallbacks, "_build_notification", _held)
    sync = asyncio.create_task(callbacks.on_update(None, head))
    await until(building.is_set)
    sync.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await sync
    assert pubsub.published == []

    await callbacks.on_update(None, head)

    assert made == [head, head]
    assert len(pubsub.published) == 1


@pytest.mark.asyncio
async def test_a_notice_too_big_for_postgres_is_split_for_each_scope_and_logged_once(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_URI", "postgres://opal@db:5432/opal")
    monkeypatch.setattr("opal_server.policy.watcher.callbacks.POSTGRES_NOTIFY_MAX_BYTES", 10)
    leader = _leader(tmp_path, git_origin, "s1", "s2")

    with capture_records() as logs:
        await leader.service.sync_scopes()

    lines = starting_with(logs.emitted, "A policy update of ")
    assert [line["level"].name for line in lines] == ["WARNING", "DEBUG"]
    assert sorted(scope_id for scope_id, _ in leader.clients.notices) == ["s1", "s2"]


@pytest.mark.asyncio
async def test_only_the_last_notices_are_kept(
    clone: GitPolicyScopeSource, tmp_path: Path, git_origin: GitOrigin
) -> None:
    """A server that runs for months sees many commits."""
    recent = _RecentNotifications()
    pubsub = cast(PubSubEndpoint, RecordingPubSub())
    callbacks = NewCommitsCallbacks(tmp_path, "s1", clone, pubsub, recent=recent)

    for _ in range(_RecentNotifications._KEPT + 5):
        await callbacks.on_update(None, git_origin.commit())

    assert len(recent._built) == _RecentNotifications._KEPT
