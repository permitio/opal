"""ScopesPolicyWatcherTask wiring: what start(), stop() and trigger() must
actually do — the periodic-polling timer, the fire-and-forget sync wrapper, the
boot and refresh-all sync paths, and the leader purge subscription's separate
subscriber id. Unit-pins them so a refactor can't silently drop one."""

import asyncio

import pytest
from opal_server.scopes.task import ScopesPolicyWatcherTask, _SyncPassQueue


class _Recorder:
    def __init__(self, events, fail_sync=False):
        self._events = events
        self._fail_sync = fail_sync
        self.pass_flags = []

    async def sync_scopes(self, *args, **kwargs):
        self._events.append("sync")
        self.pass_flags.append(
            (kwargs.get("only_poll_updates"), kwargs.get("honor_backoff"))
        )
        if self._fail_sync:
            raise RuntimeError("store scan failed")

    async def sync_scope(self, *args, **kwargs):
        self._events.append("sync_one")

    async def handle(self, *args, **kwargs):  # the purge-channel subscriber
        return None


class FakeNotifier:
    """Minimal stand-in for EventNotifier's subscriber-id API."""

    def __init__(self):
        self.subs = []
        self.unsubs = []
        self._minted = 0

    def gen_subscriber_id(self):
        self._minted += 1
        return f"fake-sub-{self._minted}"

    async def subscribe(self, subscriber_id, topics, callback):
        self.subs.append((subscriber_id, list(topics), callback))

    async def unsubscribe(self, subscriber_id, topics=None):
        self.unsubs.append((subscriber_id, list(topics) if topics else None))


def _bare_task(events, fail_sync=False):
    """Construct without __init__ (it needs Redis); wire only what the methods
    under test use."""
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    rec = _Recorder(events, fail_sync=fail_sync)
    t._service = rec
    t._purger = rec
    return _with_passes(t)


class _IdleSweep:
    """The orphan sweep, which looks at nothing here."""

    def __init__(self):
        self.runs = 0

    async def run(self):
        self.runs += 1
        await asyncio.Event().wait()


def _with_passes(t):
    t._passes = _SyncPassQueue(t._run_pass)
    t._orphans = _IdleSweep()
    t._remove_gap_listener = None
    return t


@pytest.mark.asyncio
async def test_single_scope_trigger_does_not_sync_all():
    """A single-scope refresh must dispatch to sync_scope, never fall through
    to the refresh-all branch (which would re-sync every scope on every
    webhook)."""
    events = []
    await _bare_task(events).trigger(topic=None, data={"scope_id": "s1"})
    assert events == ["sync_one"]


@pytest.mark.asyncio
async def test_periodic_polling_survives_a_raising_sync(monkeypatch):
    # A raising sync_scopes in a poll pass must be caught (logged) and the loop
    # kept alive — one store hiccup must not kill periodic sync.
    from opal_server.config import opal_server_config

    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0.001)
    events = []
    task = asyncio.create_task(_bare_task(events, fail_sync=True)._periodic_polling())
    try:
        # Bounded, and it asserts the task is ALIVE each turn. Spinning on
        # `while events.count("sync") < 2` alone wedges forever the moment the
        # loop dies — so stripping the try/except under test hung the run
        # instead of reddening it, and there is no pytest-timeout in the unit
        # suite's dependencies to catch that.
        for _ in range(10_000):
            if events.count("sync") >= 2:
                break
            assert not task.done(), (
                "the polling loop died on a raising sync instead of surviving "
                f"it: {task.exception() if task.done() else None!r}"
            )
            await asyncio.sleep(0)
        assert events.count("sync") >= 2, "the polling loop never ran twice"
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_start_subscribes_leader_purge_handler(monkeypatch):
    from opal_server.config import opal_server_config
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)

    class FakeEndpoint:
        def __init__(self):
            self.notifier = FakeNotifier()
            self.broadcaster = None

    class FakePurger:
        async def handle(self, *a, **k):
            return None

    class FakeService:
        async def sync_scopes(self, *a, **k):
            return None

    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = FakeEndpoint()
    t._purger = FakePurger()
    t._service = FakeService()
    t._tasks = []
    t._purger_sub_id = None
    _with_passes(t)
    await t.start()
    try:
        # Registered under its OWN subscriber id (not the endpoint's shared one),
        # so stop() can remove it without dropping the every-worker handler.
        assert t._pubsub_endpoint.notifier.subs == [
            (
                t._purger_sub_id,
                [opal_server_config.SCOPES_PURGE_CHANNEL],
                t._purger.handle,
            )
        ]
        assert t._purger_sub_id is not None
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


