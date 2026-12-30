"""A scope's clients are told of a change until the notice went out.

A notice does not go out when the publish fails, when a backbone gap freezes it, or when the
clone cannot be read. The scope's own branch in the clone then stays where it was, and the scope
is owed the notice: the leader syncs it again, after a gap at once, else after a few seconds,
until its clients were told the head the clone has by then.
"""

import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Never, override

import git
import pygit2
import pytest
from opal_common.schemas.policy import PolicyUpdateMessage
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.owed import RETRY_PACE
from opal_server.tests.backbone_freeze_test import _running, _Worker
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import Clients, Leader
from opal_server.tests.scope_policy_clone_wait_test import until

NOT_TOLD = "Could not tell the clients of scope"


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


def _head(origin: GitOrigin, branch: str = "master") -> str:
    return str(origin.repo.references[f"refs/heads/{branch}"].target)


def _commit_in_clone(clone: Path) -> str:
    """Move the clone's master on by one commit, as a fetch does."""
    repo = pygit2.Repository(str(clone))
    head = repo.references["refs/remotes/origin/master"].peel(pygit2.Commit)
    tree = repo.TreeBuilder(head.tree)
    blob = repo.create_blob(b"package newer\n")
    tree.insert("policy.rego", blob, pygit2.enums.FileMode.BLOB)
    author = pygit2.Signature("test", "test@example.com")
    commit = repo.create_commit(
        "refs/remotes/origin/master", author, author, "newer", tree.write(), [head.id]
    )
    repo.free()
    return str(commit)


def _leader(tmp_path: Path, origin: GitOrigin, *scope_ids: str, **options: Any) -> Leader:
    scopes = [git_scope(scope_id, origin.url, "master") for scope_id in scope_ids]
    return Leader(tmp_path / "base", scopes, **options)


