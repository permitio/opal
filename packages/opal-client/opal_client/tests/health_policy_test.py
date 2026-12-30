"""The health check policy in OPA has the client's newest state, also with a backup loaded."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Literal, override

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.store import StoreTransaction, TransactionType
from tenacity import wait_none

HEALTH_POLICY = "health.rego"
TEMPLATE = "{ready}"


class _Opa:
    """Keeps the policies it is sent, and can hold its answer to the health check policy."""

    def __init__(self) -> None:
        self.policies: dict[str, str] = {}
        self.goes_on = asyncio.Event()
        self.goes_on.set()
        self.has_a_request = asyncio.Event()
        self.on_policy: Callable[[], object] = lambda: None
        # called at the next policy, which then fails
        self.on_failure: Callable[[], object] | None = None

    async def put_policy(self, request: web.Request) -> web.Response:
        name, code = request.match_info["name"], await request.text()
        if self.on_failure is not None:
            on_failure, self.on_failure = self.on_failure, None
            on_failure()
            return web.Response(status=500)
        if name == HEALTH_POLICY and not self.has_a_request.is_set():
            self.has_a_request.set()
            await self.goes_on.wait()
        self.policies[name] = code
        if name != HEALTH_POLICY:
            self.on_policy()
        return web.json_response({})

    async def put_data(self, _request: web.Request) -> web.Response:
        return web.Response(status=204)


@pytest.fixture
def opa() -> _Opa:
    return _Opa()


@pytest_asyncio.fixture
async def opa_url(opa: _Opa) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_put("/v1/policies/{name}", opa.put_policy)
    app.router.add_put("/v1/data{path:.*}", opa.put_data)
    async with TestServer(app) as server:
        yield str(server.make_url("")).rstrip("/")
        opa.goes_on.set()


@pytest.fixture
def store(opa_url: str) -> OpaClient:
    return OpaClient(opa_url)


def _stored(kind: TransactionType) -> StoreTransaction:
    return StoreTransaction(id="1", actions=["set"], transaction_type=kind, success=True)


async def _load_backup(store: OpaClient, folder: Path) -> None:
    backup = folder / "opa.json"
    backup.write_text(json.dumps({"policies": {"app.rego": "package app"}, "data": {}}))
    async with aiofiles.open(backup) as reader:
        await store.full_import(reader)


@pytest.mark.asyncio
async def test_a_loaded_backup_makes_the_ready_rule_true(
    opa: _Opa, store: OpaClient, tmp_path: Path
) -> None:
    await store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE)
    assert opa.policies[HEALTH_POLICY] == "false"

    await _load_backup(store, tmp_path)

    assert await store.is_ready()
    assert opa.policies[HEALTH_POLICY] == "true"


@pytest.mark.asyncio
async def test_with_policy_updates_off_the_ready_rule_waits_for_the_data_only(
    opa: _Opa, opa_url: str
) -> None:
    store = OpaClient(opa_url, policy_updater_enabled=False)
    await store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE)
    assert opa.policies[HEALTH_POLICY] == "false"

    await store.log_transaction(_stored(TransactionType.data))

    assert opa.policies[HEALTH_POLICY] == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize("backup", ["is loaded", "is skipped"])
async def test_with_policy_updates_off_the_ready_rule_waits_for_an_expected_backup(
    opa: _Opa, opa_url: str, tmp_path: Path, backup: str
) -> None:
    """The data alone is not enough: the policies come with the backup."""
    store = OpaClient(opa_url, policy_updater_enabled=False)
    store.expect_backup()
    await store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE)
    await store.log_transaction(_stored(TransactionType.data))
    assert not await store.is_ready()
    assert opa.policies[HEALTH_POLICY] == "false"

    if backup == "is loaded":
        await _load_backup(store, tmp_path)
    else:
        await store.skip_backup()

    assert await store.is_ready()
    assert opa.policies[HEALTH_POLICY] == "true"


@pytest.mark.asyncio
async def test_a_backup_loaded_while_the_engine_restarted_leaves_it_not_ready(
    opa: _Opa, store: OpaClient, tmp_path: Path
) -> None:
    """The new engine does not have what was written before."""
    await store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE)
    opa.on_policy = store.forget_ready

    await _load_backup(store, tmp_path)

    assert not await store.is_ready()
    assert opa.policies[HEALTH_POLICY] == "false"


@pytest.mark.asyncio
async def test_a_health_policy_written_again_after_a_restart_has_the_state_of_then(
    opa: _Opa, store: OpaClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine stopped while it was told that it is ready, and the new one is empty."""
    monkeypatch.setattr(OpaClient._write_transaction_state.retry, "wait", wait_none())
    await store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE)
    await store.log_transaction(_stored(TransactionType.policy))
    opa.policies.clear()
    opa.on_failure = store.forget_ready

    await store.log_transaction(_stored(TransactionType.data))

    assert opa.policies[HEALTH_POLICY] == "false"


class _Lock(asyncio.Lock):
    """A lock that tells when a task has to wait for it."""

    def __init__(self) -> None:
        super().__init__()
        self.has_a_waiter = asyncio.Event()

    @override
    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.has_a_waiter.set()
        return await super().acquire()


@pytest.mark.asyncio
async def test_a_slow_write_of_the_health_policy_does_not_replace_a_newer_one(
    opa: _Opa, store: OpaClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _Lock()
    monkeypatch.setattr(store, "_transaction_state_lock", lock)
    await store.log_transaction(_stored(TransactionType.policy))
    await store.log_transaction(_stored(TransactionType.data))
    opa.goes_on.clear()
    older = asyncio.create_task(store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE))
    await opa.has_a_request.wait()

    store.forget_ready()
    newer = asyncio.create_task(store.init_healthcheck_policy(HEALTH_POLICY, TEMPLATE))
    # The newer write either waits for the older one or, when nothing makes it wait, is done.
    waits = asyncio.ensure_future(lock.has_a_waiter.wait())
    async with asyncio.timeout(30):
        await asyncio.wait({newer, waits}, return_when=asyncio.FIRST_COMPLETED)
    waits.cancel()
    opa.goes_on.set()
    await asyncio.gather(older, newer)

    assert opa.policies[HEALTH_POLICY] == "false"