# --- Round-3 review: ~35 lines of new lifecycle code had zero coverage, and
# both fixes in this file shipped green when reverted. One test per mutation. ---


class _FakeEndpoint:
    def __init__(self):
        self.notifier = FakeNotifier()
        self.broadcaster = None


def _purge_cmd(sid, confirmed):
    return {
        "source_id": sid,
        "clone_path": f"/clones/{sid}",
        "scope_id": "s1",
        "reason": "delete",
        "confirmed": confirmed,
    }


@pytest.fixture
def _clean_fetcher_caches():
    from opal_server.git_fetcher import GitPolicyFetcher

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


@pytest.mark.asyncio
async def test_stop_does_not_unsubscribe_the_every_worker_purge_handler(
    tmp_path, monkeypatch, _clean_fetcher_caches
):
    """Stop() must remove ONLY the leader's subscription.

    PubSubEndpoint files every server-side subscription under one shared
    subscriber id, and EventNotifier.unsubscribe deletes that id's whole
    callback list for the topic — so unsubscribing by topic here would also drop
    handle_purge_message, which server.py registers once at boot for every
    worker and nothing ever re-adds. The process stays up (uvicorn drains
    in-flight requests) while silently ignoring every fleet purge.

    Mutation: `await self._pubsub_endpoint.unsubscribe([CHANNEL])` must fail.
    """
    from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
    from opal_server.config import opal_server_config
    from opal_server.git_fetcher import GitPolicyFetcher
    from opal_server.policy.watcher.task import BasePolicyWatcherTask
    from opal_server.scopes.purge import subscribe_worker_purge_handler

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(
        "opal_server.scopes.purge.opal_server_config.BASE_DIR", str(tmp_path)
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)

    endpoint = PubSubEndpoint()  # real EventNotifier
    await subscribe_worker_purge_handler(endpoint)  # boot-time, every worker

    sid = "a" * 64 + "-0"
    cached_path = str(GitPolicyFetcher.base_dir(tmp_path) / sid)
    GitPolicyFetcher.repos[cached_path] = object()

    leader_calls = []

    class _RecordingPurger:
        async def handle(self, subscription, data):
            leader_calls.append(data)

        async def sync_scopes(self, *a, **k):
            return None

        def signal_stop(self):
            return None

        async def stop(self):
            return None

    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    purger = _RecordingPurger()
    t._pubsub_endpoint = endpoint
    t._purger = purger
    t._service = purger
    t._tasks = []
    t._webhook_tasks = []
    t._purger_sub_id = None
    _with_passes(t)

    await t.start()
    await t.stop()

    # The leader's own subscription is gone...
    await endpoint.publish(
        [opal_server_config.SCOPES_PURGE_CHANNEL], _purge_cmd(sid, False)
    )
    assert leader_calls == [], "leader purge handler still subscribed after stop()"

    # ...but the every-worker cache purge still works.
    await endpoint.publish(
        [opal_server_config.SCOPES_PURGE_CHANNEL], _purge_cmd(sid, True)
    )
    assert cached_path not in GitPolicyFetcher.repos, (
        "stop() also unsubscribed the every-worker purge handler"
    )


@pytest.mark.asyncio
async def test_stop_cancels_lock_holders_before_draining_purges(
    tmp_path, monkeypatch, _clean_fetcher_caches
):
    """Order matters: a queued purge's first act is to take lock_source, held by
    a sync across a whole clone/fetch (unbounded when SCOPES_GIT_FETCH_TIMEOUT
    is 0). Draining before super().stop() waits on a lock whose release requires
    that very cancellation — shutdown hangs, still holding the leadership lock,
    until k8s SIGKILLs the pod.

    The drained purge's observable completion is the confirmation it publishes
    (the leader no longer mutates the clone tree — that is the DELETE-serving
    worker's floor, and distributed disk reclaim is the orphan sweep's).

    Mutation: awaiting the drain before super().stop() must fail here (it blocks
    for the whole _PURGE_DRAIN_TIMEOUT, past this wait_for).
    """
    from opal_server.git_fetcher import GitPolicyFetcher
    from opal_server.scopes.purge import LeaderScopePurger

    class _EmptyStore:
        async def all(self):
            return []

    class _RecordingPubSub:
        def __init__(self):
            self.published = []

        async def publish(self, topics, data=None):
            self.published.append(data)

    dead_dir = GitPolicyFetcher.base_dir(tmp_path) / ("c" * 64 + "-0")
    dead_dir.mkdir(parents=True)
    sid = dead_dir.name

    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path, scopes=_EmptyStore(), pubsub_endpoint=pubsub
    )

    holding = asyncio.Event()

    async def _stuck_sync():
        async with GitPolicyFetcher.lock_source(sid):
            holding.set()
            await asyncio.sleep(3600)  # a fetch against a black-holed remote

    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = _FakeEndpoint()
    t._purger = purger
    t._service = purger
    t._tasks = [asyncio.create_task(_stuck_sync())]
    t._webhook_tasks = []
    t._purger_sub_id = None
    _with_passes(t)

    await holding.wait()
    await purger.handle(None, _purge_cmd(sid, False))  # queues behind the lock
    for _ in range(5):
        await asyncio.sleep(0)
    assert not pubsub.published, "purge should still be blocked on the held lock"

    await asyncio.wait_for(t.stop(), timeout=2)

    assert [d for d in pubsub.published if d.get("confirmed")], (
        "the drained purge never completed"
    )


