"""What the policy store clients read back, and what an export needs."""

from collections.abc import AsyncIterator
from pathlib import Path

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaClient
from opal_common.http_utils import UnexpectedStatusError


async def _policies(_request: web.Request) -> web.Response:
    modules = {"app.rego": "package app\n", "rbac.rego": "package rbac\n"}
    return web.json_response(
        {"result": [{"id": name, "raw": raw} for name, raw in modules.items()]}
    )


@pytest_asyncio.fixture
async def client() -> AsyncIterator[OpaClient]:
    app = web.Application()
    app.router.add_get("/v1/policies", _policies)
    async with TestServer(app) as server:
        yield OpaClient(opa_server_url=str(server.make_url("")).rstrip("/"))


@pytest.mark.asyncio
async def test_the_policy_module_ids_are_a_list(client: OpaClient) -> None:
    assert await client.get_policy_module_ids() == ["app.rego", "rbac.rego"]


@pytest.mark.asyncio
async def test_the_mock_store_has_no_policy_module_ids() -> None:
    assert await MockPolicyStoreClient().get_policy_module_ids() == []


@pytest.mark.asyncio
async def test_an_export_without_the_data_copy_says_what_it_needs(
    client: OpaClient, tmp_path: Path
) -> None:
    async with aiofiles.open(tmp_path / "backup.json", "w") as backup:
        with pytest.raises(RuntimeError, match="OPAL_OFFLINE_MODE_ENABLED"):
            await client.full_export(backup)


@pytest.mark.asyncio
async def test_policies_that_opa_does_not_give_are_not_taken_for_none(tmp_path: Path) -> None:
    """An export would replace a good backup with one without policies."""

    async def unauthorized(_request: web.Request) -> web.Response:
        return web.json_response({"code": "unauthorized"}, status=401)

    app = web.Application()
    app.router.add_get("/v1/policies", unauthorized)
    async with (
        TestServer(app) as server,
        aiofiles.open(tmp_path / "backup.json", "w") as backup,
    ):
        client = OpaClient(str(server.make_url("")).rstrip("/"), cache_policy_data=True)
        with pytest.raises(UnexpectedStatusError) as refused:
            await client.full_export(backup)
    assert refused.value.status == 401
