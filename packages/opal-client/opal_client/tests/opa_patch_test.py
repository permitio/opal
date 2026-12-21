"""JSON patches: what OPA is sent, and the copy of the data that offline mode keeps."""

import json
from collections.abc import AsyncIterator, Sequence

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.store import JSONPatchAction


class _Opa:
    """Takes a PATCH only where its body is a list, as OPA does."""

    def __init__(self) -> None:
        self.patches: list[tuple[str, object]] = []
        app = web.Application()
        app.router.add_route("PUT", "/v1/data{path:.*}", self._put)
        app.router.add_route("PATCH", "/v1/data{path:.*}", self._patch)
        self.server = TestServer(app)

    async def _put(self, _request: web.Request) -> web.Response:
        return web.Response(status=204)

    async def _patch(self, request: web.Request) -> web.Response:
        body = json.loads(await request.text())
        if not isinstance(body, list):
            return web.json_response({"code": "invalid_parameter"}, status=400)
        self.patches.append((request.match_info["path"], body))
        return web.Response(status=204)


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[_Opa]:
    stand_in = _Opa()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


async def _client_with(opa: _Opa, data: dict[str, list[str]]) -> OpaClient:
    client = OpaClient(
        opa_server_url=str(opa.server.make_url("")).rstrip("/"), cache_policy_data=True
    )
    await client.set_policy_data(data)
    return client


def _copy(client: OpaClient) -> object:
    cache = client._policy_data_cache
    assert cache is not None
    return cache.get_data()


ADD_BOB = {"op": "add", "path": "/-", "value": "bob"}


@pytest.mark.asyncio
async def test_a_patch_of_the_data_root_reaches_opa_as_a_list(opa: _Opa) -> None:
    client = await _client_with(opa, {"users": ["alice"]})

    await client.patch_policy_data([JSONPatchAction(op="add", path="/users/-", value="bob")])

    assert opa.patches == [("", [{"op": "add", "path": "/users/-", "value": "bob"}])]
    assert _copy(client) == {"users": ["alice", "bob"]}


@pytest.mark.parametrize("root", ["", "/"])
@pytest.mark.parametrize("op", ["add", "replace"])
@pytest.mark.asyncio
async def test_a_patch_that_replaces_all_data_replaces_the_copy(
    opa: _Opa, op: str, root: str
) -> None:
    client = await _client_with(opa, {"users": ["alice"]})

    await client.patch_policy_data(
        [
            {"op": op, "path": root, "value": {"roles": {}}},
            {"op": "add", "path": "/roles/admin", "value": ["bob"]},
        ]
    )

    assert _copy(client) == {"roles": {"admin": ["bob"]}}


@pytest.mark.parametrize(
    "actions",
    [
        pytest.param([ADD_BOB], id="fetched-from-a-url"),
        pytest.param([JSONPatchAction.model_validate(ADD_BOB)], id="inline"),
    ],
)
@pytest.mark.asyncio
async def test_a_patch_reaches_opa_and_the_copy_once(
    opa: _Opa, actions: Sequence[dict[str, str] | JSONPatchAction]
) -> None:
    client = await _client_with(opa, {"users": ["alice"]})

    await client.patch_policy_data(actions, path="/users")

    assert opa.patches == [("/users", [ADD_BOB])]
    assert _copy(client) == {"users": ["alice", "bob"]}


@pytest.mark.asyncio
async def test_a_patch_used_twice_goes_to_the_same_path_both_times(opa: _Opa) -> None:
    client = await _client_with(opa, {"users": []})
    actions = [JSONPatchAction.model_validate(ADD_BOB)]

    await client.patch_policy_data(actions, path="/users")
    await client.patch_policy_data(actions, path="/users")

    assert opa.patches == [("/users", [ADD_BOB])] * 2
    assert _copy(client) == {"users": ["bob", "bob"]}


@pytest.mark.asyncio
async def test_a_patch_the_copy_cannot_take_is_not_sent_to_opa_again(opa: _Opa) -> None:
    client = await _client_with(opa, {"users": []})

    await client.patch_policy_data([{"op": "remove", "path": "/7"}], path="/users")

    assert opa.patches == [("/users", [{"op": "remove", "path": "/7"}])]
    assert _copy(client) == {"users": []}


@pytest.mark.asyncio
async def test_an_action_without_a_path_is_for_the_path_of_the_patch(opa: _Opa) -> None:
    client = await _client_with(opa, {"users": ["alice"]})
    action = {"op": "add", "value": ["bob"]}

    await client.patch_policy_data([action], path="/users")

    assert opa.patches == [("/users", [action])]
    assert _copy(client) == {"users": ["bob"]}
