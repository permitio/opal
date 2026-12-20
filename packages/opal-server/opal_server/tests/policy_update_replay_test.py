"""An old policy update that comes again after a newer one never moves a client back.

The server tells its clients of each commit it pulls, and the update of an old commit may reach a
client after the newer one's: from a server whose clone was fetched later, say, or from the
broadcaster, which sends what it held while the backbone was down. An update is only a reason to
fetch. The client asks for the changes since the commit it has, never for the commit the update
names, and the server answers with its clone's head, or with 503 while the clone has not reached
the client's commit.

Both sides are the real ones: the client's policy updater gets the server's updates over ``/ws``
and fetches from its ``GET /policy``, which reads a clone of the policy repo.
"""

import shutil
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import override

import opal_server.policy.bundles.api as bundles_api
import pytest
from fastapi import Request, Response
from git import Repo
from opal_client import update_retry
from opal_client.config import opal_client_config
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.store import StoreTransaction
from opal_common.topics.publisher import ServerSideTopicPublisher
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.bundles.api import router
from opal_server.policy.watcher.callbacks import publish_changed_directories
from opal_server.pubsub import PubSub
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.policy_bundle_base_hash_test import (
    _clone_as_the_watcher_does,
    _fetched_an_hour_ago,
    _pull,
    _Watchers,
)
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _pubsub,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

POLICY_FILE = "policy.rego"


def _rego(version: int) -> dict[str, str]:
    """The policy repo's one policy file, at ``version``."""
    return {POLICY_FILE: f"package policy\n\nversion := {version}\n"}


class _Store(MockPolicyStoreClient):
    """A policy store that keeps its policy, and the bundles and transactions it got."""

    def __init__(self) -> None:
        super().__init__()
        self.policy: dict[str, str] = {}
        self.bundles: list[PolicyBundle] = []
        self.transactions: list[bool] = []

    @property
    def commits(self) -> list[str]:
        """The commit of each bundle loaded, in order."""
        return [bundle.hash for bundle in self.bundles]

    @override
    async def get_policy_version(self) -> str | None:
        return self.bundles[-1].hash if self.bundles else None

    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        if bundle.old_hash is None:
            self.policy.clear()
        self.policy.update({module.path: module.rego for module in bundle.policy_modules})
        self.bundles.append(bundle)

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self.transactions.append(transaction.success)


@dataclass
class _Connected:
    """A client connected to a server, and the base hash and status of each GET /policy."""

    pubsub: PubSub
    store: _Store = field(default_factory=_Store)
    watchers: _Watchers = field(default_factory=_Watchers)
    answers: list[tuple[str | None, int]] = field(default_factory=list)

    async def publish(self, clone: str, old: str, new: str) -> None:
        """Sends the update the repo watcher of ``clone`` sends when it pulls ``new`` on ``old``."""
        with Repo(clone) as repo:
            await publish_changed_directories(
                repo.commit(old),
                repo.commit(new),
                ServerSideTopicPublisher(self.pubsub.endpoint),
                file_extensions=[".rego"],
            )

    async def updates_handled(self, count: int) -> None:
        """Waits until the client has ended ``count`` policy updates, stored or failed."""
        await _wait_for(lambda: len(self.store.transactions) >= count)


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_MAIN_BRANCH", "master")
    monkeypatch.setattr(opal_server_config, "BROADCAST_URI", None)
    monkeypatch.setattr(bundles_api, "_first_held_at", OrderedDict())
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    monkeypatch.setattr(
        opal_client_config, "POLICY_UPDATER_CONN_RETRY", ConnRetryOptions(attempts=1)
    )


def _retry_after(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(update_retry, "FIRST_RETRY_WAIT_SECONDS", seconds)
    monkeypatch.setattr(update_retry, "MAX_RETRY_WAIT_SECONDS", seconds)


def _serve_from(monkeypatch: pytest.MonkeyPatch, clone_path: Path) -> None:
    """Has GET /policy read the clone under ``clone_path``, as the server that owns it does."""
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(clone_path))


