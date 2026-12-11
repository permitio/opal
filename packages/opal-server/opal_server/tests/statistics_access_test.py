"""Who may read ``/statistics`` and ``/stats``.

``/statistics`` lists every connected client's id and topics, and ``/stats``
counts the clients and servers. With authentication on, only a ``datasource``
token without an ``allowed_scopes`` claim may read them, as only such a token
may list every scope (``GET /scopes``). With authentication off they answer
any request, as before.
"""

from typing import Dict, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import get_authorization_header
from opal_server.statistics import ChannelStats, OpalStatistics, init_statistics_router
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _token,
)

CLIENT_ID = "client-1"
RPC_ID = "rpc-1"
ROUTES = ["/statistics", "/stats"]


def _headers(token: str) -> Dict[str, str]:
    return dict([get_authorization_header(token)])


def _authenticator(auth_on: bool = True) -> JWTAuthenticator:
    signer = JWTSigner(
        private_key=PRIVATE_KEY if auth_on else None,
        public_key=PRIVATE_KEY.public_key() if auth_on else None,
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )
    assert signer.enabled == auth_on
    return JWTAuthenticator(signer)


def _stats_with_one_client() -> OpalStatistics:
    stats = OpalStatistics(endpoint=None)
    stats.state.clients[CLIENT_ID] = [
        ChannelStats(rpc_id=RPC_ID, client_id=CLIENT_ID, topics=[A_DATA])
    ]
    return stats


def _get(
    route: str,
    headers: Dict[str, str],
    auth_on: bool = True,
    stats: Optional[OpalStatistics] = None,
) -> Response:
    app = FastAPI()
    app.include_router(
        init_statistics_router(
            stats or _stats_with_one_client(), _authenticator(auth_on)
        )
    )
    return TestClient(app).get(route, headers=headers)


def _assert_answers(route: str, response: Response):
    assert response.status_code == 200
    if route == "/statistics":
        assert response.json()["clients"][CLIENT_ID][0]["topics"] == [A_DATA]
    else:
        assert response.json()["client_count"] == 1


def _assert_refused(response: Response):
    assert response.status_code == 401
    for listed in (CLIENT_ID, RPC_ID, A_DATA, "client_count"):
        assert listed not in response.text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "datasource"}],
)
def test_a_datasource_token_may_read_the_statistics(route, claims):
    _assert_answers(route, _get(route, _headers(_token(**claims))))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client"},
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
        {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]},
        {"peer_type": "datasource", "allowed_scopes": []},
        {"peer_type": "listener"},
        {},
        {"peer_type": "Datasource"},
        {"peer_type": None},
    ],
    ids=[
        "client",
        "scoped client",
        "scoped datasource",
        "datasource with no scopes",
        "listener",
        "no peer_type",
        "Datasource",
        "None",
    ],
)
def test_any_other_token_may_not_read_the_statistics(route, claims):
    with capture_logs() as logs:
        response = _get(route, _headers(_token(**claims)))
    _assert_refused(response)
    assert [line for line in logs.text if "server statistics" in line]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "headers",
    [{}, _headers("not-a-token"), {"Authorization": "Basic dXNlcjpwYXNz"}],
    ids=["no token", "garbage", "not a bearer token"],
)
def test_a_request_without_a_valid_token_may_not_read_the_statistics(route, headers):
    _assert_refused(_get(route, headers))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "headers",
    [{}, _headers(_token(peer_type="client")), _headers("not-a-token")],
    ids=["no token", "client", "garbage"],
)
def test_with_authentication_off_any_request_may_read_the_statistics(route, headers):
    _assert_answers(route, _get(route, headers, auth_on=False))


@pytest.mark.parametrize("route", ROUTES)
def test_with_statistics_off_a_client_token_is_refused_before_the_501(route):
    app = FastAPI()
    app.include_router(init_statistics_router(None, _authenticator()))
    client = TestClient(app)

    refused = client.get(route, headers=_headers(_token(peer_type="client")))
    off = client.get(route, headers=_headers(_token(peer_type="datasource")))

    assert refused.status_code == 401
    assert off.status_code == 501
