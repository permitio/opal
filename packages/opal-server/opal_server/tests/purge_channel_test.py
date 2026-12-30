import asyncio
import contextlib
import datetime as dt
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Never, cast

import pygit2
import pytest
import redis.exceptions
from fastapi_websocket_pubsub import ALL_TOPICS
from fastapi_websocket_pubsub.event_notifier import Subscription
from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
from fastapi_websocket_rpc import RpcRefusedError
from fastapi_websocket_rpc.rpc_channel import RpcChannel
from opal_common.config import opal_common_config
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    _mark_git_op_done,
    _mark_git_op_started,
)
from opal_server.pubsub import PubSub
from opal_server.scopes.purge import (
    LeaderScopePurger,
    ScopePurgeCommand,
    confined_clone_path,
    handle_purge_message,
    purge_local_memory,
    subscribe_worker_purge_handler,
)
from opal_server.scopes.record_encryption import ScopeRecordError
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.scope_fakes import FirstOnAll
from opal_server.tests.scope_fakes import TopicListPubSub as _RecordingPubSub
from opal_server.tests.scope_fakes import git_scope as _scope


def test_purge_channel_config_default() -> None:
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.SCOPES_PURGE_CHANNEL == "__opal_scope_purge__"


@pytest.fixture(autouse=True)
def clear_caches() -> Iterator[None]:
    yield from cleared_fetcher_caches()


@pytest.fixture(autouse=True)
def store_read_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read of a test's scope store gets 30 seconds, not the default 10.

    It ends at once; the wait only turns a read that never ends into a failure.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_STORE_READ_TIMEOUT", 30.0)


def _cmd(
    sid: str = "sid-1", path: str = "/clones/sid-1", *, confirmed: bool = False
) -> ScopePurgeCommand:
    return ScopePurgeCommand(
        source_id=sid,
        clone_path=path,
        scope_id="s1",
        reason="delete",
        confirmed=confirmed,
    )


def _real_sid() -> str:
    # 64 hex + shard index, matching GitPolicyFetcher.source_id's shape
    return "a" * 64 + "-0"


def _derived_path(base_dir: Path, sid: str) -> str:
    return str(GitPolicyFetcher.base_dir(Path(base_dir)) / sid)


def test_purge_local_memory_pops_repo_and_timestamp_but_never_locks() -> None:
    GitPolicyFetcher.repos["/clones/sid-1"] = cast(pygit2.Repository, object())
    GitPolicyFetcher.repos_last_fetched["sid-1"] = dt.datetime.now(dt.UTC)
    lock = asyncio.Lock()
    GitPolicyFetcher.repo_locks["sid-1"] = lock

    purge_local_memory("sid-1", "/clones/sid-1")

    assert "/clones/sid-1" not in GitPolicyFetcher.repos
    assert "sid-1" not in GitPolicyFetcher.repos_last_fetched
    # Lock-identity invariant: only lock holders may pop repo_locks.
    assert GitPolicyFetcher.repo_locks["sid-1"] is lock


def test_purge_local_memory_skips_forget_repo_while_git_op_in_flight() -> None:
    """Freeing a pygit2 handle while a pool thread still uses it is a crash risk.

    Freeing a pygit2 handle while a pool thread still uses it is a crash
    risk — the handle must survive; the timestamp pop is still safe.
    """
    GitPolicyFetcher.repos["/clones/sid-1"] = cast(pygit2.Repository, object())
    GitPolicyFetcher.repos_last_fetched["sid-1"] = dt.datetime.now(dt.UTC)
    _mark_git_op_started("sid-1")
    try:
        purge_local_memory("sid-1", "/clones/sid-1")
    finally:
        _mark_git_op_done("sid-1")

    assert "/clones/sid-1" in GitPolicyFetcher.repos  # handle survived
    assert "sid-1" not in GitPolicyFetcher.repos_last_fetched


