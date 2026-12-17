"""GET /policy is refused to a token with an ``allowed_scopes`` claim, and to a listener token.

GET /policy serves the bundle of the server's own policy repo
(``OPAL_POLICY_REPO_URL``). A token with an ``allowed_scopes`` claim is held
to its scopes; a scoped client (one with ``OPAL_SCOPE_ID``) gets its bundle
from GET /scopes/{scope_id}/policy and never calls GET /policy. A listener
token is for calling an opal-client's own API, and ``/ws`` and GET
/data/config refuse it already. Such tokens are refused with 403 before the
repo is read. Client and datasource tokens without the claim, and every
request with authentication off, are served as before.

The tests run the real OpalServer app.
"""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi.testclient import TestClient
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.data_config_scoped_token_test import _token
from opal_server.tests.policy_bundle_paths_test import _repo
from opal_server.tests.token_route_master_token_test import _signer

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

pytestmark = pytest.mark.usefixtures("keep_log_sinks")


@pytest.fixture(autouse=True)
def policy_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The server's policy repo clone, with ``root.rego`` and ``team/team.rego``."""
    clone = tmp_path / "regoclone" / "opal_repo_clone"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(clone.parent))
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", clone.name)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    _repo(clone)


def _client(*, with_keys: bool = True) -> TestClient:
    server = OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys=with_keys),
        master_token="master",
    )
    return TestClient(server.app, raise_server_exceptions=False)


def _get(token: str) -> httpx.Response:
    # starlette types TestClient on httpx2, which is not installed: ty sees its answer as Unknown.
    return cast(
        "httpx.Response",
        _client().get("/policy", headers={"Authorization": f"Bearer {token}"}),
    )


@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
        {"peer_type": "client", "allowed_scopes": []},
        {"peer_type": "datasource", "allowed_scopes": ["tenant-a"]},
    ],
    ids=["scoped client", "no scopes", "scoped datasource"],
)
def test_a_token_with_allowed_scopes_is_refused(claims: dict[str, object]) -> None:
    with capture_logs() as logs:
        response = _get(_token(**claims))

    assert response.status_code == 403
    assert "policy_modules" not in response.text
    assert "/scopes/{scope_id}/policy" in response.json()["detail"]
    (line,) = [line for line in logs.text if "Refused GET /policy" in line]
    assert "WARNING" in line
    assert "allowed_scopes" in line


def test_a_listener_token_is_refused() -> None:
    with capture_logs() as logs:
        response = _get(_token(peer_type="listener"))

    assert response.status_code == 403
    assert "policy_modules" not in response.text
    assert "listener" in response.json()["detail"]
    (line,) = [line for line in logs.text if "Refused GET /policy" in line]
    assert "WARNING" in line
    assert "listener" in line


@pytest.mark.parametrize(
    "claims",
    [{"peer_type": "client"}, {"peer_type": "datasource"}, {}],
    ids=["client", "datasource", "no peer_type"],
)
def test_a_token_without_allowed_scopes_is_served(claims: dict[str, object]) -> None:
    response = _get(_token(**claims))

    assert response.status_code == 200, response.text
    paths = sorted(m["path"] for m in response.json()["policy_modules"])
    assert paths == ["root.rego", "team/team.rego"]


def test_a_request_without_a_token_is_refused() -> None:
    assert _client().get("/policy").status_code == 401


def test_with_authentication_off_every_request_is_served() -> None:
    response = _client(with_keys=False).get("/policy")

    assert response.status_code == 200, response.text
