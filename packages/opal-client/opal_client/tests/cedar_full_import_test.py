"""Restoring a Cedar backup writes every policy before it returns.

CedarClient.full_import (the offline-mode backup restore) awaits each
policy write, so when it returns the agent holds every policy of the
backup, then its data.
"""

import json
from typing import TYPE_CHECKING

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.cedar_client import CedarClient
from opal_common.schemas.policy import PolicyBundle, RegoModule

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


class CedarStandIn:
    def __init__(self) -> None:
        self.writes: list[tuple[str, object]] = []
        app = web.Application()
        app.router.add_get("/v1/policies", self._get_policies)
        app.router.add_put("/v1/policies/{policy_id}", self._put_policy)
        app.router.add_delete("/v1/policies/{policy_id}", self._delete_policy)
        app.router.add_put("/v1/data", self._put_data)
        self.server = TestServer(app)

    async def _get_policies(self, _request: web.Request) -> web.Response:
        return web.json_response(
            [{"id": "old.cedar", "content": "forbid(principal, action, resource);"}]
        )

    async def _delete_policy(self, request: web.Request) -> web.Response:
        self.writes.append(("delete", request.match_info["policy_id"]))
        return web.Response(status=204)

    async def _put_policy(self, request: web.Request) -> web.Response:
        self.writes.append(("policy", request.match_info["policy_id"]))
        return web.json_response({})

    async def _put_data(self, request: web.Request) -> web.Response:
        self.writes.append(("data", await request.json()))
        return web.json_response({})


@pytest_asyncio.fixture
async def cedar() -> AsyncIterator[CedarStandIn]:
    stand_in = CedarStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest.mark.asyncio
async def test_full_import_writes_every_policy_then_the_data(
    cedar: CedarStandIn, tmp_path: Path
) -> None:
    backup = tmp_path / "backup.json"
    backup.write_text(
        json.dumps(
            {
                "policies": {"a.cedar": "permit(principal, action, resource);"},
                "data": [{"uid": {"type": "User", "id": "alice"}}],
            }
        )
    )
    client = CedarClient(cedar_server_url=str(cedar.server.make_url("")).rstrip("/"))

    async with aiofiles.open(backup) as reader:
        await client.full_import(reader)

    assert cedar.writes == [
        ("policy", "a.cedar"),
        ("data", [{"uid": {"type": "User", "id": "alice"}}]),
    ]


@pytest.mark.asyncio
async def test_a_full_bundle_deletes_old_policies_without_printing(
    cedar: CedarStandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    client = CedarClient(cedar_server_url=str(cedar.server.make_url("")).rstrip("/"))
    bundle = PolicyBundle(
        manifest=["new.cedar"],
        hash="abc",
        data_modules=[],
        policy_modules=[
            RegoModule(
                path="new.cedar",
                package_name="",
                rego="permit(principal, action, resource);",
            )
        ],
    )

    await client.set_policies(bundle)

    assert cedar.writes == [("policy", "new.cedar"), ("delete", "old.cedar")]
    assert capsys.readouterr().out == ""
