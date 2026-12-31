"""The full data reload keeps periodic polling running until it succeeds.

get_base_policy_data (the data trigger route, a reconnect, a policy store
rehydration) fetches the data-sources config first, and replaces the
periodic polling tasks only once that fetch succeeded: a failed fetch
leaves the pollers it found running. Reloads replace them one at a time, so
concurrent triggers leave exactly one poller per periodic entry. A config
fetch that gets no answer holds back no later reload.
"""

import asyncio
import json
import ssl
from collections.abc import Iterable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from opal_client.data import updater as updater_module
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.schemas.data import DataSourceConfig
from opal_common.tests.loop_clock import loop_turns
from opal_common.tests.redaction_fixtures import capture_logs

PERIODIC_CONFIG = DataSourceConfig(
    entries=[
        {
            "url": "https://data.example/a",
            "topics": ["policy_data"],
            "periodic_update_interval": 3600,
        },
        {
            "url": "https://data.example/b",
            "topics": ["policy_data"],
            "periodic_update_interval": 3600,
        },
    ]
)


def _updater() -> DataUpdater:
    fetcher = MagicMock()
    fetcher.handle_url = AsyncMock(return_value={"value": 1})
    fetcher.stop = AsyncMock()
    return DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        data_fetcher=fetcher,
        should_send_reports=False,
    )


def _running(tasks: Iterable[asyncio.Task[Any]]) -> list[asyncio.Task[Any]]:
    return [task for task in tasks if not task.done()]


def _all_pollers() -> set[asyncio.Task[Any]]:
    """Those that run, also one that the updater no longer knows of."""
    return {
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__name__", None) == "repeated_call"
    }


@pytest.mark.asyncio
async def test_a_failed_config_fetch_leaves_polling_running() -> None:
    updater = _updater()
    updater.get_policy_data_config = AsyncMock(return_value=PERIODIC_CONFIG)
    await updater.get_base_policy_data()
    pollers = list(updater._polling_update_tasks)
    assert len(_running(pollers)) == 2

    updater.get_policy_data_config = AsyncMock(side_effect=OSError("server down"))
    with pytest.raises(OSError, match="server down"):
        await updater.get_base_policy_data(data_fetch_reason="request from sdk")
    await asyncio.sleep(0)

    assert updater._polling_update_tasks == pollers
    assert len(_running(pollers)) == 2
    await updater._stop_polling_update_tasks()


@pytest.mark.asyncio
async def test_a_successful_reload_replaces_the_pollers() -> None:
    updater = _updater()
    updater.get_policy_data_config = AsyncMock(return_value=PERIODIC_CONFIG)
    await updater.get_base_policy_data()
    old = list(updater._polling_update_tasks)

    await updater.get_base_policy_data(data_fetch_reason="request from sdk")
    await asyncio.sleep(0)

    assert all(task.cancelled() for task in old)
    assert len(_running(updater._polling_update_tasks)) == 2
    await updater._stop_polling_update_tasks()


@pytest.mark.asyncio
async def test_concurrent_reloads_leave_one_poller_per_entry() -> None:
    """The config comes only once all three reloads have got as far as they can without it."""
    updater = _updater()
    config_ready = asyncio.Event()

    async def slow_config(*_args: object, **_kwargs: object) -> DataSourceConfig:
        await config_ready.wait()
        return PERIODIC_CONFIG

    updater.get_policy_data_config = slow_config

    reloads = [asyncio.create_task(updater.get_base_policy_data()) for _ in range(3)]
    await loop_turns()
    config_ready.set()
    await asyncio.gather(*reloads)
    await asyncio.sleep(0)

    assert len(updater._polling_update_tasks) == 2
    assert len(_running(updater._polling_update_tasks)) == 2
    assert _all_pollers() == set(updater._polling_update_tasks)
    await updater._stop_polling_update_tasks()


