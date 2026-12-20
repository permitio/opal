"""An OAuth server that answers a token request with an error, whose body is JSON as a rule.

A policy or data update that could not be stored is made again when the failure may pass
(``store_may_recover``), as a server that is down does. Credentials that the server refuses stay
refused.
"""

from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from opal_client.update_retry import store_may_recover
from opal_common.http_utils import UnexpectedStatusError
from opal_common.schemas.policy import PolicyBundle
from opal_common.tests.redaction_fixtures import capture_logs
from tenacity import RetryError, wait_none

CLIENT_ID = "configured-client"
CLIENT_SECRET = "configured-secret"

# aiohttp 3.14 deprecates BasicAuth and the auth parameter, which the token request still uses
pytestmark = [
    pytest.mark.filterwarnings("ignore:BasicAuth is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:The 'auth' parameter is deprecated:DeprecationWarning"),
]


class _TokenServer:
    """Answers every token request with ``status`` and an error that repeats the credentials."""

    def __init__(self) -> None:
        self.status = 503
        app = web.Application()
        app.router.add_post("/token", self._token)
        self.server = TestServer(app)

    async def _token(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"error": "failed", "error_description": f"{CLIENT_ID}:{CLIENT_SECRET}"},
            status=self.status,
        )


@pytest_asyncio.fixture
async def token_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_TokenServer]:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # the store's own attempts, whose waits are set when its module is imported
    for call in (OpaClient._get_oauth_token, OpaClient.get_policies, OpaClient.set_policy_data):
        monkeypatch.setattr(call.retry, "wait", wait_none())
    stand_in = _TokenServer()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


def _store_policy(store: OpaClient) -> Awaitable[object]:
    return store.set_policies(
        PolicyBundle(manifest=[], hash="1", data_modules=[], policy_modules=[])
    )


def _store_data(store: OpaClient) -> Awaitable[object]:
    return store.set_policy_data({"bob": "viewer"}, path="/users")


def _first_cause(error: BaseException | None) -> BaseException | None:
    while isinstance(error, RetryError):
        error = error.last_attempt.exception()
    return error


@pytest.mark.parametrize(
    ("status", "may_pass"),
    [(500, True), (503, True), (429, True), (400, False), (401, False)],
)
@pytest.mark.parametrize("store_update", [_store_policy, _store_data])
@pytest.mark.asyncio
async def test_an_error_of_the_oauth_server_counts_by_its_status(
    token_server: _TokenServer,
    store_update: Callable[[OpaClient], Awaitable[object]],
    status: int,
    *,
    may_pass: bool,
) -> None:
    token_server.status = status
    store = OpaClient(
        "http://127.0.0.1:1",
        auth_type=PolicyStoreAuth.OAUTH,
        oauth_client_id=CLIENT_ID,
        oauth_client_secret=CLIENT_SECRET,
        oauth_server=str(token_server.server.make_url("/token")),
    )

    with capture_logs() as logs, pytest.raises(RetryError) as failed:
        await store_update(store)

    assert store_may_recover(failed.value) is may_pass
    cause = _first_cause(failed.value)
    assert isinstance(cause, UnexpectedStatusError)
    assert "OPAL_POLICY_STORE_AUTH_OAUTH_SERVER" in str(cause)
    assert str(status) in str(cause)
    assert str(cause) in logs.combined
    assert CLIENT_SECRET not in str(cause)
    assert CLIENT_SECRET not in logs.combined
