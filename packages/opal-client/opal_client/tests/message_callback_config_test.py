"""A message's callback gets DEFAULT_UPDATE_CALLBACK_CONFIG in full only if it is the operator's.

A data update message's callback url gets DEFAULT_UPDATE_CALLBACK_CONFIG in
full only when it is one of the operator's own DEFAULT_UPDATE_CALLBACKS.

Any other url-only callback in a message gets that config without its
headers, except Content-Type, so the headers the operator set for its
own callback urls (typically their auth) are sent only to those urls. A
callback that a message gives with its own config keeps that config.

Such callbacks are the publisher's, and are held to what a data source
entry may reach (EntryFetchGuard): one on a local address is dropped
with a WARNING unless OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES is on, and
one on the policy store whatever it says. A url-only callback that is
one of the operator's default urls is the operator's, and is not
checked.
"""

import asyncio
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.callbacks.register import CallbackConfig, CallbacksRegister, MessageCallbacks
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
from opal_common.fetcher.fetch_targets import EntryFetchGuard
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpMethods,
)
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

OPERATOR_AUTH = "Bearer operator-callback-token-for-tests"
OPERATOR_URL = "http://opal-server.example.com:7002/data/callback_report"
OTHER_URL = "http://elsewhere.example.com/collect"
LOCAL_SETTING = "OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES"
STORE_SETTING = "OPAL_POLICY_STORE_URL"
GUARD = EntryFetchGuard("http://localhost:8181")


def _publishers(
    register: CallbacksRegister, callbacks: list[str | CallbackConfig]
) -> list[CallbackConfig]:
    """The message callbacks ``register`` keeps as the publisher's.

    It keeps none of these as the operator's.
    """
    kept = register.normalize_message_callbacks(callbacks, GUARD)
    assert kept.operators == []
    return kept.publishers


@pytest.fixture(autouse=True)
def operator_default_config(monkeypatch: pytest.MonkeyPatch) -> HttpFetcherConfig:
    config = HttpFetcherConfig(
        method="post",
        headers={
            "Content-Type": "application/json",
            "Authorization": OPERATOR_AUTH,
            "X-Api-Key": "operator-api-key",
        },
        process_data=False,
    )
    monkeypatch.setattr(opal_client_config, "DEFAULT_UPDATE_CALLBACK_CONFIG", config)
    return config


@pytest.mark.parametrize(
    "url",
    [
        OTHER_URL,
        OPERATOR_URL + "?x=1",
        OPERATOR_URL + "/",
        OPERATOR_URL.upper(),
        OPERATOR_URL.replace("http://", "https://"),
    ],
    ids=["other-host", "query", "trailing-slash", "case", "scheme"],
)
def test_any_other_url_gets_the_default_config_without_its_headers(url: str) -> None:
    register = CallbacksRegister([OPERATOR_URL])

    ((sent_url, config),) = _publishers(register, [url])

    assert sent_url == url
    assert config.headers == {"Content-Type": "application/json"}
    assert config.method == HttpMethods.POST
    assert config.process_data is False


def test_without_default_callbacks_no_url_gets_the_default_headers() -> None:
    for register in (CallbacksRegister(), CallbacksRegister([])):
        ((_, config),) = _publishers(register, [OPERATOR_URL])

        assert config.headers == {"Content-Type": "application/json"}


def test_a_default_callback_with_its_own_config_does_not_admit_its_url() -> None:
    register = CallbacksRegister([(OPERATOR_URL, HttpFetcherConfig(headers={"X-Own": "own"}))])

    ((_, config),) = _publishers(register, [OPERATOR_URL])

    assert config.headers is not None
    assert "Authorization" not in config.headers


def test_a_callback_given_with_its_own_config_keeps_it() -> None:
    register = CallbacksRegister([OPERATOR_URL])
    own_config = HttpFetcherConfig(method="put", headers={"X-Own": "own"})

    ((url, config),) = _publishers(register, [(OTHER_URL, own_config)])

    assert (url, config) == (OTHER_URL, own_config)


def test_the_default_config_is_left_unchanged(operator_default_config: HttpFetcherConfig) -> None:
    register = CallbacksRegister([OPERATOR_URL])

    register.normalize_message_callbacks([OTHER_URL], GUARD)

    assert operator_default_config.headers is not None
    assert operator_default_config.headers["Authorization"] == OPERATOR_AUTH


def test_the_operators_default_callbacks_keep_the_default_config(
    operator_default_config: HttpFetcherConfig,
) -> None:
    register = CallbacksRegister([OPERATOR_URL])

    (entry,) = register.all()

    assert entry.config == operator_default_config


def _allow_local(monkeypatch: pytest.MonkeyPatch, *, allowed: bool) -> None:
    monkeypatch.setattr(
        opal_common_config, "DATA_UPDATE_ALLOW_LOCAL_ADDRESSES", allowed, raising=False
    )


