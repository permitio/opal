"""``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH``: the server fetches an external data config itself.

It sends the caller's token in a header, instead of redirecting the
caller with the token in the URL.

By default (and with the setting false) the caller is redirected (307) to
``external_source_url`` with its token in the ``token`` query parameter,
where proxies and access logs on the way record it, as in 0.9: a source
written for 0.9 reads the token there, and refuses a request without it.
With the setting true GET /data/config makes the server send GET
``external_source_url`` with the caller's token as ``Authorization: Bearer
<token>`` (none with authentication off and no token), follow no redirect,
and serve the data config the external source answers. An answer it cannot
use is a 502, with a WARNING that names the source's URL with credentials
masked. GET /scopes/{scope_id}/data of a scope that is not stored answers
the same way.

The server's request goes through the proxy its environment names
(HTTP_PROXY, HTTPS_PROXY, NO_PROXY) and trusts the CA in
``OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE`` (with
``OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED`` on), as opal-client's
fetch of the same config does. It sends no ~/.netrc credentials.
"""

import time
from base64 import b64encode
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import jwt
import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.config import opal_common_config
from opal_common.schemas.data import DataSourceConfig, ServerDataSourceConfig
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.data import api as data_api
from opal_server.data.data_update_publisher import DataUpdatePublisher
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.tests.conftest import TlsCert
from opal_server.tests.scope_fakes import (
    NO_PUBSUB_ENDPOINT,
    UNUSED_SCOPES_SERVICE,
    DisabledAuthenticator,
    EmptyScopeStore,
)
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _serving,
)
from opal_server.tests.token_route_master_token_test import _signer

CONFIG = {"entries": [{"url": "https://data.example.com/tenant-a", "topics": ["policy_data"]}]}
#: GET /data/config publishes nothing: the data router's publisher is never called.
_UNUSED_PUBLISHER = cast(DataUpdatePublisher, object())


def _token() -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": uuid4().hex,
            "aud": AUDIENCE,
            "iss": ISSUER,
            "iat": now,
            "exp": now + 300,
            "peer_type": "client",
        },
        PRIVATE_KEY,
        algorithm="RS256",
    )


class _ExternalSource:
    """The external data config source: records what it is sent."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.answer: Response = JSONResponse(CONFIG)
        self.app = FastAPI()

        @self.app.get("/config", response_model=None)
        async def config(request: Request) -> Response:
            self.requests.append(
                {
                    "authorization": request.headers.get("authorization"),
                    "query": dict(request.query_params),
                }
            )
            return self.answer


def _opal(url: str, *, with_keys: bool = True) -> httpx.AsyncClient:
    router = data_api.init_data_updates_router(
        _UNUSED_PUBLISHER,
        ServerDataSourceConfig(external_source_url=url),
        JWTAuthenticator(_signer(with_keys=with_keys)),
    )
    app = FastAPI()
    app.include_router(router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opal-server")


def _fetch_setting(monkeypatch: pytest.MonkeyPatch, written: str | None) -> None:
    """Sets ``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`` as the environment gives it.

    ``None`` for unset; the server then reads it.
    """
    if written is None:
        monkeypatch.delenv("OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH", raising=False)
    else:
        monkeypatch.setenv("OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH", written)
    monkeypatch.setattr(
        opal_server_config,
        "DATA_CONFIG_EXTERNAL_SOURCE_FETCH",
        OpalServerConfig(prefix="OPAL_").DATA_CONFIG_EXTERNAL_SOURCE_FETCH,
    )


@pytest.fixture
def fetch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server reads the setting written ``true``."""
    _fetch_setting(monkeypatch, "true")


