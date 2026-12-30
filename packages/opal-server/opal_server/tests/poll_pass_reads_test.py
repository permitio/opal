"""A periodic pass reads the records of the scopes it polls, and every record once in 10 minutes.

The leader knows from its last read of every scope, and from the messages of each PUT and DELETE,
which scopes have ``poll_updates``. A message can get lost, so all records are read again when the
last such read is _READ_ALL_SECONDS old. Only that read can say that a scope is gone: a pass that
read some of them forgets nothing it keeps of the others.

The syncs and the repositories are real, on local disk; the store is in memory, and counts its
reads of many records.
"""

import copy
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, override

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_fetcher, source_trouble
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, _DueRepack
from opal_server.scopes.readiness import required_clones
from opal_server.scopes.service import _READ_ALL_SECONDS
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.git_clone import remote_refs
from opal_server.tests.scope_fakes import WritableScopeStore, git_scope
from opal_server.tests.scope_leader import GitHost, Leader, polled

EVERY_SCOPE = None


class _CountingStore(WritableScopeStore):
    """Notes each read of many records in ``reads``: the ids asked for, or EVERY_SCOPE."""

    def __init__(self, scopes: Iterable[Scope]) -> None:
        super().__init__(scopes)
        self.reads: list[list[str] | None] = []
        # Called once a read of every scope has its records, before the reader gets them.
        self.has_read: Callable[[], None] = lambda: None

    @override
    async def all(self) -> list[Scope]:
        self.reads.append(EVERY_SCOPE)
        found = list(self.scopes.values())
        self.has_read()
        return found

    @override
    async def all_of(self, scope_ids: Sequence[str]) -> list[Scope]:
        self.reads.append(list(scope_ids))
        return [self.scopes[scope_id] for scope_id in scope_ids if scope_id in self.scopes]


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # No clone is marked due for a repack but by the test that is about one.
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(required_clones, "_stored", {})
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


@pytest.fixture
def other_origin(tmp_path: Path, make_origin: Callable[[Path], GitOrigin]) -> GitOrigin:
    """A second repository, whose scopes no test here polls."""
    return make_origin(tmp_path / "other.git")


async def _started(tmp_path: Path, *scopes: Scope) -> tuple[Leader, list[list[str] | None]]:
    """A leader after its first pass, and the reads its store counts from then on."""
    store = _CountingStore(scopes)
    leader = Leader(tmp_path / "base", store=store)
    await leader.runs_pass()
    assert store.reads == [EVERY_SCOPE]
    del store.reads[:]
    del leader.clients.notices[:]
    return leader, store.reads


async def _polls(leader: Leader) -> None:
    await leader.runs_pass(only_poll_updates=True)


# --- which records a poll reads ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_poll_pass_reads_only_the_scopes_that_poll(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Mutation: a poll that reads every record and leaves out most of them fails here."""
    leader, reads = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("s1", git_origin.url, "master"),
        polled(git_scope("p2", git_origin.url, "dev")),
        git_scope("s2", git_origin.url, "feature/x"),
    )
    pushed = {"p1": git_origin.commit("master"), "p2": git_origin.commit("dev")}

    await _polls(leader)

    assert reads == [["p1", "p2"]]
    assert sorted(leader.clients.notices) == sorted(pushed.items())


