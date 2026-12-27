"""Which calls opal-client makes to OPA again.

A call that OPA refuses (a 4xx status but 408, 425 and 429) is made once: OPA would refuse it
again, as it does bad data or a policy that does not compile. So is a 401, unless the client sends
OPA an OAuth token: the next attempt takes a new one if the old one has expired meanwhile. A call
that did not reach OPA, or that it could not serve then, is made again, as
OPAL_POLICY_STORE_CONN_RETRY says. So is a patch of data that OPA answers with 404: the data that it
changes may arrive a moment later.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_client.update_retry import store_may_recover
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.policy import DataModule, PolicyBundle
from tenacity import RetryError

#: The path at which the stand-in gives OAuth tokens.
TOKEN_PATH = "/token"


class _Opa:
    """Answers every request with ``status``, once ``first_statuses`` are used up, and records them.

    It also stands in for the OAuth server, whose tokens are valid for an hour.
    """

    def __init__(self) -> None:
        self.status = 400
        self.first_statuses: list[int] = []
        self.requests: list[str] = []
        app = web.Application()
        app.router.add_post(TOKEN_PATH, self._token)
        app.router.add_route("*", "/{path:.*}", self._answer)
        self.server = TestServer(app)

    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    async def _token(self, _request: web.Request) -> web.Response:
        return web.json_response({"access_token": "oauth-token", "expires_in": 3600})

    async def _answer(self, request: web.Request) -> web.Response:
        self.requests.append(f"{request.method} {request.path}")
        status = self.first_statuses.pop(0) if self.first_statuses else self.status
        if status == 204:
            return web.Response(status=status)
        return web.json_response(
            {"code": "refused", "message": "OPA does not take this request"}, status=status
        )


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[_Opa]:
    stand_in = _Opa()
    async with stand_in.server:
        yield stand_in


@pytest.fixture
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skips the waits between attempts, which the client fixes when it is imported."""
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)


def _commit_of_a_data_file() -> PolicyBundle:
    return PolicyBundle(
        manifest=["users/data.json"],
        hash="2",
        old_hash="1",
        data_modules=[DataModule(path="users", data='{"bob": "viewer"}')],
        policy_modules=[],
    )


#: Each call of the client to OPA whose answer it checks.
CALLS: dict[str, Callable[[OpaClient], Awaitable[object]]] = {
    "set_policy": lambda store: store.set_policy("app.rego", "package app"),
    "get_policy": lambda store: store.get_policy("app.rego"),
    "delete_policy": lambda store: store.delete_policy("app.rego"),
    "get_policies": lambda store: store.get_policies(),
    "set_policy_data": lambda store: store.set_policy_data({"bob": "viewer"}, path="/users"),
    "patch_policy_data": lambda store: store.patch_policy_data(
        [{"op": "add", "path": "/bob", "value": "viewer"}], path="/users"
    ),
    "delete_policy_data": lambda store: store.delete_policy_data("/users"),
    "set_policies-data-file": lambda store: store.set_policies(_commit_of_a_data_file()),
}

#: The statuses that are an answer to a call: a policy that does not compile, a module that
#: another one needs, or there is no such module or data.
_ANSWERS = {
    ("set_policy", 400),
    ("get_policy", 404),
    ("delete_policy", 400),
    ("delete_policy", 404),
    ("delete_policy_data", 404),
}

#: The data that a patch changes may arrive a moment later.
_MADE_AGAIN = {("patch_policy_data", 404)}

#: 400 and 404, an answer to some calls, are refused by the others, and 422 by all of them. Which
#: other statuses OPA refuses, and which may pass, is ``store_may_recover``'s, and
#: update_retry_test.py tests it.
REFUSALS = [
    (call, status)
    for call in CALLS
    for status in (400, 404, 422)
    if (call, status) not in _ANSWERS | _MADE_AGAIN
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("call", "status"), REFUSALS)
async def test_a_call_that_opa_refuses_is_made_once(opa: _Opa, call: str, status: int) -> None:
    """Mutation: with tenacity's default, which retries every error, it is made twice."""
    opa.status = status

    with pytest.raises(UnexpectedStatusError) as refused:
        await CALLS[call](OpaClient(opa.url()))

    assert refused.value.status == status
    assert len(opa.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("call", CALLS)
@pytest.mark.usefixtures("no_waits")
async def test_a_call_that_opa_cannot_serve_now_is_made_again(opa: _Opa, call: str) -> None:
    opa.status = 503

    with pytest.raises(RetryError) as failed:
        await CALLS[call](OpaClient(opa.url()))

    last = failed.value.last_attempt.exception()
    assert isinstance(last, UnexpectedStatusError)
    assert last.status == 503
    assert len(opa.requests) == opal_client_config.POLICY_STORE_CONN_RETRY.attempts


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_a_patch_of_data_that_opa_lacks_is_made_again(opa: _Opa) -> None:
    opa.first_statuses = [404, 204]

    await CALLS["patch_policy_data"](OpaClient(opa.url()))

    assert opa.requests == ["PATCH /v1/data/users"] * 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_a_patch_of_data_that_never_comes_is_refused_in_the_end(opa: _Opa) -> None:
    """The data updater then gives it up, as it does any other write that OPA refuses."""
    opa.status = 404

    with pytest.raises(RetryError) as failed:
        await CALLS["patch_policy_data"](OpaClient(opa.url()))

    last = failed.value.last_attempt.exception()
    assert isinstance(last, UnexpectedStatusError)
    assert last.status == 404
    assert len(opa.requests) == opal_client_config.POLICY_STORE_CONN_RETRY.attempts
    assert not store_may_recover(failed.value)


def _client_with_oauth(opa: _Opa) -> OpaClient:
    return OpaClient(
        opa.url(),
        auth_type=PolicyStoreAuth.OAUTH,
        oauth_client_id="client",
        oauth_client_secret="secret",
        oauth_server=f"{opa.url()}{TOKEN_PATH}",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waits")
async def test_a_401_to_an_oauth_token_is_made_again(opa: _Opa) -> None:
    opa.status = 401

    with pytest.raises(RetryError) as failed:
        await CALLS["set_policy_data"](_client_with_oauth(opa))

    last = failed.value.last_attempt.exception()
    assert isinstance(last, UnexpectedStatusError)
    assert last.status == 401
    assert len(opa.requests) == opal_client_config.POLICY_STORE_CONN_RETRY.attempts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_type", "token"),
    [(PolicyStoreAuth.NONE, None), (PolicyStoreAuth.TOKEN, "static-token")],
    ids=["no-credentials", "static-token"],
)
@pytest.mark.usefixtures("no_waits")
async def test_a_401_to_credentials_that_do_not_change_is_made_once(
    opa: _Opa, auth_type: PolicyStoreAuth, token: str | None
) -> None:
    """The next attempt would send them again."""
    opa.status = 401
    client = OpaClient(opa.url(), auth_type=auth_type, opa_auth_token=token)

    with pytest.raises(UnexpectedStatusError) as refused:
        await CALLS["set_policy_data"](client)

    assert refused.value.status == 401
    assert len(opa.requests) == 1
