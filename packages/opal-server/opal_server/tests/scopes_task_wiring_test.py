"""ScopesPolicyWatcherTask wiring: what start(), stop() and trigger() must actually do.

ScopesPolicyWatcherTask wiring: what start(), stop() and trigger() must
actually do — the periodic-polling timer, the fire-and-forget sync wrapper, the
boot and refresh-all sync paths, and the leader purge subscription's separate
subscriber id. Unit-pins them so a refactor can't silently drop one.
"""

import asyncio
import datetime as dt
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, ClassVar, cast, override

import pygit2
import pytest
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint, event_broadcaster
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli, health
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.scopes import task as task_module
from opal_server.scopes.branches import TrackedBranches
from opal_server.scopes.orphans import OrphanCloneSweeper
from opal_server.scopes.policy_copies import PolicyCopies
from opal_server.scopes.purge import LeaderScopePurger, subscribe_worker_purge_handler
from opal_server.scopes.remote_check import OnList, RemoteList
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask, _SyncPassQueue
from opal_server.tests.scope_fakes import FirstOnAll, NothingOwed
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone

type _Callback = Callable[[Subscription, object], Awaitable[object]]


# ScopesPolicyWatcherTask.trigger reads only its data.
_TOPIC = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC


class _Recorder(NothingOwed):
    def __init__(self, events: list[str], *, fail_sync: bool = False) -> None:
        self._events = events
        self._fail_sync = fail_sync
        self.branches = TrackedBranches()
        self.pass_flags: list[tuple[object, object]] = []

    async def sync_scopes(self, *_args: object, **kwargs: object) -> None:
        self._events.append("sync")
        self.pass_flags.append((kwargs.get("only_poll_updates"), kwargs.get("honor_backoff")))
        if self._fail_sync:
            msg = "store scan failed"
            raise RuntimeError(msg)

    async def sync_scope(self, *_args: object, **_kwargs: object) -> None:
        self._events.append("sync_one")

    @override
    async def tell_owed_scopes(self) -> None:
        self._events.append("tell_owed")

    @override
    async def fetch_owed_clones(self) -> None:
        self._events.append("fetch_owed")

    @override
    async def tell_refused_scopes(self) -> None:
        self._events.append("tell_refused")

    async def handle(self, *_args: object, **_kwargs: object) -> None:  # the purge subscriber
        return None


class FakeNotifier:
    """Minimal stand-in for EventNotifier's subscriber-id API."""

    def __init__(self) -> None:
        self.subs: list[tuple[str, list[str], _Callback]] = []
        self.unsubs: list[tuple[str, list[str] | None]] = []
        self._minted = 0

    def gen_subscriber_id(self) -> str:
        self._minted += 1
        return f"fake-sub-{self._minted}"

    async def subscribe(self, subscriber_id: str, topics: list[str], callback: _Callback) -> None:
        self.subs.append((subscriber_id, list(topics), callback))

    async def unsubscribe(self, subscriber_id: str, topics: list[str] | None = None) -> None:
        listed = list(topics) if topics is not None and len(topics) > 0 else None
        self.unsubs.append((subscriber_id, listed))


class _FakeEndpoint:
    def __init__(self) -> None:
        self.notifier = FakeNotifier()
        self.broadcaster: object = None


class _IdleSweep:
    """The orphan sweep, which looks at nothing here."""

    def __init__(self) -> None:
        self.runs = 0

    async def run(self) -> None:
        self.runs += 1
        await asyncio.Event().wait()


def _task(
    service: object,
    purger: object | None = None,
    endpoint: _FakeEndpoint | PubSubEndpoint | None = None,
) -> ScopesPolicyWatcherTask:
    """Construct without __init__ (it needs Redis); wire only what the methods under test use.

    The purger is the service unless one is given.
    """
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = cast(PubSubEndpoint, _FakeEndpoint() if endpoint is None else endpoint)
    t._scopes = cast(ScopeRepository, object())  # handed on, and never asked anything
    t._service = cast(ScopesService, service)
    t._purger = cast(LeaderScopePurger, service if purger is None else purger)
    t._tasks = []
    t._webhook_tasks = []
    t._should_stop = None
    t._leader_sub_id = None
    t._passes = _SyncPassQueue(t._run_pass)
    t._orphans = cast(OrphanCloneSweeper, _IdleSweep())
    return t


