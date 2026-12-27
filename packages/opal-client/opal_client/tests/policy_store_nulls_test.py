"""OPAL_POLICY_STORE_KEEP_NULLS: whether nulls in data reach OPA.

By default (off) the client drops every null value from data, nested ones
included, before it writes the data to OPA, as before: in Rego an absent
field and a null field evaluate differently, so writing the nulls would
change what policies decide. On, data reaches OPA exactly as the source
sent it. JSON-patch operations keep the nulls of their values when on, and
leave out their unset fields (``from``) either way. The offline-mode copy
holds what OPA was sent. For a large document that takes seconds, in which
the client goes on with its other work.
"""

import asyncio
import json
import threading
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client import client as client_module
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.policy_store import opa_client
from opal_client.policy_store.opa_client import OpaClient
from opal_common.schemas.store import JSONPatchAction
from opal_common.tests.redaction_fixtures import capture_logs

USER: dict[str, str | None] = {"email": None, "key": "alice"}
DATA = {"user": USER, "flag": None}
WITHOUT_NULLS = {"user": {"key": "alice"}}


class OpaStandIn:
    def __init__(self) -> None:
        self.bodies: list[tuple[str, object]] = []
        app = web.Application()
        app.router.add_route("*", "/v1/data/{path:.*}", self._data)
        self.server = TestServer(app)

    async def _data(self, request: web.Request) -> web.Response:
        self.bodies.append((request.method, json.loads(await request.text())))
        return web.Response(status=204)


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[OpaStandIn]:
    stand_in = OpaStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


def _client(opa: OpaStandIn, *, cache: bool = True) -> OpaClient:
    return OpaClient(
        opa_server_url=str(opa.server.make_url("")).rstrip("/"),
        cache_policy_data=cache,
    )


def _keep_nulls(monkeypatch: pytest.MonkeyPatch, *, value: bool) -> None:
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_KEEP_NULLS", value, raising=False)


def test_nulls_are_dropped_by_default() -> None:
    assert opal_client_config.POLICY_STORE_KEEP_NULLS is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("keep", "expected"), [(False, WITHOUT_NULLS), (True, DATA)])
async def test_put_writes_the_data(
    opa: OpaStandIn, monkeypatch: pytest.MonkeyPatch, *, keep: bool, expected: dict[str, object]
) -> None:
    _keep_nulls(monkeypatch, value=keep)
    client = _client(opa)

    await client.set_policy_data(DATA, path="/users")

    assert opa.bodies == [("PUT", expected)]
    cache = client._policy_data_cache
    assert cache is not None
    assert cache.get_data() == {"users": expected}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keep", "expected_value"),
    [(False, {"key": "alice"}), (True, {"email": None, "key": "alice"})],
)
async def test_patch_writes_the_values(
    opa: OpaStandIn,
    monkeypatch: pytest.MonkeyPatch,
    *,
    keep: bool,
    expected_value: dict[str, str | None],
) -> None:
    _keep_nulls(monkeypatch, value=keep)
    client = _client(opa, cache=False)

    await client.patch_policy_data(
        [JSONPatchAction(op="add", path="/alice", value=dict(USER))],
        path="/users",
    )

    assert opa.bodies == [("PATCH", [{"op": "add", "path": "/alice", "value": expected_value}])]


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", [False, True])
async def test_a_key_reaches_opa_whatever_its_name(
    opa: OpaStandIn, monkeypatch: pytest.MonkeyPatch, *, keep: bool
) -> None:
    """The encoder leaves out keys that start with _sa, unless it is told not to."""
    _keep_nulls(monkeypatch, value=keep)
    document = {"_salary": 1, "teams": [{"_sales": {"_sa_key": 2}}]}
    client = _client(opa)

    await client.set_policy_data(document, path="/users")
    await client.patch_policy_data(
        [JSONPatchAction(op="add", path="/alice", value=document)], path="/users"
    )

    assert opa.bodies == [
        ("PUT", document),
        ("PATCH", [{"op": "add", "path": "/alice", "value": document}]),
    ]


@pytest.mark.asyncio
async def test_the_client_does_other_work_while_data_is_prepared_for_opa(
    opa: OpaStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()

    def wait_for_other_work(data: object) -> object:
        other_work = threading.Event()
        loop.call_soon_threadsafe(other_work.set)
        assert other_work.wait(30), "the event loop stood still"
        return data

    monkeypatch.setattr(opa_client, "policy_store_json", wait_for_other_work)
    client = _client(opa)
    actions = [{"op": "add", "path": "/alice", "value": {}}]

    await client.set_policy_data({}, path="/users")
    await client.patch_policy_data(actions, path="/users")

    assert opa.bodies == [("PUT", {}), ("PATCH", actions)]


@pytest.mark.parametrize(("keep", "logged"), [(False, True), (True, False)])
def test_the_client_says_at_startup_that_nulls_are_dropped(
    monkeypatch: pytest.MonkeyPatch, *, keep: bool, logged: bool
) -> None:
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)
    _keep_nulls(monkeypatch, value=keep)

    with capture_logs() as logs:
        OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False)

    lines = [line for line in logs.text if "OPAL_POLICY_STORE_KEEP_NULLS" in line]
    assert len(lines) == (1 if logged else 0)
    if logged:
        assert "INFO" in lines[0]
