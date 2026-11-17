"""OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES also bounds what the client reads
from the OPAL server: the data-sources config and the policy bundle.

As for data sources, the body is counted as decompressed while it is read,
and a bigger one is refused with a WARNING that names the (masked) URL and
the setting. A refused bundle is not fetched again by the bundle retries.
"""

import json

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.fetcher import PolicyFetcher
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.config import opal_common_config
from opal_common.http_utils import FetchedResponseTooLargeError
from opal_common.tests.redaction_fixtures import capture_logs

LIMIT = 2000


def _config(padding: int) -> dict:
    return {
        "entries": [
            {
                "url": "https://data.example/users",
                "topics": ["policy_data"],
                "dst_path": "/users",
                "config": {"headers": {"X-Padding": "p" * padding}},
            }
        ]
    }


def _bundle(padding: int) -> dict:
    return {
        "manifest": ["data.json"],
        "hash": "abc123",
        "data_modules": [{"path": ".", "data": json.dumps({"pad": "p" * padding})}],
        "policy_modules": [],
    }


class OpalServerStandIn:
    def __init__(self):
        self.config_padding = 10
        self.bundle_padding = 10
        self.bundle_requests = 0

    async def data_config(self, request):
        return web.json_response(_config(self.config_padding))

    async def policy(self, request):
        self.bundle_requests += 1
        return web.json_response(_bundle(self.bundle_padding))

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/data/config", self.data_config)
        app.router.add_get("/policy", self.policy)
        return app


@pytest_asyncio.fixture
async def opal_server(monkeypatch):
    monkeypatch.setattr(
        opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", LIMIT, raising=False
    )
    monkeypatch.setattr(opal_client_config, "SCOPE_ID", "default")
    stand_in = OpalServerStandIn()
    server = TestServer(stand_in.app())
    await server.start_server()
    try:
        yield stand_in, str(server.make_url("")).rstrip("/")
    finally:
        await server.close()


def _data_updater(base_url: str) -> DataUpdater:
    return DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url=f"{base_url}/data/config",
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
    )


def _size_warnings(lines):
    return [
        line
        for line in lines
        if "WARNING" in line and "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES" in line
    ]


@pytest.mark.asyncio
async def test_a_data_sources_config_within_the_limit_is_read(opal_server):
    _, base_url = opal_server

    config = await _data_updater(base_url).get_policy_data_config()

    assert [entry.dst_path for entry in config.entries] == ["/users"]


@pytest.mark.asyncio
async def test_a_data_sources_config_over_the_limit_is_refused(opal_server):
    stand_in, base_url = opal_server
    stand_in.config_padding = LIMIT

    with capture_logs() as logs:
        with pytest.raises(FetchedResponseTooLargeError):
            await _data_updater(base_url).get_policy_data_config()

    warnings = _size_warnings(logs.text)
    assert len(warnings) == 1
    assert f"{base_url}/data/config" in warnings[0]


@pytest.mark.asyncio
async def test_a_policy_bundle_within_the_limit_is_read(opal_server):
    _, base_url = opal_server

    bundle = await PolicyFetcher(backend_url=base_url).fetch_policy_bundle()

    assert bundle.hash == "abc123"


@pytest.mark.asyncio
async def test_a_policy_bundle_over_the_limit_is_refused_once(opal_server):
    stand_in, base_url = opal_server
    stand_in.bundle_padding = LIMIT

    with capture_logs() as logs:
        with pytest.raises(FetchedResponseTooLargeError):
            await PolicyFetcher(backend_url=base_url).fetch_policy_bundle()

    assert stand_in.bundle_requests == 1
    warnings = _size_warnings(logs.text)
    assert len(warnings) >= 1
    assert f"{base_url}/policy" in warnings[0]
