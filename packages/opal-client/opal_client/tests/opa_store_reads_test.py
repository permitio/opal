"""What the OPA client reads back from OPA, and what it writes at the root of OPA's data."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.store import JSONPatchAction


class _Opa:
    """Answers OPA's policy list, and applies a PATCH only where its body is a list, as OPA does."""

    def __init__(self) -> None:
        self.modules = {"app.rego": "package app\n", "rbac.rego": "package rbac\n"}
        self.patches: list[tuple[str, object]] = []
        app = web.Application()
        app.router.add_get("/v1/policies", self._policies)
        app.router.add_patch("/v1/data", self._patch)
        self.server = TestServer(app)

    async def _policies(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"result": [{"id": name, "raw": raw} for name, raw in self.modules.items()]}
        )

    async def _patch(self, request: web.Request) -> web.Response:
        body = json.loads(await request.text())
        if not isinstance(body, list):
            return web.json_response({"code": "invalid_parameter"}, status=400)
        self.patches.append((request.path, body))
        return web.Response(status=204)


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[_Opa]:
    stand_in = _Opa()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


def _client(opa: _Opa, *, cache: bool = False) -> OpaClient:
    return OpaClient(
        opa_server_url=str(opa.server.make_url("")).rstrip("/"), cache_policy_data=cache
    )


@pytest.mark.asyncio
async def test_the_policy_module_ids_are_a_list(opa: _Opa) -> None:
    assert await _client(opa).get_policy_module_ids() == ["app.rego", "rbac.rego"]


@pytest.mark.asyncio
async def test_the_mock_store_has_no_policy_module_ids() -> None:
    assert await MockPolicyStoreClient().get_policy_module_ids() == []


@pytest.mark.asyncio
async def test_a_json_patch_of_the_data_root_reaches_opa_as_a_list(opa: _Opa) -> None:
    client = _client(opa, cache=True)

    await client.patch_policy_data([JSONPatchAction(op="add", path="/users", value={"a": 1})])

    assert opa.patches == [("/v1/data", [{"op": "add", "path": "/users", "value": {"a": 1}}])]
    cache = client._policy_data_cache
    assert cache is not None
    assert cache.get_data() == {"users": {"a": 1}}


@pytest.mark.asyncio
async def test_an_export_without_the_data_copy_says_what_it_needs(
    opa: _Opa, tmp_path: Path
) -> None:
    async with aiofiles.open(tmp_path / "backup.json", "w") as backup:
        with pytest.raises(RuntimeError, match="OPAL_OFFLINE_MODE_ENABLED"):
            await _client(opa).full_export(backup)
