"""Policy bundles whose files were renamed or deleted, against a store that answers as OPA does.

OPA refuses (400) a module whose ``default`` rule another module has too, so a renamed file is
taken only once the old one is gone, and it answers 404 to the delete of a module it does not have.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.policy import DeletedFiles, PolicyBundle, RegoModule

APP = "package app\n\ndefault allow := false\n"
RBAC = "package rbac\n\ndefault allow := false\n"
BROKEN = "package app\n\ndefault allow :=\n"


def _package(raw: str) -> str:
    return raw.split()[1]


class _Opa:
    def __init__(self) -> None:
        self.modules: dict[str, str] = {}
        app = web.Application()
        app.router.add_get("/v1/policies", self._list)
        app.router.add_put("/v1/policies/{id}", self._put)
        app.router.add_delete("/v1/policies/{id}", self._delete)
        self.server = TestServer(app)

    async def _list(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"result": [{"id": name, "raw": raw} for name, raw in self.modules.items()]}
        )

    async def _put(self, request: web.Request) -> web.Response:
        name, raw = request.match_info["id"], await request.text()
        others = [_package(text) for other, text in self.modules.items() if other != name]
        if raw == BROKEN or _package(raw) in others:
            return web.json_response({"code": "invalid_parameter"}, status=400)
        self.modules[name] = raw
        return web.json_response({})

    async def _delete(self, request: web.Request) -> web.Response:
        if self.modules.pop(request.match_info["id"], None) is None:
            return web.json_response({"code": "resource_not_found"}, status=404)
        return web.json_response({})


def _bundle(
    new_hash: str,
    modules: dict[str, str],
    *,
    old_hash: str | None = None,
    deleted: tuple[str, ...] = (),
) -> PolicyBundle:
    return PolicyBundle(
        manifest=list(modules),
        hash=new_hash,
        old_hash=old_hash,
        data_modules=[],
        policy_modules=[
            RegoModule(path=path, package_name=_package(raw), rego=raw)
            for path, raw in modules.items()
        ],
        deleted_files=DeletedFiles(policy_modules=[Path(path) for path in deleted]),
    )


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[_Opa]:
    stand_in = _Opa()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest.fixture
def client(opa: _Opa) -> OpaClient:
    return OpaClient(opa_server_url=str(opa.server.make_url("")).rstrip("/"))


@pytest.mark.asyncio
async def test_a_full_bundle_with_a_renamed_file_is_stored(opa: _Opa, client: OpaClient) -> None:
    opa.modules = {"old.rego": APP, "gone.rego": RBAC}

    await client.set_policies(_bundle("1", {"new.rego": APP}))

    assert opa.modules == {"new.rego": APP}
    assert await client.get_policy_version() == "1"


@pytest.mark.asyncio
async def test_a_delete_that_was_already_made_does_not_fail_the_next_bundle(
    opa: _Opa, client: OpaClient
) -> None:
    await client.set_policies(_bundle("1", {"a.rego": APP, "b.rego": RBAC}))
    broken = _bundle("2", {"a.rego": BROKEN}, old_hash="1", deleted=("b.rego",))
    with pytest.raises(RuntimeError, match="Giving up"):
        await client.set_policies(broken)
    assert opa.modules == {"a.rego": APP}

    fixed = APP + "\nallow if input.admin\n"
    await client.set_policies(_bundle("3", {"a.rego": fixed}, old_hash="1", deleted=("b.rego",)))

    assert opa.modules == {"a.rego": fixed}
    assert await client.get_policy_version() == "3"
