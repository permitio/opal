"""Only the built-in default callback is sent with the client's token.

With OPAL_DEFAULT_UPDATE_CALLBACKS not set, opal-client reports to the OPAL
server's own callback route, which takes a token while authentication is on.
The client sends OPAL_CLIENT_TOKEN there, and to no other callback: not to
one that the operator, the callbacks API or a data update message names,
even for the same url, and not on a redirect to another origin. Neither the
callbacks API nor the logs show the token.
"""

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from click.testing import CliRunner
from fastapi.testclient import TestClient
from loguru import logger
from opal_client.client import OpalClient
from opal_client.config import OpalClientConfig, opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
from opal_common.schemas.data import (
    DataSourceEntry,
    DataUpdate,
    DataUpdateReport,
    UpdateCallback,
)
from opal_common.tests.redaction_fixtures import without_log_patcher

TOKEN = "client-token-for-tests"
REPORT_PATH = "/data/callback_report"
JSON_TYPE = "application/json"


class _Receiver:
    """A callback receiver on 127.0.0.1, which keeps the headers of each request."""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.received = asyncio.Event()
        self.status = 200
        self.redirect_to: str | None = None
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._receive)
        self.server = TestServer(app, host="127.0.0.1")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.port}"

    @property
    def report_url(self) -> str:
        return f"{self.url}{REPORT_PATH}"

    @property
    def authorizations(self) -> list[str | None]:
        return [headers.get("authorization") for headers in self.requests]

    async def _receive(self, request: web.Request) -> web.Response:
        self.requests.append({name.lower(): value for name, value in request.headers.items()})
        self.received.set()
        if self.redirect_to is not None:
            return web.Response(status=307, headers={"Location": self.redirect_to})
        return web.json_response({}, status=self.status)

    async def wait_for(self, count: int) -> None:
        """Waits until ``count`` requests have arrived."""
        while len(self.requests) < count:
            await self.received.wait()
            self.received.clear()


@pytest_asyncio.fixture
async def opal_server() -> AsyncIterator[_Receiver]:
    receiver = _Receiver()
    await receiver.server.start_server()
    yield receiver
    await receiver.server.close()


@pytest_asyncio.fixture
async def other() -> AsyncIterator[_Receiver]:
    """Another receiver, which is not the OPAL server."""
    receiver = _Receiver()
    await receiver.server.start_server()
    yield receiver
    await receiver.server.close()


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, opal_server: _Receiver) -> None:
    """The settings of a client with a token that names only its OPAL server."""
    for variable in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("OPAL_DEFAULT_UPDATE_CALLBACKS", raising=False)
    monkeypatch.delenv("OPAL_DEFAULT_UPDATE_CALLBACK_CONFIG", raising=False)
    monkeypatch.setenv("OPAL_SERVER_URL", opal_server.url)
    monkeypatch.setenv("OPAL_CLIENT_TOKEN", TOKEN)
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_client_config, "SHOULD_REPORT_ON_DATA_UPDATES", True)
    monkeypatch.setattr(opal_client_config, "DATA_UPDATER_CONN_RETRY", ConnRetryOptions(attempts=1))


def _use_settings(monkeypatch: pytest.MonkeyPatch, settings: OpalClientConfig) -> None:
    for name in (
        "SERVER_URL",
        "CLIENT_TOKEN",
        "DEFAULT_UPDATE_CALLBACKS",
        "DEFAULT_UPDATE_CALLBACK_CONFIG",
    ):
        monkeypatch.setattr(opal_client_config, name, getattr(settings, name))


def _client(
    monkeypatch: pytest.MonkeyPatch, settings: OpalClientConfig | None = None
) -> OpalClient:
    """A client with ``settings``, or with those in the environment."""
    _use_settings(monkeypatch, settings or OpalClientConfig(prefix="OPAL_"))
    return OpalClient(
        policy_store=MockPolicyStoreClient(), inline_opa_enabled=False, policy_updater=False
    )


def _data_updater(client: OpalClient) -> DataUpdater:
    assert isinstance(client.data_updater, DataUpdater)
    return client.data_updater


async def _report(client: OpalClient) -> None:
    """Reports an update to the client's callbacks."""
    reporter = _data_updater(client).callbacks_reporter
    await reporter.start()
    try:
        await reporter.report_update_results(DataUpdateReport(reports=[]))
    finally:
        await reporter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("http_client", ["aiohttp", "httpx"])
