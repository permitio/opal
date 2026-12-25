"""Policy ids that need quoting in a URL reach cedar-agent whole.

cedar-agent reads a policy's id from one segment of the URL path (``/v1/policies/<id>``) and
percent-decodes it; a ``+`` stays a plus sign. The stand-in here reads it the same way, from the
path as it was sent. A full update (a bundle without ``old_hash``) writes each policy, then lists
the stored ones and deletes, by id, those that are not in the bundle: a policy stored under
another id than its file's name was deleted right after it was written.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import unquote

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.cedar_client import CedarClient
from opal_common.schemas.policy import DeletedFiles, PolicyBundle, RegoModule

FORBID = 'forbid(principal == User::"bob", action, resource);'
PERMIT = "permit(principal, action, resource);"
ONE_POLICY = "/v1/policies/"

NAMES = {
    "space": "a b.cedar",
    "folder-and-space": "folder/a b.cedar",
    "plus": "one+two.cedar",
    "percent": "100%.cedar",
    "percent-escape": "a%20b.cedar",
    "query-and-fragment": "what?now#.cedar",
    "not-ascii": "\u05de\u05d3/\u00e9t\u00e9.cedar",
}


def _not_found() -> web.Response:
    return web.json_response(
        {"reason": "The requested resource was not found", "description": "", "code": 404},
        status=404,
    )


class CedarPolicies:
    """Answers cedar-agent's policy API, with each id read from the path as cedar-agent reads it."""

    def __init__(self) -> None:
        self.policies: dict[str, str] = {}
        self.deleted: list[str] = []
        app = web.Application()
        app.router.add_get("/v1/policies", self._list)
        app.router.add_route("*", ONE_POLICY + "{rest:.*}", self._one)
        self.server = TestServer(app)

    async def _list(self, _request: web.Request) -> web.Response:
        return web.json_response(
            [{"id": policy_id, "content": content} for policy_id, content in self.policies.items()]
        )

    async def _one(self, request: web.Request) -> web.Response:
        segment = request.rel_url.raw_path.removeprefix(ONE_POLICY)
        if "/" in segment:
            return _not_found()  # the id is one segment, so no route matches
        policy_id = unquote(segment)
        if request.method == "PUT":
            self.policies[policy_id] = (await request.json())["content"]
        elif policy_id not in self.policies:
            return _not_found()
        elif request.method == "DELETE":
            del self.policies[policy_id]
            self.deleted.append(policy_id)
            return web.Response(status=204)
        return web.json_response({"id": policy_id, "content": self.policies[policy_id]})


@pytest_asyncio.fixture
async def cedar() -> AsyncIterator[CedarPolicies]:
    stand_in = CedarPolicies()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


def _client(cedar: CedarPolicies) -> CedarClient:
    return CedarClient(cedar_server_url=str(cedar.server.make_url("")).rstrip("/"))


def _full_bundle(new_hash: str, policies: dict[str, str]) -> PolicyBundle:
    return PolicyBundle(
        manifest=list(policies),
        hash=new_hash,
        data_modules=[],
        policy_modules=[
            RegoModule(path=path, package_name="", rego=text) for path, text in policies.items()
        ],
    )


@pytest.mark.parametrize("name", list(NAMES.values()), ids=list(NAMES))
@pytest.mark.asyncio
async def test_a_full_update_keeps_the_policy_under_its_name(
    cedar: CedarPolicies, name: str
) -> None:
    client = _client(cedar)

    await client.set_policies(_full_bundle("1", {name: FORBID, "other.cedar": PERMIT}))
    await client.set_policies(_full_bundle("2", {name: FORBID, "other.cedar": PERMIT}))

    assert cedar.policies == {name: FORBID, "other.cedar": PERMIT}
    assert cedar.deleted == []
    assert await client.get_policy_version() == "2"


@pytest.mark.asyncio
async def test_a_full_update_deletes_a_policy_with_a_space_in_its_name_once_its_file_is_gone(
    cedar: CedarPolicies,
) -> None:
    client = _client(cedar)
    await client.set_policies(_full_bundle("1", {"a b.cedar": FORBID, "other.cedar": PERMIT}))

    await client.set_policies(_full_bundle("2", {"other.cedar": PERMIT}))

    assert cedar.policies == {"other.cedar": PERMIT}
    assert cedar.deleted == ["a b.cedar"]


@pytest.mark.parametrize("name", list(NAMES.values()), ids=list(NAMES))
@pytest.mark.asyncio
async def test_a_bundle_of_changes_deletes_the_policy_of_a_deleted_file(
    cedar: CedarPolicies, name: str
) -> None:
    cedar.policies = {name: FORBID, "other.cedar": PERMIT}
    bundle = PolicyBundle(
        manifest=["other.cedar"],
        hash="2",
        old_hash="1",
        data_modules=[],
        policy_modules=[],
        deleted_files=DeletedFiles(policy_modules=[Path(name)]),
    )

    await _client(cedar).set_policies(bundle)

    assert cedar.policies == {"other.cedar": PERMIT}
    assert cedar.deleted == [name]


@pytest.mark.parametrize("name", list(NAMES.values()), ids=list(NAMES))
@pytest.mark.asyncio
async def test_a_policy_is_read_and_deleted_by_its_name(cedar: CedarPolicies, name: str) -> None:
    client = _client(cedar)
    cedar.policies[name] = FORBID

    assert await client.get_policy(name) == FORBID
    deleted = await client.delete_policy(name)

    assert deleted is not None
    assert deleted.status_code == 204
    assert cedar.policies == {}
    assert await client.get_policy(name) is None