@pytest.mark.asyncio
async def test_stop_says_what_a_purge_abandoned_at_the_drain_bound_leaves(
    tmp_path, monkeypatch, _clean_fetcher_caches
):
    """A leader purge still waiting for its source's lock at the drain's
    bound has published no confirmation, so the other workers keep their
    cache entries for the source. It touches no clone dir, and the WARNING
    names none."""
    from opal_common.tests.log_capture import capture_records
    from opal_server.git_fetcher import GitPolicyFetcher
    from opal_server.scopes import task as task_module
    from opal_server.scopes.purge import LeaderScopePurger

    monkeypatch.setattr(task_module, "_PURGE_DRAIN_TIMEOUT", 0.05)

    class _EmptyStore:
        async def all(self):
            return []

    class _RecordingPubSub:
        def __init__(self):
            self.published = []

        async def publish(self, topics, data=None):
            self.published.append(data)

    sid = "e" * 64 + "-0"
    holding, release = asyncio.Event(), asyncio.Event()

    async def _a_delete_floor_holding_the_lock():
        async with GitPolicyFetcher.lock_source(sid):
            holding.set()
            await release.wait()

    holder = asyncio.create_task(_a_delete_floor_holding_the_lock())
    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path, scopes=_EmptyStore(), pubsub_endpoint=pubsub
    )
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = _FakeEndpoint()
    t._purger = purger
    t._tasks = []
    t._webhook_tasks = []
    t._purger_sub_id = None
    _with_passes(t)
    await holding.wait()
    await purger.handle(None, _purge_cmd(sid, False))  # waits for the lock
    try:
        with capture_records() as captured:
            await asyncio.wait_for(t.stop(), timeout=2)
    finally:
        release.set()
        await holder
        await purger.stop()

    warnings = [r["message"] for r in captured.deployed if r["level"].name == "WARNING"]
    assert warnings == [
        "Abandoned in-flight scope purges at shutdown after 0.05s; the other "
        "workers may keep their cache entries for those sources until they "
        "restart"
    ]


@pytest.mark.asyncio
async def test_stop_is_idempotent(monkeypatch):
    """Stop() runs twice on the normal path — BasePolicyWatcherTask.__aexit__
    and stop_server_background_tasks both call it — so the second pass must be
    a clean no-op (the old comment claimed it ran exactly once)."""
    from opal_server.config import opal_server_config
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)

    stops = []

    class _Purger:
        async def handle(self, *a, **k):
            return None

        def signal_stop(self):
            return None

        async def stop(self):
            stops.append("purger")

    class _Service:
        async def sync_scopes(self, *a, **k):
            return None

        async def stop(self):
            stops.append("service")

    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    purger = _Purger()
    t._pubsub_endpoint = _FakeEndpoint()
    t._purger = purger
    t._service = _Service()
    t._tasks = []
    t._webhook_tasks = []
    t._purger_sub_id = None
    _with_passes(t)

    await t.start()
    sub_id = t._purger_sub_id
    await t.stop()
    await t.stop()  # must not raise, must not unsubscribe twice

    assert t._pubsub_endpoint.notifier.unsubs == [
        (sub_id, [opal_server_config.SCOPES_PURGE_CHANNEL])
    ]
    # Only the purger is drained here, on every stop(). The DELETE floor's
    # drain is deliberately NOT the watcher's job — the floor's tasks live on
    # the ScopesService init_scope_router received, and the watcher exists only
    # on the leader while a DELETE usually lands on a non-leader. That drain is
    # pinned by test_shutdown_drains_the_routers_scopes_service.
    assert stops == ["purger", "purger"]


