"""Cached policy store clients are keyed by their credentials.

``PolicyStoreClientFactory.get`` hands out one client per store type, URL and
credentials. A caller that names a store another caller already uses, with
other credentials, gets a client of its own that sends its own credentials.
Callers that pass the same arguments share one client, and an argument left
unset means the configured value, for ``get`` as for ``create``. The cache key
holds no URL or credential as written.
"""

from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.policy_store.policy_store_client_factory import (
    DEFAULT_POLICY_STORE_GETTER,
    PolicyStoreClientFactory,
)
from opal_client.policy_store.schemas import PolicyStoreAuth, PolicyStoreTypes

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient

OPA = PolicyStoreTypes.OPA
MOCK = PolicyStoreTypes.MOCK
TOKEN = PolicyStoreAuth.TOKEN
URL = "http://127.0.0.1:1"

CONFIGURED_CREDENTIALS = (
    "POLICY_STORE_AUTH_TOKEN",
    "POLICY_STORE_AUTH_OAUTH_CLIENT_ID",
    "POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET",
    "POLICY_STORE_AUTH_OAUTH_SERVER",
    "POLICY_STORE_TLS_CLIENT_CERT",
    "POLICY_STORE_TLS_CLIENT_KEY",
    "POLICY_STORE_TLS_CA",
)


class OpaStandIn:
    """Answers ``GET /v1/data/...`` and records each request's Authorization."""

    def __init__(self) -> None:
        self.authorizations: list[str | None] = []
        app = web.Application()
        app.router.add_get("/v1/data/{path:.*}", self._data)
        self.server = TestServer(app)

    async def _data(self, request: web.Request) -> web.Response:
        self.authorizations.append(request.headers.get("Authorization"))
        return web.json_response({"result": {}})

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest_asyncio.fixture
async def opa() -> AsyncIterator[OpaStandIn]:
    stand_in = OpaStandIn()
    await stand_in.server.start_server()
    try:
        yield stand_in
    finally:
        await stand_in.server.close()


@pytest.fixture(autouse=True)
def empty_cache_and_no_configured_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PolicyStoreClientFactory, "CACHE", {})
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_TYPE", OPA)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TYPE", PolicyStoreAuth.NONE)
    for setting in CONFIGURED_CREDENTIALS:
        monkeypatch.setattr(opal_client_config, setting, None)


@pytest.mark.asyncio
async def test_two_tokens_for_one_store_give_two_clients_each_sending_its_own(
    opa: OpaStandIn,
) -> None:
    first = PolicyStoreClientFactory.get(OPA, opa.url, token="token-a", auth_type=TOKEN)
    second = PolicyStoreClientFactory.get(OPA, opa.url, token="token-b", auth_type=TOKEN)

    assert first is not second
    await first.get_data("/x")
    await second.get_data("/x")
    assert opa.authorizations == ["Bearer token-a", "Bearer token-b"]


@pytest.mark.parametrize(
    ("argument", "first_value", "second_value"),
    [
        ("url", URL, "http://127.0.0.1:2"),
        ("token", "token-a", "token-b"),
        ("auth_type", PolicyStoreAuth.NONE, PolicyStoreAuth.OAUTH),
        ("oauth_client_id", "client-a", "client-b"),
        ("oauth_client_secret", "secret-a", "secret-b"),
        ("oauth_server", "http://127.0.0.1:3", "http://127.0.0.1:4"),
    ],
)
def test_each_argument_of_get_that_differs_gives_its_own_client(
    argument: str, first_value: object, second_value: object
) -> None:
    def get(value: object) -> BasePolicyStoreClient:
        arguments: dict[str, Any] = {"url": URL, argument: value}
        return PolicyStoreClientFactory.get(MOCK, **arguments)

    first = get(first_value)
    second = get(second_value)

    assert first is not second
    assert get(first_value) is first
    assert get(second_value) is second


@pytest.mark.parametrize("setting", CONFIGURED_CREDENTIALS)
def test_a_changed_configured_credential_gives_a_new_client(
    monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setattr(opal_client_config, setting, "first")
    first = PolicyStoreClientFactory.get(MOCK, URL)
    monkeypatch.setattr(opal_client_config, setting, "second")
    second = PolicyStoreClientFactory.get(MOCK, URL)

    assert first is not second
    monkeypatch.setattr(opal_client_config, setting, "first")
    assert PolicyStoreClientFactory.get(MOCK, URL) is first


def test_get_returns_the_client_create_cached_for_the_same_arguments() -> None:
    made = PolicyStoreClientFactory.create(OPA, URL, token="token-a", auth_type=TOKEN)

    got = PolicyStoreClientFactory.get(OPA, URL, token="token-a", auth_type=TOKEN)

    assert got is made


@pytest.mark.parametrize(
    "get_configured_store",
    [
        pytest.param(DEFAULT_POLICY_STORE_GETTER, id="no arguments"),
        pytest.param(lambda: PolicyStoreClientFactory.get(OPA), id="type"),
        pytest.param(
            lambda: PolicyStoreClientFactory.get(OPA, URL),
            id="type and url",
        ),
    ],
)
def test_get_with_unset_arguments_shares_the_configured_stores_client(
    monkeypatch: pytest.MonkeyPatch, get_configured_store: Callable[[], BasePolicyStoreClient]
) -> None:
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_URL", URL)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TYPE", TOKEN)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_AUTH_TOKEN", "configured")
    made = PolicyStoreClientFactory.create()

    assert get_configured_store() is made


def test_save_to_cache_false_stores_nothing() -> None:
    arguments: dict[str, Any] = {"url": URL, "token": "token-a", "auth_type": TOKEN}

    first = PolicyStoreClientFactory.get(OPA, save_to_cache=False, **arguments)
    PolicyStoreClientFactory.create(OPA, save_to_cache=False, **arguments)

    assert PolicyStoreClientFactory.CACHE == {}
    assert PolicyStoreClientFactory.get(OPA, **arguments) is not first


def test_no_cache_key_holds_a_url_or_credential_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_TLS_CLIENT_CERT", "/cert-text")
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_TLS_CLIENT_KEY", "/key-text")
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_TLS_CA", "/ca-text")
    arguments: dict[str, Any] = {
        "url": "http://user:password-text@127.0.0.1:1",
        "token": "token-text",
        "auth_type": TOKEN,
        "oauth_client_id": "client-id-text",
        "oauth_client_secret": "client-secret-text",
        "oauth_server": "http://oauth-server-text:1",
    }
    written = (
        "password-text",
        "token-text",
        "client-id-text",
        "client-secret-text",
        "oauth-server-text",
        "/cert-text",
        "/key-text",
        "/ca-text",
    )

    PolicyStoreClientFactory.get(MOCK, **arguments)
    PolicyStoreClientFactory.create(MOCK, **arguments)

    assert PolicyStoreClientFactory.CACHE
    for key in PolicyStoreClientFactory.CACHE:
        assert [value for value in written if value in key] == []
