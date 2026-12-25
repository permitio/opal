"""Policies written to cedar-agent, from a bundle and from the offline-mode backup.

CedarClient.full_import (the backup restore) awaits each policy write, so when it
returns the agent holds every policy of the backup, then its data. cedar-agent
answers 400 to a policy it cannot read and keeps the one it had: that fails the
bundle or the restore, once the rest of it is written.
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import aiofiles
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.cedar_client import CedarClient
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.policy import DeletedFiles, PolicyBundle, RegoModule
from opal_common.tests.redaction_fixtures import capture_logs

PERMIT = "permit(principal, action, resource);"
BROKEN = "permit(principal, action"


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
        if (await request.json())["content"] == BROKEN:
            return web.json_response({"reason": "unexpected end of input"}, status=400)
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


def _client(cedar: CedarStandIn) -> CedarClient:
    return CedarClient(cedar_server_url=str(cedar.server.make_url("")).rstrip("/"))


def _bundle(policies: dict[str, str], old_hash: str | None = None) -> PolicyBundle:
    return PolicyBundle(
        manifest=list(policies),
        hash="abc",
        old_hash=old_hash,
        data_modules=[],
        policy_modules=[
            RegoModule(path=path, package_name="", rego=text) for path, text in policies.items()
        ],
        deleted_files=DeletedFiles(policy_modules=[Path("old.cedar")]),
    )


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
    client = _client(cedar)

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
    client = _client(cedar)

    await client.set_policies(_bundle({"new.cedar": PERMIT}))

    assert cedar.writes == [("policy", "new.cedar"), ("delete", "old.cedar")]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("old_hash", [None, "aaa"], ids=["full", "changes"])
@pytest.mark.asyncio
async def test_a_bundle_with_a_policy_the_agent_refuses_fails(
    cedar: CedarStandIn, old_hash: str | None
) -> None:
    client = _client(cedar)
    bundle = _bundle({"bad.cedar": BROKEN, "new.cedar": PERMIT}, old_hash)

    with capture_logs() as logs, pytest.raises(RuntimeError, match=r"refused .*bad\.cedar"):
        await client.set_policies(bundle)

    assert cedar.writes == [("policy", "new.cedar"), ("delete", "old.cedar")]
    assert await client.get_policy_version() is None
    assert "unexpected end of input" in "".join(logs.text)


@pytest.mark.asyncio
async def test_a_backup_with_a_policy_the_agent_refuses_fails_once_the_rest_is_written(
    cedar: CedarStandIn, tmp_path: Path
) -> None:
    backup = tmp_path / "backup.json"
    policies = {"bad.cedar": BROKEN, "new.cedar": PERMIT}
    backup.write_text(json.dumps({"policies": policies, "data": []}))

    async with aiofiles.open(backup) as reader:
        with pytest.raises(RuntimeError, match=r"refused .*bad\.cedar"):
            await _client(cedar).full_import(reader)

    assert cedar.writes == [("policy", "new.cedar"), ("data", [])]


@pytest.mark.parametrize("refused_path", ["/v1/policies", "/v1/data"])
@pytest.mark.asyncio
async def test_a_read_that_the_agent_refuses_names_the_status(
    tmp_path: Path, refused_path: str
) -> None:
    """An export would otherwise fail on the error body, or save it as the data.

    The read is made once: the agent would refuse it again.
    """
    refusals: list[str] = []

    async def answer(request: web.Request) -> web.Response:
        if request.path == refused_path:
            refusals.append(request.path)
            return web.json_response({"reason": "no token", "code": 401}, status=401)
        return web.json_response([])

    app = web.Application()
    app.router.add_get("/{path:.*}", answer)
    async with (
        TestServer(app) as server,
        aiofiles.open(tmp_path / "backup.json", "w") as backup,
    ):
        client = CedarClient(cedar_server_url=str(server.make_url("")).rstrip("/"))
        with pytest.raises(UnexpectedStatusError) as refused:
            await client.full_export(backup)

    assert refused.value.status == 401
    assert "401" in str(refused.value)
    assert refusals == [refused_path]
    assert (tmp_path / "backup.json").read_text() == ""