DELETE = HttpFetcherConfig(method="delete")
LOCAL_CALLBACKS = [
    "http://127.0.0.1:9000/x",
    "http://hook-user:hook-secret@169.254.169.254/latest/meta-data/",
]
STORE_CALLBACK = ("http://localhost:8181/v1/policies/p", DELETE)


@pytest.mark.parametrize("allowed", [False, True])
def test_a_message_callback_on_a_local_address_or_the_policy_store_is_dropped(
    monkeypatch: pytest.MonkeyPatch, *, allowed: bool
) -> None:
    """By default; with the opt-out, only the one on the policy store."""
    _allow_local(monkeypatch, allowed=allowed)
    register = CallbacksRegister([OPERATOR_URL])

    with capture_logs() as logs:
        kept = _publishers(register, [*LOCAL_CALLBACKS, STORE_CALLBACK])

    assert [url for url, _ in kept] == (LOCAL_CALLBACKS if allowed else [])
    refusals = [line for line in logs.text if "Refused callback" in line]
    assert len(refusals) == (1 if allowed else 3)
    assert all("WARNING" in line for line in refusals)
    assert "http://localhost:8181/v1/policies/p" in refusals[-1]
    setting = STORE_SETTING if allowed else LOCAL_SETTING
    assert all(setting in line for line in refusals)
    assert "hook-secret" not in logs.combined


def test_a_message_callback_on_a_private_address_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_local(monkeypatch, allowed=False)

    kept = _publishers(CallbacksRegister(), ["http://10.0.0.5/hook"])

    assert [url for url, _ in kept] == ["http://10.0.0.5/hook"]


@pytest.mark.parametrize("allowed", [False, True])
def test_a_url_only_default_url_in_a_message_is_the_operators_and_not_checked(
    operator_default_config: HttpFetcherConfig, monkeypatch: pytest.MonkeyPatch, *, allowed: bool
) -> None:
    """OPAL's own default callback is on localhost."""
    _allow_local(monkeypatch, allowed=allowed)
    default_url = "http://localhost:7002/data/callback_report"
    register = CallbacksRegister([default_url])

    kept = register.normalize_message_callbacks([default_url], GUARD)

    assert kept == MessageCallbacks(
        operators=[(default_url, operator_default_config)], publishers=[]
    )


def test_a_default_url_given_with_a_config_of_its_own_is_the_publishers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_local(monkeypatch, allowed=False)
    default_url = "http://localhost:7002/data/callback_report"
    register = CallbacksRegister([default_url])

    kept = register.normalize_message_callbacks([(default_url, DELETE)], GUARD)

    assert kept == MessageCallbacks(operators=[], publishers=[])


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.received = asyncio.Event()

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append(
            {"path": request.path, **{k.lower(): v for k, v in request.headers.items()}}
        )
        self.received.set()
        return web.json_response({})

    async def wait_for(self, count: int) -> None:
        """Waits until ``count`` requests have arrived."""
        while len(self.requests) < count:
            await self.received.wait()
            self.received.clear()


@pytest_asyncio.fixture
async def receiver() -> AsyncIterator[tuple[_Recorder, str]]:
    recorder = _Recorder()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", recorder.handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield recorder, f"http://127.0.0.1:{server.port}"
    await server.close()


@pytest.mark.asyncio
async def test_a_data_update_message_callback_gets_no_operator_headers(
    receiver: tuple[_Recorder, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # the receiver is on 127.0.0.1, which a message's callback may reach only so
    _allow_local(monkeypatch, allowed=True)
    recorder, base = receiver
    operator_url = f"{base}/data/callback_report"
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        policy_store=MockPolicyStoreClient(),
        should_send_reports=True,
        data_topics=["policy_data"],
        callbacks_register=CallbacksRegister([operator_url]),
    )
    await updater._data_fetcher.start()
    await updater._callbacks_reporter.start()
    message = {
        "reason": "test",
        "entries": [{"url": "", "data": {"x": 1}, "topics": ["policy_data"], "dst_path": "/x"}],
        "callback": {"callbacks": [f"{base}/collect", operator_url]},
    }
    try:
        await updater._update_policy_data_callback(data=message, topic="policy_data")
        async with asyncio.timeout(30):
            await recorder.wait_for(3)
    finally:
        await updater._data_fetcher.stop()
        await updater._callbacks_reporter.stop()

    by_path: dict[str, list[dict[str, str]]] = {}
    for request in recorder.requests:
        by_path.setdefault(request["path"], []).append(request)
    # the register's own callback, and the message's two
    assert len(by_path["/data/callback_report"]) == 2
    assert all(
        request["authorization"] == OPERATOR_AUTH for request in by_path["/data/callback_report"]
    )
    (collected,) = by_path["/collect"]
    assert "authorization" not in collected
    assert "x-api-key" not in collected
    assert collected["content-type"] == "application/json"