class _Lists:
    """The requests for the data sources configuration, which the test answers."""

    def __init__(self) -> None:
        self.asked: list[asyncio.Future[DataSourceConfig]] = []

    async def __call__(self, *_args: object, **_kwargs: object) -> DataSourceConfig:
        answer = asyncio.Future[DataSourceConfig]()
        self.asked.append(answer)
        return await answer


def _config(name: str) -> DataSourceConfig:
    entry = {"url": f"https://data.example/{name}", "topics": ["policy_data"], "dst_path": name}
    return DataSourceConfig(entries=[entry])


def _fetched(updater: DataUpdater) -> list[str]:
    handle_url = updater._data_fetcher.handle_url
    assert isinstance(handle_url, AsyncMock)
    return [call.kwargs["url"] for call in handle_url.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["answers", "fails"])
async def test_a_list_request_without_an_answer_does_not_hold_back_a_reconnect(ends: str) -> None:
    """The engine restarts while the server goes away, and the client finds another server."""
    updater = _updater()
    lists = updater.get_policy_data_config = _Lists()
    updater.forget_loaded_data()
    after_restart = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()

    reconnect = asyncio.create_task(updater.on_connect(MagicMock(), MagicMock()))
    await loop_turns()
    assert len(lists.asked) == 2
    lists.asked[1].set_result(_config("newer"))
    await loop_turns()

    assert reconnect.done()
    assert updater.data_sources_loaded
    assert not after_restart.done()

    # the first request ends at last, which changes nothing
    if ends == "answers":
        lists.asked[0].set_result(_config("older"))
    else:
        lists.asked[0].set_exception(OSError("no answer"))
    await loop_turns()
    await after_restart
    assert _fetched(updater) == ["https://data.example/newer"]
    assert updater.data_sources_loaded
    await updater.stop()


@pytest.mark.asyncio
async def test_a_reload_without_an_answer_does_not_hold_back_a_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(updater_module, "retry_wait", lambda _retries: 0)
    updater = _updater()
    lists = updater.get_policy_data_config = _Lists()
    updater.schedule_reload("The data was not loaded")
    await loop_turns()
    assert len(lists.asked) == 1

    reconnect = asyncio.create_task(updater.on_connect(MagicMock(), MagicMock()))
    await loop_turns()
    assert len(lists.asked) == 2
    lists.asked[1].set_result(_config("newer"))
    await loop_turns()
    assert reconnect.done()
    assert updater.data_sources_loaded

    lists.asked[0].set_exception(OSError("no answer"))
    await loop_turns()
    # nor does it ask again: another load came
    assert len(lists.asked) == 2
    assert updater._reload_task is not None
    assert updater._reload_task.done()
    await updater.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["answers", "fails"])