@pytest.mark.asyncio
async def test_handle_purge_message_parses_and_purges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    sid = _real_sid()
    path = _derived_path(tmp_path, sid)
    GitPolicyFetcher.repos[path] = cast(pygit2.Repository, object())
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)

    await handle_purge_message(None, _cmd(sid=sid, path=path, confirmed=True).model_dump())

    assert path not in GitPolicyFetcher.repos
    assert sid not in GitPolicyFetcher.repos_last_fetched
    # The handler mints a repo_locks entry through lock_source and must pop it
    # under the lock, or every purged source leaks one (invariant I4).
    assert sid not in GitPolicyFetcher.repo_locks, "worker purge left a stray lock"


@pytest.mark.asyncio
async def test_handle_purge_message_ignores_unconfirmed_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workers must not purge on a raw request, only on the leader's confirmation.

    Workers must not purge on a raw request — only the leader's sibling-
    checked confirmation may drop cache entries (over-purge of a shared source
    was a bed regression).

    Uses a VALID source_id and seeds the cache at its DERIVED path, so the ONLY
    thing that can stop the purge is the `confirmed` gate. With the old
    `sid="sid-1"` the handler returned at the malformed-source_id branch instead
    (after the gate), so the test passed even with the gate deleted and never
    actually observed it.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    sid = _real_sid()
    path = _derived_path(tmp_path, sid)
    GitPolicyFetcher.repos[path] = cast(pygit2.Repository, object())
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)

    # confirmed defaults False -> a raw request; the gate must stop it.
    await handle_purge_message(None, _cmd(sid=sid, path=path).model_dump())

    assert path in GitPolicyFetcher.repos
    assert sid in GitPolicyFetcher.repos_last_fetched


@pytest.mark.asyncio
async def test_handle_purge_message_tolerates_garbage_payload() -> None:
    # Must not raise — a bad message must never kill the subscription.
    await handle_purge_message(None, {"nonsense": True})
    await handle_purge_message(None, None)
    await handle_purge_message(None, "not-a-dict")


# --- SCOPES_PURGE_CHANNEL is server-internal; external RPC peers (clients/
# PDPs) must not be able to publish or subscribe to it (a forged purge would
# churn the whole fleet's caches). The restriction runs only when a channel is
# present (external peer); legitimate server/broadcaster traffic is channel=None
# and never reaches it. See PubSub._reject_external_purge_channel. ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topics", "rejected"),
    [
        pytest.param([opal_server_config.SCOPES_PURGE_CHANNEL], True, id="purge"),
        # A forged one has every named scope's clients fetch their whole policy.
        pytest.param([opal_server_config.SCOPES_REFUSED_TOPIC], True, id="refused-scopes"),
        pytest.param(
            ["policy:some_dir", opal_server_config.SCOPES_PURGE_CHANNEL],
            True,
            id="purge-mixed-with-others",
        ),
        # The same callback guards subscribe, and notify() fans every published
        # topic (purge included) to the ALL_TOPICS bucket. No opal-client
        # subscribes to ALL_TOPICS; the broadcaster does, with channel=None.
        pytest.param(ALL_TOPICS, True, id="all-topics"),
        # The only channel a real opal-client publishes to (STATISTICS enabled).
        pytest.param(
            [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
            False,
            id="client-stats",
        ),
        pytest.param(["policy:dir_a", "data:tenant/x"], False, id="client-topics"),
    ],
)
async def test_purge_channel_restriction_for_an_external_peer(
    topics: list[str], *, rejected: bool
) -> None:
    expectation = pytest.raises(RpcRefusedError) if rejected else contextlib.nullcontext()
    with expectation:
        await PubSub._reject_external_purge_channel(topics, cast(RpcChannel, object()))


class FakeScopeRepository(FirstOnAll):
    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def all(self) -> list[Scope]:
        await asyncio.sleep(0)
        return list(self._scopes.values())

    async def delete(self, scope_id: str) -> None:
        await asyncio.sleep(0)
        self._scopes.pop(scope_id, None)


def _confirmations(pubsub: _RecordingPubSub) -> list[dict[str, Any]]:
    return [d for _, d in pubsub.published if d.get("confirmed")]


def _make_clone(tmp_path: Path, source: GitPolicyScopeSource) -> Path:
    clone = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    clone.mkdir(parents=True)
    (clone / "marker").write_text("x")
    return clone


