"""The token that the client gets from an OAuth server for its requests to OPA.

How long a token is valid is optional in the server's answer, so the client may send one that has
expired, which OPA answers with 401. An answer with no token in it is an error: a policy or data
update that could not be stored is made again when the error may pass (``store_may_recover``), as
that of a server that is down does. Credentials that the server refuses stay refused: the token is
asked for once.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy_store import opa_client
from opal_client.policy_store.opa_client import OAuthTokenError, OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_client.update_retry import store_may_recover
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.loop_clock import LoopClock
from opal_common.tests.redaction_fixtures import capture_logs
from pydantic import BaseModel
from tenacity import RetryError, stop_after_attempt, wait_none

STUCK = 30
CLIENT_ID = "configured-client"
CLIENT_SECRET = "configured-secret"


class _TokenServer:
    """Gives token-1, then token-2 and so on, or answers with ``error``, a status and a body."""

    def __init__(self) -> None:
        self.given = 0
        #: How many requests there were for a token.
        self.asked = 0
        self.asking = asyncio.Event()
        #: Requests are answered while it is set.
        self.answering = asyncio.Event()
        self.answering.set()
        #: The ``expires_in`` of the tokens, which is left out when it is None.
        self.expires_in: object = None
        self.error: tuple[int, str] | None = None
        app = web.Application()
        app.router.add_post("/token", self._token)
        self.server = TestServer(app)

    async def _token(self, _request: web.Request) -> web.Response:
        self.asked += 1
        self.asking.set()
        await self.answering.wait()
        if self.error is not None:
            status, body = self.error
            return web.Response(status=status, text=body, content_type="application/json")
        self.given += 1
        answer: dict[str, object] = {"access_token": f"token-{self.given}"}
        if self.expires_in is not None:
            answer["expires_in"] = self.expires_in
        return web.json_response(answer)


class _Opa:
    """Takes every request with a token that is not one of ``refused``, and records them all."""

    def __init__(self) -> None:
        self.refused: set[str] = set()
        #: The method, the path and the body of each request, and its token.
        self.requests: list[tuple[tuple[str, str, str], str | None]] = []
        #: A request to /v1/data/held is answered once ``release`` is set.
        self.holding = asyncio.Event()
        self.release = asyncio.Event()
        #: Where OPA sends every request on to.
        self.redirect: str | None = None
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._answer)
        self.server = TestServer(app)

    @property
    def tokens(self) -> list[str | None]:
        return [token for _, token in self.requests]

    async def _answer(self, request: web.Request) -> web.Response:
        authorization = request.headers.get("Authorization")
        token = None if authorization is None else authorization.removeprefix("Bearer ")
        self.requests.append(((request.method, request.raw_path, await request.text()), token))
        if request.path == "/v1/data/held":
            self.holding.set()
            await self.release.wait()
        if token is None or token in self.refused:
            return web.json_response({"code": "unauthorized"}, status=401)
        if self.redirect is not None:
            return web.Response(status=307, headers={"Location": self.redirect})
        if request.path.startswith("/v1/data") and request.method not in {"GET", "POST"}:
            return web.Response(status=204)
        return web.json_response({"result": [] if request.path == "/v1/policies" else {}})


@pytest_asyncio.fixture
async def token_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_TokenServer]:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # the store's own attempts, whose waits are set when its module is imported
    for call in (OpaClient._get_oauth_token, OpaClient.get_policies, OpaClient.set_policy_data):
        monkeypatch.setattr(call.retry, "wait", wait_none())
    stand_in = _TokenServer()
    async with stand_in.server:
        yield stand_in
        stand_in.answering.set()


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[_Opa]:
    stand_in = _Opa()
    async with stand_in.server:
        yield stand_in
        stand_in.release.set()


@pytest.fixture
def store(token_server: _TokenServer, opa: _Opa) -> OpaClient:
    return OpaClient(
        str(opa.server.make_url("")).rstrip("/"),
        auth_type=PolicyStoreAuth.OAUTH,
        oauth_client_id=CLIENT_ID,
        oauth_client_secret=CLIENT_SECRET,
        oauth_server=str(token_server.server.make_url("/token")),
    )


def _store_policy(store: OpaClient) -> Awaitable[object]:
    return store.set_policies(
        PolicyBundle(manifest=[], hash="1", data_modules=[], policy_modules=[])
    )


def _store_data(store: OpaClient) -> Awaitable[object]:
    return store.set_policy_data({"bob": "viewer"}, path="/users")


_store_data_once = OpaClient.set_policy_data.retry_with(stop=stop_after_attempt(1))


def _first_cause(error: BaseException | None) -> BaseException | None:
    while isinstance(error, RetryError):
        error = error.last_attempt.exception()
    return error


ERROR = json.dumps({"error": "failed", "error_description": f"{CLIENT_ID}:{CLIENT_SECRET}"})


@pytest.mark.parametrize(
    ("status", "body", "may_pass"),
    [
        (500, ERROR, True),
        (503, ERROR, True),
        (429, ERROR, True),
        (400, ERROR, False),
        (401, ERROR, False),
        (403, ERROR, False),
        pytest.param(200, ERROR, True, id="no-token"),
        pytest.param(200, '{"access_token": null}', True, id="null-token"),
        pytest.param(200, '{"access_token": ""}', True, id="empty-token"),
        pytest.param(200, f'["{CLIENT_SECRET}"]', True, id="no-object"),
        pytest.param(200, f"<p>{CLIENT_SECRET}</p>", True, id="no-json"),
        pytest.param(200, "", True, id="empty"),
    ],
)
@pytest.mark.parametrize("store_update", [_store_policy, _store_data])
@pytest.mark.asyncio
async def test_an_answer_with_no_token_is_an_error_that_tells_whether_it_may_pass(
    token_server: _TokenServer,
    opa: _Opa,
    store: OpaClient,
    store_update: Callable[[OpaClient], Awaitable[object]],
    *,
    status: int,
    body: str,
    may_pass: bool,
) -> None:
    token_server.error = (status, body)

    with capture_logs() as logs, pytest.raises((RetryError, OAuthTokenError)) as failed:
        await store_update(store)

    assert store_may_recover(failed.value) is may_pass
    if may_pass:
        assert isinstance(failed.value, RetryError)
    else:
        assert isinstance(failed.value, OAuthTokenError)
        assert token_server.asked == 1
    assert opa.requests == []
    cause = _first_cause(failed.value)
    assert "OPAL_POLICY_STORE_AUTH_OAUTH_SERVER" in str(cause)
    assert f"status {status}" in str(cause)
    assert str(cause) in logs.combined
    assert CLIENT_SECRET not in str(cause)
    assert CLIENT_SECRET not in logs.combined


@pytest.mark.parametrize(
    ("expires_in", "used_for"),
    [(None, 60), ("soon", 60), (3600, 3590), ("3600", 3590)],
)
@pytest.mark.asyncio
async def test_a_token_is_used_until_shortly_before_it_expires_or_for_a_minute(
    monkeypatch: pytest.MonkeyPatch,
    token_server: _TokenServer,
    opa: _Opa,
    store: OpaClient,
    *,
    expires_in: object,
    used_for: int,
) -> None:
    now = 1000.0
    monkeypatch.setattr(opa_client, "time", SimpleNamespace(time=lambda: now))
    token_server.expires_in = expires_in

    await _store_data(store)
    now += used_for - 1
    await _store_data(store)
    now += 2
    await _store_data(store)

    assert opa.tokens == ["token-1", "token-1", "token-2"]


class _Input(BaseModel):
    user: str = "bob"


CALLS: dict[str, Callable[[OpaClient], Awaitable[object]]] = {
    "set_policy": lambda store: store.set_policy("app.rego", "package app"),
    "get_policy": lambda store: store.get_policy("app.rego"),
    "get_policies": lambda store: store.get_policies(),
    "delete_policy": lambda store: store.delete_policy("app.rego"),
    "set_policy_data": _store_data,
    "patch_policy_data": lambda store: store.patch_policy_data(
        [{"op": "add", "path": "/bob", "value": "viewer"}], path="/users"
    ),
    "delete_policy_data": lambda store: store.delete_policy_data("/users"),
    "get_data": lambda store: store.get_data("/users"),
    "get_data_with_input": lambda store: store.get_data_with_input("app/allow", _Input()),
}


@pytest.mark.parametrize("name", CALLS)
@pytest.mark.asyncio
async def test_a_request_is_sent_again_with_a_new_token_when_the_old_one_may_have_expired(
    token_server: _TokenServer, opa: _Opa, store: OpaClient, name: str
) -> None:
    await _store_data(store)
    opa.requests.clear()
    opa.refused = {"token-1"}

    await CALLS[name](store)

    [(refused, _), (sent_again, _)] = opa.requests
    assert sent_again == refused
    assert opa.tokens == ["token-1", "token-2"]
    assert token_server.given == 2


@pytest.mark.asyncio
async def test_one_new_token_is_asked_for_when_opa_refuses_that_too(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    opa.refused = {"token-1", "token-2", "token-3"}

    with pytest.raises(RetryError) as failed:
        await _store_data_once(store, {"bob": "viewer"}, path="/users")

    assert opa.tokens == ["token-1", "token-2"]
    assert token_server.given == 2
    assert isinstance(_first_cause(failed.value), UnexpectedStatusError)
    assert not store_may_recover(failed.value)


@pytest.mark.asyncio
async def test_a_refused_token_that_is_known_to_be_valid_is_not_replaced(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    token_server.expires_in = 3600
    opa.refused = {"token-1"}

    with pytest.raises(RetryError):
        await _store_data_once(store, {"bob": "viewer"}, path="/users")

    assert opa.tokens == ["token-1"]
    assert token_server.given == 1


@pytest.mark.asyncio
async def test_a_request_takes_the_new_token_that_another_one_got_meanwhile(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    await _store_data(store)
    opa.refused = {"token-1"}

    async with asyncio.timeout(STUCK), asyncio.TaskGroup() as tasks:
        tasks.create_task(store.set_policy_data({}, path="/held"))
        await opa.holding.wait()
        await _store_data(store)
        opa.release.set()

    assert opa.tokens == ["token-1", "token-1", "token-1", "token-2", "token-2"]
    assert token_server.given == 2


@pytest.mark.parametrize("credentials", [None, "url", "netrc"])
@pytest.mark.asyncio
async def test_no_token_goes_to_another_host_that_opa_redirects_to(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    token_server: _TokenServer,
    opa: _Opa,
    store: OpaClient,
    *,
    credentials: str | None,
) -> None:
    """Also when the URL it redirects to has other credentials for that host, which it refuses.

    The netrc file's credentials for that host are not read: a request with a token goes without
    ``trust_env``.
    """
    basic = encode_basic_auth("someone", "pw")
    other = _Opa()
    other.refused = {basic}
    async with other.server:
        target = other.server.make_url("/v1/data/users").with_host("localhost")
        if credentials == "url":
            target = target.with_user("someone").with_password("pw")
        if credentials == "netrc":
            (tmp_path / "netrc").write_text("machine localhost login someone password pw\n")
            monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))
        opa.redirect = str(target)
        with pytest.raises(RetryError):
            await _store_data_once(store, {"bob": "viewer"}, path="/users")

    assert other.tokens == [basic if credentials == "url" else None]
    assert token_server.given == 1


@pytest.mark.asyncio
async def test_a_failure_to_get_the_new_token_tells_whether_it_may_pass(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    """Once the OAuth server is up again, the next write asks for the token anew."""
    await _store_data(store)
    opa.refused = {"token-1"}
    token_server.error = (503, ERROR)

    with pytest.raises(RetryError) as failed:
        await _store_data(store)
    assert store_may_recover(failed.value)

    token_server.error = None
    opa.requests.clear()
    await _store_data(store)
    assert opa.tokens == ["token-2"]


def _store_in_ten_paths(store: OpaClient) -> Awaitable[list[object]]:
    return asyncio.gather(
        *(_store_data_once(store, {}, path=f"/users/{i}") for i in range(10)),
        return_exceptions=True,
    )


@pytest.mark.parametrize("old_token", ["none", "expired", "refused"])
@pytest.mark.asyncio
async def test_requests_that_need_a_new_token_at_the_same_time_share_one(
    token_server: _TokenServer, opa: _Opa, store: OpaClient, old_token: str
) -> None:
    if old_token != "none":
        token_server.expires_in = 0 if old_token == "expired" else None
        await _store_data(store)
        token_server.expires_in = None
        opa.refused = {"token-1"}
        token_server.asked = 0

    results = await _store_in_ten_paths(store)

    assert [result for result in results if isinstance(result, Exception)] == []
    assert token_server.asked == 1


@pytest.mark.asyncio
async def test_requests_that_wait_for_one_token_fail_together(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    """Not one after the other, each once its own attempts to get a token have failed."""
    token_server.error = (503, ERROR)

    results = await _store_in_ten_paths(store)

    assert all(isinstance(result, RetryError) and store_may_recover(result) for result in results)
    assert token_server.asked == opal_client_config.POLICY_STORE_CONN_RETRY.attempts
    assert opa.requests == []

    token_server.error = None
    await _store_data(store)
    assert opa.tokens == ["token-1"]


@pytest.mark.asyncio
async def test_a_request_that_is_cancelled_leaves_the_token_to_the_others(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    token_server.answering.clear()
    cancelled = asyncio.ensure_future(_store_data(store))
    other = asyncio.ensure_future(store.set_policy_data({}, path="/roles"))
    async with asyncio.timeout(STUCK):
        await token_server.asking.wait()

    cancelled.cancel()
    await asyncio.wait({cancelled})
    token_server.answering.set()
    await other

    assert opa.tokens == ["token-1"]
    assert token_server.asked == 1


@pytest.mark.asyncio
async def test_an_oauth_server_that_does_not_answer_is_an_error_that_may_pass(
    token_server: _TokenServer, opa: _Opa, store: OpaClient
) -> None:
    """Each request for the token ends at its timeout, which the loop's clock is moved past."""
    clock = LoopClock()
    token_server.answering.clear()

    with capture_logs() as logs:
        storing = asyncio.ensure_future(_store_data_once(store, {}, path="/users"))
        for _ in range(opal_client_config.POLICY_STORE_CONN_RETRY.attempts):
            async with asyncio.timeout(STUCK):
                await token_server.asking.wait()
            token_server.asking.clear()
            # one second more: aiohttp rounds the end of a timeout this long up to a whole second
            clock.advance(opa_client._TOKEN_REQUEST_TIMEOUT_SECONDS + 1)
        with pytest.raises(RetryError) as failed:
            async with asyncio.timeout(STUCK):
                await storing

    assert store_may_recover(failed.value)
    assert "OAuth server connection error: TimeoutError" in logs.combined
    assert opa.requests == []
