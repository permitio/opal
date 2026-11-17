"""Restoring a Cedar backup writes every policy before it returns.

CedarClient.full_import (the offline-mode backup restore) awaits each
policy write, so when it returns the agent holds every policy of the
backup, then its data.
"""

import json

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.cedar_client import CedarClient


class CedarStandIn:
    def __init__(self):
        self.writes = []
        app = web.Application()
        app.router.add_put("/v1/policies/{policy_id}", self._put_policy)
        app.router.add_put("/v1/data", self._put_data)
        self.server = TestServer(app)

    async def _put_policy(self, request):
        self.writes.append(("policy", request.match_info["policy_id"]))
        return web.json_response({})

    async def _put_data(self, request):
        self.writes.append(("data", await request.json()))
        return web.json_response({})


@pytest_asyncio.fixture
async def cedar():
    stand_in = CedarStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest.mark.asyncio
async def test_full_import_writes_every_policy_then_the_data(cedar, tmp_path):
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