@pytest.fixture
def _noop_base_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """BasePolicyWatcherTask.start, which listens for webhooks, does nothing."""

    async def _noop_start(_self: BasePolicyWatcherTask) -> None:
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)


@pytest.mark.asyncio
async def test_single_scope_trigger_does_not_sync_all() -> None:
    """A single-scope refresh must dispatch to sync_scope, never to the refresh-all branch.

    A single-scope refresh must dispatch to sync_scope, never fall through
    to the refresh-all branch (which would re-sync every scope on every
    webhook).
    """
    events: list[str] = []
    await _task(_Recorder(events)).trigger(topic=_TOPIC, data={"scope_id": "s1"})
    assert events == ["sync_one"]


@pytest.mark.asyncio
async def test_a_refresh_with_no_scope_id_names_the_missing_key_not_the_values() -> None:
    """A refresh without a scope_id is warned of by its keys, not its values.

    A single-scope refresh published without a scope_id: the warning names
    the missing key and the keys it had, not their values (clients may publish
    on the topic too).
    """
    events: list[str] = []
    task = _task(_Recorder(events))

    with capture_records() as logs:
        await task.trigger(
            opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
            {"scope": "s1", "token": "s3cr3t-value"},
        )

    lines = [r for r in logs.emitted if "invalid keyword args" in r["message"]]
    assert [(r["level"].name, r["message"]) for r in lines] == [
        (
            "WARNING",
            (
                "Got invalid keyword args for single scope refresh: missing "
                "'scope_id', got keys ['scope', 'token']"
            ),
        )
    ]
    assert "s3cr3t-value" not in str([r["message"] for r in logs.emitted])
    assert events == []


@pytest.mark.asyncio
async def test_periodic_polling_survives_a_raising_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    # A raising sync_scopes in a poll pass must be caught (logged) and the loop
    # kept alive — one store hiccup must not kill periodic sync.
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0.001)
    events: list[str] = []
    task = asyncio.create_task(_task(_Recorder(events, fail_sync=True))._periodic_polling())
    try:
        # A polling loop that died runs no second pass: its end ends the wait.
        await _until(lambda: events.count("sync") >= 2 or task.done())
        assert not task.done(), (
            f"the polling loop died on a raising sync instead of surviving it: {task.exception()!r}"
        )
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# --- stop(): the leader's purge subscription and the purge drain. ---


def _purge_cmd(sid: str, *, confirmed: bool) -> dict[str, str | bool]:
    return {
        "source_id": sid,
        "clone_path": f"/clones/{sid}",
        "scope_id": "s1",
        "reason": "delete",
        "confirmed": confirmed,
    }


class _EmptyStore(FirstOnAll):
    async def all(self) -> list[Scope]:
        return []


class _RecordingPubSub:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish(self, topics: list[str], data: dict[str, Any]) -> None:
        del topics  # every publish here is a purge confirmation
        self.published.append(data)


@pytest.fixture
def _clean_fetcher_caches() -> Iterator[None]:
    caches = (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
    )
    for d in caches:
        d.clear()
    yield
    for d in caches:
        d.clear()


