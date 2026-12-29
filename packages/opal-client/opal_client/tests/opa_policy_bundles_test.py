"""Policy bundles whose files were renamed or deleted, against a store that answers as OPA does.

OPA refuses (400) a module whose ``default`` rule another module has too, so a renamed file is
taken only once the old one is gone. It refuses the delete of a module whose function another one
uses, and answers 404 to the delete of a module it does not have.
"""

import itertools
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.fake_opa_data import FakeOpaData, FakeOpaPolicies
from opal_common.schemas.policy import DeletedFiles, PolicyBundle, RegoModule

APP = "package app\n\ndefault allow := false\n"
RBAC = "package rbac\n\ndefault allow := false\n"
BROKEN = "package app\n\ndefault allow :=\n"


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
            RegoModule(path=path, package_name=raw.split()[1], rego=raw)
            for path, raw in modules.items()
        ],
        deleted_files=DeletedFiles(policy_modules=[Path(path) for path in deleted]),
    )


@pytest.fixture
def opa() -> FakeOpaPolicies:
    return FakeOpaPolicies(FakeOpaData())


@pytest_asyncio.fixture
async def client(opa: FakeOpaPolicies) -> AsyncIterator[OpaClient]:
    app = web.Application()
    opa.add_routes(app)
    async with TestServer(app) as server:
        yield OpaClient(opa_server_url=str(server.make_url("")).rstrip("/"))


@pytest.mark.asyncio
async def test_a_full_bundle_with_a_renamed_file_is_stored(
    opa: FakeOpaPolicies, client: OpaClient
) -> None:
    opa.modules = {"old.rego": APP, "gone.rego": RBAC}

    await client.set_policies(_bundle("1", {"new.rego": APP}))

    assert opa.modules == {"new.rego": APP}
    assert await client.get_policy_version() == "1"


@pytest.mark.asyncio
async def test_a_delete_that_was_already_made_does_not_fail_the_next_bundle(
    opa: FakeOpaPolicies, client: OpaClient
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


KEPT = "package kept\n\ndefault allow := false\n"
USERS = "package users\n\nfound(name) := name\n"
ROLES = """package roles

import data.users

of(name) := users.found(name)
"""
USING_ROLES = """package app

import data.roles

default allow := false

allow if roles.of(input.user) == "admin"
"""


@pytest.mark.parametrize("old_hash", ["1", None])
@pytest.mark.parametrize("gone", [*itertools.permutations(["a.rego", "b.rego", "c.rego"])])
@pytest.mark.asyncio
async def test_policies_that_use_each_other_are_deleted_in_any_order(
    opa: FakeOpaPolicies, client: OpaClient, gone: tuple[str, str, str], old_hash: str | None
) -> None:
    """A diff deletes them in the order that the server sends, and a full bundle by name."""
    chain = dict(zip(gone, [USERS, ROLES, USING_ROLES], strict=True))
    await client.set_policies(_bundle("1", {**chain, "kept.rego": KEPT}))
    assert opa.modules.keys() == {*gone, "kept.rego"}

    modules = {"kept.rego": KEPT} if old_hash is None else {}
    await client.set_policies(_bundle("2", modules, old_hash=old_hash, deleted=gone))

    assert opa.modules == {"kept.rego": KEPT}
    assert await client.get_policy_version() == "2"


@pytest.mark.asyncio
async def test_a_policy_that_a_kept_one_uses_is_not_deleted(
    opa: FakeOpaPolicies, client: OpaClient
) -> None:
    modules = {"roles.rego": ROLES, "users.rego": USERS}
    await client.set_policies(_bundle("1", modules))

    with pytest.raises(RuntimeError, match="Giving up"):
        await client.set_policies(_bundle("2", {}, old_hash="1", deleted=("users.rego",)))

    assert opa.modules == modules
    assert await client.get_policy_version() == "1"


NAMES = {
    "space": "a b.rego",
    "folder-and-space": "folder/a b.rego",
    "plus": "one+two.rego",
    "percent": "100%.rego",
    "percent-escape": "a%20b.rego",
    "query-and-fragment": "what?now#.rego",
    "not-ascii": "\u05de\u05d3/\u00e9t\u00e9.rego",
}


@pytest.mark.parametrize("name", list(NAMES.values()), ids=list(NAMES))
@pytest.mark.asyncio
async def test_a_full_bundle_keeps_a_module_under_its_file_name(
    opa: FakeOpaPolicies, client: OpaClient, name: str
) -> None:
    """A module stored under another id than its file's name is deleted by the next full bundle."""
    await client.set_policies(_bundle("1", {name: APP, "rbac.rego": RBAC}))
    await client.set_policies(_bundle("2", {name: APP, "rbac.rego": RBAC}))

    assert opa.modules == {name: APP, "rbac.rego": RBAC}
    assert await client.get_policy(name) == APP


@pytest.mark.parametrize("name", list(NAMES.values()), ids=list(NAMES))
@pytest.mark.asyncio
async def test_a_bundle_of_changes_deletes_the_module_of_a_deleted_file(
    opa: FakeOpaPolicies, client: OpaClient, name: str
) -> None:
    opa.modules = {name: APP, "rbac.rego": RBAC}

    await client.set_policies(_bundle("2", {}, old_hash="1", deleted=(name,)))

    assert opa.modules == {"rbac.rego": RBAC}
    assert await client.get_policy(name) is None