@pytest.mark.asyncio
async def test_a_poll_pass_with_no_polled_scope_reads_nothing(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    leader, reads = await _started(tmp_path, git_scope("s1", git_origin.url, "master"))

    await _polls(leader)

    assert reads == []


@pytest.mark.asyncio
async def test_the_first_poll_of_a_leader_that_read_nothing_yet_reads_every_scope(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Its first pass failed, or is not through yet: it knows of no scope to poll.

    Mutation: going by the empty index fails here.
    """
    store = _CountingStore([polled(git_scope("p1", git_origin.url, "master"))])
    leader = Leader(tmp_path / "base", store=store)

    await _polls(leader)
    assert store.reads == [EVERY_SCOPE]
    assert leader.clone_of("p1").is_dir()

    await _polls(leader)
    assert store.reads == [EVERY_SCOPE, ["p1"]]


@pytest.mark.asyncio
async def test_a_scope_put_on_another_server_is_polled_once_its_message_came(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Mutation: a sync that does not note whether its scope is polled fails here."""
    leader, reads = await _started(tmp_path, polled(git_scope("p1", git_origin.url, "master")))
    await leader.store.put(polled(git_scope("new", git_origin.url, "dev")))
    await leader.hears({"scope_id": "new", "force_fetch": True, "repointed": True})
    pushed = git_origin.commit("dev")

    await _polls(leader)

    assert reads == [["p1", "new"]]
    assert leader.clients.told("new")[-1] == pushed


@pytest.mark.asyncio
async def test_a_scope_whose_message_was_lost_is_polled_after_the_next_read_of_every_scope(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Mutation: polls that never read every scope again leave it out for good."""
    clock = LoopClock()
    leader, reads = await _started(tmp_path, polled(git_scope("p1", git_origin.url, "master")))
    await leader.store.put(polled(git_scope("new", git_origin.url, "dev")))

    await _polls(leader)
    assert reads == [["p1"]]

    clock.advance(_READ_ALL_SECONDS)
    await _polls(leader)
    assert reads == [["p1"], EVERY_SCOPE]
    pushed = git_origin.commit("dev")
    await _polls(leader)

    assert reads == [["p1"], EVERY_SCOPE, ["p1", "new"]]
    assert leader.clients.told("new")[-1] == pushed


@pytest.mark.asyncio
async def test_a_scope_whose_move_was_not_heard_of_is_told_after_the_next_read_of_every_scope(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The branch it moved to has no new commit, and the scope has no ``poll_updates``.

    Mutation: a poll that only corrects what the leader knows leaves the scope's clients on the
    branch it left, until the next commit on the new one.
    """
    clock = LoopClock()
    leader, _ = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("s1", git_origin.url, "dev"),
        git_scope("moved", git_origin.url, "master"),
    )
    await leader.store.put(git_scope("moved", git_origin.url, "dev"))

    for _ in range(2):
        clock.advance(_READ_ALL_SECONDS)
        await _polls(leader)

    dev = str(git_origin.repo.references["refs/heads/dev"].target)
    assert leader.clients.notices == [("moved", dev)]


@pytest.mark.asyncio
async def test_a_server_that_found_no_news_at_its_start_tells_of_a_move_it_did_not_hear_of(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Mutation: going only by the notices that this process sent fails here."""
    clock = LoopClock()
    scopes = [
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("moved", git_origin.url, "master"),
    ]
    await _started(tmp_path, *scopes)
    GitPolicyFetcher.reset_caches()
    leader = Leader(tmp_path / "base", store=_CountingStore(scopes))
    await leader.runs_pass()
    assert leader.clients.notices == []
    await leader.store.put(git_scope("moved", git_origin.url, "dev"))

    clock.advance(_READ_ALL_SECONDS)
    await _polls(leader)

    dev = str(git_origin.repo.references["refs/heads/dev"].target)
    assert leader.clients.notices == [("moved", dev)]


@pytest.mark.asyncio
async def test_a_source_that_an_unheard_move_names_is_tried_at_the_pace_of_its_failures(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """There is no repository at the address the scope moved to.

    Mutation: a scope that goes on the owed list has it tried once a minute from then on.
    """
    clock = LoopClock()
    leader, _ = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("moved", git_origin.url, "master"),
    )
    nowhere = git_scope("moved", f"file://{tmp_path}/nowhere.git", "master")
    await leader.store.put(nowhere)

    clock.advance(_READ_ALL_SECONDS)
    await _polls(leader)

    trouble = source_trouble.troubles[GitPolicyFetcher.source_id(nowhere.policy)]
    assert trouble.failures == 1
    assert not leader.service.owed


@pytest.mark.asyncio
async def test_a_pass_of_every_scope_puts_off_the_next_read_of_every_scope(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """Mutation: a poll that counts from the last poll that read every scope fails here."""
    clock = LoopClock()
    leader, reads = await _started(tmp_path, polled(git_scope("p1", git_origin.url, "master")))
    clock.advance(_READ_ALL_SECONDS)
    await leader.runs_pass()

    await _polls(leader)

    assert reads == [EVERY_SCOPE, ["p1"]]


def _cannot_be_read() -> None:
    msg = "a record that is not a scope"
    raise ValueError(msg)


@pytest.mark.asyncio
async def test_the_known_scopes_are_polled_while_the_read_of_every_scope_fails(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """One stored record that is not a scope makes that read raise.

    Each poll tries it again, and says so in one ERROR. A poll that ends there leaves every polled
    scope on its commit until the record is repaired. One that takes what it knows for all there
    is forgets what is kept of a clone whose scope it has not heard of.
    """
    clock = LoopClock()
    leader, reads = await _started(tmp_path, polled(git_scope("p1", git_origin.url, "master")))
    assert isinstance(leader.store, _CountingStore)
    unheard_of = {"another-clone": {"never-pushed"}}
    GitPolicyFetcher.missing_branches.update(unheard_of)
    leader.store.has_read = _cannot_be_read
    clock.advance(_READ_ALL_SECONDS)

    for _ in range(2):
        pushed = git_origin.commit("master")
        with capture_records() as logs:
            await _polls(leader)
        assert leader.clients.told("p1")[-1] == pushed
        errors = [r["message"] for r in logs.emitted if r["level"].name in ("ERROR", "CRITICAL")]
        assert len(errors) == 1
        assert "a record that is not a scope" in errors[0]
        assert GitPolicyFetcher.missing_branches == unheard_of

    leader.store.has_read = lambda: None
    await _polls(leader)
    await _polls(leader)

    failed = [EVERY_SCOPE, ["p1"]]
    assert reads == [*failed, *failed, EVERY_SCOPE, ["p1"]]
    assert GitPolicyFetcher.missing_branches == {}


@pytest.mark.asyncio
async def test_a_poll_that_knows_of_no_scope_to_poll_fails_when_the_read_of_every_scope_does(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """It may be that nothing was read yet: ended without an error, it counts as a good sync."""
    store = _CountingStore([polled(git_scope("p1", git_origin.url, "master"))])
    store.has_read = _cannot_be_read
    leader = Leader(tmp_path / "base", store=store)

    with pytest.raises(ValueError, match="a record that is not a scope"):
        await leader.service.sync_scopes(only_poll_updates=True)


@pytest.mark.asyncio
async def test_a_deleted_scope_leaves_the_polled_ones_without_an_error(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The message of its DELETE was lost.

    Mutation: reading the polled scopes with a read that raises for a missing one ends the pass
    and fails here, and so does keeping it on the list.
    """
    leader, reads = await _started(
        tmp_path,
        polled(git_scope("gone", git_origin.url, "dev")),
        polled(git_scope("p1", git_origin.url, "master")),
    )
    del leader.store.scopes["gone"]
    pushed = git_origin.commit("master")

    with capture_records() as logs:
        await _polls(leader)
        await _polls(leader)

    assert reads == [["gone", "p1"], ["p1"]]
    assert leader.clients.notices == [("p1", pushed)]
    assert [r["message"] for r in logs.emitted if r["level"].name in ("ERROR", "CRITICAL")] == []


@pytest.mark.asyncio
async def test_a_scope_deleted_while_a_pass_reads_every_scope_does_not_come_back(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    """The message of the DELETE comes once the read has its record, before the pass notes it.

    Mutation: a pass that only skips a scope it no longer finds stored counts it, and has its
    branch fetched, until every scope is read again.
    """
    store = _CountingStore(
        [git_scope("gone", git_origin.url, "dev"), git_scope("s1", git_origin.url, "master")]
    )
    leader = Leader(tmp_path / "base", store=store)

    def _delete() -> None:
        del store.scopes["gone"]
        leader.service.forget_scope("gone")

    store.has_read = _delete
    await leader.runs_pass()

    assert leader.service.branches.count() == 1
    assert set(leader.service.branches_of(leader.clone_of("s1").name)) == {"master"}


@pytest.mark.asyncio
async def test_a_scope_that_stopped_polling_is_neither_fetched_nor_read_again(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The message of that PUT was lost."""
    leader, reads = await _started(tmp_path, polled(git_scope("s1", git_origin.url, "master")))
    host = GitHost(monkeypatch)
    await leader.store.put(git_scope("s1", git_origin.url, "master"))

    await _polls(leader)
    await _polls(leader)

    assert reads == [["s1"]]
    assert host.asked == []


# --- what a poll does beyond its own scopes ----------------------------------------


@pytest.mark.asyncio
async def test_a_poll_fetches_the_lost_branch_of_a_scope_on_the_clone_that_does_not_poll(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The branches to ask for are those of every scope on the clone.

    Mutation: taking them from the records the pass read leaves the branch out.
    """
    leader, reads = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("waiting", git_origin.url, "late"),
    )
    host = GitHost(monkeypatch)
    git_origin.branch("late")

    await _polls(leader)

    assert reads == [["p1"]]
    assert host.asked == [frozenset({"master", "late"})]
    assert "refs/remotes/origin/late" in remote_refs(leader.clone_of("waiting"))


@pytest.mark.asyncio
async def test_a_due_repack_of_a_clone_no_scope_polls_survives_a_poll_pass(
    tmp_path: Path,
    git_origin: GitOrigin,
    other_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It runs at the end of the poll. Only a read of every scope drops the mark of an unused clone.

    Mutation: giving run_due_repacks the clones of the polled scopes drops the mark and fails here.
    """
    repacked: list[str] = []

    async def _repack(due: _DueRepack, _lock: object) -> None:
        repacked.append(due.source_id)

    monkeypatch.setattr(GitPolicyFetcher, "_repack_due_clone", staticmethod(_repack))
    clock = LoopClock()
    leader, _ = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("s1", other_origin.url, "master"),
    )
    clone = leader.clone_of("s1")
    due = _DueRepack(
        source_id=clone.name, repo_path=str(clone), scope_id="s1", url=other_origin.url
    )
    git_fetcher._repacks_due[clone.name] = due

    await _polls(leader)
    assert repacked == [clone.name]

    git_fetcher._repacks_due[clone.name] = due
    del leader.store.scopes["s1"]
    clock.advance(_READ_ALL_SECONDS)
    await _polls(leader)
    assert repacked == [clone.name]
    assert git_fetcher._repacks_due == {}


@pytest.mark.asyncio
async def test_every_poll_sends_how_many_scopes_are_stored(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: a poll that sends the count of what it read, or none, fails here."""
    counts: list[float] = []

    def _gauge(metric: str, value: float, tags: object = None) -> None:  # noqa: ARG001  # the facade's signature
        if metric == "opal_server.scopes.count":
            counts.append(value)

    monkeypatch.setattr(metrics, "gauge", _gauge)
    leader, _ = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("s1", git_origin.url, "master"),
        git_scope("s2", git_origin.url, "dev"),
    )

    await _polls(leader)
    await leader.store.put(git_scope("s3", git_origin.url, "dev"))
    await leader.hears({"scope_id": "s3", "force_fetch": True, "repointed": True})
    await _polls(leader)

    assert counts == [3, 3, 4]


@pytest.mark.asyncio
async def test_only_a_read_of_every_scope_forgets_what_is_kept_of_the_others(
    tmp_path: Path,
    git_origin: GitOrigin,
    other_origin: GitOrigin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What was logged of a missing branch, who was told what, and the clones readiness waits for.

    Mutation: a poll that takes the records it read for every stored one logs the missing branch
    at ERROR again in the next pass, and warns that no scope uses the required repository.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [other_origin.url])
    clock = LoopClock()
    leader, reads = await _started(
        tmp_path,
        polled(git_scope("p1", git_origin.url, "master")),
        git_scope("s1", other_origin.url, "master"),
        git_scope("waiting", other_origin.url, "never-pushed"),
    )
    other = leader.clone_of("s1").name
    pushed = other_origin.commit("master")
    await leader.runs_pass()

    def _kept() -> list[Any]:
        return copy.deepcopy(
            [
                GitPolicyFetcher.missing_branches.get(other),
                GitPolicyFetcher.told_heads.get(other),
                (other, "master") in GitPolicyFetcher.history_checked,
                required_clones._stored.get(other_origin.url),
            ]
        )

    def _unmatched() -> int:
        return sum("OPAL_SCOPES_READY_REQUIRED_REPOS names" in r["message"] for r in logs.emitted)

    of_every_scope = [{"never-pushed"}, {"s1": pushed}, True, [other]]
    assert _kept() == of_every_scope

    with capture_records() as logs:
        await _polls(leader)
        assert _kept() == of_every_scope

        for scope_id in ("s1", "waiting"):
            del leader.store.scopes[scope_id]
        await _polls(leader)
        assert _kept() == of_every_scope
        assert _unmatched() == 0

        clock.advance(_READ_ALL_SECONDS)
        await _polls(leader)

    assert reads == [EVERY_SCOPE, ["p1"], ["p1"], EVERY_SCOPE]
    assert _kept() == [None, None, False, None]
    assert _unmatched() == 1