@pytest.mark.asyncio
async def test_leader_confirms_memory_purge_for_unshared_source(tmp_path: Path) -> None:
    """The leader authorizes the fleet-wide MEMORY purge and touches no disk.

    Disk reclaim on delete belongs to the DELETE-serving worker's floor
    (ScopesService._purge_local_clone_best_effort); distributed disk
    reclaim is the orphan sweep's. Mutation: dropping the confirmation
    publish fails here.
    """
    dead = _scope("dead", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    clone = _make_clone(tmp_path, dead.policy)
    GitPolicyFetcher.repo_locks[sid] = asyncio.Lock()
    pubsub = _RecordingPubSub()

    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    task = await purger.handle(
        None,
        ScopePurgeCommand(
            source_id=sid, clone_path=str(clone), scope_id="dead", reason="delete"
        ).model_dump(),
    )
    assert task is not None
    await task

    assert _confirmations(pubsub), "no memory purge was authorized"
    assert len(pubsub.published) == 1
    _, payload = pubsub.published[0]
    assert payload["confirmed"] is True
    assert payload["source_id"] == sid
    assert clone.exists(), "the leader must not mutate the clone tree"
    assert sid not in GitPolicyFetcher.repo_locks  # popped under the held lock


@pytest.mark.asyncio
async def test_leader_keeps_disk_when_live_sibling_shares_source(tmp_path: Path) -> None:
    survivor = _scope("survivor", "https://git/shared.git")
    sid = GitPolicyFetcher.source_id(survivor.policy)
    clone = _make_clone(tmp_path, survivor.policy)

    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([survivor])),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    task = await purger.handle(
        None,
        ScopePurgeCommand(
            source_id=sid,
            clone_path=str(clone),
            scope_id="deleted-sibling",
            reason="delete",
        ).model_dump(),
    )
    assert task is not None
    await task

    # The withheld confirmation and the kept lock entry are the assertions with
    # teeth: clone.exists() cannot fail now that the leader has no disk role.
    assert not _confirmations(pubsub), (
        "authorized a fleet-wide purge of a source a live sibling still shares"
    )
    assert sid in GitPolicyFetcher.repo_locks, "drained a live source's lock"
    assert clone.exists(), "shared clone must survive a sibling's delete"


