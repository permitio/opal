import asyncio
import json

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server import health
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.health import LeaderHeartbeat, heartbeat_path
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.scopes import task as scopes_task
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.task import ScopesPolicyWatcherTask


class _Watcher(BasePolicyWatcherTask):
    async def trigger(self, topic, data):
        return None  # fast no-op so the created task finishes quickly


@pytest.mark.asyncio
async def test_done_tasks_are_all_removed():
    w = _Watcher(pubsub_endpoint=None)

    async def _done():
        return None

    # three already-finished tasks pre-loaded into the list
    finished = [asyncio.create_task(_done()) for _ in range(3)]
    await asyncio.gather(*finished)
    w._webhook_tasks = list(finished)

    await w._on_webhook("webhook", None)

    # all 3 done ones removed...
    remaining_done = [t for t in w._webhook_tasks if t in finished]
    assert remaining_done == [], f"stale done tasks leaked: {remaining_done}"
    # ...and exactly the one freshly scheduled trigger task survives.
    survivors = [t for t in w._webhook_tasks if t not in finished]
    assert len(w._webhook_tasks) == 1
    assert len(survivors) == 1, f"new trigger task not scheduled: {w._webhook_tasks}"

    # Await the trigger task directly (not sleep(0)) so the test doesn't depend
    # on scheduler tick ordering.
    await asyncio.gather(*survivors)


class _FailingWatcher(BasePolicyWatcherTask):
    async def trigger(self, topic, data):
        raise RuntimeError("trigger blew up")


