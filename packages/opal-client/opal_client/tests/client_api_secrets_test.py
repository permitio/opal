"""The client API leaves secrets out of its responses by default.

GET /policy-store/config omits the policy store token and OAuth client
secret while OPAL_EXCLUDE_POLICY_STORE_SECRETS is on (the default), and
the /callbacks routes return each callback's header values masked (names
kept). The callbacks themselves still send their real headers. Off, the
responses carry the values, as before.
"""

import pytest
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig

STORE_TOKEN = "store-token-for-tests"
OAUTH_SECRET = "oauth-secret-for-tests"
CALLBACK_AUTH = "Bearer callback-token-for-tests"
DEFAULT_CALLBACK_AUTH = "Bearer default-callback-token-for-tests"


@pytest.fixture
def api_and_client(monkeypatch):
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TOKEN", STORE_TOKEN)
    monkeypatch.setattr(
        opal_client_config, "POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET", OAUTH_SECRET
    )
    monkeypatch.setattr(
        opal_client_config,
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
        HttpFetcherConfig(
            method="post",
            headers={
                "Content-Type": "application/json",
                "Authorization": DEFAULT_CALLBACK_AUTH,
            },
        ),
    )
    # no key here: let a URL-only callback take the default config's headers
    monkeypatch.setattr(
        opal_client_config, "CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY", True
    )
    client = OpalClient(
        inline_opa_enabled=False, data_updater=False, policy_updater=False
    )
    return TestClient(client.app), client


def _exclude(monkeypatch, value: bool):
    monkeypatch.setattr(opal_client_config, "EXCLUDE_POLICY_STORE_SECRETS", value)


def _register_callbacks(api: TestClient):
    with_headers = api.post(
        "/callbacks",
        json={
            "url": "https://callbacks.example/with-headers",
            "config": {"method": "post", "headers": {"Authorization": CALLBACK_AUTH}},
        },
    )
    url_only = api.post("/callbacks", json={"url": "https://callbacks.example/plain"})
    return with_headers, url_only


def test_secrets_are_excluded_by_default():
    assert opal_client_config.EXCLUDE_POLICY_STORE_SECRETS is True


def test_policy_store_config_omits_the_secrets(api_and_client, monkeypatch):
    _exclude(monkeypatch, True)
    api, _ = api_and_client

    details = api.get("/policy-store/config").json()

    assert "token" not in details
    assert "oauth_client_secret" not in details
    assert STORE_TOKEN not in str(details) and OAUTH_SECRET not in str(details)


def test_callbacks_routes_mask_header_values(api_and_client, monkeypatch):
    _exclude(monkeypatch, True)
    api, client = api_and_client

    with_headers, url_only = _register_callbacks(api)
    listed = api.get("/callbacks").json()
    one = api.get(f"/callbacks/{with_headers.json()['key']}").json()

    for body in [with_headers.text, url_only.text, str(listed), str(one)]:
        assert CALLBACK_AUTH not in body
        assert DEFAULT_CALLBACK_AUTH not in body
    assert with_headers.json()["config"]["headers"] == {"Authorization": "***"}
    assert url_only.json()["config"]["headers"] == {
        "Content-Type": "***",
        "Authorization": "***",
    }
    stored = client._callbacks_register.get(with_headers.json()["key"])
    assert stored.config.headers == {"Authorization": CALLBACK_AUTH}


def test_with_the_setting_off_responses_carry_the_values(api_and_client, monkeypatch):
    _exclude(monkeypatch, False)
    api, _ = api_and_client

    details = api.get("/policy-store/config").json()
    with_headers, _ = _register_callbacks(api)

    assert details["token"] == STORE_TOKEN
    assert details["oauth_client_secret"] == OAUTH_SECRET
    assert with_headers.json()["config"]["headers"] == {"Authorization": CALLBACK_AUTH}