@pytest.mark.asyncio
async def test_leader_confirms_even_while_a_git_op_is_in_flight(tmp_path: Path) -> None:
    """The leader confirms even while a git op is in flight: it has no disk work to defer.

    The leader has no disk work left to defer, so an in-flight git op no
    longer gates the confirmation — each worker's purge_local_memory applies
    its own in-flight guard when freeing its own handle.
    """
    dead = _scope("dead", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    clone = _make_clone(tmp_path, dead.policy)
    pubsub = _RecordingPubSub()

    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    _mark_git_op_started(sid)
    try:
        task = await purger.handle(
            None,
            ScopePurgeCommand(
                source_id=sid,
                clone_path=str(clone),
                scope_id="dead",
                reason="repoint",
            ).model_dump(),
        )
        assert task is not None
        await task
    finally:
        _mark_git_op_done(sid)

    assert _confirmations(pubsub), "in-flight op wrongly withheld the memory purge"
    assert clone.exists(), "rmtree while a git thread touches the repo is unsafe"
    assert not purger._pending_purges, "nothing should be queued after the purge"


class _FailingStore(FirstOnAll):
    """A store whose every read raises ``error``."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def all(self) -> Never:
        raise self._error


class _SilentStore(FirstOnAll):
    """A store that never answers a read; ``asked`` is set by the first one."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()

    async def all(self) -> list[Scope]:
        self.asked.set()
        await asyncio.Event().wait()
        return []


async def _leader_that_knows(
    sid: str, store: FirstOnAll, base_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> LeaderScopePurger:
    """The leader's purger over ``store``, in a process that has fetched source ``sid``.

    Its endpoint runs the handler every worker has, so a confirmed purge drops what the
    process knows of the source.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(base_dir))
    GitPolicyFetcher.repos_last_fetched[sid] = dt.datetime.now(dt.UTC)
    monkeypatch.setitem(GitPolicyFetcher.scope_branches, sid, {"sibling": "main"})
    endpoint = PubSubEndpoint()
    await subscribe_worker_purge_handler(endpoint)
    return LeaderScopePurger(
        base_dir=base_dir, scopes=cast(ScopeRepository, store), pubsub_endpoint=endpoint
    )


def _assert_nothing_was_purged(sid: str) -> None:
    assert GitPolicyFetcher.scope_branches.get(sid) == {"sibling": "main"}, (
        "a check without an answer purged a source a sibling may still use"
    )
    assert sid in GitPolicyFetcher.repos_last_fetched
    assert sid not in GitPolicyFetcher.repo_locks, "left a lock on a source nobody may use"


@pytest.mark.asyncio
async def test_a_confirmed_purge_drops_what_the_process_knows_of_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for the two tests below: a check that finds no scope does purge."""
    sid = _real_sid()
    purger = await _leader_that_knows(sid, FakeScopeRepository([]), tmp_path, monkeypatch)

    await purger.purge_source_if_unshared(_cmd(sid=sid))

    assert sid not in GitPolicyFetcher.scope_branches
    assert sid not in GitPolicyFetcher.repos_last_fetched


@pytest.mark.parametrize("reason", ["delete", "repoint"])
@pytest.mark.parametrize(
    ("error", "shown"),
    [
        pytest.param(
            redis.exceptions.ConnectionError("Connection closed by server."),
            "ConnectionError: Connection closed by server.",
            id="store-down",
        ),
        pytest.param(
            ScopeRecordError("other", "k9", "does not open"),
            "ScopeRecordError: The stored record of scope 'other' does not open",
            id="record-not-readable",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_sibling_check_that_fails_confirms_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, error: Exception, shown: str
) -> None:
    """A check that failed does not know whether another scope uses the source.

    So nothing is purged, after a delete as after a repoint: the scopes that do use the
    source would lose what every worker knows of it. The WARNING gives the error's
    message, which a Redis error's repr leaves out from redis-py 7.2 on.

    Mutation: taking the failure for "no scope uses it" (``sharer = None`` in place of the
    return), for either reason, fails here.
    """
    sid = _real_sid()
    purger = await _leader_that_knows(sid, _FailingStore(error), tmp_path, monkeypatch)
    cmd = _cmd(sid=sid).model_copy(update={"reason": reason})

    with capture_records() as logs:
        await purger.purge_source_if_unshared(cmd)

    _assert_nothing_was_purged(sid)
    [line] = starting_with(logs.deployed, f"Sibling check for {sid} failed on a {reason};")
    assert line["level"].name == "WARNING"
    assert "not confirming" in line["message"]
    assert shown in line["message"]


@pytest.mark.parametrize("reason", ["delete", "repoint"])
@pytest.mark.asyncio
async def test_a_sibling_check_that_takes_too_long_confirms_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """The check ends after SCOPES_STORE_READ_TIMEOUT, and that is no answer either.

    Mutation: ``sharer = None`` on the timeout, for either reason, fails here.
    """
    clock = LoopClock()
    monkeypatch.setattr(opal_server_config, "SCOPES_STORE_READ_TIMEOUT", 3600.0)
    sid = _real_sid()
    store = _SilentStore()
    purger = await _leader_that_knows(sid, store, tmp_path, monkeypatch)
    cmd = _cmd(sid=sid).model_copy(update={"reason": reason})

    with capture_records() as logs:
        purge = asyncio.create_task(purger.purge_source_if_unshared(cmd))
        async with asyncio.timeout(30):
            await store.asked.wait()
        clock.advance(3600)
        async with asyncio.timeout(30):
            await purge

    _assert_nothing_was_purged(sid)
    [line] = starting_with(logs.deployed, f"Sibling check for {sid} timed out after 3600.0s")
    assert line["level"].name == "WARNING"
    assert f"on a {reason}; not confirming" in line["message"]


@pytest.mark.asyncio
async def test_leader_handle_returns_fast_and_purge_waits_for_lock(tmp_path: Path) -> None:
    """Handle() returns promptly while the source lock is held; the purge waits for it.

    Handle() must return promptly even while the source lock is held (the
    publish path awaits it inline — DELETE/PUT latency contract), while the
    background purge still serializes on the lock.
    """
    dead = _scope("dead", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    clone = _make_clone(tmp_path, dead.policy)

    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    lock = GitPolicyFetcher.repo_locks.setdefault(sid, asyncio.Lock())
    await lock.acquire()
    try:
        task = await asyncio.wait_for(
            purger.handle(
                None,
                ScopePurgeCommand(
                    source_id=sid,
                    clone_path=str(clone),
                    scope_id="dead",
                    reason="delete",
                ).model_dump(),
            ),
            timeout=30,
        )
        assert task is not None
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done(), "purge ran while the fetch held the source lock"
        assert not _confirmations(pubsub), "confirmed without taking the lock"
    finally:
        lock.release()

    await asyncio.wait_for(task, timeout=30)
    assert _confirmations(pubsub)


@pytest.mark.asyncio
async def test_leader_handle_tolerates_garbage_payload(tmp_path: Path) -> None:
    """A malformed purge message never raises out of the leader handler.

    A malformed purge message must never raise out of the leader handler — a
    raised exception could kill the pub/sub subscription.
    """
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=None,
    )
    assert await purger.handle(None, {"nonsense": True}) is None
    assert await purger.handle(None, None) is None
    assert await purger.handle(None, "not-a-dict") is None


@pytest.mark.asyncio
async def test_leader_ignores_confirmation_broadcasts(tmp_path: Path) -> None:
    dead = _scope("dead", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    clone = _make_clone(tmp_path, dead.policy)
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=None,
    )
    task = await purger.handle(
        None,
        ScopePurgeCommand(
            source_id=sid,
            clone_path=str(clone),
            scope_id="dead",
            reason="delete",
            confirmed=True,
        ).model_dump(),
    )
    assert task is None
    assert clone.exists(), "leader acted on its own confirmation broadcast"


@pytest.mark.asyncio
async def test_confirmation_is_published_while_holding_the_source_lock(tmp_path: Path) -> None:
    """The confirmation frees this process's pygit2 handle via the inline local subscriber.

    It MUST be published under lock_source, or a re-created scope's sync can cache a fresh handle in
    the gap and have it freed mid- _notify_on_changes (use-after-free).

    Discriminates by capturing the lock object BEFORE the purge runs, then
    checking ``.locked()`` from inside the fake endpoint's ``publish()``.
    ``publish()`` runs on the purge's own task, so this is a same-task state
    check, not a cross-task race: if the publish call happens before the
    ``async with`` block has exited, the lock is still held and ``.locked()``
    is True; if it happens after, the lock was already released and
    ``.locked()`` is False. The lock is popped from ``repo_locks`` under the
    lock before the confirm, so this check must use the captured reference,
    not a fresh dict lookup.
    """
    dead = _scope("dead", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    clone = _make_clone(tmp_path, dead.policy)
    # Capture the lock object the purge will acquire, before it runs.
    source_lock = GitPolicyFetcher.repo_locks.setdefault(sid, asyncio.Lock())
    lock_state_at_publish = []

    class LockProbingEndpoint:
        async def publish(self, _topics: list[str], _data: object = None) -> None:
            lock_state_at_publish.append(source_lock.locked())

    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=cast(PubSubEndpoint, LockProbingEndpoint()),
    )
    task = await purger.handle(
        None,
        ScopePurgeCommand(
            source_id=sid,
            clone_path=str(clone),
            scope_id="dead",
            reason="delete",
        ).model_dump(),
    )
    assert task is not None
    await task
    assert lock_state_at_publish == [True], (
        f"confirmation published outside lock_source: {lock_state_at_publish}"
    )


@pytest.mark.asyncio
async def test_leader_rejects_malformed_source_id(tmp_path: Path) -> None:
    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    task = await purger.handle(
        None,
        ScopePurgeCommand(
            source_id="../../etc",
            clone_path=str(tmp_path / "evil"),
            scope_id="d",
            reason="delete",
        ).model_dump(),
    )
    assert task is not None
    await task
    assert not _confirmations(pubsub), "authorized a purge for a malformed source_id"


@pytest.mark.asyncio
async def test_concurrent_purges_for_shared_source_do_not_both_skip(tmp_path: Path) -> None:
    a = _scope("a", "https://git/shared.git")
    b = _scope("b", "https://git/shared.git")
    sid = GitPolicyFetcher.source_id(a.policy)
    assert sid == GitPolicyFetcher.source_id(b.policy)
    clone = _make_clone(tmp_path, a.policy)
    repo = FakeScopeRepository([a, b])
    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, repo),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )

    async def delete_then_purge(scope_id: str) -> None:
        await repo.delete(scope_id)
        task = await purger.handle(
            None,
            ScopePurgeCommand(
                source_id=sid, clone_path=str(clone), scope_id=scope_id, reason="delete"
            ).model_dump(),
        )
        assert task is not None
        await task

    await asyncio.gather(delete_then_purge("a"), delete_then_purge("b"))
    assert _confirmations(pubsub), (
        "both purges skipped — the shared source's caches leaked fleet-wide"
    )


@pytest.mark.asyncio
async def test_recreate_after_delete_serializes_and_sees_clean_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The third dropped PR2 regression, ported to the fleet-purge design.

    A re-created scope's first sync queued while the leader is purging
    the old source must run only AFTER the purge completes, on the
    freshly-minted lock, and see clean caches — never the stale pygit2
    handle the purge is about to free. Delete and purge are no longer
    synchronous, so lock_source is the only thing serializing them; this
    is the use-after-free the confirmation-under- lock discipline exists
    to prevent.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    sid = _real_sid()
    clone_path = _derived_path(tmp_path, sid)
    GitPolicyFetcher.repos[clone_path] = cast(
        pygit2.Repository, object()
    )  # stale handle from before the delete

    # Leader purge for a source no live scope maps to (it was deleted). It
    # authorizes under lock_source and publishes; publish() runs the every-worker
    # handler INLINE on this task, and that is what drops the cached handle — so
    # a real endpoint is required for the "clean caches" half to mean anything.
    endpoint = PubSubEndpoint()
    await subscribe_worker_purge_handler(endpoint)
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=endpoint,
    )
    cmd = _cmd(sid=sid, path=clone_path, confirmed=False)

    order = []
    gate = GitPolicyFetcher.repo_locks.setdefault(sid, asyncio.Lock())
    await gate.acquire()  # stands in for the in-flight op the purge queues behind
    try:

        async def deleter() -> None:
            await purger.purge_source_if_unshared(cmd)
            order.append("purge-done")

        async def recreator() -> None:  # the re-created scope's first sync
            async with GitPolicyFetcher.lock_source(sid):
                order.append(("recreate-in", clone_path in GitPolicyFetcher.repos))

        d = asyncio.create_task(deleter())
        for _ in range(5):
            await asyncio.sleep(0)  # purge queues on the held lock first
        r = asyncio.create_task(recreator())
        for _ in range(5):
            await asyncio.sleep(0)  # recreate queues behind it
    finally:
        gate.release()

    await asyncio.wait_for(asyncio.gather(d, r), timeout=30)
    # Recreate ran AFTER the purge, and saw the handle already gone (clean caches).
    assert order == ["purge-done", ("recreate-in", False)]


# --- Each test below fails when one guard of the purge is taken out. ---


@pytest.mark.asyncio
async def test_handle_purge_message_waits_for_the_source_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The every-worker handler must free the pygit2 handle only under lock_source.

    Without the lock, forget_repo -> Repository.free() can land while a
    re-created scope's sync holds that handle across an await (and then
    set_target()s it) — the use-after-free the leader path avoids, on
    every process except the publisher. Mutation: replacing the
    `async with lock_source(...)` with `if True:` must fail here.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    sid = _real_sid()
    path = _derived_path(tmp_path, sid)
    GitPolicyFetcher.repos[path] = cast(pygit2.Repository, object())

    holder = GitPolicyFetcher.repo_locks.setdefault(sid, asyncio.Lock())
    await holder.acquire()  # stands in for the sync holding the handle
    task = asyncio.create_task(
        handle_purge_message(None, _cmd(sid=sid, path=path, confirmed=True).model_dump())
    )
    try:
        for _ in range(10):
            await asyncio.sleep(0)
        assert path in GitPolicyFetcher.repos, "handle freed while another holder owned lock_source"
        assert not task.done()
    finally:
        holder.release()

    await asyncio.wait_for(task, timeout=30)
    assert path not in GitPolicyFetcher.repos  # freed once the lock was free


