"""The update trigger routes when their updater is turned off.

POST /data-updater/trigger and POST /policy-updater/trigger stay mounted
whether or not their updater runs (a PDP-shaped client that embeds opal-
client replaces them by path). With OPAL_DATA_UPDATER_ENABLED or
OPAL_POLICY_UPDATER_ENABLED off, the route answers 503 and says which
updater is off.
"""

import pytest
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.config import opal_common_config


@pytest.fixture
def client_without_updaters(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_client_config, "POLICY_UPDATER_ENABLED", False)
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_ENABLED", False)
    client = OpalClient(inline_opa_enabled=False)
    assert client.policy_updater is None
    assert client.data_updater is None
    return TestClient(client.app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("route", "updater"),
    [
        ("/policy-updater/trigger", "Policy Updater"),
        ("/data-updater/trigger", "Data Updater"),
    ],
)
def test_a_trigger_answers_503_when_its_updater_is_off(
    client_without_updaters: TestClient, route: str, updater: str
) -> None:
    response = client_without_updaters.post(route)

    assert response.status_code == 503
    assert response.json()["detail"].startswith(f"{updater} is currently disabled")