@pytest.mark.usefixtures("_noop_base_start", "_clean_fetcher_caches")
@pytest.mark.asyncio
async def test_stop_does_not_unsubscribe_the_every_worker_purge_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start() subscribes the leader's purge handler; stop() must remove ONLY that subscription.

    PubSubEndpoint files every server-side subscription under one shared
    subscriber id, and EventNotifier.unsubscribe deletes that id's whole
    callback list for the topic — so unsubscribing by topic here would also drop
    handle_purge_message, which server.py registers once at boot for every
    worker and nothing ever re-adds. The process stays up (uvicorn drains
    in-flight requests) while silently ignoring every fleet purge.

    Mutation: `await self._pubsub_endpoint.unsubscribe([CHANNEL])` must fail.
    """
    monkeypatch.setattr("opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)

    endpoint = PubSubEndpoint()  # real EventNotifier
    await subscribe_worker_purge_handler(endpoint)  # boot-time, every worker

    sid = "a" * 64 + "-0"
    cached_path = str(GitPolicyFetcher.base_dir(tmp_path) / sid)
    GitPolicyFetcher.repos[cached_path] = cast(pygit2.Repository, object())

    leader_calls: list[object] = []

    class _RecordingPurger(NothingOwed):
        async def handle(self, _subscription: Subscription, data: object) -> None:
            leader_calls.append(data)

        async def sync_scopes(self, *_args: object, **_kwargs: object) -> None:
            return None

        def signal_stop(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    t = _task(_RecordingPurger(), endpoint=endpoint)

    await t.start()
    # The leader's own subscription is there after start()...
    await endpoint.publish(
        [opal_server_config.SCOPES_PURGE_CHANNEL], _purge_cmd(sid, confirmed=False)
    )
    assert leader_calls == [_purge_cmd(sid, confirmed=False)], (
        "start() did not subscribe the leader purge handler"
    )
    leader_calls.clear()
    await t.stop()

    # ...and gone after stop()...
    await endpoint.publish(
        [opal_server_config.SCOPES_PURGE_CHANNEL], _purge_cmd(sid, confirmed=False)
    )
    assert leader_calls == [], "leader purge handler still subscribed after stop()"

    # ...but the every-worker cache purge still works.
    await endpoint.publish(
        [opal_server_config.SCOPES_PURGE_CHANNEL], _purge_cmd(sid, confirmed=True)
    )
    assert cached_path not in GitPolicyFetcher.repos, (
        "stop() also unsubscribed the every-worker purge handler"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean_fetcher_caches")
async def test_stop_cancels_lock_holders_before_draining_purges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop cancels the lock holders before it drains the purges.

    Order matters: a queued purge's first act is to take lock_source, held by
    a sync across a whole clone/fetch (unbounded when SCOPES_GIT_FETCH_TIMEOUT
    is 0). Draining before super().stop() waits on a lock whose release requires
    that very cancellation — shutdown hangs, still holding the leadership lock,
    until k8s SIGKILLs the pod.

    The drained purge's observable completion is the confirmation it publishes
    (the leader no longer mutates the clone tree — that is the DELETE-serving
    worker's floor, and distributed disk reclaim is the orphan sweep's).

    Mutation: awaiting the drain before super().stop() must fail here (it blocks
    for the whole _PURGE_DRAIN_TIMEOUT, an hour here, past this wait_for).
    """
    monkeypatch.setattr(task_module, "_PURGE_DRAIN_TIMEOUT", 3600.0)
    dead_dir = GitPolicyFetcher.base_dir(tmp_path) / ("c" * 64 + "-0")
    dead_dir.mkdir(parents=True)
    sid = dead_dir.name

    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, _EmptyStore()),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )

    holding = asyncio.Event()

    async def _stuck_sync() -> None:
        async with GitPolicyFetcher.lock_source(sid):
            holding.set()
            await asyncio.sleep(3600)  # a fetch against a black-holed remote

    t = _task(purger)
    t._tasks.append(asyncio.create_task(_stuck_sync()))

    await holding.wait()
    await purger.handle(None, _purge_cmd(sid, confirmed=False))  # queues behind the lock
    for _ in range(5):
        await asyncio.sleep(0)
    assert not pubsub.published, "purge should still be blocked on the held lock"

    await asyncio.wait_for(t.stop(), timeout=30)

    assert [d for d in pubsub.published if d.get("confirmed")], "the drained purge never completed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean_fetcher_caches")
