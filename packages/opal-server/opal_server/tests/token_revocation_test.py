"""``OPAL_AUTH_REVOKED_TOKEN_IDS``: tokens the server refuses everywhere.

``POST /token`` gives every token a ``jti`` of its own and reports it with
the claims in the answer's details; the token's ``sub`` is the request's ``id``. A token
whose ``jti`` or ``sub`` the setting lists is refused on every route (401)
and at the ``/ws`` handshake (403). The list is empty by default; the
server reads it when it starts.
"""

import pytest
import websockets
from fastapi.testclient import TestClient
from opal_common.config import opal_common_config
from opal_common.utils import get_authorization_header
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _serving,
)

MASTER = "master-token"


@pytest.fixture(autouse=True)
def server_keys(monkeypatch):
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", PRIVATE_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ISSUER", ISSUER)


def _server() -> OpalServer:
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token=MASTER,
    )


def _issue(server: OpalServer, **body) -> dict:
    response = TestClient(server.app).post(
        "/token",
        json={"type": "datasource", **body},
        headers={"Authorization": f"Bearer {MASTER}"},
    )
    assert response.status_code == 200
    return response.json()


def _route(server: OpalServer, token: str) -> int:
    return (
        TestClient(server.app)
        .get("/pubsub_client_info", headers=dict([get_authorization_header(token)]))
        .status_code
    )


def test_each_issued_token_has_its_own_jti_in_its_details():
    server = _server()
    first, second = _issue(server), _issue(server)
    assert first["details"]["claims"]["jti"] != second["details"]["claims"]["jti"]
    assert len(first["details"]["claims"]["jti"]) == 32


def test_a_token_revoked_by_jti_is_refused_and_others_are_not(monkeypatch):
    issued = _issue(_server())
    other = _issue(_server())
    monkeypatch.setattr(
        opal_server_config,
        "AUTH_REVOKED_TOKEN_IDS",
        [issued["details"]["claims"]["jti"]],
    )
    server = _server()
    assert _route(server, issued["token"]) == 401
    assert _route(server, other["token"]) == 200


def test_a_token_revoked_by_sub_is_refused(monkeypatch):
    issued = _issue(_server(), id="0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(
        opal_server_config,
        "AUTH_REVOKED_TOKEN_IDS",
        ["0123456789abcdef0123456789abcdef"],
    )
    assert _route(_server(), issued["token"]) == 401


@pytest.mark.asyncio
async def test_ws_refuses_a_revoked_token(monkeypatch):
    issued = _issue(_server(), type="client")
    other = _issue(_server(), type="client")
    monkeypatch.setattr(
        opal_server_config,
        "AUTH_REVOKED_TOKEN_IDS",
        [issued["details"]["claims"]["jti"]],
    )
    async with _serving(_server().app) as host:
        with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
            await websockets.connect(
                f"ws://{host}/ws",
                additional_headers=[get_authorization_header(issued["token"])],
            )
        peer = await websockets.connect(
            f"ws://{host}/ws",
            additional_headers=[get_authorization_header(other["token"])],
        )
        await peer.close()
    assert refused.value.response.status_code == 403


def test_no_token_is_revoked_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_AUTH_REVOKED_TOKEN_IDS", raising=False)
    assert OpalServerConfig(prefix="OPAL_").AUTH_REVOKED_TOKEN_IDS == []


def test_the_list_is_read_from_its_environment_variable(monkeypatch):
    monkeypatch.setenv("OPAL_AUTH_REVOKED_TOKEN_IDS", "a1, b2")
    assert OpalServerConfig(prefix="OPAL_").AUTH_REVOKED_TOKEN_IDS == ["a1", "b2"]