@pytest.mark.asyncio
async def test_failed_trigger_exception_is_retrieved_and_logged():
    """Sweeping a failed trigger task must retrieve and log its exception, not
    silently drop the reference (asyncio's 'exception was never retrieved')."""
    from opal_common.logger import logger as opal_logger

    w = _FailingWatcher(pubsub_endpoint=None)

    await w._on_webhook("webhook", None)  # schedules a trigger that raises
    failed = list(w._webhook_tasks)
    await asyncio.gather(*failed, return_exceptions=True)

    records = []
    sink_id = opal_logger.add(lambda m: records.append(str(m)), level="ERROR")
    try:
        await w._on_webhook("webhook", None)  # sweep must log the failure
    finally:
        opal_logger.remove(sink_id)

    assert failed[0] not in w._webhook_tasks, "failed task not swept"
    assert any(
        "Webhook trigger task failed" in r and "trigger blew up" in r for r in records
    ), f"failure not logged: {records}"

    await asyncio.gather(*w._webhook_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_webhook_listener_line_is_debug_and_failure_line_stays_error():
    """'Webhook listener triggered (N)' is DEBUG (at INFO it was one line per
    webhook message per pod leader); N, the task-list length, is still in the
    message.

    The swept-failure ERROR stays visible at the deployed level.
    """
    w = _FailingWatcher(pubsub_endpoint=None)

    with capture_records() as logs:
        await w._on_webhook("webhook", None)  # schedules a trigger that raises
        await asyncio.gather(*w._webhook_tasks, return_exceptions=True)
        await w._on_webhook("webhook", None)  # sweeps the failure
        await asyncio.gather(*w._webhook_tasks, return_exceptions=True)

    listener = starting_with(logs.emitted, "Webhook listener triggered")
    assert [r["message"] for r in listener] == [
        "Webhook listener triggered (0)",
        "Webhook listener triggered (1)",
    ]
    assert {r["level"].name for r in listener} == {"DEBUG"}
    [failure] = starting_with(logs.emitted, "Webhook trigger task failed")
    assert failure["level"].name == "ERROR"

    assert starting_with(logs.deployed, "Webhook trigger task failed")
    assert not starting_with(logs.deployed, "Webhook listener triggered")


class _CredentialLeakingWatcher(BasePolicyWatcherTask):
    async def trigger(self, topic, data):
        raise RuntimeError("fetch https://user:secret@host/repo failed")


@pytest.mark.asyncio
async def test_failed_trigger_log_redacts_credentialed_url():
    """A git exception can embed a credentialed remote URL verbatim; the
    sweep's failure log must not leak it."""
    from opal_common.logger import logger as opal_logger

    w = _CredentialLeakingWatcher(pubsub_endpoint=None)

    await w._on_webhook("webhook", None)  # schedules a trigger that raises
    failed = list(w._webhook_tasks)
    await asyncio.gather(*failed, return_exceptions=True)

    records = []
    sink_id = opal_logger.add(lambda m: records.append(str(m)), level="ERROR")
    try:
        await w._on_webhook("webhook", None)  # sweep must log the failure
    finally:
        opal_logger.remove(sink_id)

    assert any("Webhook trigger task failed" in r for r in records), records
    assert any("://***@" in r for r in records), records
    assert not any("secret" in r for r in records), records

    await asyncio.gather(*w._webhook_tasks, return_exceptions=True)


class _HangingWatcher(BasePolicyWatcherTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = asyncio.Event()

    async def trigger(self, topic, data):
        self.started.set()
        await asyncio.Event().wait()  # hangs until cancelled


@pytest.mark.asyncio
async def test_stop_cancels_and_gathers_inflight_trigger():
    w = _HangingWatcher(pubsub_endpoint=None)
    await w._on_webhook("webhook", None)
    await asyncio.wait_for(w.started.wait(), timeout=5)

    await w.stop()  # must cancel the hung trigger AND await it (gather)

    assert all(t.cancelled() for t in w._webhook_tasks)


class _DeletedScopes:
    """The scope store once the refreshed scope was deleted."""

    async def get(self, scope_id):
        raise ScopeNotFoundError(scope_id)


class _BrokenScopes:
    async def get(self, scope_id):
        raise RuntimeError("the scope store is down")


@pytest.fixture
def heartbeat(monkeypatch, tmp_path) -> LeaderHeartbeat:
    """The process's heartbeat, fresh, writing to tmp_path."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    fresh = LeaderHeartbeat()
    monkeypatch.setattr(health, "leader_heartbeat", fresh)
    return fresh


def _last_attempt(heartbeat: LeaderHeartbeat, base_dir) -> str:
    heartbeat.beat(1)
    return json.loads(heartbeat_path(base_dir).read_text())["last_attempt"]


def _scopes_watcher(monkeypatch, scopes) -> ScopesPolicyWatcherTask:
    monkeypatch.setattr(scopes_task, "RedisDB", lambda url: None)
    monkeypatch.setattr(scopes_task, "ScopeRepository", lambda db: scopes)
    return ScopesPolicyWatcherTask(pubsub_endpoint=None)


async def _two_webhooks(watcher, data) -> None:
    """A refresh, then the next one, which sweeps the first's task."""
    for _ in range(2):
        await watcher._on_webhook("webhook", data)
        await asyncio.gather(*watcher._webhook_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_refresh_of_a_deleted_scope_is_skipped_with_one_info_line(
    monkeypatch, heartbeat, tmp_path
):
    """A deleted scope is an expected case: no failed trigger on the next
    webhook, no failed attempt on the leader's heartbeat, no repack."""
    watcher = _scopes_watcher(monkeypatch, _DeletedScopes())
    repacks = []

    async def run_due_repack(source_id, wait_for_lock=False):
        repacks.append(source_id)

    monkeypatch.setattr(GitPolicyFetcher, "run_due_repack", run_due_repack)

    with capture_records() as logs:
        await _two_webhooks(watcher, {"scope_id": "gone"})

    skipped = starting_with(logs.deployed, "Scope gone is not stored")
    assert [r["level"].name for r in skipped] == ["INFO", "INFO"]
    assert [r for r in logs.emitted if r["level"].no >= 30] == []
    assert _last_attempt(heartbeat, tmp_path) is None
    assert repacks == []


@pytest.mark.asyncio
async def test_a_refresh_that_fails_otherwise_is_still_an_error(
    monkeypatch, heartbeat, tmp_path
):
    watcher = _scopes_watcher(monkeypatch, _BrokenScopes())

    with capture_records() as logs:
        await _two_webhooks(watcher, {"scope_id": "s1"})

    [failure] = starting_with(logs.emitted, "Webhook trigger task failed")
    assert failure["level"].name == "ERROR"
    assert "the scope store is down" in failure["message"]
    assert _last_attempt(heartbeat, tmp_path) == "failed"