async def test_stop_says_what_a_purge_abandoned_at_the_drain_bound_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop warns that a purge abandoned at the drain's bound leaves the workers' cache entries.

    A leader purge still waiting for its source's lock at the drain's
    bound has published no confirmation, so the other workers keep their
    cache entries for the source. It touches no clone dir, and the WARNING
    names none.
    """
    monkeypatch.setattr(task_module, "_PURGE_DRAIN_TIMEOUT", 0.05)

    sid = "e" * 64 + "-0"
    holding, release = asyncio.Event(), asyncio.Event()

    async def _a_delete_floor_holding_the_lock() -> None:
        async with GitPolicyFetcher.lock_source(sid):
            holding.set()
            await release.wait()

    holder = asyncio.create_task(_a_delete_floor_holding_the_lock())
    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, _EmptyStore()),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    t = _task(purger)
    await holding.wait()
    await purger.handle(None, _purge_cmd(sid, confirmed=False))  # waits for the lock
    try:
        with capture_records() as captured:
            await asyncio.wait_for(t.stop(), timeout=30)
    finally:
        release.set()
        await holder
        await purger.stop()

    warnings = [r["message"] for r in captured.deployed if r["level"].name == "WARNING"]
    assert warnings == [
        (
            "Abandoned in-flight scope purges at shutdown after 0.05s; the other "
            "workers may keep their cache entries for those sources until they "
            "restart"
        )
    ]


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.asyncio
async def test_stop_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second stop() is a clean no-op.

    Stop() runs twice on the normal path — BasePolicyWatcherTask.__aexit__
    and stop_server_background_tasks both call it — so the second pass must be
    a clean no-op (the old comment claimed it ran exactly once).
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)

    stops: list[str] = []

    class _Purger:
        async def handle(self, *_args: object, **_kwargs: object) -> None:
            return None

        def signal_stop(self) -> None:
            return None

        async def stop(self) -> None:
            stops.append("purger")

    class _Service(NothingOwed):
        async def sync_scopes(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def stop(self) -> None:
            stops.append("service")

    endpoint = _FakeEndpoint()
    t = _task(_Service(), purger=_Purger(), endpoint=endpoint)

    await t.start()
    sub_id = t._leader_sub_id
    await t.stop()
    await t.stop()  # must not raise, must not unsubscribe twice

    own_topics = [opal_server_config.SCOPES_PURGE_CHANNEL, opal_server_config.SCOPES_REFUSED_TOPIC]
    subscribed = [(sub, topic) for sub, topics, _ in endpoint.notifier.subs for topic in topics]
    assert subscribed == [(sub_id, topic) for topic in own_topics]
    assert endpoint.notifier.unsubs == [(sub_id, own_topics)]
    # Only the purger is drained here, on every stop(). The DELETE floor's
    # drain is deliberately NOT the watcher's job — the floor's tasks live on
    # the ScopesService init_scope_router received, and the watcher exists only
    # on the leader while a DELETE usually lands on a non-leader. That drain is
    # pinned by test_shutdown_drains_the_routers_scopes_service.
    assert stops == ["purger", "purger"]


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.asyncio
async def test_start_tries_the_owed_scopes_and_clones_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without it a scope whose notice did not go out is told only by the next pass.

    So is one whose refresh could not fetch, and one that was refused its policy is
    told by none.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0)
    events: list[str] = []
    t = _task(_Recorder(events))

    await t.start()
    await asyncio.wait_for(asyncio.gather(*t._tasks), timeout=30)

    assert sorted(events) == ["fetch_owed", "sync", "tell_owed", "tell_refused"]


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.parametrize("interval", [600.0, 0.0])
@pytest.mark.asyncio
async def test_the_orphan_sweep_runs_on_the_leader_when_on(
    interval: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started with the leader's tasks, so stop() cancels it with them."""
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", interval)
    t = _task(_Recorder([]))

    await t.start()
    try:
        await asyncio.sleep(0)
        orphans = t._orphans
        assert isinstance(orphans, _IdleSweep)
        assert orphans.runs == (1 if interval else 0)
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


