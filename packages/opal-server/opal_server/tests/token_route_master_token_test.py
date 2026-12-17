"""POST /token issues tokens only to a caller holding OPAL_AUTH_MASTER_TOKEN.

When the server has no master token (unset or empty), /token refuses
every request with 503 and names the setting to configure, instead of
issuing tokens to anyone. With JWT keys set, the server logs that at
startup.

The tests run the real OpalServer app.
"""

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from opal_common.authentication.signer import JWTSigner
from opal_common.authentication.types import JWTAlgorithm
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import (
    AUDIENCE,
    ISSUER,
    PRIVATE_KEY,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from opal_common.tests.redaction_fixtures import CapturedLogs

MASTER_TOKEN = "master-token-for-the-token-route-tests"
DATASOURCE_REQUEST = {"type": "datasource"}


def _signer(with_keys: bool = True) -> JWTSigner:  # noqa: FBT001, FBT002  # callers pass it by position
    return JWTSigner(
        private_key=PRIVATE_KEY if with_keys else None,
        public_key=PRIVATE_KEY.public_key() if with_keys else None,
        algorithm=JWTAlgorithm.RS256,
        audience=AUDIENCE,
        issuer=ISSUER,
    )


def _server(master_token: str | None, *, with_keys: bool = True) -> OpalServer:
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=False,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        signer=_signer(with_keys),
        master_token=master_token,
    )


def _client(master_token: str | None, *, with_keys: bool = True) -> TestClient:
    return TestClient(_server(master_token, with_keys=with_keys).app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("master_token", [None, ""], ids=["unset", "empty"])
@pytest.mark.parametrize(
    "headers",
    [{}, _bearer("anything"), _bearer(""), {"Authorization": "Basic x"}],
    ids=["no-header", "some-bearer", "empty-bearer", "not-bearer"],
)
def test_without_a_master_token_no_token_is_issued(
    master_token: str | None, headers: dict[str, str]
) -> None:
    response = _client(master_token).post("/token", json=DATASOURCE_REQUEST, headers=headers)

    assert response.status_code == 503
    assert "token" not in response.json()
    assert "OPAL_AUTH_MASTER_TOKEN" in response.json()["detail"]["error"]


@pytest.mark.parametrize("master_token", [None, ""], ids=["unset", "empty"])
def test_without_a_master_token_or_keys_no_token_is_issued(master_token: str | None) -> None:
    response = _client(master_token, with_keys=False).post("/token", json=DATASOURCE_REQUEST)

    assert response.status_code == 503
    assert "token" not in response.json()


@pytest.mark.parametrize(
    "headers",
    [{}, _bearer("wrong-token"), _bearer(MASTER_TOKEN + "x"), _bearer("")],
    ids=["no-header", "wrong", "longer", "empty"],
)
def test_with_a_master_token_other_callers_are_refused(headers: dict[str, str]) -> None:
    response = _client(MASTER_TOKEN).post("/token", json=DATASOURCE_REQUEST, headers=headers)

    assert response.status_code == 401


def test_with_a_master_token_its_holder_gets_a_working_token() -> None:
    client = _client(MASTER_TOKEN)

    response = client.post("/token", json=DATASOURCE_REQUEST, headers=_bearer(MASTER_TOKEN))

    assert response.status_code == 200
    token = response.json()["token"]
    assert response.json()["details"]["claims"]["peer_type"] == "datasource"
    assert client.get("/pubsub_client_info", headers=_bearer(token)).status_code == (200)


@pytest.fixture
def startup_logs(monkeypatch: pytest.MonkeyPatch) -> Iterator[CapturedLogs]:
    """Keeps the server's log setup from removing the capturing sinks."""
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    with capture_logs() as logs:
        yield logs


@pytest.mark.parametrize("master_token", [None, ""], ids=["unset", "empty"])
def test_startup_with_keys_and_no_master_token_logs_how_to_fix_it(
    master_token: str | None, startup_logs: CapturedLogs
) -> None:
    _server(master_token)

    warnings = [line for line in startup_logs.text if "OPAL_AUTH_MASTER_TOKEN" in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "/token" in warnings[0]


@pytest.mark.parametrize(
    ("master_token", "with_keys"),
    [(MASTER_TOKEN, True), (None, False)],
    ids=["master-token-set", "no-keys"],
)
def test_startup_logs_nothing_about_the_master_token_otherwise(
    master_token: str | None, *, with_keys: bool, startup_logs: CapturedLogs
) -> None:
    _server(master_token, with_keys=with_keys)

    assert "OPAL_AUTH_MASTER_TOKEN" not in startup_logs.combined
