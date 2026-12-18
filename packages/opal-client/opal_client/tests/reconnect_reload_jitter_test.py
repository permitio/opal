"""The full reload after a reconnect waits a random time first.

When an updater's connection to the server comes back (a server restart
reconnects every client at about the same time), the updater waits a
random time of up to OPAL_RECONNECT_RELOAD_JITTER_SECONDS (5 by default)
before its full reload, so the clients' reloads do not all reach the
server and the data sources at once. The first connection after the
updater starts (or is reset, as when connectivity is enabled again)
reloads at once, and 0 turns the wait off.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from opal_client import pubsub_connection
from opal_client.config import opal_client_config
from opal_client.data.updater import DataUpdater
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient

DRAWN_DELAY = 0.3


def _data_updater():
    updater = DataUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        data_sources_config_url="http://127.0.0.1:1/data/config",
        data_topics=["policy_data"],
        policy_store=MockPolicyStoreClient(),
        should_send_reports=False,
    )
    reload = AsyncMock()
    updater.get_base_policy_data = reload
    return updater, updater.on_connect, reload


def _policy_updater():
    updater = PolicyUpdater(
        token="client-token",
        pubsub_url="ws://127.0.0.1:1/ws",
        policy_store=MockPolicyStoreClient(),
    )
    reload = AsyncMock()
    updater.trigger_update_policy = reload
    return updater, updater._on_connect, reload


UPDATERS = pytest.mark.parametrize(
    "make_updater", [_data_updater, _policy_updater], ids=["data", "policy"]
)


@pytest.fixture
def drawn_delays(monkeypatch):
    """Records each random draw and returns DRAWN_DELAY for it."""
    draws = []

    def uniform(low, high):
        draws.append((low, high))
        return DRAWN_DELAY

    monkeypatch.setattr(pubsub_connection.random, "uniform", uniform)
    return draws


async def _connect(on_connect) -> float:
    started = time.monotonic()
    await on_connect(MagicMock(), MagicMock())
    return time.monotonic() - started


@pytest.mark.asyncio
@UPDATERS
async def test_a_reconnect_reloads_after_a_random_wait(make_updater, drawn_delays):
    updater, on_connect, reload = make_updater()

    first = await _connect(on_connect)
    assert reload.await_count == 1
    assert first < DRAWN_DELAY
    assert drawn_delays == []

    second = await _connect(on_connect)
    assert reload.await_count == 2
    assert second >= DRAWN_DELAY
    assert drawn_delays == [(0, opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS)]


@pytest.mark.asyncio
@UPDATERS
async def test_the_first_connect_after_a_reset_reloads_at_once(
    make_updater, drawn_delays
):
    updater, on_connect, reload = make_updater()
    await _connect(on_connect)

    updater.reset()
    elapsed = await _connect(on_connect)

    assert reload.await_count == 2
    assert elapsed < DRAWN_DELAY
    assert drawn_delays == []


@pytest.mark.asyncio
async def test_multi_source_connects_force_full_policy_refresh(monkeypatch):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0)
    updater, on_connect, reload = _policy_updater()
    updater._multi_source = True

    await _connect(on_connect)
    await _connect(on_connect)

    reload.assert_has_awaits(
        [call(force_full_update=True), call(force_full_update=True)]
    )


@pytest.mark.asyncio
@UPDATERS
async def test_zero_turns_the_wait_off(make_updater, drawn_delays, monkeypatch):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 0)
    updater, on_connect, reload = make_updater()

    await _connect(on_connect)
    elapsed = await _connect(on_connect)

    assert reload.await_count == 2
    assert elapsed < DRAWN_DELAY
    assert drawn_delays == []


def test_the_default_wait_is_at_most_five_seconds():
    assert opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS == 5


@pytest.mark.asyncio
async def test_stopping_during_the_wait_cancels_the_reload(monkeypatch):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 60)
    updater, on_connect, reload = _data_updater()
    await _connect(on_connect)

    reconnect = asyncio.create_task(on_connect(MagicMock(), MagicMock()))
    await asyncio.sleep(0.1)
    reconnect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reconnect

    assert reload.await_count == 1


@pytest.mark.asyncio
@UPDATERS
async def test_stop_ends_the_wait_at_once_and_skips_the_reload(
    make_updater, monkeypatch
):
    monkeypatch.setattr(opal_client_config, "RECONNECT_RELOAD_JITTER_SECONDS", 60)
    updater, on_connect, reload = make_updater()
    await _connect(on_connect)
    reconnect = asyncio.create_task(on_connect(MagicMock(), MagicMock()))
    await asyncio.sleep(0.1)

    started = time.monotonic()
    await asyncio.wait_for(updater.stop(), timeout=5)
    done, _ = await asyncio.wait({reconnect}, timeout=1)

    assert time.monotonic() - started < 1
    assert reconnect in done
    assert reload.await_count == 1
