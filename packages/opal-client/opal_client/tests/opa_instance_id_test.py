"""OpaClient.get_instance_id: OPA's labels.id from GET /v1/config, read with
the policy store's credentials, used by the data updater to tell an OPA that
restarted (empty) since it saved data."""

from typing import List, Optional

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth


class _FakeOpa:
    def __init__(self):
        self.instance_id: Optional[str] = "5b1e2c3a-0000-4000-8000-000000000001"
        self.status = 200
        self.auth_headers: List[Optional[str]] = []

    async def config(self, request: web.Request) -> web.Response:
        self.auth_headers.append(request.headers.get("Authorization"))
        if self.status != 200:
            return web.Response(status=self.status)
        labels = {"version": "1.23.3"}
        if self.instance_id is not None:
            labels["id"] = self.instance_id
        return web.json_response({"result": {"labels": labels}})


@pytest_asyncio.fixture
async def opa():
    fake = _FakeOpa()
    app = web.Application()
    app.router.add_get("/v1/config", fake.config)
    server = TestServer(app)
    await server.start_server()
    fake.url = str(server.make_url("")).rstrip("/")
    yield fake
    await server.close()


def _client(url: str, token: Optional[str] = None) -> OpaClient:
    return OpaClient(
        opa_server_url=url,
        opa_auth_token=token,
        auth_type=PolicyStoreAuth.TOKEN if token else PolicyStoreAuth.NONE,
        data_updater_enabled=True,
        policy_updater_enabled=True,
        cache_policy_data=False,
    )


@pytest.mark.asyncio
async def test_reads_labels_id(opa):
    assert await _client(opa.url).get_instance_id() == opa.instance_id


@pytest.mark.asyncio
async def test_a_new_process_has_a_new_id(opa):
    client = _client(opa.url)
    before = await client.get_instance_id()
    opa.instance_id = "5b1e2c3a-0000-4000-8000-000000000002"
    assert await client.get_instance_id() != before


@pytest.mark.asyncio
async def test_sends_the_policy_store_credentials(opa):
    await _client(opa.url, token="s3cret").get_instance_id()
    assert opa.auth_headers == ["Bearer s3cret"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_a_failed_read_raises(opa, status):
    opa.status = status
    with pytest.raises(Exception):
        await _client(opa.url).get_instance_id()


@pytest.mark.asyncio
async def test_no_id_raises(opa):
    opa.instance_id = None
    with pytest.raises(ValueError):
        await _client(opa.url).get_instance_id()


@pytest.mark.asyncio
async def test_a_store_without_an_id_says_so():
    class _Store(BasePolicyStoreClient):
        pass

    with pytest.raises(NotImplementedError):
        await _Store().get_instance_id()
