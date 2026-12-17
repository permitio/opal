"""A client without OPAL_AUTH_PUBLIC_KEY: its API takes no token.

Such a client starts only with OPAL_AUTH_DISABLED=true, and logs at startup,
as a WARNING, that its API takes no token. POST /callbacks then refuses
(403) to register a callback without a config of its own when that callback
would get headers of DEFAULT_UPDATE_CALLBACK_CONFIG other than Content-Type
(typically its credentials), since anyone who reaches the port could point
those headers at any URL; OPAL_CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY=true
allows it. A callback with its own config, a default config with no such
header, or a client that verifies tokens registers as before.
"""

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from opal_client import client as client_module
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.tests.client_api_auth_test import RSA_KEY, _token, _use_key
from opal_common.authentication.types import JWTAlgorithm
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes

DEFAULT_AUTH = "Bearer default-callback-token-for-tests"


@pytest.fixture(autouse=True)
def default_callback_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "configure_logs", lambda: None)
    monkeypatch.setattr(
        opal_client_config,
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig(
            method="post",
            headers={"Content-Type": "application/json", "Authorization": DEFAULT_AUTH},
        ),
    )


def _client(
    monkeypatch: pytest.MonkeyPatch, public_key: PublicKeyTypes | None = None
) -> OpalClient:
    """A client with ``public_key``.

    Without one, with OPAL_AUTH_DISABLED, which a client without a key needs to start.
    """
    _use_key(monkeypatch, public_key, JWTAlgorithm.RS256)
    return OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False)  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it


def _registered_urls(client: OpalClient) -> list[str]:
    return [entry.url for entry in client._callbacks_register.all()]


def test_no_warning_with_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_logs() as logs:
        _client(monkeypatch, RSA_KEY.public_key())

    assert not [line for line in logs.text if "authentication is off" in line]


def test_without_a_key_a_callback_cannot_take_the_default_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    api = TestClient(client.app)

    response = api.post("/callbacks", json={"url": "https://elsewhere.example/x"})

    assert response.status_code == 403
    assert "OPAL_CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY" in response.text
    assert DEFAULT_AUTH not in response.text
    assert "https://elsewhere.example/x" not in _registered_urls(client)


def test_without_a_key_a_callback_with_its_own_config_registers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    api = TestClient(client.app)

    response = api.post(
        "/callbacks",
        json={"url": "https://elsewhere.example/x", "config": {"method": "post"}},
    )

    assert response.status_code == 200
    assert "https://elsewhere.example/x" in _registered_urls(client)


def test_the_operator_can_allow_the_default_headers_without_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_client_config, "CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY", True)
    client = _client(monkeypatch)

    response = TestClient(client.app).post(
        "/callbacks", json={"url": "https://elsewhere.example/x"}
    )

    assert response.status_code == 200
    assert DEFAULT_AUTH not in response.text


def test_a_default_config_without_credential_headers_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        opal_client_config,
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig(headers={"Content-Type": "application/json"}),
    )
    client = _client(monkeypatch)

    response = TestClient(client.app).post(
        "/callbacks", json={"url": "https://elsewhere.example/x"}
    )

    assert response.status_code == 200


def test_with_a_key_a_listener_registers_with_the_default_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, RSA_KEY.public_key())

    response = TestClient(client.app).post(
        "/callbacks",
        json={"url": "https://elsewhere.example/x"},
        headers={"Authorization": f"Bearer {_token('listener')}"},
    )

    assert response.status_code == 200
    stored = [
        entry
        for entry in client._callbacks_register.all()
        if entry.url == "https://elsewhere.example/x"
    ]
    config = stored[0].config
    assert config is not None
    assert config.headers is not None
    assert config.headers["Authorization"] == DEFAULT_AUTH


def test_the_setting_is_off_by_default() -> None:
    assert opal_client_config.CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY is False
