"""``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH``: the server fetches an external
data config itself, the caller's token in a header, instead of redirecting the
caller with the token in the URL.

By default (and with the setting true) GET /data/config makes the server
send GET ``external_source_url`` with the caller's token as
``Authorization: Bearer <token>`` (none with authentication off and no
token), follow no redirect, and serve the data config the external source
answers. An answer it cannot use is a 502, with a WARNING that names the
source's URL with credentials masked. With the setting false the caller is
redirected (307) to ``external_source_url`` with its token in the ``token``
query parameter, where proxies and access logs on the way record it.
"""

import time
from typing import Any, Dict, List, Optional
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.data import DataSourceConfig, ServerDataSourceConfig
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.data import api as data_api
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _serving,
)
from opal_server.tests.token_route_master_token_test import _signer

CONFIG = {
    "entries": [{"url": "https://data.example.com/tenant-a", "topics": ["policy_data"]}]
}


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
        self.requests: List[Dict[str, Any]] = []
        self.answer: Any = JSONResponse(CONFIG)
        self.app = FastAPI()

        @self.app.get("/config")
        async def config(request: Request):
            self.requests.append(
                {
                    "authorization": request.headers.get("authorization"),
                    "query": dict(request.query_params),
                }
            )
            return self.answer


def _opal(url: str, with_keys: bool = True) -> httpx.AsyncClient:
    router = data_api.init_data_updates_router(
        None,
        ServerDataSourceConfig(external_source_url=url),
        JWTAuthenticator(_signer(with_keys)),
    )
    app = FastAPI()
    app.include_router(router)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://opal-server"
    )


def _fetch_setting(monkeypatch, written: Optional[str]) -> None:
    """Sets ``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`` as the environment
    gives it, ``None`` for unset, and has the server read it."""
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
def fetch_default(monkeypatch):
    """The server reads the setting with nothing set."""
    _fetch_setting(monkeypatch, None)


async def _get(opal: httpx.AsyncClient, token=None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return await opal.get(opal_server_config.DATA_CONFIG_ROUTE, headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [None, "true"], ids=["unset", "true"])
async def test_the_server_fetches_with_the_token_in_a_header_and_serves_the_config(
    monkeypatch, written
):
    _fetch_setting(monkeypatch, written)
    source = _ExternalSource()
    token = _token()
    async with _serving(source.app) as host:
        async with _opal(f"http://{host}/config?tenant=a") as opal:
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
@pytest.mark.usefixtures("fetch_default")
async def test_with_authentication_off_and_no_token_no_header_is_sent():
    source = _ExternalSource()
    async with _serving(source.app) as host:
        async with _opal(f"http://{host}/config", with_keys=False) as opal:
            response = await _get(opal)
    assert response.status_code == 200
    assert source.requests == [{"authorization": None, "query": {}}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_default")
@pytest.mark.parametrize(
    "answer,reason",
    [
        (JSONResponse({"error": "no"}, status_code=401), "answered 401"),
        (JSONResponse({"entries": "not a list"}), "not a data source config"),
        (JSONResponse("text"), "not a data source config"),
        (RedirectResponse("http://elsewhere.example/config"), "answered 307"),
    ],
    ids=["refused", "bad config", "not an object", "redirect"],
)
async def test_an_answer_the_server_cannot_use_is_a_502(answer, reason):
    source = _ExternalSource()
    source.answer = answer
    token = _token()
    with capture_records() as logs:
        async with _serving(source.app) as host:
            async with _opal(f"http://{host}/config?key=secret") as opal:
                response = await _get(opal, token)
    assert response.status_code == 502
    assert reason in response.json()["detail"]
    assert token not in response.text
    [line] = starting_with(logs.emitted, "Fetching the external data config")
    assert line["level"].name == "WARNING"
    assert not [record for record in logs.emitted if token in record["message"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_default")
async def test_a_failure_logs_the_source_url_with_credentials_masked():
    with capture_records() as logs:
        async with _opal("http://user:pass@127.0.0.1:9/config") as opal:
            response = await _get(opal, _token())
    assert response.status_code == 502
    [line] = starting_with(logs.emitted, "Fetching the external data config")
    assert "pass" not in line["message"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetch_default")
async def test_an_unreachable_source_is_a_502():
    async with _opal("http://127.0.0.1:9/config") as opal:
        response = await _get(opal, _token())
    assert response.status_code == 502


@pytest.mark.asyncio
async def test_with_false_the_caller_is_redirected_with_the_token_in_the_url(
    monkeypatch,
):
    _fetch_setting(monkeypatch, "false")
    token = _token()
    async with _opal("http://config.example.com/config") as opal:
        response = await _get(opal, token)
    assert response.status_code == 307
    assert response.headers["location"] == (
        f"http://config.example.com/config?token={token}"
    )


@pytest.mark.asyncio
async def test_with_false_and_no_token_the_redirect_adds_none(monkeypatch):
    _fetch_setting(monkeypatch, "false")
    async with _opal("http://config.example.com/config", with_keys=False) as opal:
        response = await _get(opal)
    assert response.status_code == 307
    assert response.headers["location"] == "http://config.example.com/config"


def test_the_fetch_is_on_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH", raising=False)
    assert OpalServerConfig(prefix="OPAL_").DATA_CONFIG_EXTERNAL_SOURCE_FETCH is True
