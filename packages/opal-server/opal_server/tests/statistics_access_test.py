"""Who may read the routes that show every scope's clients or the server's state.

``/statistics`` lists every connected client's id and topics, ``/stats``
counts the clients and servers, and ``/pubsub_client_info`` lists every
connected client's topics and the query params of its connection. With
``OPAL_DEBUG_INTERNAL_STATS`` on, ``/internal/git-fetcher-cache-stats``
reports the git fetcher's caches, whose keys are the source ids of the
repositories the server serves: hashes of their URLs, so a caller could
confirm a guessed URL. With authentication on, only a ``datasource`` token
without an ``allowed_scopes`` claim may read them, as only such a token may
list every scope (``GET /scopes``). With authentication off they answer any
request, as before.
"""

from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm, JWTClaims
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.debug_stats import register_internal_stats_route
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.pubsub import OPAL_CLIENT_INFO_CLIENT_ID
from opal_server.server import OpalServer
from opal_server.statistics import ChannelStats, OpalStatistics, init_statistics_router
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _pubsub,
    _pubsub_without_auth,
    _token,
)
from starlette.datastructures import QueryParams

if TYPE_CHECKING:
    from httpx2 import Response

CLIENT_ID = "client-1"
RPC_ID = "rpc-1"
ORG_ID = "org-1"
QUERY = f"{OPAL_CLIENT_INFO_CLIENT_ID}={CLIENT_ID}&org_id={ORG_ID}"
SOURCE_ID = "a-source-id"
CLIENT_INFO = "/pubsub_client_info"
CACHE_STATS = "/internal/git-fetcher-cache-stats"
STATISTICS_ROUTES = ["/statistics", "/stats"]
ROUTES = [*STATISTICS_ROUTES, CLIENT_INFO, CACHE_STATS]
# What each route's refusal logs it was asked for.
REFUSED_LOG = {
    "/statistics": "server statistics",
    "/stats": "brief server statistics",
    CLIENT_INFO: "pub/sub client info",
    CACHE_STATS: "git fetcher cache stats",
}


@pytest.fixture(autouse=True)
def one_cached_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(GitPolicyFetcher, "repos", {SOURCE_ID: object()})


def _headers(token: str) -> dict[str, str]:
    return dict([get_authorization_header(token)])


def _authenticator(*, auth_on: bool = True) -> JWTAuthenticator:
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
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    stats.state.clients[CLIENT_ID] = [
        ChannelStats(rpc_id=RPC_ID, client_id=CLIENT_ID, topics=[A_DATA])
    ]
    return stats


def _get(route: str, headers: dict[str, str], *, auth_on: bool = True) -> Response:
    """GET ``route`` while one client is connected and one repository is cached.

    The client is connected with ``QUERY`` and subscribed to ``A_DATA``, and
    the git fetcher caches one repository.
    """
    app = FastAPI()
    if route == CLIENT_INFO:
        pubsub = _pubsub() if auth_on else _pubsub_without_auth()
        app.include_router(pubsub.api_router)
        with pubsub.client_tracker.new_client("10.0.0.1", 4242, QueryParams(QUERY)) as client_info:
            client_info.subscribed_topics.add(A_DATA)
            return TestClient(app).get(route, headers=headers)
    if route == CACHE_STATS:
        register_internal_stats_route(
            app, enabled=True, authenticator=_authenticator(auth_on=auth_on)
        )
    else:
        app.include_router(
            init_statistics_router(_stats_with_one_client(), _authenticator(auth_on=auth_on))
        )
    return TestClient(app).get(route, headers=headers)


def _assert_answers(route: str, response: Response) -> None:
    assert response.status_code == 200
    body = response.json()
    if route == "/statistics":
        assert body["clients"][CLIENT_ID][0]["topics"] == [A_DATA]
    elif route == "/stats":
        assert body["client_count"] == 1
    elif route == CLIENT_INFO:
        assert body[CLIENT_ID]["query_params"]["org_id"] == ORG_ID
        assert body[CLIENT_ID]["subscribed_topics"] == [A_DATA]
    else:
        assert body["repos_keys"] == [SOURCE_ID]


def _assert_refused(response: Response) -> None:
    assert response.status_code == 401
    for listed in (CLIENT_ID, RPC_ID, ORG_ID, A_DATA, "client_count", SOURCE_ID):
        assert listed not in response.text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "datasource"}],
)
def test_a_datasource_token_may_read_the_statistics(route: str, claims: JWTClaims) -> None:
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
def test_any_other_token_may_not_read_the_statistics(route: str, claims: JWTClaims) -> None:
    with capture_logs() as logs:
        response = _get(route, _headers(_token(**claims)))
    _assert_refused(response)
    assert [line for line in logs.text if REFUSED_LOG[route] in line]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "headers",
    [{}, _headers("not-a-token"), {"Authorization": "Basic dXNlcjpwYXNz"}],
    ids=["no token", "garbage", "not a bearer token"],
)
def test_a_request_without_a_valid_token_may_not_read_the_statistics(
    route: str, headers: dict[str, str]
) -> None:
    _assert_refused(_get(route, headers))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "headers",
    [{}, _headers(_token(peer_type="client")), _headers("not-a-token")],
    ids=["no token", "client", "garbage"],
)
def test_with_authentication_off_any_request_may_read_the_statistics(
    route: str, headers: dict[str, str]
) -> None:
    _assert_answers(route, _get(route, headers, auth_on=False))


@pytest.mark.parametrize("route", STATISTICS_ROUTES)
def test_with_statistics_off_a_client_token_is_refused_before_the_501(route: str) -> None:
    app = FastAPI()
    app.include_router(init_statistics_router(None, _authenticator()))
    client = TestClient(app)

    refused = client.get(route, headers=_headers(_token(peer_type="client")))
    off = client.get(route, headers=_headers(_token(peer_type="datasource")))

    assert refused.status_code == 401
    assert off.status_code == 501


def test_with_the_flag_off_the_cache_stats_route_is_not_mounted() -> None:
    app = FastAPI()
    register_internal_stats_route(app, enabled=False, authenticator=_authenticator())
    response = TestClient(app).get(CACHE_STATS, headers=_headers(_token(peer_type="datasource")))
    assert response.status_code == 404


def _server_app(monkeypatch: pytest.MonkeyPatch, *, debug_internal_stats: bool) -> FastAPI:
    monkeypatch.setattr(opal_server_config, "DEBUG_INTERNAL_STATS", debug_internal_stats)
    return OpalServer(
        init_policy_watcher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
    ).app


def test_server_wiring_mounts_endpoint_when_flag_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real OpalServer app mounts the route when DEBUG_INTERNAL_STATS is on.

    The tests above exercise register_internal_stats_route() on a bare
    FastAPI app; this one covers the wiring in server.py itself —
    without it, removing the register_internal_stats_route() call from
    _init_fast_api_app would leave every unit test green.
    """
    response = TestClient(_server_app(monkeypatch, debug_internal_stats=True)).get(CACHE_STATS)
    assert response.status_code == 200
    assert set(response.json()) == {
        "pid",
        "repo_locks",
        "repos",
        "repos_last_fetched",
        "rss_kb",
        "repo_locks_keys",
        "repos_keys",
        "repos_last_fetched_keys",
        "pending_branches_keys",
        "branch_attempts_keys",
    }


def test_server_wiring_omits_endpoint_when_flag_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    response = TestClient(_server_app(monkeypatch, debug_internal_stats=False)).get(CACHE_STATS)
    assert response.status_code == 404