@pytest.mark.asyncio
async def test_inline_confirmation_delivery_does_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The inline delivery of the confirmation does not deadlock on the held source lock.

    Publish() runs local subscribers INLINE, so the confirmation issued
    inside purge_source_if_unshared's held lock_source re-enters
    handle_purge_message, which asks for the same non-reentrant lock.

    The only reason that is not a deadlock is that repo_locks.pop runs
    BEFORE the publish, so the handler mints a fresh lock. Every other
    purge test uses a recording fake endpoint and cannot see this;
    mutation: moving the pop below the publish must fail here (it hangs,
    hence the wait_for).
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    dead = _scope("dead", "https://git/inline-delivery.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    clone = _make_clone(tmp_path, dead.policy)
    GitPolicyFetcher.repos[str(clone)] = cast(pygit2.Repository, object())

    endpoint = PubSubEndpoint()  # real EventNotifier, no broadcaster
    await subscribe_worker_purge_handler(endpoint)  # the every-worker handler
    received: list[dict[str, Any]] = []

    async def _recorder(_subscription: Subscription, data: dict[str, Any]) -> None:
        received.append(data)

    await endpoint.subscribe([opal_server_config.SCOPES_PURGE_CHANNEL], _recorder)

    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=endpoint,
    )
    await asyncio.wait_for(
        purger.purge_source_if_unshared(_cmd(sid=sid, path=str(clone))), timeout=30
    )

    # Proves the confirmation really was delivered inline on this task (so the
    # no-deadlock assertion above is meaningful, not vacuous).
    assert [d["confirmed"] for d in received] == [True]
    assert sid not in GitPolicyFetcher.repo_locks


