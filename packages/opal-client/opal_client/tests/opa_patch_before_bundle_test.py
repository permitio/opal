"""A patch of data that reaches OPA before the data that it changes.

When the client starts, or refills an OPA that restarted, it loads the data and the policy at the
same time. So a patch may come before the data file of the policy bundle that it changes a part of.
OPA then answers it 404, and the client makes it again as OPAL_POLICY_STORE_CONN_RETRY says.
For a policy that takes longer than that, see patch_before_policy_test.py.
"""

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.fake_opa_data import FakeOpaData, FakeOpaPolicies
from opal_common.schemas.policy import DataModule, PolicyBundle
from tenacity import RetryError

STUCK = 30
ADD_BOB = [{"op": "add", "path": "/bob", "value": "viewer"}]
BUNDLE = PolicyBundle(
    manifest=["users/data.json"],
    hash="1",
    old_hash=None,
    data_modules=[DataModule(path="users", data='{"alice": "admin"}')],
    policy_modules=[],
)


class _RetryWait:
    """The wait before a patch is made again, which is over when the test says so."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.over = asyncio.Event()

    async def __call__(self, _seconds: float) -> None:
        self.started.set()
        await self.over.wait()


@pytest.fixture
def retry_wait(monkeypatch: pytest.MonkeyPatch) -> _RetryWait:
    wait = _RetryWait()
    monkeypatch.setattr(OpaClient.patch_policy_data.retry, "sleep", wait)
    return wait


@pytest.fixture
def opa() -> FakeOpaData:
    return FakeOpaData()


@pytest_asyncio.fixture
async def store(opa: FakeOpaData) -> AsyncIterator[OpaClient]:
    app = web.Application()
    opa.add_routes(app)
    FakeOpaPolicies(opa).add_routes(app)
    async with TestServer(app) as server:
        yield OpaClient(str(server.make_url("")).rstrip("/"))


@pytest.mark.asyncio
async def test_a_patch_is_applied_to_the_data_file_that_comes_before_its_next_attempt(
    opa: FakeOpaData, store: OpaClient, retry_wait: _RetryWait
) -> None:
    """While the patch waits, it does not hold the lock that the write of the data file takes."""
    async with asyncio.timeout(STUCK), asyncio.TaskGroup() as tasks:
        tasks.create_task(store.patch_policy_data(ADD_BOB, path="/users"))
        await retry_wait.started.wait()
        await store.set_policies(BUNDLE)
        retry_wait.over.set()

    assert opa.data == {"users": {"alice": "admin", "bob": "viewer"}}
    assert opa.writes.count(("PATCH", "/users")) == 2


@pytest.mark.asyncio
async def test_a_patch_is_not_applied_to_a_data_file_that_comes_after_its_last_attempt(
    opa: FakeOpaData, store: OpaClient, retry_wait: _RetryWait
) -> None:
    retry_wait.over.set()
    with pytest.raises(RetryError):
        await store.patch_policy_data(ADD_BOB, path="/users")

    await store.set_policies(BUNDLE)

    assert opa.data == {"users": {"alice": "admin"}}
    attempts = opal_client_config.POLICY_STORE_CONN_RETRY.attempts
    assert opa.writes.count(("PATCH", "/users")) == attempts
