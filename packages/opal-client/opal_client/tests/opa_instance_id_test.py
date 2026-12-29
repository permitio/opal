"""OPA's instance id, which tells that OPA restarted (and lost its data).

Both the restart watch (OPAL_POLICY_STORE_REHYDRATION_ENABLED) and the data updater's
conditional fetches read it. OpaClient reads it from ``result.labels.id`` of ``GET /v1/config``,
with the auth headers of every other request to OPA. A store without one says so with
NotImplementedError.
"""

from collections.abc import AsyncIterator

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_common.http_utils import UnexpectedStatusError

TOKEN = "opa-token"


class FakeOpa:
    """Answers ``GET /v1/config`` with ``config`` and ``status``, and records the auth headers."""

    def __init__(self) -> None:
        self.config: object = {"result": {"labels": {"id": "instance-1", "version": "1.4.2"}}}
        self.status = 200
        self.authorizations: list[str | None] = []
        app = web.Application()
        app.router.add_get("/v1/config", self._config)
        self.server = TestServer(app)

    async def _config(self, request: web.Request) -> web.Response:
        self.authorizations.append(request.headers.get("Authorization"))
        return web.json_response(self.config, status=self.status)

    def client(self, auth_type: PolicyStoreAuth = PolicyStoreAuth.TOKEN) -> OpaClient:
        url = str(self.server.make_url("")).rstrip("/")
        return OpaClient(opa_server_url=url, opa_auth_token=TOKEN, auth_type=auth_type)


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[FakeOpa]:
    fake = FakeOpa()
    await fake.server.start_server()
    try:
        yield fake
    finally:
        await fake.server.close()


@pytest.mark.asyncio
async def test_the_instance_id_is_read_with_the_token(opa: FakeOpa) -> None:
    assert await opa.client().get_instance_id() == "instance-1"
    assert opa.authorizations == [f"Bearer {TOKEN}"]


@pytest.mark.asyncio
async def test_without_auth_no_token_is_sent(opa: FakeOpa) -> None:
    assert await opa.client(PolicyStoreAuth.NONE).get_instance_id() == "instance-1"
    assert opa.authorizations == [None]


@pytest.mark.asyncio
async def test_each_read_asks_opa_again(opa: FakeOpa) -> None:
    client = opa.client()
    first = await client.get_instance_id()
    opa.config = {"result": {"labels": {"id": "instance-2"}}}

    assert (first, await client.get_instance_id()) == ("instance-1", "instance-2")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_a_refused_read_raises(opa: FakeOpa, status: int) -> None:
    opa.status = status

    with pytest.raises(UnexpectedStatusError) as refused:
        await opa.client().get_instance_id()

    assert refused.value.status == status
    assert len(opa.authorizations) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {"result": {"labels": {"version": "1.4.2"}}},
        {"result": {"labels": {"id": ""}}},
        {"result": {"labels": {"id": 7}}},
        {"result": {"labels": None}},
        {"result": []},
        {},
        ["not", "a", "config"],
    ],
    ids=["no-id", "empty-id", "number-id", "no-labels", "list-result", "empty", "list"],
)
async def test_a_config_without_an_id_raises(opa: FakeOpa, config: object) -> None:
    opa.config = config

    with pytest.raises(ValueError, match=r"result\.labels\.id"):
        await opa.client().get_instance_id()


@pytest.mark.asyncio
async def test_opa_that_does_not_answer_raises() -> None:
    fake = FakeOpa()
    await fake.server.start_server()
    client = fake.client()
    await fake.server.close()

    with pytest.raises(aiohttp.ClientConnectionError):
        await client.get_instance_id()


@pytest.mark.asyncio
async def test_a_store_without_instance_id_says_so() -> None:
    with pytest.raises(NotImplementedError):
        await MockPolicyStoreClient().get_instance_id()
