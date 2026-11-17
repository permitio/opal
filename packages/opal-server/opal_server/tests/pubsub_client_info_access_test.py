"""Who may read ``/pubsub_client_info``.

The route lists every connected client's topics and the query params of its
connection. With authentication on, only a ``datasource`` token without an
``allowed_scopes`` claim may read it, as only such a token may list every
scope (``GET /scopes``). With authentication off it answers any request, as
before.
"""

from typing import Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import get_authorization_header
from opal_server.pubsub import OPAL_CLIENT_INFO_CLIENT_ID, PubSub
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    _pubsub,
    _pubsub_without_auth,
    _token,
)
from starlette.datastructures import QueryParams

CLIENT_ID = "client-1"
ORG_ID = "org-1"
QUERY = f"{OPAL_CLIENT_INFO_CLIENT_ID}={CLIENT_ID}&permit_org_id={ORG_ID}"


def _headers(token: str) -> Dict[str, str]:
    return dict([get_authorization_header(token)])


def _client_info(pubsub: PubSub, headers: Dict[str, str]) -> Response:
    """GET ``/pubsub_client_info`` while one client is connected with ``QUERY``
    and subscribed to ``A_DATA``."""
    app = FastAPI()
    app.include_router(pubsub.api_router)
    with pubsub.client_tracker.new_client(
        "10.0.0.1", 4242, QueryParams(QUERY)
    ) as client_info:
        client_info.subscribed_topics.add(A_DATA)
        return TestClient(app).get("/pubsub_client_info", headers=headers)


def _assert_lists_the_client(response: Response):
    assert response.status_code == 200
    info = response.json()[CLIENT_ID]
    assert info["query_params"]["permit_org_id"] == ORG_ID
    assert info["subscribed_topics"] == [A_DATA]


def _assert_refused(response: Response):
    assert response.status_code == 401
    for listed in (CLIENT_ID, ORG_ID, A_DATA):
        assert listed not in response.text


@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "datasource"}],
)
def test_a_datasource_token_may_read_the_client_info(claims):
    response = _client_info(_pubsub(), _headers(_token(**claims)))
    _assert_lists_the_client(response)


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
def test_any_other_token_may_not_read_the_client_info(claims):
    with capture_logs() as logs:
        response = _client_info(_pubsub(), _headers(_token(**claims)))
    _assert_refused(response)
    assert [line for line in logs.text if "pub/sub client info" in line]


@pytest.mark.parametrize(
    "headers",
    [{}, _headers("not-a-token"), {"Authorization": "Basic dXNlcjpwYXNz"}],
    ids=["no token", "garbage", "not a bearer token"],
)
def test_a_request_without_a_valid_token_may_not_read_the_client_info(headers):
    _assert_refused(_client_info(_pubsub(), headers))


@pytest.mark.parametrize(
    "headers",
    [{}, _headers(_token(peer_type="client")), _headers("not-a-token")],
    ids=["no token", "client", "garbage"],
)
def test_with_authentication_off_any_request_may_read_the_client_info(headers):
    _assert_lists_the_client(_client_info(_pubsub_without_auth(), headers))