async def test_a_reload_without_an_answer_goes_on_after_another_restart(
    monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """The engine loses the reconnect's data too: the old request's end is not the reload's."""
    monkeypatch.setattr(updater_module, "retry_wait", lambda _retries: 0)
    updater = _updater()
    lists = updater.get_policy_data_config = _Lists()
    updater.schedule_reload("The data was not loaded")
    await loop_turns()
    reconnect = asyncio.create_task(updater.on_connect(MagicMock(), MagicMock()))
    await loop_turns()
    lists.asked[1].set_result(_config("newer"))
    await reconnect

    updater.forget_loaded_data()
    updater.schedule_reload("The data was not loaded after the policy engine restarted")
    if ends == "answers":
        lists.asked[0].set_result(_config("older"))
    else:
        lists.asked[0].set_exception(OSError("no answer"))
    await loop_turns()
    assert len(lists.asked) == 3
    assert not updater.data_sources_loaded
    lists.asked[2].set_result(_config("newest"))
    await loop_turns()

    assert updater.data_sources_loaded
    assert _fetched(updater) == ["https://data.example/newer", "https://data.example/newest"]
    await updater.stop()


@pytest.mark.asyncio
async def test_of_two_lists_the_one_asked_for_last_counts() -> None:
    """Both answers come, the older one first: its load begins, and the newer one replaces it."""
    updater = _updater()
    lists = updater.get_policy_data_config = _Lists()
    older = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()
    newer = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()

    lists.asked[0].set_result(_config("older"))
    await loop_turns()
    assert older.done()
    assert _fetched(updater) == ["https://data.example/older"]
    lists.asked[1].set_result(_config("newer"))
    await loop_turns()

    assert newer.done()
    assert _fetched(updater) == ["https://data.example/older", "https://data.example/newer"]
    await updater.stop()


@pytest.mark.asyncio
async def test_a_failed_list_request_is_told_when_only_an_older_one_was_loaded() -> None:
    updater = _updater()
    lists = updater.get_policy_data_config = _Lists()
    older = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()
    newer = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()

    lists.asked[0].set_result(_config("older"))
    await loop_turns()
    lists.asked[1].set_exception(OSError("server down"))
    await loop_turns()

    assert older.done()
    with pytest.raises(OSError, match="server down"):
        await newer
    await updater.stop()


async def _updater_that_polls() -> tuple[DataUpdater, _Lists]:
    updater = _updater()
    lists = updater.get_policy_data_config = _Lists()
    load = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()
    lists.asked[0].set_result(PERIODIC_CONFIG)
    await load
    await loop_turns()
    assert len(_all_pollers()) == 2
    return updater, lists


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", [None, *range(12)])
async def test_a_load_that_is_under_way_at_a_stop_leaves_no_poller(turns: int | None) -> None:
    """Its configuration comes after the stop (None), or so many turns of the loop before it."""
    updater, lists = await _updater_that_polls()
    load = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()

    if turns is None:
        await updater.stop()
        lists.asked[1].set_result(PERIODIC_CONFIG)
    else:
        lists.asked[1].set_result(PERIODIC_CONFIG)
        await loop_turns(turns)
        await updater.stop()
    await load
    await loop_turns()

    assert not _all_pollers()


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(12))
async def test_a_load_that_is_cancelled_did_all_of_it_or_does_not_count(turns: int) -> None:
    """The connection is lost while its load begins: an older request's failure matters then."""
    updater, lists = await _updater_that_polls()
    older = asyncio.create_task(updater.get_base_policy_data())
    await loop_turns()
    reconnect = asyncio.create_task(updater.on_connect(MagicMock(), MagicMock()))
    await loop_turns()

    lists.asked[2].set_result(_config("newer"))
    await loop_turns(turns)
    reconnect.cancel()
    await loop_turns()
    lists.asked[1].set_exception(OSError("server down"))
    [outcome] = await asyncio.gather(older, return_exceptions=True)

    is_loaded = "https://data.example/newer" in _fetched(updater)
    assert is_loaded == (outcome is None)
    assert is_loaded or isinstance(outcome, OSError)
    await updater.stop()


def _certificate_refused() -> aiohttp.ClientConnectorCertificateError:
    key = MagicMock(host="opal.example", port=443, ssl=True)
    return aiohttp.ClientConnectorCertificateError(key, ssl.SSLCertVerificationError("expired"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "level"),
    [
        pytest.param(aiohttp.ServerDisconnectedError(), "WARNING", id="server-went-away"),
        pytest.param(ValueError("not a config"), "ERROR", id="a-fault"),
        pytest.param(_certificate_refused(), "ERROR", id="a-tls-failure-is-a-fault"),
    ],
)
async def test_a_config_fetch_that_lost_the_server_is_one_warning(
    error: Exception, level: str
) -> None:
    """One line for a server that went away; a fault is an ERROR with its traceback."""
    updater = _updater()
    updater.get_policy_data_config = AsyncMock(side_effect=error)
    with capture_logs() as logs, pytest.raises(type(error)):
        await updater.get_base_policy_data()

    records = [json.loads(line)["record"] for line in logs.serialized]
    failed = [r for r in records if r["message"].startswith("Failed to load data sources config")]
    assert [r["level"]["name"] for r in failed] == [level]
    assert (failed[0]["exception"] is not None) is (level == "ERROR")
