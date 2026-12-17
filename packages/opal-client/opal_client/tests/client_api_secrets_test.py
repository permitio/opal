"""The client API leaves secrets out of its responses by default.

GET /policy-store/config omits the policy store token and OAuth client
secret while OPAL_EXCLUDE_POLICY_STORE_SECRETS is on (the default), and
the /callbacks routes return each callback's header values masked (names
kept). The callbacks themselves still send their real headers. Off, the
responses carry the values, as before.
"""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig

if TYPE_CHECKING:
    import httpx

STORE_TOKEN = "store-token-for-tests"
OAUTH_SECRET = "oauth-secret-for-tests"
CALLBACK_AUTH = "Bearer callback-token-for-tests"
DEFAULT_CALLBACK_AUTH = "Bearer default-callback-token-for-tests"


@pytest.fixture
def api_and_client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, OpalClient]:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TOKEN", STORE_TOKEN)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET", OAUTH_SECRET)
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
    monkeypatch.setattr(opal_client_config, "CALLBACKS_DEFAULT_CONFIG_WITHOUT_KEY", True)
    client = OpalClient(inline_opa_enabled=False, data_updater=False, policy_updater=False)  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it
    return TestClient(client.app), client


def _exclude(monkeypatch: pytest.MonkeyPatch, *, value: bool) -> None:
    monkeypatch.setattr(opal_client_config, "EXCLUDE_POLICY_STORE_SECRETS", value)


def _register_callbacks(api: TestClient) -> tuple[httpx.Response, httpx.Response]:
    with_headers = api.post(
        "/callbacks",
        json={
            "url": "https://callbacks.example/with-headers",
            "config": {"method": "post", "headers": {"Authorization": CALLBACK_AUTH}},
        },
    )
    url_only = api.post("/callbacks", json={"url": "https://callbacks.example/plain"})
    # starlette types its responses with httpx2, which is not installed; they are httpx's
    return cast("httpx.Response", with_headers), cast("httpx.Response", url_only)


def test_secrets_are_excluded_by_default() -> None:
    assert opal_client_config.EXCLUDE_POLICY_STORE_SECRETS is True


def test_policy_store_config_omits_the_secrets(
    api_and_client: tuple[TestClient, OpalClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    _exclude(monkeypatch, value=True)
    api, _ = api_and_client

    details = api.get("/policy-store/config").json()

    assert "token" not in details
    assert "oauth_client_secret" not in details
    assert STORE_TOKEN not in str(details)
    assert OAUTH_SECRET not in str(details)


def test_callbacks_routes_mask_header_values(
    api_and_client: tuple[TestClient, OpalClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    _exclude(monkeypatch, value=True)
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
    assert stored is not None
    assert stored.config is not None
    assert stored.config.headers == {"Authorization": CALLBACK_AUTH}


def test_with_the_setting_off_responses_carry_the_values(
    api_and_client: tuple[TestClient, OpalClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    _exclude(monkeypatch, value=False)
    api, _ = api_and_client

    details = api.get("/policy-store/config").json()
    with_headers, _ = _register_callbacks(api)

    assert details["token"] == STORE_TOKEN
    assert details["oauth_client_secret"] == OAUTH_SECRET
    assert with_headers.json()["config"]["headers"] == {"Authorization": CALLBACK_AUTH}


CREDENTIALED_URL = "https://cb-user:cb-password@callbacks.example/x?token=cb-token"


def test_callback_urls_and_bodies_are_masked_too(
    api_and_client: tuple[TestClient, OpalClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    _exclude(monkeypatch, value=True)
    api, client = api_and_client

    response = api.post(
        "/callbacks",
        json={
            "url": CREDENTIALED_URL,
            "config": {"method": "post", "data": {"secret": "body-secret"}},
        },
    )
    listed = api.get("/callbacks").text

    for body in (response.text, listed):
        assert "cb-password" not in body
        assert "cb-token" not in body
        assert "body-secret" not in body
    assert response.json()["url"] == "https://***@callbacks.example/x?token=***"
    stored = client._callbacks_register.get(response.json()["key"])
    assert stored is not None
    assert stored.url == CREDENTIALED_URL
    assert stored.config is not None
    assert stored.config.data == {"secret": "body-secret"}


def test_the_policy_store_url_is_masked(
    api_and_client: tuple[TestClient, OpalClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    _exclude(monkeypatch, value=True)
    monkeypatch.setattr(
        opal_client_config, "POLICY_STORE_URL", "http://opa-user:opa-password@opa:8181"
    )
    api, _ = api_and_client

    details = api.get("/policy-store/config").json()

    assert details["url"] == "http://***@opa:8181"