class _IdleCheck:
    """The remote check, which asks for nothing here."""

    made: ClassVar[list[_IdleCheck]] = []

    def __init__(self, stored: object, readers: Sequence[OnList]) -> None:
        self.stored = stored
        self.readers = list(readers)
        self.runs = 0
        self.made.append(self)

    async def run(self) -> None:
        self.runs += 1
        await asyncio.Event().wait()


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.parametrize("interval", [300.0, 0.0])
@pytest.mark.asyncio
async def test_the_remote_check_runs_on_the_leader_when_on(
    interval: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The syncs then tell it of their fetches. Off, there is none: no task, no read, no git."""
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", interval)
    monkeypatch.setattr(task_module, "RemoteCheckTask", _IdleCheck)
    monkeypatch.setattr(_IdleCheck, "made", [])
    service = _Recorder([])
    t = _task(service)

    await t.start()
    try:
        await asyncio.sleep(0)
        if interval:
            [check] = _IdleCheck.made
            assert (check.stored, check.readers, check.runs) == (service, [], 1)
            assert service.remote_check is check
        else:
            assert _IdleCheck.made == []
            assert service.remote_check is None
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


class _FailingService(_Recorder):
    """A service one of whose required clones cannot be fetched."""

    def required_failing(self) -> dict[str, dt.datetime]:
        return {"a-0": dt.datetime(2026, 1, 1, tzinfo=dt.UTC)}


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.parametrize("required", [["https://git.example.com/org/policy.git"], []])
@pytest.mark.asyncio
async def test_the_leader_s_heartbeat_says_what_its_service_knows_of_the_required_repositories(
    required: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a required repository it says nothing of them."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", required)
    monkeypatch.setattr(health, "leader_heartbeat", health.LeaderHeartbeat())
    t = _task(_FailingService([]))

    await t.start()
    try:
        health.leader_heartbeat.beat(1)
        written = (tmp_path / health.HEARTBEAT_FILE_NAME).read_text()
        assert ('"policy_updates": "degraded"' in written) == bool(required)
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


class _IdleCopies(PolicyCopies):
    """The copies of lost branches' policies, which are asked for nothing here."""

    made: ClassVar[list[_IdleCopies]] = []

    def __init__(self, *made_with: object) -> None:
        self.made_with = made_with
        self.ran_with: list[object] = []
        self.made.append(self)

    @override
    async def on_list(self, seen: RemoteList) -> None:
        raise AssertionError(seen)

    @override
    async def run(self, check: object) -> None:
        self.ran_with.append(check)
        await asyncio.Event().wait()


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.parametrize(("value", "interval"), [("redis", 300.0), ("redis", 0.0), ("disk", 300.0)])
@pytest.mark.asyncio
async def test_the_copies_of_lost_branches_are_told_what_the_remote_check_finds(
    value: str, interval: float, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nothing else tells them of a lost branch. They look at the scopes the leader's syncs note.

    The leader's service has them too, for the scopes that were refused a policy: without them it
    tells none that there is a copy.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", interval)
    monkeypatch.setattr(opal_server_config, "SCOPES_KEEP_LAST_POLICY", value)
    for name, idle in (("RemoteCheckTask", _IdleCheck), ("PolicyCopies", _IdleCopies)):
        monkeypatch.setattr(task_module, name, idle)
        monkeypatch.setattr(idle, "made", [])
    service, scopes = _Recorder([]), cast(ScopeRepository, object())
    t = _task(service)
    t._scopes = scopes

    await t.start()
    try:
        await asyncio.sleep(0)
        if value == "redis" and interval:
            [copies], [check] = _IdleCopies.made, _IdleCheck.made
            assert copies.made_with == (tmp_path, scopes, service.branches, service.refused)
            assert copies.ran_with == [check]
            assert check.readers == [copies.on_list]
            assert service.copies is copies
        else:
            assert _IdleCopies.made == []
            assert service.copies is None
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


class _BlockingService(NothingOwed):
    """sync_scopes records each pass's flags and blocks until released."""

    def __init__(self) -> None:
        self.flags: list[tuple[bool, bool]] = []
        self.release = asyncio.Event()

    async def sync_scopes(
        self, *, only_poll_updates: bool = False, honor_backoff: bool = True, **_kwargs: object
    ) -> None:
        self.flags.append((only_poll_updates, honor_backoff))
        await self.release.wait()


async def _until(predicate: Callable[[], object]) -> None:
    """Wait for ``predicate``; the timeout only turns a wait that never ends into a failure.

    Wait for ``predicate``; the timeout only turns a wait for something that
    never comes into a failure.
    """
    async with asyncio.timeout(30):
        while not predicate():  # noqa: ASYNC110  # any predicate: no event to wait on
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_refresh_all_requests_during_a_pass_share_one_follow_up_pass() -> None:
    """Refresh-all requests made during a pass share the one pass that follows it.

    Two POST /scopes/refresh during a pass give two passes in all, not
    three: one leader runs one pass of every scope at a time, and a refresh-all
    made while one runs waits for the one that starts after it.

    Mutation: requesting a pass of its own per trigger must fail here.
    """
    service = _BlockingService()
    t = _task(service)
    first = asyncio.create_task(t.trigger(topic=_TOPIC, data=None))
    await _until(lambda: len(service.flags) == 1)
    more = [asyncio.create_task(t.trigger(topic=_TOPIC, data=None)) for _ in range(2)]
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(service.flags) == 1, "a pass started beside the running one"

    service.release.set()
    await asyncio.wait_for(asyncio.gather(first, *more), timeout=30)
    assert service.flags == [(False, False), (False, False)]


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.asyncio
async def test_periodic_polling_requests_a_poll_pass_that_honours_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start() starts the polling timer, whose passes honour the backoff, after the boot pass.

    The polling timer is the leader's only re-sync of scope repos outside
    webhooks and refresh-all: start() starts it, after the boot pass.

    Mutation: dropping `if POLICY_REFRESH_INTERVAL > 0: create_task(
    self._periodic_polling())` from start() must fail here. Nothing else covers
    it — the git-leak bed runs with OPAL_POLICY_REFRESH_INTERVAL=0, so it never
    starts the task either.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0.001)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0)
    recorder = _Recorder([])
    t = _task(recorder)
    await t.start()
    try:
        await _until(lambda: (True, True) in recorder.pass_flags)
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)
        await t._passes.stop()
    assert recorder.pass_flags[0] == (False, True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean_fetcher_caches")
async def test_stop_cancels_a_pass_holding_a_clone_lock_before_draining_purges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop cancels a pass holding a clone's lock before it drains the purges.

    A pass runs in the pass queue's own task, which super().stop() does
    not cancel: it cancels only the requests waiting for it. A pass holding a
    clone's lock_source must be cancelled before the purge drain, which
    first takes that lock.

    Mutation: not stopping the queue, or stopping it after the purge drain,
    must fail here (the drain blocks for _PURGE_DRAIN_TIMEOUT, an hour here).
    """
    monkeypatch.setattr(task_module, "_PURGE_DRAIN_TIMEOUT", 3600.0)
    dead_dir = GitPolicyFetcher.base_dir(tmp_path) / ("d" * 64 + "-0")
    dead_dir.mkdir(parents=True)
    sid = dead_dir.name
    holding = asyncio.Event()

    class _StuckService:
        async def sync_scopes(self, **_kwargs: object) -> None:
            async with GitPolicyFetcher.lock_source(sid):
                holding.set()
                await asyncio.sleep(3600)  # a fetch against a black-holed remote

    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, _EmptyStore()),
        pubsub_endpoint=cast(PubSubEndpoint, pubsub),
    )
    t = _task(_StuckService(), purger=purger)
    t._webhook_tasks.append(asyncio.create_task(t.trigger(topic=_TOPIC, data=None)))

    await holding.wait()
    await purger.handle(None, _purge_cmd(sid, confirmed=False))  # queues behind the lock
    for _ in range(5):
        await asyncio.sleep(0)
    assert not pubsub.published, "purge should still be blocked on the held lock"

    await asyncio.wait_for(t.stop(), timeout=30)

    assert [d for d in pubsub.published if d.get("confirmed")], "the drained purge never completed"


# --- The leader's sync pass after a broadcaster backbone gap. ---
#
# These run the real BasePolicyWatcherTask.start, which adds the leader's hook for a gap, on the
# library's EventBroadcaster over a backbone the test takes down by hand.


def _gap_endpoint(backbone: SharedBackbone) -> PubSubEndpoint:
    notifier = EventNotifier()
    broadcaster = EventBroadcaster(
        "memory://",
        notifier,
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        max_retries=0,
        backoff_min=0.01,
        backoff_max=0.02,
        # With _gap_task's FIRST_ATTEMPT_SECONDS: however late the reader's first
        # subscribe comes, it is no gap, whose end would run a pass.
        operation_timeout=3600.0,
        settle_seconds=0,
    )
    return PubSubEndpoint(broadcaster=broadcaster, notifier=notifier)


def _gap_task(
    monkeypatch: pytest.MonkeyPatch,
    service: _BlockingService,
    endpoint: PubSubEndpoint,
    *,
    resync: bool = True,
) -> ScopesPolicyWatcherTask:
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", resync)
    # The boot pass alone: the orphan sweep's task never ends.
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0)
    monkeypatch.setattr(event_broadcaster, "FIRST_ATTEMPT_SECONDS", 3600.0)

    class _Purger:
        async def handle(self, *_args: object, **_kwargs: object) -> None:
            return None

        def signal_stop(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    return _task(service, purger=_Purger(), endpoint=endpoint)


class _Gaps:
    """Ends backbone gaps, each once the hooks the leader added for it ran.

    Its own hook is added after the leader's, once the leader listens, and
    the library runs the hooks of a gap one after the other, in the order
    added.
    """

    def __init__(self, backbone: SharedBackbone, broadcaster: EventBroadcaster) -> None:
        self._backbone = backbone
        self._broadcaster = broadcaster
        self.ended = 0
        broadcaster.on_reconnect(self._count)

    async def _count(self) -> None:
        self.ended += 1

    async def gap(self) -> None:
        ended = self.ended
        self._backbone.fault()
        await _until(lambda: self._broadcaster.in_gap)
        self._backbone.recover()
        await _until(lambda: self.ended == ended + 1)


async def _leader_listens(t: ScopesPolicyWatcherTask, backbone: SharedBackbone) -> _Gaps:
    """Wait until the started leader listens to the backbone; its gaps, from then on."""
    broadcaster = t._pubsub_endpoint.broadcaster
    assert broadcaster is not None
    await _until(lambda: broadcaster.is_connected)
    return _Gaps(backbone, broadcaster)


async def _settled(t: ScopesPolicyWatcherTask) -> None:
    """Wait until no pass runs or waits, and no webhook trigger runs."""
    queue = t._passes
    await _until(
        lambda: (
            not queue._queued
            and all(draining.done() for draining in queue._drain_tasks.values())
            and all(trigger.done() for trigger in t._webhook_tasks)
        )
    )


@pytest.mark.asyncio
async def test_one_backbone_gap_gives_one_pass_that_honours_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a backbone gap the leader runs exactly one full pass, which honours the backoff.

    A backbone gap can lose a refresh published during it. The base
    watcher's pull is trigger(topic, None), POST /scopes/refresh's pass,
    which skips the backoff: in scopes mode it is not a second hook.

    Mutation: the base watcher's pull as a hook of its own (a second pass,
    or the queued one without the backoff), or no hook, must fail here.
    """
    service = _BlockingService()
    service.release.set()
    backbone = SharedBackbone()
    t = _gap_task(monkeypatch, service, _gap_endpoint(backbone))
    await t.start()
    try:
        gaps = await _leader_listens(t, backbone)
        await _until(lambda: service.flags)
        await _settled(t)
        assert service.flags == [(False, True)]  # the boot pass

        await gaps.gap()
        await _settled(t)
        assert service.flags == [(False, True), (False, True)]
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_no_pass_after_a_backbone_gap_with_broadcast_resync_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With BROADCAST_RESYNC_ON_RECONNECT off, a backbone gap starts no pass.

    Mutation: the base watcher's pull as the hook, or the pass without the
    setting's check, must fail here.
    """
    service = _BlockingService()
    service.release.set()
    backbone = SharedBackbone()
    t = _gap_task(monkeypatch, service, _gap_endpoint(backbone), resync=False)
    await t.start()
    try:
        gaps = await _leader_listens(t, backbone)
        await _until(lambda: service.flags)
        await gaps.gap()
        await _settled(t)
        assert service.flags == [(False, True)]  # the boot pass alone
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_two_gaps_during_a_pass_make_one_queued_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gaps during a pass join the one pass queued after it, which the hook does not wait for.

    The gap's pass goes through the pass queue: gaps during a pass join the
    one pass that starts after it, and the hook does not wait for that
    pass, so the broadcaster's recovery is not held for it (a hook that
    waited would hold the test's own, which runs after it).
    """
    service = _BlockingService()
    backbone = SharedBackbone()
    t = _gap_task(monkeypatch, service, _gap_endpoint(backbone))
    await t.start()
    try:
        gaps = await _leader_listens(t, backbone)
        await _until(lambda: len(service.flags) == 1)  # the boot pass, blocked
        await gaps.gap()
        await gaps.gap()
        assert len(service.flags) == 1

        service.release.set()
        await _until(lambda: len(service.flags) == 2)
        await _settled(t)
        assert service.flags == [(False, True), (False, True)]
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_no_gap_pass_without_a_broadcaster(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server with no broadcaster has no backbone: start() runs the boot pass, and stop() ends."""
    service = _BlockingService()
    service.release.set()
    t = _gap_task(monkeypatch, service, PubSubEndpoint(notifier=EventNotifier()))
    await t.start()
    try:
        await _until(lambda: service.flags)
        await _settled(t)
        assert service.flags == [(False, True)]
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_stop_removes_the_gap_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gap after stop() reaches no hook of the stopped leader.

    The worker's own reader (here the test's listening context) outlives
    the leader, and a later leader in the same worker adds its own hook.

    Mutation: not removing the hook when the watcher's listening ends must
    fail here.
    """
    service = _BlockingService()
    service.release.set()
    backbone = SharedBackbone()
    endpoint = _gap_endpoint(backbone)
    broadcaster = endpoint.broadcaster
    assert broadcaster is not None
    t = _gap_task(monkeypatch, service, endpoint)
    await t.start()
    try:
        gaps = await _leader_listens(t, backbone)
    except BaseException:
        await t.stop()
        raise
    async with broadcaster.get_listening_context():
        await t.stop()
        with capture_records() as logs:
            await gaps.gap()
    assert not [r for r in logs.emitted if "backbone gap ended" in r["message"]]


@pytest.mark.usefixtures("_noop_base_start")
@pytest.mark.asyncio
async def test_start_removes_the_reflogs_a_dead_process_set_aside(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The leader's start removes, off the event loop, the reflogs a dead process set aside.

    The leader's start removes, off the event loop, the reflogs a repack set
    aside before its process died, which a quiet clone's next repack may never
    come to remove.

    Mutation: calling remove_reflogs_left_set_aside on the loop, not through
    run_sync, lists the clones on the loop's thread.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    # The orphan sweep (on by default) never ends; this test awaits the
    # start's tasks.
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    aside = (
        GitPolicyFetcher.base_dir(tmp_path)
        / f"{'a' * 64}-0"
        / ".git"
        / f"{git_cli.REFLOGS_SET_ASIDE}dead"
    )
    (aside / "refs").mkdir(parents=True)
    (aside / "refs" / "x").write_text("0" * 40 + "\n")
    looked_on: list[int] = []
    remove = task_module.remove_reflogs_left_set_aside

    def _recorded(base_dir: Path) -> int:
        looked_on.append(threading.get_ident())
        return remove(base_dir)

    monkeypatch.setattr(task_module, "remove_reflogs_left_set_aside", _recorded)
    t = _task(_Recorder([]))

    await t.start()
    await asyncio.wait_for(asyncio.gather(*t._tasks), timeout=30)

    deadline = time.monotonic() + 30
    while aside.exists():
        assert time.monotonic() < deadline, "the reflogs set aside stayed"
        await asyncio.sleep(0.01)
    assert len(looked_on) == 1
    assert looked_on != [threading.get_ident()]