async def test_the_built_in_callback_gets_the_clients_token(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch, http_client: str
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", http_client)

    await _report(_client(monkeypatch))

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]
    assert opal_server.requests[0]["content-type"] == JSON_TYPE


def _from_command_line(*args: str) -> OpalClientConfig:
    """The settings of a client run with these options."""
    settings = OpalClientConfig(prefix="OPAL_")
    result = CliRunner().invoke(settings.get_cli_object(), list(args))
    assert result.exit_code == 0, result.output
    return settings


@pytest.mark.asyncio
async def test_the_token_is_sent_by_a_client_run_from_the_command_line(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _report(_client(monkeypatch, _from_command_line()))

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]


@pytest.mark.asyncio
async def test_the_built_in_callback_goes_to_the_server_of_the_command_line(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the token of the command line too, and nothing to the server of the variable."""
    monkeypatch.setenv("OPAL_SERVER_URL", other.url)
    monkeypatch.delenv("OPAL_CLIENT_TOKEN")
    options = ["--server-url", opal_server.url, "--client-token", TOKEN]

    await _report(_client(monkeypatch, _from_command_line(*options)))

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]
    assert other.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("set_by", ["option", "variable"])
async def test_a_set_callback_gets_no_token_with_the_server_url_option(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch, set_by: str
) -> None:
    """Not even the built-in callback's own url, which the server url option leaves as it is set."""
    monkeypatch.setenv("OPAL_SERVER_URL", other.url)
    callbacks = f'{{"callbacks": ["{opal_server.report_url}"]}}'
    options = ["--server-url", opal_server.url]
    if set_by == "option":
        options += ["--default-update-callbacks", callbacks]
    else:
        monkeypatch.setenv("OPAL_DEFAULT_UPDATE_CALLBACKS", callbacks)

    await _report(_client(monkeypatch, _from_command_line(*options)))

    assert opal_server.authorizations == [None]
    assert other.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, ""], ids=["unset", "empty"])
