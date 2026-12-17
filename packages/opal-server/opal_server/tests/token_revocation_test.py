"""``OPAL_AUTH_REVOKED_TOKEN_IDS``: tokens the server refuses everywhere.

``POST /token`` gives every token a ``jti`` of its own and reports it with
the claims in the answer's details; the token's ``sub`` is the request's ``id``. A token
whose ``jti`` or ``sub`` the setting lists is refused on every route (401)
and at the ``/ws`` handshake (403). The list is empty by default; the
server reads it when it starts.
"""

from typing import TYPE_CHECKING, Any

import pytest
import websockets
from fastapi.testclient import TestClient
from opal_common.authentication.revoked_token_ids import parse_revoked_token_ids
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records
from opal_common.utils import get_authorization_header
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
    _serving,
)

if TYPE_CHECKING:
    from collections.abc import Callable

MASTER = "master-token"


@pytest.fixture(autouse=True)
def server_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    monkeypatch.setattr(opal_server_config, "AUTH_PRIVATE_KEY", PRIVATE_KEY)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", PRIVATE_KEY.public_key())
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", False)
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


def _issue(server: OpalServer, **body: Any) -> dict[str, Any]:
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


def _revoke(monkeypatch: pytest.MonkeyPatch, written: str) -> None:
    """Set OPAL_AUTH_REVOKED_TOKEN_IDS as the environment variable reads ``written``.

    The setting holds for the servers the test builds next.
    """
    monkeypatch.setenv("OPAL_AUTH_REVOKED_TOKEN_IDS", written)
    monkeypatch.setattr(
        opal_server_config,
        "AUTH_REVOKED_TOKEN_IDS",
        OpalServerConfig(prefix="OPAL_").AUTH_REVOKED_TOKEN_IDS,
    )


def test_each_issued_token_has_its_own_jti_in_its_details() -> None:
    server = _server()
    first, second = _issue(server), _issue(server)
    assert first["details"]["claims"]["jti"] != second["details"]["claims"]["jti"]
    assert len(first["details"]["claims"]["jti"]) == 32


def test_a_token_revoked_by_jti_is_refused_and_others_are_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issued = _issue(_server())
    other = _issue(_server())
    _revoke(monkeypatch, issued["details"]["claims"]["jti"])
    server = _server()
    assert _route(server, issued["token"]) == 401
    assert _route(server, other["token"]) == 200


def test_a_token_revoked_by_sub_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    issued = _issue(_server(), id="0123456789abcdef0123456789abcdef")
    _revoke(monkeypatch, "0123456789abcdef0123456789abcdef")
    assert _route(_server(), issued["token"]) == 401


@pytest.mark.parametrize(
    "form", [str, lambda reported: str(reported).upper()], ids=["as reported", "upper case"]
)
def test_a_token_revoked_by_the_id_post_token_reports_is_refused(
    monkeypatch: pytest.MonkeyPatch, form: Callable[[str], str]
) -> None:
    issued = _issue(_server(), id="3fa85f64-5717-4562-b3fc-2c963f66afa6")
    reported = issued["details"]["id"]
    assert reported == "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    _revoke(monkeypatch, form(reported))
    assert _route(_server(), issued["token"]) == 401


@pytest.mark.asyncio
async def test_ws_refuses_a_revoked_token(monkeypatch: pytest.MonkeyPatch) -> None:
    issued = _issue(_server(), type="client")
    other = _issue(_server(), type="client")
    _revoke(monkeypatch, issued["details"]["claims"]["jti"])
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


def test_no_token_is_revoked_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_AUTH_REVOKED_TOKEN_IDS", raising=False)
    assert parse_revoked_token_ids(OpalServerConfig(prefix="OPAL_").AUTH_REVOKED_TOKEN_IDS) == []


# --- how the setting is written (see opal_common's revoked_token_ids_setting_test)


@pytest.mark.parametrize("written", ['["abc123"]', "x9, abc123"])
def test_a_token_listed_in_either_form_is_refused(
    monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    issued = _issue(_server())
    _revoke(monkeypatch, written.replace("abc123", issued["details"]["claims"]["jti"]))
    assert _route(_server(), issued["token"]) == 401


@pytest.mark.parametrize("written", ["abc123;def456", "abc123 def456", '["abc123"'])
def test_the_server_does_not_start_with_a_value_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    _revoke(monkeypatch, written)
    with (
        capture_records() as logs,
        pytest.raises(ValueError, match="OPAL_AUTH_REVOKED_TOKEN_IDS"),
    ):
        _server()
    [line] = [r for r in logs.emitted if r["level"].name == "ERROR"]
    assert "OPAL_AUTH_REVOKED_TOKEN_IDS" in line["message"]
    assert "abc123" not in line["message"]


def test_the_server_says_how_many_tokens_are_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    _revoke(monkeypatch, '["a1", "b2"]')
    with capture_records() as logs:
        _server()
    [line] = [r for r in logs.emitted if "revoked" in r["message"]]
    assert line["level"].name == "INFO"
    assert "2 token ids" in line["message"]
    assert "a1" not in line["message"]