@asynccontextmanager
async def _connected_client(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[_Connected]:
    """A client that has subscribed, and loaded the policy GET /policy serves."""
    connected = _Connected(_pubsub())
    app = _app(connected.pubsub)
    app.include_router(router)
    app.state.policy_pull = connected.watchers.asker

    @app.middleware("http")
    async def record(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        connected.answers.append((request.query_params.get("base_hash"), response.status_code))
        return response

    async with _serving(app) as host:
        monkeypatch.setattr(opal_client_config, "SERVER_URL", f"http://{host}")
        updater = PolicyUpdater(
            token=_token(),
            pubsub_url=f"ws://{host}/ws",
            subscription_directories=["."],
            policy_store=connected.store,
        )
        await updater.start()
        try:
            await _wait_for(lambda: "policy:." in _subscribed(connected.pubsub))
            await connected.updates_handled(1)
            yield connected
        finally:
            await updater.stop()


@pytest.mark.asyncio
async def test_an_old_update_after_a_newer_one_changes_nothing(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = make_origin(tmp_path / "origin.git")
    first = origin.commit("master", _rego(1))
    clone = await _clone_as_the_watcher_does(origin, tmp_path / "server")
    _serve_from(monkeypatch, tmp_path / "server")

    async with _connected_client(monkeypatch) as client:
        second = origin.commit("master", _rego(2))
        _pull(clone)
        await client.publish(clone, first, second)
        await client.updates_handled(2)
        third = origin.commit("master", _rego(3))
        _pull(clone)
        await client.publish(clone, second, third)
        await client.updates_handled(3)

        await client.publish(clone, first, second)
        await client.updates_handled(4)

    assert client.store.commits == [first, second, third, third]
    assert client.store.policy == _rego(3)
    assert client.answers[-1] == (third, 200)
    assert client.store.bundles[-1].old_hash == third
    assert client.store.bundles[-1].policy_modules == []


@pytest.mark.asyncio
async def test_an_old_update_from_a_server_that_is_behind_leaves_the_client_on_the_newest_commit(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server behind answers the fetch too: 503, and once it has pulled, the client's retry."""
    _retry_after(monkeypatch, 0.01)
    origin = make_origin(tmp_path / "origin.git")
    first = origin.commit("master", _rego(1))
    second = origin.commit("master", _rego(2))
    behind = await _clone_as_the_watcher_does(origin, tmp_path / "behind")
    _fetched_an_hour_ago(tmp_path / "behind")
    third = origin.commit("master", _rego(3))
    await _clone_as_the_watcher_does(origin, tmp_path / "current")
    _serve_from(monkeypatch, tmp_path / "current")

    async with _connected_client(monkeypatch) as client:
        assert client.store.commits == [third]

        _serve_from(monkeypatch, tmp_path / "behind")
        await client.publish(behind, first, second)
        await client.updates_handled(2)
        assert client.store.commits == [third]
        assert client.answers[1] == (third, 503)
        assert client.watchers.asked == 1

        _pull(behind)
        await client.updates_handled(3)

    assert client.store.transactions == [True, False, True]
    assert client.store.commits == [third, third]
    assert client.store.policy == _rego(3)
    assert {base_hash for base_hash, _ in client.answers[1:]} == {third}


@pytest.mark.asyncio
async def test_an_old_update_while_the_newest_one_waits_for_its_retry_brings_the_newest_commit(
    make_origin: Callable[[Path], GitOrigin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _retry_after(monkeypatch, 3600)
    origin = make_origin(tmp_path / "origin.git")
    first = origin.commit("master", _rego(1))
    second = origin.commit("master", _rego(2))
    clone = await _clone_as_the_watcher_does(origin, tmp_path / "server")
    _serve_from(monkeypatch, tmp_path / "server")

    async with _connected_client(monkeypatch) as client:
        third = origin.commit("master", _rego(3))
        _pull(clone)
        _serve_from(monkeypatch, tmp_path / "no-clone-yet")
        await client.publish(clone, second, third)
        await client.updates_handled(2)
        assert client.store.commits == [second]
        assert client.answers[-1] == (second, 503)

        _serve_from(monkeypatch, tmp_path / "server")
        for handled in (3, 4):
            await client.publish(clone, first, second)
            await client.updates_handled(handled)

    assert client.store.transactions == [True, False, True, True]
    assert client.store.commits == [second, third, third]
    assert client.store.policy == _rego(3)