# --- Round-6 review: splitting the orphan sweep out deleted six tests here,
# three of which each carried a SECOND assertion about task.py code that
# survives. Those halves are restored below, sweep-free. ---


@pytest.mark.parametrize("interval", [600.0, 0.0])
@pytest.mark.asyncio
async def test_the_orphan_sweep_runs_on_the_leader_when_on(interval, monkeypatch):
    """Started with the leader's tasks, so stop() cancels it with them."""
    from opal_server.config import opal_server_config
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", interval)
    rec = _Recorder([])
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = _FakeEndpoint()
    t._purger = rec
    t._service = rec
    t._tasks = []
    t._purger_sub_id = None
    _with_passes(t)

    await t.start()
    try:
        await asyncio.sleep(0)
        assert t._orphans.runs == (1 if interval else 0)
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_periodic_polling_starts_when_enabled(monkeypatch):
    """The polling timer is the leader's only re-sync of scope repos outside
    webhooks and refresh-all.

    Mutation: dropping `if POLICY_REFRESH_INTERVAL > 0: create_task(
    self._periodic_polling())` from start() must fail here. Nothing else covers
    it — the git-leak bed runs with OPAL_POLICY_REFRESH_INTERVAL=0, so it never
    starts the task either.
    """
    from opal_server.config import opal_server_config
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 30)

    events = []
    rec = _Recorder(events)
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = _FakeEndpoint()
    t._purger = rec
    t._service = rec
    t._tasks = []
    t._purger_sub_id = None
    _with_passes(t)

    await t.start()
    try:
        running = {task.get_coro().__name__ for task in t._tasks}
        assert "_periodic_polling" in running, running
    finally:
        for task in t._tasks:
            task.cancel()
        await asyncio.gather(*t._tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_boot_pass_survives_a_raising_sync():
    """The boot pass is requested fire-and-forget from start(), so an
    unhandled raise would die silently: stop() gathers with
    return_exceptions=True and discards it. The pass queue logs it and
    resolves the request.

    Mutation: letting the pass's exception out of the queue must fail here.
    """
    events = []
    t = _bare_task(events, fail_sync=True)
    await t._passes.request(only_poll_updates=False, honor_backoff=True)
    assert events == ["sync"]


@pytest.mark.asyncio
async def test_refresh_all_trigger_syncs():
    """Trigger() with no scope_id is the refresh-all path: a full pass that
    does not honour the backoff.

    Mutation: dropping the pass request from trigger's else-branch must fail
    here.
    """
    events = []
    t = _bare_task(events)
    await t.trigger(topic=None, data=None)
    assert events == ["sync"]
    assert t._service.pass_flags == [(False, False)]


class _BlockingService:
    """sync_scopes records each pass's flags and blocks until released."""

    def __init__(self):
        self.flags = []
        self.release = asyncio.Event()

    async def sync_scopes(self, only_poll_updates=False, honor_backoff=True, **kw):
        self.flags.append((only_poll_updates, honor_backoff))
        await self.release.wait()


async def _until(predicate):
    for _ in range(10_000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never met")


@pytest.mark.asyncio
async def test_refresh_alls_during_a_pass_share_one_follow_up_pass():
    """Two POST /scopes/refresh during a pass give two passes in all, not
    three: one leader runs one pass at a time, and a refresh-all made while a
    pass runs waits for the one that starts after it.

    Mutation: requesting a pass of its own per trigger must fail here.
    """
    service = _BlockingService()
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._service = service
    _with_passes(t)
    first = asyncio.create_task(t.trigger(topic=None, data=None))
    await _until(lambda: len(service.flags) == 1)
    more = [asyncio.create_task(t.trigger(topic=None, data=None)) for _ in range(2)]
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(service.flags) == 1, "a pass started beside the running one"

    service.release.set()
    await asyncio.wait_for(asyncio.gather(first, *more), timeout=5)
    assert service.flags == [(False, False), (False, False)]


@pytest.mark.asyncio
async def test_boot_requests_a_full_pass_that_honours_the_backoff(monkeypatch):
    from opal_server.config import opal_server_config
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    # The boot pass alone: the orphan sweep's task never ends.
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0)
    events = []
    t = _bare_task(events)
    t._pubsub_endpoint = _FakeEndpoint()
    t._tasks = []
    t._purger_sub_id = None
    await t.start()
    await asyncio.wait_for(asyncio.gather(*t._tasks), timeout=5)
    assert t._service.pass_flags == [(False, True)]


@pytest.mark.asyncio
async def test_periodic_polling_requests_a_poll_pass_that_honours_the_backoff(
    monkeypatch,
):
    from opal_server.config import opal_server_config

    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0.001)
    events = []
    t = _bare_task(events)
    task = asyncio.create_task(t._periodic_polling())
    try:
        await _until(lambda: len(events) >= 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await t._passes.stop()
    assert t._service.pass_flags[0] == (True, True)


@pytest.mark.asyncio
async def test_stop_cancels_a_pass_holding_a_clone_lock_before_draining_purges(
    tmp_path, monkeypatch, _clean_fetcher_caches
):
    """A pass runs in the pass queue's own task, which super().stop() does
    not cancel: it cancels only the requests waiting for it. A pass holding a
    clone's lock_source must be cancelled before the purge drain, which
    first takes that lock.

    Mutation: not stopping the queue, or stopping it after the purge drain,
    must fail here (the drain blocks for _PURGE_DRAIN_TIMEOUT).
    """
    from opal_server.git_fetcher import GitPolicyFetcher
    from opal_server.scopes.purge import LeaderScopePurger

    class _EmptyStore:
        async def all(self):
            return []

    class _RecordingPubSub:
        def __init__(self):
            self.published = []

        async def publish(self, topics, data=None):
            self.published.append(data)

    dead_dir = GitPolicyFetcher.base_dir(tmp_path) / ("d" * 64 + "-0")
    dead_dir.mkdir(parents=True)
    sid = dead_dir.name
    holding = asyncio.Event()

    class _StuckService:
        async def sync_scopes(self, **kwargs):
            async with GitPolicyFetcher.lock_source(sid):
                holding.set()
                await asyncio.sleep(3600)  # a fetch against a black-holed remote

    pubsub = _RecordingPubSub()
    purger = LeaderScopePurger(
        base_dir=tmp_path, scopes=_EmptyStore(), pubsub_endpoint=pubsub
    )
    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = _FakeEndpoint()
    t._purger = purger
    t._service = _StuckService()
    t._tasks = []
    t._purger_sub_id = None
    _with_passes(t)
    t._webhook_tasks = [asyncio.create_task(t.trigger(topic=None, data=None))]

    await holding.wait()
    await purger.handle(None, _purge_cmd(sid, False))  # queues behind the lock
    for _ in range(5):
        await asyncio.sleep(0)
    assert not pubsub.published, "purge should still be blocked on the held lock"

    await asyncio.wait_for(t.stop(), timeout=2)

    assert [d for d in pubsub.published if d.get("confirmed")], (
        "the drained purge never completed"
    )


# --- The leader's sync pass after a broadcaster backbone gap. ---


class _GapBroadcaster:
    """A ReconnectingBroadcaster whose reconnect listeners the test fires by
    hand; nothing else of it is used."""

    def __init__(self):
        from opal_server.pubsub_resilience import ReconnectingBroadcaster

        self.real = ReconnectingBroadcaster("memory://", notifier=None, channel="t")

    @property
    def listeners(self):
        return self.real._reconnect_listeners

    async def gap(self):
        for listener in list(self.listeners):
            await listener()


class _GapEndpoint(_FakeEndpoint):
    def __init__(self, broadcaster):
        super().__init__()
        self.broadcaster = broadcaster


def _gap_task(monkeypatch, service, broadcaster, resync=True):
    from opal_server.config import opal_server_config
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
    monkeypatch.setattr(opal_server_config, "POLICY_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RESYNC_ON_RECONNECT", resync)
    # The boot pass alone: the orphan sweep's task never ends.
    monkeypatch.setattr(opal_server_config, "SCOPES_ORPHAN_SWEEP_INTERVAL", 0)

    class _Purger:
        async def handle(self, *a, **k):
            return None

        def signal_stop(self):
            return None

        async def stop(self):
            return None

    t = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
    t._pubsub_endpoint = _GapEndpoint(broadcaster)
    t._purger = _Purger()
    t._service = service
    t._tasks = []
    t._webhook_tasks = []
    t._purger_sub_id = None
    return _with_passes(t)


@pytest.mark.asyncio
async def test_leader_runs_a_sync_pass_after_a_backbone_gap(monkeypatch):
    """A backbone gap can lose a refresh published during it: the leader
    runs one full pass that honours the backoff once the backbone is back.

    Mutation: not registering the listener in start() must fail here.
    """
    service = _BlockingService()
    service.release.set()
    broadcaster = _GapBroadcaster()
    t = _gap_task(monkeypatch, service, broadcaster.real)
    await t.start()
    try:
        await asyncio.wait_for(asyncio.gather(*t._tasks), timeout=5)
        assert service.flags == [(False, True)]  # the boot pass

        await broadcaster.real._fire_reconnect()
        await _until(lambda: len(service.flags) == 2)
        assert service.flags[1] == (False, True)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_two_gaps_during_a_pass_make_one_queued_pass(monkeypatch):
    """The gap resync goes through the pass queue: gaps during a pass join
    the one pass that starts after it, and the listener does not wait for
    that pass, so the broadcaster's recovery is not held for it."""
    service = _BlockingService()
    broadcaster = _GapBroadcaster()
    t = _gap_task(monkeypatch, service, broadcaster.real)
    await t.start()
    try:
        await _until(lambda: len(service.flags) == 1)  # the boot pass, blocked
        await asyncio.wait_for(broadcaster.gap(), timeout=1)
        await asyncio.wait_for(broadcaster.gap(), timeout=1)
        for _ in range(50):
            await asyncio.sleep(0)
        assert len(service.flags) == 1

        service.release.set()
        await _until(lambda: len(service.flags) == 2)
        for _ in range(50):
            await asyncio.sleep(0)
        assert service.flags == [(False, True), (False, True)]
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_no_gap_resync_with_broadcast_resync_off(monkeypatch):
    service = _BlockingService()
    service.release.set()
    broadcaster = _GapBroadcaster()
    t = _gap_task(monkeypatch, service, broadcaster.real, resync=False)
    await t.start()
    try:
        assert broadcaster.listeners == []
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_no_gap_resync_without_the_reconnecting_broadcaster(monkeypatch):
    """The stock broadcaster has no gap signal; a server with no broadcaster
    has no backbone.

    Neither gets a listener, and start() does not fail.
    """

    class _StockBroadcaster:
        pass

    for broadcaster in (_StockBroadcaster(), None):
        service = _BlockingService()
        service.release.set()
        t = _gap_task(monkeypatch, service, broadcaster)
        await t.start()
        await t.stop()


@pytest.mark.asyncio
async def test_stop_removes_the_gap_listener(monkeypatch):
    service = _BlockingService()
    service.release.set()
    broadcaster = _GapBroadcaster()
    t = _gap_task(monkeypatch, service, broadcaster.real)
    await t.start()
    assert len(broadcaster.listeners) == 1
    await t.stop()
    assert broadcaster.listeners == []
    await t.stop()  # a second stop is a no-op
    assert broadcaster.listeners == []


@pytest.mark.asyncio
async def test_start_removes_the_reflogs_a_dead_process_set_aside(
    monkeypatch, tmp_path
):
    """The leader's start removes, off the event loop, the reflogs a repack set
    aside before its process died, which a quiet clone's next repack may never
    come to remove.

    Mutation: calling remove_reflogs_left_set_aside on the loop, not through
    run_sync, lists the clones on the loop's thread.
    """
    import threading
    import time

    import opal_server.scopes.task as task_module
    from opal_server import git_cli
    from opal_server.config import opal_server_config
    from opal_server.git_fetcher import GitPolicyFetcher
    from opal_server.policy.watcher.task import BasePolicyWatcherTask

    async def _noop_start(self):
        return None

    monkeypatch.setattr(BasePolicyWatcherTask, "start", _noop_start)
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
    looked_on = []
    remove = task_module.remove_reflogs_left_set_aside

    def _recorded(base_dir):
        looked_on.append(threading.get_ident())
        return remove(base_dir)

    monkeypatch.setattr(task_module, "remove_reflogs_left_set_aside", _recorded)
    t = _bare_task([])
    t._pubsub_endpoint = _FakeEndpoint()
    t._tasks = []
    t._purger_sub_id = None

    await t.start()
    await asyncio.wait_for(asyncio.gather(*t._tasks), timeout=5)

    deadline = time.monotonic() + 10
    while aside.exists():
        assert time.monotonic() < deadline, "the reflogs set aside stayed"
        await asyncio.sleep(0.01)
    assert len(looked_on) == 1
    assert looked_on != [threading.get_ident()]
