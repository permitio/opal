import asyncio
import json
from typing import TYPE_CHECKING, Any, Never, override

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server import health
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.health import LeaderHeartbeat, heartbeat_path
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.scopes import task as scopes_task
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.task import ScopesPolicyWatcherTask

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi_websocket_pubsub import Topic


class _Watcher(BasePolicyWatcherTask):
    @override
    async def trigger(self, topic: Topic, data: object) -> None:
        del topic, data  # fast no-op so the created task finishes quickly


@pytest.mark.asyncio
async def test_done_tasks_are_all_removed() -> None:
    w = _Watcher(pubsub_endpoint=PubSubEndpoint())

    async def _done() -> None:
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
    @override
    async def trigger(self, topic: Topic, data: object) -> Never:
        del topic, data
        msg = "trigger blew up"
        raise RuntimeError(msg)


@pytest.mark.asyncio
async def test_webhook_listener_line_is_debug_and_failure_line_stays_error() -> None:
    """'Webhook listener triggered (N)' is DEBUG; a failed trigger is still an ERROR.

    'Webhook listener triggered (N)' is DEBUG (at INFO it was one line per
    webhook message per pod leader); N, the task-list length, is still in the
    message.

    The next webhook sweeps a failed trigger task: it retrieves the task's
    exception (not left to asyncio's 'exception was never retrieved'), logs
    it at ERROR, visible at the deployed level, and drops the task.
    """
    w = _FailingWatcher(pubsub_endpoint=PubSubEndpoint())

    with capture_records() as logs:
        await w._on_webhook("webhook", None)  # schedules a trigger that raises
        await asyncio.gather(*w._webhook_tasks, return_exceptions=True)
        await w._on_webhook("webhook", None)  # sweeps the failure
        await asyncio.gather(*w._webhook_tasks, return_exceptions=True)

    assert len(w._webhook_tasks) == 1
    listener = starting_with(logs.emitted, "Webhook listener triggered")
    assert [r["message"] for r in listener] == [
        "Webhook listener triggered (0)",
        "Webhook listener triggered (1)",
    ]
    assert {r["level"].name for r in listener} == {"DEBUG"}
    [failure] = starting_with(logs.emitted, "Webhook trigger task failed")
    assert failure["level"].name == "ERROR"
    assert "trigger blew up" in failure["message"]

    assert starting_with(logs.deployed, "Webhook trigger task failed")
    assert not starting_with(logs.deployed, "Webhook listener triggered")


class _HangingWatcher(BasePolicyWatcherTask):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.started = asyncio.Event()

    @override
    async def trigger(self, topic: Topic, data: object) -> None:
        del topic, data
        self.started.set()
        await asyncio.Event().wait()  # hangs until cancelled


@pytest.mark.asyncio
async def test_stop_cancels_and_gathers_inflight_trigger() -> None:
    w = _HangingWatcher(pubsub_endpoint=PubSubEndpoint())
    await w._on_webhook("webhook", None)
    await asyncio.wait_for(w.started.wait(), timeout=5)

    await w.stop()  # must cancel the hung trigger AND await it (gather)

    assert all(t.cancelled() for t in w._webhook_tasks)


class _DeletedScopes:
    """The scope store once the refreshed scope was deleted."""

    async def get(self, scope_id: str) -> Never:
        raise ScopeNotFoundError(scope_id)


class _BrokenScopes:
    async def get(self, _scope_id: str) -> Never:
        msg = "the scope store is down"
        raise RuntimeError(msg)


@pytest.fixture
def heartbeat(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LeaderHeartbeat:
    """The process's heartbeat, fresh, writing to tmp_path."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    fresh = LeaderHeartbeat()
    monkeypatch.setattr(health, "leader_heartbeat", fresh)
    return fresh


def _last_attempt(heartbeat: LeaderHeartbeat, base_dir: Path) -> str | None:
    heartbeat.beat(1)
    last_attempt = json.loads(heartbeat_path(base_dir).read_text())["last_attempt"]
    assert last_attempt is None or isinstance(last_attempt, str)
    return last_attempt


def _scopes_watcher(
    monkeypatch: pytest.MonkeyPatch, scopes: _DeletedScopes | _BrokenScopes
) -> ScopesPolicyWatcherTask:
    monkeypatch.setattr(scopes_task, "RedisDB", lambda _url: None)
    monkeypatch.setattr(scopes_task, "ScopeRepository", lambda _db: scopes)
    return ScopesPolicyWatcherTask(pubsub_endpoint=PubSubEndpoint())


async def _two_webhooks(watcher: ScopesPolicyWatcherTask, data: dict[str, Any]) -> None:
    """A refresh, then the next one, which sweeps the first's task."""
    for _ in range(2):
        await watcher._on_webhook("webhook", data)
        await asyncio.gather(*watcher._webhook_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_refresh_of_a_deleted_scope_is_skipped_with_one_info_line(
    monkeypatch: pytest.MonkeyPatch, heartbeat: LeaderHeartbeat, tmp_path: Path
) -> None:
    """A deleted scope is an expected case, skipped with one INFO line.

    A deleted scope is an expected case: no failed trigger on the next
    webhook, no failed attempt on the leader's heartbeat, no repack.
    """
    watcher = _scopes_watcher(monkeypatch, _DeletedScopes())
    repacks: list[str] = []

    async def run_due_repack(source_id: str, *, wait_for_lock: bool = False) -> None:
        del wait_for_lock  # only which clone was due is recorded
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
    monkeypatch: pytest.MonkeyPatch, heartbeat: LeaderHeartbeat, tmp_path: Path
) -> None:
    watcher = _scopes_watcher(monkeypatch, _BrokenScopes())

    with capture_records() as logs:
        await _two_webhooks(watcher, {"scope_id": "s1"})

    [failure] = starting_with(logs.emitted, "Webhook trigger task failed")
    assert failure["level"].name == "ERROR"
    assert "the scope store is down" in failure["message"]
    assert _last_attempt(heartbeat, tmp_path) == "failed"
