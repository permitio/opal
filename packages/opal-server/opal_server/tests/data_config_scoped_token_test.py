"""GET /data/config is refused to a token with an ``allowed_scopes`` claim, and to a listener token.

GET /data/config serves the server-wide data sources config
(``OPAL_DATA_CONFIG_SOURCES``), fetcher headers included, or redirects to
its external source with the caller's token. A token with an
``allowed_scopes`` claim is held to its scopes; a scoped client (one with
``OPAL_SCOPE_ID``) gets its data config from GET /scopes/{scope_id}/data and
never calls GET /data/config. A listener token is for calling an
opal-client's own API, and ``/ws`` refuses it already. Such tokens are
refused with 403, before anything is served or redirected. Client and
datasource tokens without the claim, and every request with authentication
off, are served as before.
"""

import time
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.data import DataSourceConfig, ServerDataSourceConfig
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.data import api as data_api
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
)
from opal_server.tests.token_route_master_token_test import _signer

if TYPE_CHECKING:
    import httpx
    from opal_server.data.data_update_publisher import DataUpdatePublisher

SECRET_HEADER = "Bearer secret-of-the-global-source"
CONFIG = ServerDataSourceConfig(
    config=DataSourceConfig(
        entries=[
            {
                "url": "https://data.example.com/all",
                "topics": ["policy_data"],
                "config": {"headers": {"Authorization": SECRET_HEADER}},
            }
        ]
    )
)
EXTERNAL = ServerDataSourceConfig(external_source_url="https://config.example.com/data/config")
#: GET /data/config publishes nothing: the data router's publisher is never called.
_UNUSED_PUBLISHER = cast("DataUpdatePublisher", object())


def _token(**claims: Any) -> str:
    now = int(time.time())
    payload = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    return jwt.encode(payload, PRIVATE_KEY, algorithm="RS256")


def _client(config: ServerDataSourceConfig, *, with_keys: bool = True) -> TestClient:
    router = data_api.init_data_updates_router(
        _UNUSED_PUBLISHER, config, JWTAuthenticator(_signer(with_keys=with_keys))
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _get(client: TestClient, token: str) -> httpx.Response:
    # starlette types TestClient on httpx2, which is not installed: ty sees its answer as Unknown.
    return cast(
        "httpx.Response",
        client.get(
            opal_server_config.DATA_CONFIG_ROUTE,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        ),
    )


@pytest.mark.parametrize("config", [CONFIG, EXTERNAL], ids=["inline", "external"])
@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
        {"peer_type": "client", "allowed_scopes": []},
        {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]},
    ],
    ids=["scoped client", "no scopes", "scoped datasource"],
)
def test_a_token_with_allowed_scopes_is_refused(
    config: ServerDataSourceConfig, claims: dict[str, object]
) -> None:
    response = _get(_client(config), _token(**claims))

    assert response.status_code == 403
    assert "location" not in response.headers
    assert SECRET_HEADER not in response.text
    assert "/scopes/{scope_id}/data" in response.json()["detail"]


@pytest.mark.parametrize("config", [CONFIG, EXTERNAL], ids=["inline", "external"])
def test_a_listener_token_is_refused(config: ServerDataSourceConfig) -> None:
    with capture_logs() as logs:
        response = _get(_client(config), _token(peer_type="listener"))

    assert response.status_code == 403
    assert "location" not in response.headers
    assert SECRET_HEADER not in response.text
    assert "listener" in response.json()["detail"]
    (line,) = [line for line in logs.text if "Refused GET" in line]
    assert "WARNING" in line
    assert "listener" in line


@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "client"}, {"peer_type": "datasource"}, {}],
    ids=["client", "datasource", "no peer_type"],
)
def test_a_token_without_allowed_scopes_is_served(claims: dict[str, object]) -> None:
    response = _get(_client(CONFIG), _token(**claims))

    assert response.status_code == 200
    assert response.json()["entries"][0]["url"] == "https://data.example.com/all"


def test_with_authentication_off_every_request_is_served() -> None:
    client = _client(CONFIG, with_keys=False)

    response = client.get(opal_server_config.DATA_CONFIG_ROUTE)

    assert response.status_code == 200
    assert DataSourceConfig.model_validate(response.json()) == CONFIG.config