@pytest.mark.asyncio
async def test_a_notice_that_failed_is_told_again_and_the_ref_waits_for_it(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Without the change the ref moves with the lost notice, and no later sync tells the commit."""
    clock = LoopClock()
    leader = _leader(tmp_path, git_origin, "s")
    clients = leader.clients
    await leader.refresh("s")
    first = _head(git_origin)
    assert clients.told("s") == [first]

    lost = git_origin.commit()
    clients.refuses = lambda _scope_id: True
    await leader.refresh("s")
    assert leader.told_ref("s") == first, "the ref says the clients were told"
    assert "s" in leader.service.owed

    async with leader.telling_owed_scopes():
        await loop_turns()
        clients.refuses = lambda _scope_id: False
        clock.advance(RETRY_PACE[0])
        await until(lambda: "s" not in leader.service.owed)

    assert clients.told("s") == [first, lost]
    assert leader.told_ref("s") == lost


@pytest.mark.asyncio
async def test_a_first_notice_that_failed_leaves_the_scope_without_a_ref(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """A new leader finds a scope without a ref to be told; one with a ref at the head it skips."""
    leader = _leader(tmp_path, git_origin, "s")
    leader.clients.refuses = lambda _scope_id: True
    await leader.refresh("s")
    assert leader.told_ref("s") is None

    GitPolicyFetcher.reset_caches()
    new_leader = Leader(leader.base_dir, store=leader.store)
    await new_leader.service.sync_scopes()

    assert new_leader.clients.told("s") == [_head(git_origin)]
    assert new_leader.told_ref("s") == _head(git_origin)


@pytest.mark.asyncio
async def test_a_retry_tells_the_newest_head_not_the_lost_one(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    clock = LoopClock()
    leader = _leader(tmp_path, git_origin, "s")
    await leader.refresh("s")
    leader.clients.refuses = lambda _scope_id: True
    git_origin.commit()
    await leader.refresh("s")
    newest = git_origin.commit()
    await leader.refresh("s")
    assert len(leader.service.owed) == 1

    leader.clients.refuses = lambda _scope_id: False
    del leader.clients.notices[:]
    async with leader.telling_owed_scopes():
        await loop_turns()
        clock.advance(RETRY_PACE[-1])
        await until(lambda: not leader.service.owed)

    assert leader.clients.told("s") == [newest]


@pytest.mark.asyncio
async def test_the_ref_moves_to_the_commit_that_was_told_not_to_the_head_by_then(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The clone's branch moves on while the notice goes out: the newer commit is told next."""
    leader = _leader(tmp_path, git_origin, "s")
    await leader.refresh("s")
    told = git_origin.commit()
    source = leader.store.scopes["s"].policy
    clone = GitPolicyFetcher.repo_clone_path(leader.base_dir, source)
    newer: list[str] = []

    class MovingOn(Clients):
        @override
        async def publish(self, topics: list[str], data: object = None) -> None:
            await super().publish(topics, data)
            # Not at the message that tells the other servers of the commit, which goes first.
            if self.notices and not newer:
                newer.append(_commit_in_clone(clone))

    clients = MovingOn()
    leader = Leader(leader.base_dir, store=leader.store, endpoint=clients)
    await leader.refresh("s")
    assert clients.told("s") == [told]
    assert leader.told_ref("s") == told

    await leader.service.sync_scope(scope_id="s")
    assert clients.told("s") == [told, *newer]


@pytest.mark.asyncio
async def test_a_notice_a_gap_froze_is_told_right_after_it_whatever_the_resync_setting(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No time passes on the loop's clock but the gap's: a retry on its pace would not come."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", False)
    monkeypatch.setattr("opal_server.scopes.owed.RETRY_PACE", (3600.0,))
    async with _running(_Worker()) as worker:

        def told() -> list[str]:
            updates = [data for data in worker.delivered if isinstance(data, PolicyUpdateMessage)]
            return [update.new_policy_hash for update in updates]

        leader = _leader(tmp_path, git_origin, "s", endpoint=worker.endpoint)
        await leader.refresh("s")
        first = _head(git_origin)
        assert told() == [first]

        await worker.lose_the_backbone()
        frozen = git_origin.commit()
        async with leader.telling_owed_scopes():
            with capture_records() as logs:
                await leader.refresh("s")
            assert told() == [first]
            assert leader.told_ref("s") == first
            [line] = starting_with(logs.deployed, NOT_TOLD)
            assert line["level"].name == "WARNING"

            await worker.get_it_back()
            await leader.task._catch_up_after_gap()
            await until(lambda: not leader.service.owed)

    assert told() == [first, frozen]


@pytest.mark.asyncio
async def test_no_scope_is_tried_while_the_gap_lasts(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = LoopClock()
    async with _running(_Worker()) as worker:
        leader = _leader(tmp_path, git_origin, "s", endpoint=worker.endpoint)
        await worker.lose_the_backbone()
        await leader.refresh("s")
        synced: list[str] = []

        async def sync_scope(*, scope_id: str, **_options: object) -> None:
            synced.append(scope_id)

        monkeypatch.setattr(leader.service, "sync_scope", sync_scope)
        async with leader.telling_owed_scopes():
            await loop_turns()
            # Its clone's turn comes, and comes again: the gap goes on.
            for wait in RETRY_PACE:
                clock.advance(wait)
                await loop_turns()
    assert synced == []
    assert "s" in leader.service.owed


@pytest.mark.asyncio
async def test_a_clone_that_cannot_be_read_keeps_the_notices_owed_and_logs_one_error(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scopes of one clone fail for the same reason: one ERROR, the others at DEBUG."""
    clock = LoopClock()
    leader = _leader(tmp_path, git_origin, "s1", "s2", "s3")
    await leader.service.sync_scopes()
    changed = git_origin.commit()
    del leader.clients.notices[:]

    def unreadable(path: Path) -> Never:
        raise git.InvalidGitRepositoryError(path)

    with monkeypatch.context() as patched, capture_records() as logs:
        patched.setattr(git, "Repo", unreadable)
        await leader.service.sync_scopes()
    lines = starting_with(logs.emitted, NOT_TOLD)
    assert sorted(line["level"].name for line in lines) == ["DEBUG", "DEBUG", "ERROR"]
    assert leader.clients.notices == []
    assert len(leader.service.owed) == 3

    async with leader.telling_owed_scopes():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.owed)
    assert sorted(leader.clients.notices) == [(s, changed) for s in ("s1", "s2", "s3")]


@pytest.mark.asyncio
async def test_a_scope_deleted_or_without_its_branch_leaves_the_list(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    clock = LoopClock()
    leader = _leader(tmp_path, git_origin, "deleted")
    await leader.store.put(git_scope("branchless", git_origin.url, "dev"))
    leader.clients.refuses = lambda _scope_id: True
    await leader.service.sync_scopes()
    assert len(leader.service.owed) == 2

    leader.clients.refuses = lambda _scope_id: False
    del leader.store.scopes["deleted"]
    git_origin.delete("dev")
    clone = GitPolicyFetcher.repo_clone_path(
        leader.base_dir, leader.store.scopes["branchless"].policy
    )
    repo = pygit2.Repository(str(clone))
    repo.references.delete("refs/remotes/origin/dev")
    repo.free()
    async with leader.telling_owed_scopes():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.owed)
    assert leader.clients.notices == []


def _lose_the_branch(clone: Path) -> None:
    repo = pygit2.Repository(str(clone))
    repo.references.delete("refs/remotes/origin/master")
    repo.free()


@pytest.mark.asyncio
@pytest.mark.parametrize("lose", [shutil.rmtree, _lose_the_branch], ids=["clone", "branch"])
async def test_owed_scopes_leave_a_repository_that_fails_to_what_tries_it_again(
    tmp_path: Path,
    git_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
    lose: Callable[[Path], None],
) -> None:
    """Their clone has nothing to tell them of, and its repository does not answer.

    Without the change each of them clones or fetches it for itself, one after the other and
    again and again, and each failure doubles the time the source is left alone.
    """
    clock = LoopClock()
    scope_ids = [f"s{n}" for n in range(12)]
    leader = _leader(tmp_path, git_origin, *scope_ids)
    leader.clients.refuses = lambda _scope_id: True
    await leader.service.sync_scopes()
    leader.clients.refuses = lambda _scope_id: False
    lose(leader.clone_of("s0"))
    asked: list[str] = []
    synced: list[str] = []
    sync_scope = leader.service.sync_scope

    async def no_answer(*_args: object, **options: Any) -> Never:
        asked.append("git")
        options["on_gone"](False)  # noqa: FBT003  # OnGone takes its flag positionally
        raise GitCliError(128, "fatal: unable to access the remote: Failed to connect")

    async def counted(*, scope_id: str, **options: Any) -> None:
        await sync_scope(scope_id=scope_id, **options)
        synced.append(scope_id)

    with monkeypatch.context() as patched:
        patched.setattr(leader.service, "sync_scope", counted)
        patched.setattr(git_fetcher, "cli_clone", no_answer)
        patched.setattr(git_fetcher, "cli_fetch", no_answer)
        async with leader.telling_owed_scopes():
            await loop_turns()
            for _ in range(4):
                tried = len(synced)
                clock.advance(RETRY_PACE[-1])
                await until(lambda tried=tried: len(synced) > tried)
                await until(
                    lambda: not any(c.running for c in leader.service.owed._clones.values())
                )
    assert asked == ["git"]
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["s0"].policy)
    assert source_id not in GitPolicyFetcher.source_backoff
    assert len(leader.service.owed) == len(scope_ids)

    async with leader.trying_again():
        await loop_turns()
        clock.advance(RETRY_PACE[-1])
        await until(lambda: not leader.service.fetches)
        clock.advance(RETRY_PACE[-1])
        await until(lambda: not leader.service.owed)
    assert sorted(leader.clients.notices) == sorted((s, _head(git_origin)) for s in scope_ids)


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_read_keeps_the_scope_on_the_list(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = LoopClock()
    leader = _leader(tmp_path, git_origin, "s")
    leader.clients.refuses = lambda _scope_id: True
    await leader.refresh("s")
    leader.clients.refuses = lambda _scope_id: False
    reads: list[str] = []

    async def unreachable(scope_id: str) -> Never:
        reads.append(scope_id)
        msg = "the store is down"
        raise ConnectionError(msg)

    async with leader.telling_owed_scopes():
        with monkeypatch.context() as patched:
            patched.setattr(leader.store, "get", unreachable)
            await loop_turns()
            clock.advance(RETRY_PACE[0])
            await until(lambda: reads)
            await loop_turns()
        assert "s" in leader.service.owed
        assert not leader.service.fetches, "a notice's own try asks for a fetch as well"
        clock.advance(RETRY_PACE[1])
        await until(lambda: not leader.service.owed)
    assert leader.clients.told("s") == [_head(git_origin)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "clones_each_try"),
    [
        pytest.param("Failed to connect to its port", 1, id="no answer"),
        pytest.param("Permission denied (publickey).", 0, id="key refused"),
    ],
)
async def test_an_owed_scope_whose_new_source_cannot_be_cloned_waits_for_the_clone(
    *,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    clones_each_try: int,
) -> None:
    """Only what tries failed fetches again asks for it, and not when somebody has to repair it.

    With a clone for each try of the notice too, a silent host is asked twice as often, and a
    refused key is tried every minute. Each failure would count in the source's backoff.
    """
    clock = LoopClock()
    old, new = make_origin(tmp_path / "old.git"), make_origin(tmp_path / "new.git")
    leader = _leader(tmp_path, old, "s")
    await leader.refresh("s")
    leader.clients.refuses = lambda _scope_id: True
    old.commit()
    await leader.refresh("s")
    leader.clients.refuses = lambda _scope_id: False
    await leader.store.put(git_scope("s", new.url, "master"))
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["s"].policy)
    clones: list[str] = []

    async def _refused(fetcher: GitPolicyFetcher) -> Never:
        clones.append(fetcher._source_id)
        raise GitCliError(128, f"fatal: {failure}")

    def tried_since(tries: int) -> bool:
        owed = leader.service.owed
        running = any(clone.running for clone in owed._clones.values())
        return owed._scopes["s"].failures > tries and not running

    async with leader.trying_again():
        with monkeypatch.context() as patched:
            patched.setattr(GitPolicyFetcher, "_clone_measured", _refused)
            await leader.refresh("s", repointed=True)
            assert clones == [source_id]
            for wait in RETRY_PACE:
                tries, made = leader.service.owed._scopes["s"].failures, len(clones)
                clock.advance(wait)
                await until(lambda tries=tries: tried_since(tries))
                await until(lambda made=made: len(clones) >= made + clones_each_try)
                await leader.between_tries()
            assert len(clones) == 1 + clones_each_try * len(RETRY_PACE)
            assert GitPolicyFetcher.source_backoff[source_id].consecutive_failures == 1

        if clones_each_try:
            clock.advance(RETRY_PACE[-1])
        else:
            await leader.refresh("s")
        await until(lambda: "s" not in leader.service.owed)
    assert leader.clients.told("s")[-1] == _head(new)
    assert leader.clients.topics[-1] == ["s:policy:."]


@pytest.mark.asyncio
async def test_the_first_clone_that_an_owed_scope_asks_for_is_not_counted_in_the_backoff(
    tmp_path: Path, make_origin: Callable[[Path], GitOrigin], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope moved, and the message about it was lost: its next try is the first to know."""
    clock = LoopClock()
    old, new = make_origin(tmp_path / "old.git"), make_origin(tmp_path / "new.git")
    leader = _leader(tmp_path, old, "s")
    leader.clients.refuses = lambda _scope_id: True
    await leader.refresh("s")
    await leader.store.put(git_scope("s", new.url, "master"))
    source_id = GitPolicyFetcher.source_id(leader.store.scopes["s"].policy)

    async def _no_answer(_fetcher: GitPolicyFetcher) -> Never:
        raise GitCliError(128, "fatal: Failed to connect to its port")

    monkeypatch.setattr(GitPolicyFetcher, "_clone_measured", _no_answer)
    async with leader.telling_owed_scopes():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: source_id in leader.service.fetches)
    assert source_id not in GitPolicyFetcher.source_backoff


@pytest.mark.asyncio
async def test_a_repoint_s_notice_that_failed_names_every_directory_when_told_again(
    tmp_path: Path, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """The head of the new source was told before: only a notice of every directory tells it."""
    clock = LoopClock()
    old, new = make_origin(tmp_path / "old.git"), make_origin(tmp_path / "new.git")
    leader = _leader(tmp_path, new, "s")
    await leader.refresh("s")
    await leader.store.put(git_scope("s", old.url, "master"))
    await leader.refresh("s", repointed=True)
    await leader.store.put(git_scope("s", new.url, "master"))
    leader.clients.refuses = lambda _scope_id: True
    await leader.refresh("s", repointed=True)
    leader.clients.refuses = lambda _scope_id: False
    del leader.clients.notices[:]

    async with leader.telling_owed_scopes():
        await loop_turns()
        clock.advance(RETRY_PACE[0])
        await until(lambda: not leader.service.owed)
    assert leader.clients.told("s") == [_head(new)]
    assert leader.clients.topics[-1] == ["s:policy:."]