async def _get(opal: httpx.AsyncClient, token: str | None = None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None and token != "" else {}
    return await opal.get(opal_server_config.DATA_CONFIG_ROUTE, headers=headers)


class _TokenInQuerySource:
    """An external source written for 0.9: it reads the caller's token from ``?token=`` only.

    It answers the config to a request whose ``token`` query parameter is
    ``token``, and 401 to any other, one with the token in an
    ``Authorization`` header included.
    """

    def __init__(self, token: str) -> None:
        self.app = FastAPI()

        @self.app.get("/config", response_model=None)
        async def config(request: Request) -> Response:
            if request.query_params.get("token") == token:
                return JSONResponse(CONFIG)
            return JSONResponse({"detail": "no token in the URL"}, status_code=401)


def _opal_scopes(monkeypatch: pytest.MonkeyPatch, url: str) -> httpx.AsyncClient:
    """The scopes routes, with no scope stored and ``url`` as the external source."""
    monkeypatch.setattr(
        opal_server_config, "DATA_CONFIG_SOURCES", ServerDataSourceConfig(external_source_url=url)
    )
    router = init_scope_router(
        cast(ScopeRepository, EmptyScopeStore()),
        cast(JWTAuthenticator, DisabledAuthenticator()),
        NO_PUBSUB_ENDPOINT,
        UNUSED_SCOPES_SERVICE,
    )
    app = FastAPI()
    app.include_router(router, prefix="/scopes")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opal-server")


async def _ask_for_the_config(
    monkeypatch: pytest.MonkeyPatch, route: str, url: str, token: str
) -> httpx.Response:
    """GET ``route``'s config, its external source at ``url``, with ``token``."""
    if route == "data-config":
        async with _opal(url) as opal:
            return await _get(opal, token)
    async with _opal_scopes(monkeypatch, url) as opal:
        return await opal.get(
            "/scopes/not-stored/data", headers={"Authorization": f"Bearer {token}"}
        )


_ROUTES = pytest.mark.parametrize("route", ["data-config", "scope-not-stored"])


@pytest.mark.asyncio
@_ROUTES
async def test_by_default_a_source_that_reads_the_token_from_the_url_serves_the_client(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """The caller is redirected, and the redirect, followed as opal-client does, gets the config."""
    _fetch_setting(monkeypatch, None)
    token = _token()
    source = _TokenInQuerySource(token)
    async with _serving(source.app) as host:
        response = await _ask_for_the_config(monkeypatch, route, f"http://{host}/config", token)
        assert response.status_code == 307
        async with httpx.AsyncClient() as client:
            followed = await client.get(
                response.headers["location"], headers={"Authorization": f"Bearer {token}"}
            )
    assert followed.status_code == 200
    assert DataSourceConfig.model_validate(followed.json()) == (
        DataSourceConfig.model_validate(CONFIG)
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
@_ROUTES
async def test_with_true_a_source_that_reads_the_token_from_the_url_is_a_502(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    token = _token()
    source = _TokenInQuerySource(token)
    async with _serving(source.app) as host:
        response = await _ask_for_the_config(monkeypatch, route, f"http://{host}/config", token)
    assert response.status_code == 502
    assert "answered 401" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
async def test_with_true_the_server_fetches_the_config_with_the_token_in_a_header() -> None:
    source = _ExternalSource()
    token = _token()
    async with _serving(source.app) as host, _opal(f"http://{host}/config?tenant=a") as opal:
        response = await _get(opal, token)
    assert response.status_code == 200
    assert "location" not in response.headers
    assert DataSourceConfig.model_validate(response.json()) == (
        DataSourceConfig.model_validate(CONFIG)
    )
    [sent] = source.requests
    assert sent["authorization"] == f"Bearer {token}"
    assert "token" not in sent["query"]
    assert sent["query"] == {"tenant": "a"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
async def test_with_authentication_off_and_no_token_no_header_is_sent() -> None:
    source = _ExternalSource()
    async with (
        _serving(source.app) as host,
        _opal(f"http://{host}/config", with_keys=False) as opal,
    ):
        response = await _get(opal)
    assert response.status_code == 200
    assert source.requests == [{"authorization": None, "query": {}}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (JSONResponse({"error": "no"}, status_code=401), "answered 401"),
        (JSONResponse({"entries": "not a list"}), "not a data source config"),
        (JSONResponse("text"), "not a data source config"),
        (RedirectResponse("http://elsewhere.example/config"), "answered 307"),
    ],
    ids=["refused", "bad config", "not an object", "redirect"],
)
async def test_an_answer_the_server_cannot_use_is_a_502(answer: Response, reason: str) -> None:
    source = _ExternalSource()
    source.answer = answer
    token = _token()
    with capture_records() as logs:
        async with (
            _serving(source.app) as host,
            _opal(f"http://{host}/config?key=secret") as opal,
        ):
            response = await _get(opal, token)
    assert response.status_code == 502
    assert reason in response.json()["detail"]
    assert token not in response.text
    [line] = starting_with(logs.emitted, "Fetching the external data config")
    assert line["level"].name == "WARNING"
    assert not [record for record in logs.emitted if token in record["message"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
async def test_a_url_with_a_user_and_password_is_a_502_beside_a_token() -> None:
    """A source URL's user and password beside a token is a 502, as one header cannot carry both.

    One Authorization header cannot carry both, so the source is not asked;
    without a token (authentication off) it gets the user and password.
    """
    source = _ExternalSource()
    token = _token()
    with capture_records() as logs:
        async with _serving(source.app) as host:
            url = f"http://reader:s3cret-pw@{host}/config"
            async with _opal(url) as opal:
                refused = await _get(opal, token)
            assert source.requests == []
            async with _opal(url, with_keys=False) as opal:
                served = await _get(opal)
    assert refused.status_code == 502
    assert served.status_code == 200
    assert [sent["authorization"] for sent in source.requests] == [
        "Basic " + b64encode(b"reader:s3cret-pw").decode()
    ]
    said = [refused.text, *(record["message"] for record in logs.emitted)]
    assert not [text for text in said if "s3cret-pw" in text or token in text]


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [None, "false"], ids=["unset", "false"])
async def test_the_caller_is_redirected_with_the_token_in_the_url(
    monkeypatch: pytest.MonkeyPatch, written: str | None
) -> None:
    _fetch_setting(monkeypatch, written)
    token = _token()
    async with _opal("http://config.example.com/config") as opal:
        response = await _get(opal, token)
    assert response.status_code == 307
    assert response.headers["location"] == (f"http://config.example.com/config?token={token}")


class _Proxy:
    """An HTTP proxy that answers every request itself, with the config.

    It records the host it was asked for, the Authorization header and the
    Proxy-Authorization header.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._answer)
        self.server = TestServer(app)

    async def _answer(self, request: web.Request) -> web.Response:
        self.requests.append(
            {
                "host": request.headers.get("Host"),
                "path": request.path,
                "authorization": request.headers.get("Authorization"),
                "proxy-authorization": request.headers.get("Proxy-Authorization"),
            }
        )
        return web.json_response(CONFIG)


def _clear_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def no_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env_proxy(monkeypatch)


@pytest_asyncio.fixture
async def env_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[_Proxy]:
    """A proxy that HTTP_PROXY names, with no netrc credentials for it.

    The proxy's credentials may come from the netrc file, and the developer's ~/.netrc could
    have an entry for 127.0.0.1, or a default one.
    """
    _clear_env_proxy(monkeypatch)
    no_credentials = tmp_path / "empty-netrc"
    no_credentials.write_text("")
    no_credentials.chmod(0o600)
    monkeypatch.setenv("NETRC", str(no_credentials))
    proxy = _Proxy()
    await proxy.server.start_server()
    monkeypatch.setenv("HTTP_PROXY", str(proxy.server.make_url("")))
    try:
        yield proxy
    finally:
        await proxy.server.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
async def test_the_fetch_goes_through_the_environment_s_proxy(env_proxy: _Proxy) -> None:
    """The server's fetch goes through the proxy its environment names.

    Mutation: the session opened without the environment's proxy resolves
    the source's host itself, which does not resolve: a 502.
    """
    token = _token()
    async with _opal("http://data-config.example.invalid/config") as opal:
        response = await _get(opal, token)
    assert response.status_code == 200
    assert DataSourceConfig.model_validate(response.json()) == (
        DataSourceConfig.model_validate(CONFIG)
    )
    assert env_proxy.requests == [
        {
            "host": "data-config.example.invalid",
            "path": "/config",
            "authorization": f"Bearer {token}",
            "proxy-authorization": None,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
@pytest.mark.parametrize("proxy_credentials", ["url", "netrc"])
async def test_the_environment_s_proxy_gets_its_own_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_proxy: _Proxy, *, proxy_credentials: str
) -> None:
    """From the proxy's URL, else from the netrc file's entry for the proxy's host.

    Mutation: the proxy's credentials left out are a request without
    Proxy-Authorization.
    """
    proxy = env_proxy.server.make_url("")
    if proxy_credentials == "url":
        proxy = proxy.with_user("proxy-user").with_password("proxy-password")
    else:
        netrc = tmp_path / "netrc"
        netrc.write_text("machine 127.0.0.1 login proxy-user password proxy-password\n")
        netrc.chmod(0o600)
        monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTP_PROXY", str(proxy))
    token = _token()
    async with _opal("http://data-config.example.invalid/config") as opal:
        response = await _get(opal, token)
    assert response.status_code == 200
    [sent] = env_proxy.requests
    assert sent["authorization"] == f"Bearer {token}"
    assert sent["proxy-authorization"] == encode_basic_auth("proxy-user", "proxy-password")


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on", "no_env_proxy")
@pytest.mark.parametrize("with_keys", [True, False], ids=["token", "auth off"])
async def test_no_netrc_credentials_go_to_the_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, with_keys: bool
) -> None:
    """The server's fetch sends no ~/.netrc credentials to the source.

    Mutation: aiohttp's trust_env, which also reads ~/.netrc, refuses the
    request beside the token (a 502) and sends the netrc password without one.
    """
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc-user password netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    source = _ExternalSource()
    token = _token() if with_keys else None
    async with (
        _serving(source.app) as host,
        _opal(f"http://{host}/config", with_keys=with_keys) as opal,
    ):
        response = await _get(opal, token)
    assert response.status_code == 200
    [sent] = source.requests
    assert sent["authorization"] == (
        f"Bearer {token}" if token is not None and token != "" else None
    )


@pytest_asyncio.fixture
async def tls_source(tls_cert: TlsCert) -> AsyncIterator[TestServer]:
    async def config(_request: web.Request) -> web.Response:
        return web.json_response(CONFIG)

    app = web.Application()
    app.router.add_get("/config", config)
    server = TestServer(app)
    await server.start_server(ssl=tls_cert.context)
    try:
        yield server
    finally:
        await server.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_on")
async def test_the_fetch_trusts_the_custom_ca(
    tls_source: TestServer, tls_cert: TlsCert, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's fetch trusts the CA of OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE.

    The source's certificate is trusted only through the two settings
    (without them, data_config_external_fetch_errors_test sees it fail).

    Mutation: the request sent without the custom context is a 502.
    """
    monkeypatch.setattr(opal_common_config, "CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED", True)
    monkeypatch.setattr(
        opal_common_config, "CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE", str(tls_cert.path)
    )
    async with _opal(str(tls_source.make_url("/config"))) as opal:
        response = await _get(opal, _token())
    assert response.status_code == 200
    assert DataSourceConfig.model_validate(response.json()) == (
        DataSourceConfig.model_validate(CONFIG)
    )
