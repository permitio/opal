"""The OAuth token request sends the configured client credentials, whatever ~/.netrc holds.

OpaClient asks the OAuth server for a token with aiohttp's ``trust_env=True``, which also
reads the netrc file (``NETRC``, else ``~/.netrc``) for a request that carries no ``auth``.
"""

import base64
from collections.abc import AsyncIterator  # noqa: TC003  # plain imports in tests
from pathlib import Path  # noqa: TC003  # plain imports in tests

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from tenacity import stop_after_attempt

CLIENT_ID = "configured-client"
CLIENT_SECRET = "configured-secret"


class _TokenServer:
    """An OAuth token endpoint that records the Authorization header of each request."""

    def __init__(self) -> None:
        self.authorizations: list[str | None] = []
        app = web.Application()
        app.router.add_post("/token", self._token)
        self.server = TestServer(app)

    async def _token(self, request: web.Request) -> web.Response:
        self.authorizations.append(request.headers.get("Authorization"))
        return web.json_response({"access_token": "a-token", "expires_in": 60})


@pytest_asyncio.fixture
async def token_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_TokenServer]:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server = _TokenServer()
    await server.server.start_server()
    try:
        yield server
    finally:
        await server.server.close()


@pytest.fixture
def netrc_for_the_token_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc-user password netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))


# aiohttp 3.14 deprecates BasicAuth and the auth parameter, which the token request still
# uses: the replacement it names, an Authorization header, raises ValueError when the netrc
# file has an entry for the token host, as here.
@pytest.mark.filterwarnings("ignore:BasicAuth is deprecated:DeprecationWarning")
@pytest.mark.filterwarnings("ignore:The 'auth' parameter is deprecated:DeprecationWarning")
@pytest.mark.usefixtures("netrc_for_the_token_host")
@pytest.mark.asyncio
async def test_the_token_request_carries_the_configured_credentials(
    token_server: _TokenServer,
) -> None:
    client = OpaClient(
        "http://127.0.0.1:1",
        auth_type=PolicyStoreAuth.OAUTH,
        oauth_client_id=CLIENT_ID,
        oauth_client_secret=CLIENT_SECRET,
        oauth_server=str(token_server.server.make_url("/token")),
    )
    get_token_once = OpaClient._get_oauth_token.retry_with(stop=stop_after_attempt(1), reraise=True)

    token = await get_token_once(client)

    assert token["token"] == "a-token"
    configured = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    assert token_server.authorizations == [f"Basic {configured}"]
