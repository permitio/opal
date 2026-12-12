"""OPAL_DATA_UPDATE_FETCH_PROVIDERS: the fetch providers data updates may use.

Each data source entry, and each callback a data update message names, may
choose its fetch provider (``config.fetcher``; none means HttpFetchProvider).
With the setting empty (the default) any registered provider may be chosen,
as before. With a list set, an entry whose provider is not in it is refused
with a WARNING: it is not fetched, it is reported as not fetched, and the
update's other entries are applied. A message callback whose provider is not
in it is dropped with a WARNING. An entry with inline data fetches nothing
and is applied whatever it names.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from opal_client.callbacks.register import CallbacksRegister
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.fetcher.fetch_targets import EntryFetchGuard
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.redaction_fixtures import capture_logs

TOPIC = "policy_data"
GUARD = EntryFetchGuard("http://localhost:8181")
RPC_CONFIG = {
    "fetcher": "FastApiRpcFetchProvider",
    "rpc_method_name": "get_data",
    "rpc_arguments": {},
}


def _allow(monkeypatch, providers):
    monkeypatch.setattr(
        opal_client_config, "DATA_UPDATE_FETCH_PROVIDERS", providers, raising=False
    )


def _updater() -> DataUpdater:
    async def handle_url(url, config, data):
        # as DataFetcher.handle_url: inline data is returned, not fetched
        return data if data is not None else {"value": 1}

    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(side_effect=handle_url)
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://localhost:1/ws",
        data_sources_config_url="http://localhost:1/data/config",
        policy_store=MockPolicyStoreClient(),
        data_fetcher=fetcher,
        data_topics=[TOPIC],
        should_send_reports=False,
    )
    updater._send_reports = AsyncMock()
    return updater


def _entry(dst_path, url, config=None, data=None) -> DataSourceEntry:
    return DataSourceEntry(
        url=url, topics=[TOPIC], dst_path=dst_path, config=config, data=data
    )


def _fetched_urls(updater: DataUpdater):
    """The urls the updater fetched (an entry with inline data fetches
    nothing)."""
    return [
        call.kwargs["url"]
        for call in updater._data_fetcher.handle_url.await_args_list
        if call.kwargs["data"] is None
    ]


@pytest.mark.asyncio
async def test_by_default_any_provider_may_be_chosen(monkeypatch):
    _allow(monkeypatch, [])
    updater = _updater()

    await updater._update_policy_data(
        DataUpdate(entries=[_entry("/rpc", "ws://rpc.example/rpc", RPC_CONFIG)])
    )

    assert _fetched_urls(updater) == ["ws://rpc.example/rpc"]


@pytest.mark.asyncio
async def test_an_entry_naming_a_provider_not_listed_is_refused(monkeypatch):
    _allow(monkeypatch, ["HttpFetchProvider"])
    updater = _updater()
    store: MockPolicyStoreClient = updater._policy_store
    update = DataUpdate(
        entries=[
            _entry("/rpc", "ws://rpc.example/rpc", RPC_CONFIG),
            _entry("/users", "https://data.example/users"),
            _entry(
                "/inline",
                "",
                config={"fetcher": "FastApiRpcFetchProvider"},
                data={"inline": True},
            ),
        ]
    )

    with capture_logs() as logs:
        await updater._update_policy_data(update)

    assert _fetched_urls(updater) == ["https://data.example/users"]
    assert store._data == {"/users": {"value": 1}, "/inline": {"inline": True}}
    warnings = [line for line in logs.text if "Refused data entry" in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "FastApiRpcFetchProvider" in warnings[0]
    assert "OPAL_DATA_UPDATE_FETCH_PROVIDERS" in warnings[0]
    reports = updater._send_reports.await_args.args[0]
    assert [(r.entry.dst_path, r.fetched, r.saved) for r in reports] == [
        ("/rpc", False, False),
        ("/users", True, True),
        ("/inline", True, True),
    ]


@pytest.mark.asyncio
async def test_an_entry_naming_no_provider_uses_the_http_provider(monkeypatch):
    _allow(monkeypatch, ["MyProvider"])
    updater = _updater()

    with capture_logs() as logs:
        await updater._update_policy_data(
            DataUpdate(
                entries=[
                    _entry("/users", "https://data.example/users"),
                    _entry(
                        "/mine", "https://data.example/mine", {"fetcher": "MyProvider"}
                    ),
                ]
            )
        )

    assert _fetched_urls(updater) == ["https://data.example/mine"]
    assert "'HttpFetchProvider'" in logs.combined


def test_a_message_callback_naming_a_provider_not_listed_is_dropped(monkeypatch):
    _allow(monkeypatch, ["HttpFetchProvider"])
    register = CallbacksRegister()
    rpc_config = HttpFetcherConfig(fetcher="FastApiRpcFetchProvider")

    with capture_logs() as logs:
        callbacks = register.normalize_message_callbacks(
            [
                "https://callbacks.example/plain",
                ("https://callbacks.example/http", HttpFetcherConfig()),
                ("ws://callbacks.example/rpc", rpc_config),
            ],
            GUARD,
        )

    assert [url for url, _ in callbacks.publishers] == [
        "https://callbacks.example/plain",
        "https://callbacks.example/http",
    ]
    warnings = [line for line in logs.text if "Refused callback" in line]
    assert len(warnings) == 1
    assert "ws://callbacks.example/rpc" in warnings[0]


def test_by_default_message_callbacks_may_name_any_provider(monkeypatch):
    _allow(monkeypatch, [])
    rpc_config = HttpFetcherConfig(fetcher="FastApiRpcFetchProvider")

    callbacks = CallbacksRegister().normalize_message_callbacks(
        [("ws://callbacks.example/rpc", rpc_config)], GUARD
    )

    assert [url for url, _ in callbacks.publishers] == ["ws://callbacks.example/rpc"]


def test_the_default_allows_any_provider():
    assert opal_client_config.DATA_UPDATE_FETCH_PROVIDERS == []
