"""The OAuth token request sends the configured client credentials, whatever ~/.netrc holds.

The request goes through the proxy the environment names (HTTP_PROXY, HTTPS_PROXY, NO_PROXY),
with the proxy's credentials from its URL or from the netrc file (``NETRC``, else ``~/.netrc``),
as aiohttp's ``trust_env`` would. It is sent without ``trust_env``, which would also read the
netrc file for the OAuth server's host, and refuse a request with an Authorization header to a
host that has an entry there.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from opal_client.policy_store.opa_client import OpaClient
from opal_client.policy_store.schemas import PolicyStoreAuth
from tenacity import stop_after_attempt

CLIENT_ID = "configured-client"
CLIENT_SECRET = "configured-secret"
CONFIGURED = encode_basic_auth(CLIENT_ID, CLIENT_SECRET)

_get_token_once = OpaClient._get_oauth_token.retry_with(stop=stop_after_attempt(1), reraise=True)


class _TokenServer:
    """An OAuth token endpoint, or a proxy that answers as one, that records each request."""

    def __init__(self) -> None:
        self.requests: list[dict[str, str | None]] = []
        app = web.Application()
        app.router.add_post("/token", self._token)
        self.server = TestServer(app)

    async def _token(self, request: web.Request) -> web.Response:
        self.requests.append(
            {
                "host": request.headers.get("Host"),
                "authorization": request.headers.get("Authorization"),
                "proxy-authorization": request.headers.get("Proxy-Authorization"),
            }
        )
        return web.json_response({"access_token": "a-token", "expires_in": 60})


@pytest_asyncio.fixture
async def token_server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_TokenServer]:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = _TokenServer()
    await server.server.start_server()
    try:
        yield server
    finally:
        await server.server.close()


def _netrc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text(f"{line}\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))


def _client(oauth_server: str, secret: str = CLIENT_SECRET) -> OpaClient:
    return OpaClient(
        "http://127.0.0.1:1",
        auth_type=PolicyStoreAuth.OAUTH,
        oauth_client_id=CLIENT_ID,
        oauth_client_secret=secret,
        oauth_server=oauth_server,
    )


@pytest.mark.asyncio
async def test_the_token_request_carries_the_configured_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token_server: _TokenServer
) -> None:
    """Also when the netrc file has other credentials for the OAuth server's host."""
    _netrc(monkeypatch, tmp_path, "machine 127.0.0.1 login netrc-user password netrc-password")

    token = await _get_token_once(_client(str(token_server.server.make_url("/token"))))

    assert token["token"] == "a-token"
    assert [sent["authorization"] for sent in token_server.requests] == [CONFIGURED]


@pytest.mark.asyncio
async def test_the_credentials_go_in_latin1_as_aiohttp_s_basic_auth_sent_them(
    token_server: _TokenServer,
) -> None:
    await _get_token_once(_client(str(token_server.server.make_url("/token")), secret="sécret"))

    assert [sent["authorization"] for sent in token_server.requests] == [
        encode_basic_auth(CLIENT_ID, "sécret", encoding="latin1")
    ]


@pytest.mark.parametrize("proxy_credentials", ["url", "netrc"])
@pytest.mark.asyncio
async def test_the_token_request_goes_through_the_environment_s_proxy_with_its_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    token_server: _TokenServer,
    *,
    proxy_credentials: str,
) -> None:
    """The proxy, here the token server itself, gets its own credentials and passes the rest.

    Mutation: without the environment's proxy, the OAuth server's host does not resolve.
    """
    proxy = token_server.server.make_url("")
    if proxy_credentials == "url":
        proxy = proxy.with_user("proxy-user").with_password("proxy:p@ss")
    else:
        _netrc(monkeypatch, tmp_path, "machine 127.0.0.1 login proxy-user password proxy:p@ss")
    monkeypatch.setenv("HTTP_PROXY", str(proxy))

    token = await _get_token_once(_client("http://oauth.example.invalid/token"))

    assert token["token"] == "a-token"
    assert token_server.requests == [
        {
            "host": "oauth.example.invalid",
            "authorization": CONFIGURED,
            "proxy-authorization": encode_basic_auth("proxy-user", "proxy:p@ss"),
        }
    ]