@pytest.mark.asyncio
async def test_stop_awaits_a_slow_pending_purge(tmp_path: Path) -> None:
    """LeaderScopePurger.stop must actually drain: mutation to `return None` must fail here."""
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=None,
    )
    finished = []

    async def _slow(cmd: ScopePurgeCommand) -> None:
        await loop_turns()  # more than a stop() that does not wait takes
        finished.append(cmd.source_id)

    purger.purge_source_if_unshared = _slow
    sid = _real_sid()
    await purger.handle(None, _cmd(sid=sid).model_dump())
    assert finished == [], "handle must return before the purge completes"

    await purger.stop()

    assert finished == [sid], "stop() did not await the in-flight purge"


@pytest.mark.asyncio
async def test_handle_ignores_purge_requests_once_stopping(tmp_path: Path) -> None:
    """After signal_stop, no new purge may be queued.

    After signal_stop, no new purge may be queued — the watcher's drain is
    bounded and would abandon it, or it would start an rmtree nothing waits
    on.
    """
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=None,
    )
    purger.signal_stop()

    assert await purger.handle(None, _cmd(sid=_real_sid()).model_dump()) is None
    assert not purger._pending_purges


# --- The SECURITY confinement guard had no falsifiable test: gutting
# git_fetcher.SOURCE_ID_RE so confined_clone_path never rejects anything left the whole
# suite green. These fail when it does. ---