async def test_without_a_token_the_callback_has_no_authorization(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    if token is None:
        monkeypatch.delenv("OPAL_CLIENT_TOKEN")
    else:
        monkeypatch.setenv("OPAL_CLIENT_TOKEN", token)

    await _report(_client(monkeypatch))

    assert opal_server.authorizations == [None]


@pytest.mark.asyncio
async def test_a_callback_the_operator_sets_gets_no_token(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same path on another host, and the built-in callback's own url."""
    monkeypatch.setenv(
        "OPAL_DEFAULT_UPDATE_CALLBACKS",
        f'{{"callbacks": ["{other.report_url}", "{opal_server.report_url}"]}}',
    )

    await _report(_client(monkeypatch))

    assert other.authorizations == [None]
    assert opal_server.authorizations == [None]


@pytest.mark.asyncio
async def test_the_built_in_url_alone_set_by_the_operator_gets_no_token(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "OPAL_DEFAULT_UPDATE_CALLBACKS", f'{{"callbacks": ["{opal_server.report_url}"]}}'
    )

    await _report(_client(monkeypatch))

    assert opal_server.authorizations == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"authorization": "Bearer operator-token"},
        {"content-type": JSON_TYPE, "x-api-key": "operator-key"},
        {"content-type": "application/vnd.api+json"},
        {},
    ],
    ids=["authorization", "another-header", "content-type", "none"],
)
async def test_headers_the_operator_sets_are_sent_as_set(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    config = OpalClientConfig(prefix="OPAL_").DEFAULT_UPDATE_CALLBACK_CONFIG
    monkeypatch.setenv(
        "OPAL_DEFAULT_UPDATE_CALLBACK_CONFIG",
        config.model_copy(update={"headers": headers}).model_dump_json(),
    )

    await _report(_client(monkeypatch))

    (sent,) = opal_server.requests
    assert sent.get("authorization") == headers.get("authorization")
    assert headers.items() <= sent.items()


@pytest.mark.asyncio
async def test_a_default_config_without_headers_leaves_the_token(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPAL_DEFAULT_UPDATE_CALLBACK_CONFIG", '{"method": "put"}')

    await _report(_client(monkeypatch))

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]


@pytest.mark.asyncio
async def test_a_callback_registered_with_the_api_gets_no_token(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)

    registered = TestClient(client.app).post("/callbacks", json={"url": other.report_url})
    await _report(client)

    assert registered.status_code == 200
    assert other.authorizations == [None]
    assert opal_server.authorizations == [f"Bearer {TOKEN}"]


@pytest.mark.asyncio
async def test_a_callback_registered_in_place_of_the_built_in_one_gets_no_token(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the built-in callback's key, with another url and then with its own."""
    client = _client(monkeypatch)
    api = TestClient(client.app)
    (built_in,) = api.get("/callbacks").json()

    for url in (other.report_url, opal_server.report_url):
        api.post("/callbacks", json={"key": built_in["key"], "url": url})
        await _report(client)

    assert other.authorizations == [None]
    assert opal_server.authorizations == [None]


@pytest.mark.asyncio
async def test_a_callback_a_message_names_gets_no_token(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not even for the built-in callback's own url, which is also reported to with the token."""
    # the receivers are on 127.0.0.1, which a message's callback may reach only so
    monkeypatch.setattr(opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", True)
    updater = _data_updater(_client(monkeypatch))
    update = DataUpdate(
        reason="test",
        entries=[DataSourceEntry(url="", data={"x": 1}, topics=["policy_data"], dst_path="/x")],
        callback=UpdateCallback(callbacks=[other.report_url, opal_server.report_url]),
    )

    await updater.callbacks_reporter.start()
    try:
        await updater.trigger_data_update(update)
        async with asyncio.timeout(30):
            await opal_server.wait_for(2)
            await other.wait_for(1)
    finally:
        await updater.callbacks_reporter.stop()

    assert other.authorizations == [None]
    assert sorted(opal_server.authorizations, key=str) == [f"Bearer {TOKEN}", None]


@pytest.mark.asyncio
async def test_a_redirect_to_another_origin_gets_no_token(
    opal_server: _Receiver, other: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With aiohttp only, as httpx follows no redirect."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    opal_server.redirect_to = other.report_url

    await _report(_client(monkeypatch))

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]
    assert other.authorizations == [None]


@pytest.mark.asyncio
async def test_a_server_url_changed_after_the_settings_load_gets_no_token(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The built-in callback keeps the url it loaded with, which is then not the server's."""
    settings = OpalClientConfig(prefix="OPAL_")
    settings.SERVER_URL = "http://opal-server.example:7002"

    await _report(_client(monkeypatch, settings))

    assert opal_server.authorizations == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("masked", [True, False])
async def test_the_callbacks_api_does_not_show_the_token(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch, *, masked: bool
) -> None:
    """Not even with the masking of header values off."""
    monkeypatch.setattr(opal_client_config, "EXCLUDE_POLICY_STORE_SECRETS", masked)
    client = _client(monkeypatch)
    api = TestClient(client.app)

    await _report(client)
    listed = api.get("/callbacks")
    one = api.get(f"/callbacks/{listed.json()[0]['key']}")

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]
    assert list(one.json()["config"]["headers"]) == ["content-type"]
    assert TOKEN not in listed.text + one.text


@pytest.mark.asyncio
@pytest.mark.parametrize("http_client", ["aiohttp", "httpx"])
async def test_a_failed_report_does_not_log_the_token(
    opal_server: _Receiver, monkeypatch: pytest.MonkeyPatch, http_client: str
) -> None:
    """At any level, in the text of a record, its extra fields and its traceback.

    Without the masking that configure_logs adds to every record, so that what a call logs is
    what is checked.
    """
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", http_client)
    opal_server.status = 401
    client = _client(monkeypatch)
    text: list[str] = []
    serialized: list[str] = []

    with without_log_patcher():
        sinks = [
            logger.add(text.append, level=0, colorize=False, backtrace=True, diagnose=False),
            logger.add(serialized.append, level=0, serialize=True, diagnose=False),
        ]
        try:
            await _report(client)
        finally:
            for sink in sinks:
                logger.remove(sink)

    assert opal_server.authorizations == [f"Bearer {TOKEN}"]
    (failure,) = [line for line in text if f"Failed to send report to {opal_server.url}" in line]
    assert "401" in failure
    assert TOKEN not in "".join(text + serialized)
