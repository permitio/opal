"""Git webhooks that each ask the leader to check the policy repository are coalesced.

Git webhooks, which need no secret when POLICY_REPO_WEBHOOK_SECRET is unset,
each ask the leader to check the policy repository (a git pull outside scopes
mode, a sync pass over every scope in scopes mode).

They are
coalesced: at most one check runs and one waits, and a webhook that arrives
while one waits is served by that one, which starts after it arrived. So a
burst of webhooks costs at most two checks, not one each.
"""

import asyncio
from typing import Any, cast, override

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.sources.base_policy_source import BasePolicySource
from opal_server.config import opal_server_config
from opal_server.policy.watcher.task import PolicyWatcherTask
from opal_server.scopes import task as scopes_task_module
from opal_server.scopes.service import ScopesService


class _BlockingSource(BasePolicySource):
    """A policy source whose check for changes blocks until released."""

    def __init__(self) -> None:
        super().__init__(remote_source_url=None, local_clone_path="unused")
        self.checks = 0
        self.started = asyncio.Condition()
        self.release = asyncio.Event()

    @override
    async def get_initial_policy_state_from_remote(self) -> None:
        pass

    @override
    async def _check_for_changes(self) -> None:
        async with self.started:
            self.checks += 1
            self.started.notify_all()
        await self.release.wait()


async def _settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


async def _until_checks(source: _BlockingSource, count: int) -> None:
    """Wait until count checks have started.

    Each check first reads the commit the clients know in a worker thread, so
    no number of event-loop turns is sure to reach it.
    """
    async with asyncio.timeout(10), source.started:
        await source.started.wait_for(lambda: source.checks >= count)


async def _drain(tasks: list[asyncio.Task[None]]) -> None:
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)


@pytest.mark.asyncio
async def test_a_burst_of_webhooks_costs_at_most_two_pulls() -> None:
    source = _BlockingSource()
    watcher = PolicyWatcherTask(source, pubsub_endpoint=None)
    topic = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC

    await watcher._on_webhook(topic, None)
    await _until_checks(source, 1)
    for _ in range(20):
        await watcher._on_webhook(topic, None)
    await _settle()
    assert source.checks == 1
    source.release.set()
    await _drain(watcher._webhook_tasks)

    assert source.checks == 2


@pytest.mark.asyncio
async def test_a_webhook_after_the_queued_pull_started_gets_one_of_its_own() -> None:
    """A webhook that arrives once the queued check has started queues one more.

    Such a webhook (whose check may have read the repository before its
    push) queues one more.
    """
    source = _BlockingSource()
    watcher = PolicyWatcherTask(source, pubsub_endpoint=None)
    topic = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC

    await watcher._on_webhook(topic, None)
    await watcher._on_webhook(topic, None)
    await _settle()
    source.release.set()
    await _until_checks(source, 2)
    assert source.checks == 2
    await watcher._on_webhook(topic, None)
    await _drain(watcher._webhook_tasks)

    assert source.checks == 3


class _BlockingService:
    """A ScopesService whose sync pass blocks until released."""

    def __init__(self) -> None:
        self.passes: list[Any] = []
        self.release = asyncio.Event()

    async def sync_scopes(
        self, *, only_poll_updates: bool = False, honor_backoff: bool = True
    ) -> None:
        self.passes.append((only_poll_updates, honor_backoff))
        await self.release.wait()


@pytest.mark.asyncio
async def test_in_scopes_mode_a_burst_of_webhooks_costs_at_most_two_passes() -> None:
    service = _BlockingService()
    task = scopes_task_module.ScopesPolicyWatcherTask.__new__(
        scopes_task_module.ScopesPolicyWatcherTask
    )
    # These webhooks reach the task directly; the endpoint is not used.
    scopes_task_module.BasePolicyWatcherTask.__init__(task, PubSubEndpoint())
    task._service = cast(ScopesService, service)
    task._passes = scopes_task_module._SyncPassQueue(task._run_pass)
    topic = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC
    try:
        await task._on_webhook(topic, None)
        await _settle()
        for _ in range(20):
            await task._on_webhook(topic, None)
        await _settle()
        assert len(service.passes) == 1
        service.release.set()
        await _drain(task._webhook_tasks)

        assert service.passes == [(False, False), (False, False)]
    finally:
        await task._passes.stop()