@pytest.mark.parametrize(
    "hostile",
    [
        "../../etc/passwd",
        "../victim",
        "a" * 64 + "-0/../../escape",
        "a" * 63 + "-0",  # one hex short
        "A" * 64 + "-0",  # uppercase is not [0-9a-f]
        "a" * 64,  # no shard index
        "a" * 64 + "-",  # empty shard index
        "a" * 64 + "-0\n",  # trailing newline (\Z, not $)
        "a" * 64 + "-\u0660",  # Arabic-Indic digit zero: \d would match, [0-9] must not
        "",
    ],
)
def test_confined_clone_path_rejects_hostile_source_ids(tmp_path: Path, hostile: str) -> None:
    """Mutation: relaxing git_fetcher.SOURCE_ID_RE (e.g. to r".*") fails here."""
    assert confined_clone_path(tmp_path, hostile) is None, hostile


def test_confined_clone_path_confines_a_valid_source_id(tmp_path: Path) -> None:
    sid = "a" * 64 + "-3"
    derived = confined_clone_path(tmp_path, sid)
    base = str(GitPolicyFetcher.base_dir(Path(tmp_path)))
    assert derived == f"{base}/{sid}"
    # confined: no traversal out of git_sources
    assert Path(derived).resolve().is_relative_to(Path(base).resolve())


