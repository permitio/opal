"""``OPAL_AUTH_REQUIRE_EXP`` makes opal-server refuse tokens without ``exp``.

A token without ``exp`` never expires. Tokens from ``POST /token`` always
carry one, but a token signed elsewhere with the server's private key may
not. By default the server refuses such a token on every route (401) and on
``/ws`` (403 at the handshake). ``OPAL_AUTH_REQUIRE_EXP=false`` accepts it,
and the server logs a WARNING at startup saying so.
"""

import time
from typing import Optional
from uuid import uuid4

import jwt
import pytest
import websockets
from fastapi.testclient import TestClient
from opal_common.config import opal_common_config
from opal_common.tests.redaction_fixtures import capture_logs
from opal_common.utils import get_authorization_header
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _serving,
)
from opal_server.tests.token_route_master_token_test import _signer

_WARNING = "Tokens without an exp claim are accepted"


def _token(with_exp: bool) -> str:
    now = int(time.time())
    claims = {
        "sub": uuid4().hex,
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "peer_type": "datasource",
    }
    if with_exp:
        claims["exp"] = now + 300
    return jwt.encode(claims, PRIVATE_KEY, algorithm="RS256")


def _require_exp(monkeypatch, written: Optional[str]) -> None:
    """Sets ``OPAL_AUTH_REQUIRE_EXP`` as the environment gives it, ``None``
    for unset, and has the server read it."""
    if written is None:
        monkeypatch.delenv("OPAL_AUTH_REQUIRE_EXP", raising=False)
    else:
        monkeypatch.setenv("OPAL_AUTH_REQUIRE_EXP", written)
    monkeypatch.setattr(
        opal_server_config,
        "AUTH_REQUIRE_EXP",
        OpalServerConfig(prefix="OPAL_").AUTH_REQUIRE_EXP,
    )


def _server(signer=None) -> OpalServer:
    """The real server app; with no ``signer``, the server builds its own from
    the configured keys."""
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=signer,
        master_token="master",
    )


@pytest.fixture(autouse=True)
def keep_log_sinks(monkeypatch):
    """Keeps the server's log setup from removing the capturing sinks."""
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


@pytest.fixture
def server_keys(monkeypatch):
    """The server builds its own signer from the configured keys."""
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", PRIVATE_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", False)
    # With authentication on, a git policy source starts only with a strong webhook secret.
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_WEBHOOK_SECRET", "w" * 16)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(opal_common_config, "AUTH_JWT_ISSUER", ISSUER)


def _get_pubsub_info(server: OpalServer, token: str) -> int:
    client = TestClient(server.app)
    return client.get(
        "/pubsub_client_info", headers=dict([get_authorization_header(token)])
    ).status_code


@pytest.mark.parametrize("written", [None, "true"], ids=["unset", "true"])
@pytest.mark.usefixtures("server_keys")
def test_a_token_without_exp_is_refused_by_default_and_with_true(monkeypatch, written):
    _require_exp(monkeypatch, written)
    with capture_logs() as logs:
        server = _server()
    assert _get_pubsub_info(server, _token(with_exp=False)) == 401
    assert _get_pubsub_info(server, _token(with_exp=True)) == 200
    assert not [line for line in logs.text if _WARNING in line]


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [None, "true"], ids=["unset", "true"])
@pytest.mark.usefixtures("server_keys")
async def test_ws_refuses_a_token_without_exp_by_default_and_with_true(
    monkeypatch, written
):
    _require_exp(monkeypatch, written)
    server = _server()
    async with _serving(server.app) as host:
        with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
            await websockets.connect(
                f"ws://{host}/ws",
                additional_headers=[get_authorization_header(_token(with_exp=False))],
            )
        peer = await websockets.connect(
            f"ws://{host}/ws",
            additional_headers=[get_authorization_header(_token(with_exp=True))],
        )
        await peer.close()
    assert refused.value.response.status_code == 403


@pytest.mark.usefixtures("server_keys")
def test_with_false_a_token_without_exp_is_accepted_with_a_startup_warning(
    monkeypatch,
):
    _require_exp(monkeypatch, "false")
    with capture_logs() as logs:
        server = _server()
    assert _get_pubsub_info(server, _token(with_exp=False)) == 200
    assert _get_pubsub_info(server, _token(with_exp=True)) == 200
    warnings = [line for line in logs.text if _WARNING in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "OPAL_AUTH_REQUIRE_EXP" in warnings[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("server_keys")
async def test_with_false_ws_accepts_a_token_without_exp(monkeypatch):
    _require_exp(monkeypatch, "false")
    server = _server()
    async with _serving(server.app) as host:
        peer = await websockets.connect(
            f"ws://{host}/ws",
            additional_headers=[get_authorization_header(_token(with_exp=False))],
        )
        await peer.close()


def test_without_keys_there_is_no_warning():
    with capture_logs() as logs:
        _server(signer=_signer(with_keys=False))
    assert not [line for line in logs.text if _WARNING in line]


def test_require_exp_is_on_by_default(monkeypatch):
    monkeypatch.delenv("OPAL_AUTH_REQUIRE_EXP", raising=False)
    assert OpalServerConfig(prefix="OPAL_").AUTH_REQUIRE_EXP is True
