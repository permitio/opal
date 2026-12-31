"""A scopes leader over repositories on local disk, and what the clients of its scopes were told.

The syncs are the real ones. The endpoint is a stand-in, which a test can have refuse the notices
of some scopes.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable
from pathlib import Path
from typing import Any, cast

import pygit2
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.schemas.policy import PolicyUpdateMessage
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import loop_turns
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.remote_check import OnList, RemoteCheckTask
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.scopes.task import ScopesPolicyWatcherTask, _SyncPassQueue
from opal_server.tests.scope_fakes import WritableScopeStore
from opal_server.tests.scope_policy_clone_wait_test import until


class Clients:
    """The endpoint a leader publishes on, and the notices its scopes' clients got."""

    def __init__(self) -> None:
        # (scope id, commit) of each notice that went out, in order.
        self.notices: list[tuple[str, str]] = []
        # The topics of each, as published.
        self.topics: list[list[str]] = []
        # The messages on the topic that asks leaders for a sync.
        self.asked: list[dict[str, Any]] = []
        # Whether a notice for this scope fails now.
        self.refuses: Callable[[str], bool] = lambda _scope_id: False
        # Every notice, refused ones too.
        self.tries: list[str] = []

    async def publish(self, topics: list[str], data: object = None) -> None:
        if opal_server_config.POLICY_REPO_WEBHOOK_TOPIC in topics:
            self.asked.append(cast(dict[str, Any], data))
            return
        scope_id = topics[0].partition(":policy:")[0]
        self.tries.append(scope_id)
        if self.refuses(scope_id):
            msg = "the broker is gone"
            raise ConnectionError(msg)
        assert isinstance(data, PolicyUpdateMessage), data
        self.notices.append((scope_id, data.new_policy_hash))
        self.topics.append(topics)

    def told(self, scope_id: str) -> list[str]:
        """The commits the scope's clients were told of, in order."""
        return [commit for told, commit in self.notices if told == scope_id]


class GitHost:
    """The host every clone is fetched from: what it was asked, and how it answers a fetch."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The branches each fetch asked for; None for every branch.
        self.asked: list[frozenset[str] | None] = []
        # Raised by each fetch, in place of asking the remote.
        self.fails: Exception | None = None
        # It answers from a copy that lacks what was pushed last: a fetch works, and brings nothing.
        self.is_behind = False
        fetch = GitPolicyFetcher._fetch

        async def _fetch(
            fetcher: GitPolicyFetcher,
            repo: pygit2.Repository,
            branches: frozenset[str] | None = None,
        ) -> None:
            self.asked.append(branches)
            if self.fails is not None:
                raise self.fails
            if not self.is_behind:
                await fetch(fetcher, repo, branches)

        monkeypatch.setattr(GitPolicyFetcher, "_fetch", _fetch)


def polled(scope: Scope) -> Scope:
    """The same scope with ``poll_updates`` on."""
    return scope.model_copy(
        update={"policy": scope.policy.model_copy(update={"poll_updates": True})}
    )


@contextlib.asynccontextmanager
async def _running(work: Coroutine[Any, Any, None]) -> AsyncGenerator[None]:
    task = asyncio.create_task(work)
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class Leader:
    """One server's leader: its scope store, its service, and its watcher without the listeners."""

    def __init__(
        self,
        base_dir: Path,
        scopes: Iterable[Scope] = (),
        *,
        store: WritableScopeStore | None = None,
        endpoint: object | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.store = WritableScopeStore(scopes) if store is None else store
        self.clients = Clients()
        self.service = ScopesService(
            base_dir=base_dir,
            scopes=cast(ScopeRepository, self.store),
            pubsub_endpoint=cast(PubSubEndpoint, self.clients if endpoint is None else endpoint),
        )
        self.task = ScopesPolicyWatcherTask.__new__(ScopesPolicyWatcherTask)
        self.task._service = self.service
        self.task._passes = _SyncPassQueue(self.task._run_pass)

    async def refresh(self, scope_id: str, **options: object) -> None:
        """The sync POST /scopes/{scope_id}/refresh asks for."""
        await self.task.trigger(
            opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
            {"scope_id": scope_id, "force_fetch": True, **options},
        )

    async def runs_pass(self, *, only_poll_updates: bool = False) -> None:
        """One sync pass through the leader's queue: a poll, or one of every scope."""
        await self.task._passes.request(only_poll_updates=only_poll_updates, honor_backoff=True)

    async def hears(self, message: dict[str, Any]) -> None:
        """A message another server published on the topic that asks leaders for a sync."""
        await self.task.trigger(opal_server_config.POLICY_REPO_WEBHOOK_TOPIC, message)

    @contextlib.asynccontextmanager
    async def telling_owed_scopes(self) -> AsyncGenerator[None]:
        """The leader's task that tries the owed scopes again runs within the block."""
        async with _running(self.service.tell_owed_scopes()):
            yield

    @contextlib.asynccontextmanager
    async def trying_again(self) -> AsyncGenerator[None]:
        """Both of the leader's tasks for what is owed run within the block."""
        async with (
            _running(self.service.tell_owed_scopes()),
            _running(self.service.fetch_owed_clones()),
        ):
            yield

    @contextlib.asynccontextmanager
    async def checking(self, *readers: OnList) -> AsyncGenerator[RemoteCheckTask]:
        """The leader's check of the repositories runs within the block, and what it leads to."""
        check = RemoteCheckTask(self.service, readers)
        self.service.remote_check = check
        try:
            async with self.trying_again(), _running(check.run()):
                await loop_turns()
                yield check
        finally:
            self.service.remote_check = None

    async def hears_of_refusals(self, note: dict[str, Any]) -> None:
        """A worker's note of the scopes it refused their policy."""
        await self.task._on_refused(None, note)

    @contextlib.asynccontextmanager
    async def telling_refused_scopes(self) -> AsyncGenerator[None]:
        """The leader's tasks for what is owed and for refused scopes run within the block."""
        async with self.trying_again(), _running(self.service.tell_refused_scopes()):
            yield

    async def between_tries(self) -> None:
        """Wait until no try of an owed fetch runs: what comes next is a matter of time."""
        await until(
            lambda: not any(clone.running for clone in self.service.fetches._clones.values())
        )

    def clone_of(self, scope_id: str) -> Path:
        """The directory of the clone the scope is served from."""
        return GitPolicyFetcher.repo_clone_path(self.base_dir, self.store.scopes[scope_id].policy)

    def told_ref(self, scope_id: str) -> str | None:
        """The commit the scope's own branch in its clone is at: the one its clients were told."""
        repo = pygit2.Repository(str(self.clone_of(scope_id)))
        try:
            ref = repo.references.get(f"refs/heads/scopes/{scope_id}")
            return None if ref is None else str(ref.target)
        finally:
            repo.free()