@pytest.mark.asyncio
async def test_forged_source_id_cannot_free_an_arbitrary_cached_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forged source_id cannot evict an arbitrary GitPolicyFetcher.repos entry.

    A forged source_id must not let a pub/sub message evict an arbitrary
    GitPolicyFetcher.repos entry.

    The wire's own clone_path is never used, but the DERIVED path is only safe
    because source_id is validated — with the validation relaxed, a traversal
    id derives straight onto a victim key.

    Mutation: relaxing git_fetcher.SOURCE_ID_RE fails here.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    forged_sid = "../victim"
    victim_key = f"{GitPolicyFetcher.base_dir(Path(tmp_path))}/{forged_sid}"
    sentinel = object()
    GitPolicyFetcher.repos[victim_key] = cast(pygit2.Repository, sentinel)

    await handle_purge_message(
        None,
        {
            "source_id": forged_sid,
            "clone_path": "/etc",  # wire path, must be ignored entirely
            "scope_id": "s1",
            "reason": "delete",
            "confirmed": True,
        },
    )

    assert GitPolicyFetcher.repos.get(victim_key) is sentinel, (
        "a forged source_id evicted a cached handle"
    )


@pytest.mark.asyncio
async def test_finally_does_not_pop_a_successor_lock_minted_during_the_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge's `finally` pops the lock it minted, and no other.

    Its own comment names the hazard: two coroutines inside lock_source for
    the same source at once. The sequence: the leader pops the entry so the
    inline confirmation handler can mint a fresh
    lock instead of deadlocking on the held one, then AWAITS the publish. During
    that await another coroutine can enter lock_source and mint a SUCCESSOR. If
    the `finally` then pops unconditionally, it discards that successor while
    its holder is still inside the critical section, and the next entrant mints
    a third lock — two coroutines in at once.

    Mutation: dropping the `is minted` check from the `finally` fails here.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    dead = _scope("dead", "https://git/repo-a.git")
    sid = GitPolicyFetcher.source_id(dead.policy)
    _make_clone(tmp_path, dead.policy)
    successor_in = asyncio.Event()
    purge_over = asyncio.Event()

    class _SlowPubSub:
        """Publishes with a real await, the window a successor can appear in."""

        def __init__(self) -> None:
            self.published: list[tuple[list[str], object]] = []

        async def publish(self, topics: list[str], data: object = None) -> None:
            self.published.append((list(topics), data))
            entrant = asyncio.create_task(_take_the_lock())
            await successor_in.wait()  # a successor now holds a freshly-minted lock
            self._entrant = entrant

    async def _take_the_lock() -> None:
        async with GitPolicyFetcher.lock_source(sid):
            successor_in.set()
            await purge_over.wait()

    pubsub = _SlowPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository([])),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    await purger.purge_source_if_unshared(
        ScopePurgeCommand(source_id=sid, clone_path="/ignored", scope_id="dead", reason="delete")
    )
    successor_lock = GitPolicyFetcher.repo_locks.get(sid)
    purge_over.set()
    await pubsub._entrant

    assert successor_lock is not None, (
        "the finally popped a lock minted by another coroutine during the "
        "publish — its holder was still inside lock_source"
    )
