"""A data update message's callback url gets DEFAULT_UPDATE_CALLBACK_CONFIG in
full only when it is one of the operator's own DEFAULT_UPDATE_CALLBACKS.

Any other url-only callback in a message gets that config without its
headers, except Content-Type, so the headers the operator set for its
own callback urls (typically their auth) are sent only to those urls. A
callback that a message gives with its own config keeps that config.
"""

import asyncio
from typing import Dict, List

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.callbacks.register import CallbacksRegister
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpMethods,
)

OPERATOR_AUTH = "Bearer operator-callback-token-for-tests"
OPERATOR_URL = "http://opal-server.example.com:7002/data/callback_report"
OTHER_URL = "http://elsewhere.example.com/collect"


@pytest.fixture(autouse=True)
def operator_default_config(monkeypatch) -> HttpFetcherConfig:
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


def test_the_operators_default_url_gets_the_default_config(operator_default_config):
    register = CallbacksRegister([OPERATOR_URL])

    ((url, config),) = register.normalize_message_callbacks([OPERATOR_URL])

    assert url == OPERATOR_URL
    assert config == operator_default_config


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
def test_any_other_url_gets_the_default_config_without_its_headers(url):
    register = CallbacksRegister([OPERATOR_URL])

    ((sent_url, config),) = register.normalize_message_callbacks([url])

    assert sent_url == url
    assert config.headers == {"Content-Type": "application/json"}
    assert config.method == HttpMethods.POST
    assert config.process_data is False


def test_without_default_callbacks_no_url_gets_the_default_headers():
    for register in (CallbacksRegister(), CallbacksRegister([])):
        ((_, config),) = register.normalize_message_callbacks([OPERATOR_URL])

        assert config.headers == {"Content-Type": "application/json"}


def test_a_default_callback_with_its_own_config_does_not_admit_its_url():
    register = CallbacksRegister(
        [(OPERATOR_URL, HttpFetcherConfig(headers={"X-Own": "own"}))]
    )

    ((_, config),) = register.normalize_message_callbacks([OPERATOR_URL])

    assert "Authorization" not in config.headers


def test_a_callback_given_with_its_own_config_keeps_it():
    register = CallbacksRegister([OPERATOR_URL])
    own_config = HttpFetcherConfig(method="put", headers={"X-Own": "own"})

    ((url, config),) = register.normalize_message_callbacks([(OTHER_URL, own_config)])

    assert (url, config) == (OTHER_URL, own_config)


def test_the_default_config_is_left_unchanged(operator_default_config):
    register = CallbacksRegister([OPERATOR_URL])

    register.normalize_message_callbacks([OTHER_URL])

    assert operator_default_config.headers["Authorization"] == OPERATOR_AUTH


def test_the_operators_default_callbacks_keep_the_default_config(
    operator_default_config,
):
    register = CallbacksRegister([OPERATOR_URL])

    (entry,) = register.all()

    assert entry.config == operator_default_config


class _Recorder:
    def __init__(self):
        self.requests: List[Dict[str, str]] = []

    async def handle(self, request: web.Request):
        self.requests.append(
            {"path": request.path, **{k.lower(): v for k, v in request.headers.items()}}
        )
        return web.json_response({})


@pytest_asyncio.fixture
async def receiver():
    recorder = _Recorder()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", recorder.handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield recorder, f"http://127.0.0.1:{server.port}"
    await server.close()


@pytest.mark.asyncio
async def test_a_data_update_message_callback_gets_no_operator_headers(receiver):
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
        "entries": [
            {"url": "", "data": {"x": 1}, "topics": ["policy_data"], "dst_path": "/x"}
        ],
        "callback": {"callbacks": [f"{base}/collect", operator_url]},
    }
    try:
        await updater._update_policy_data_callback(data=message, topic="policy_data")
        for _ in range(100):
            if len(recorder.requests) >= 3:
                break
            await asyncio.sleep(0.05)
    finally:
        await updater._data_fetcher.stop()
        await updater._callbacks_reporter.stop()

    by_path: Dict[str, List[Dict[str, str]]] = {}
    for request in recorder.requests:
        by_path.setdefault(request["path"], []).append(request)
    # the register's own callback, and the message's two
    assert len(by_path["/data/callback_report"]) == 2
    assert all(
        request["authorization"] == OPERATOR_AUTH
        for request in by_path["/data/callback_report"]
    )
    (collected,) = by_path["/collect"]
    assert "authorization" not in collected
    assert "x-api-key" not in collected
    assert collected["content-type"] == "application/json"
