"""Who may read ``/internal/git-fetcher-cache-stats``.

With ``OPAL_DEBUG_INTERNAL_STATS`` on, the route reports the git fetcher's
caches, whose keys are the source ids of the repositories the server serves:
hashes of their URLs, so a caller could confirm a guessed URL. With
authentication on, only a ``datasource`` token without an ``allowed_scopes``
claim may read it, as only such a token may list every scope
(``GET /scopes``). With authentication off it answers any request, as
before.
"""

from typing import Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import get_authorization_header
from opal_server.config import opal_server_config
from opal_server.debug_stats import register_internal_stats_route
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _token,
)

ROUTE = "/internal/git-fetcher-cache-stats"
SOURCE_ID = "a-source-id"


@pytest.fixture(autouse=True)
def one_cached_repo(monkeypatch):
    monkeypatch.setattr(GitPolicyFetcher, "repos", {SOURCE_ID: object()})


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


def _get(headers: Dict[str, str], auth_on: bool = True) -> Response:
    app = FastAPI()
    register_internal_stats_route(
        app, enabled=True, authenticator=_authenticator(auth_on)
    )
    return TestClient(app).get(ROUTE, headers=headers)


def _assert_answers(response: Response):
    assert response.status_code == 200
    assert response.json()["repos_keys"] == [SOURCE_ID]


def _assert_refused(response: Response):
    assert response.status_code == 401
    assert SOURCE_ID not in response.text


@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "datasource"}],
)
def test_a_datasource_token_may_read_the_cache_stats(claims):
    _assert_answers(_get(_headers(_token(**claims))))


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
def test_any_other_token_may_not_read_the_cache_stats(claims):
    with capture_logs() as logs:
        response = _get(_headers(_token(**claims)))
    _assert_refused(response)
    assert [line for line in logs.text if "git fetcher cache stats" in line]


@pytest.mark.parametrize(
    "headers",
    [{}, _headers("not-a-token"), {"Authorization": "Basic dXNlcjpwYXNz"}],
    ids=["no token", "garbage", "not a bearer token"],
)
def test_a_request_without_a_valid_token_may_not_read_the_cache_stats(headers):
    _assert_refused(_get(headers))


@pytest.mark.parametrize(
    "headers",
    [{}, _headers(_token(peer_type="client")), _headers("not-a-token")],
    ids=["no token", "client", "garbage"],
)
def test_with_authentication_off_any_request_may_read_the_cache_stats(headers):
    _assert_answers(_get(headers, auth_on=False))


def test_with_the_flag_off_the_route_is_not_mounted():
    app = FastAPI()
    register_internal_stats_route(app, enabled=False, authenticator=_authenticator())
    response = TestClient(app).get(
        ROUTE, headers=_headers(_token(peer_type="datasource"))
    )
    assert response.status_code == 404


def _server_app(monkeypatch, debug_internal_stats: bool) -> FastAPI:
    monkeypatch.setattr(
        opal_server_config, "DEBUG_INTERNAL_STATS", debug_internal_stats
    )
    return OpalServer(
        init_policy_watcher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
    ).app


def test_server_wiring_mounts_endpoint_when_flag_enabled(monkeypatch):
    """The real OpalServer app mounts the route when DEBUG_INTERNAL_STATS is
    on.

    The tests above exercise register_internal_stats_route() on a bare
    FastAPI app; this one covers the wiring in server.py itself —
    without it, removing the register_internal_stats_route() call from
    _init_fast_api_app would leave every unit test green.
    """
    response = TestClient(_server_app(monkeypatch, True)).get(ROUTE)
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


def test_server_wiring_omits_endpoint_when_flag_disabled(monkeypatch):
    response = TestClient(_server_app(monkeypatch, False)).get(ROUTE)
    assert response.status_code == 404
