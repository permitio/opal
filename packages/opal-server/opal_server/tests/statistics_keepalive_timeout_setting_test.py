"""OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT is a number of seconds above 0,
read when the settings load, and each worker sends its keepalive every half of
it, a failed round included.

It was read as a string and turned into a number at each use, in the
keepalive task, so a value that is not a number got past the start and failed
there, over and over. 0 or less, inf and nan got past the start too: 0 made
the task send keepalives without a pause. A round that failed was logged twice,
and the next round started at once.
"""

import asyncio
import os

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.statistics import OpalStatistics
from typing import Never

_KEY = "OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT"
_FAILED = "Statistics: periodic server keepalive failed"
_FAILED_ROUNDS = 3


@pytest.fixture(autouse=True)
def no_opal_environment(monkeypatch) -> None:
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)


def test_a_value_that_is_not_a_number_stops_the_settings_loading(monkeypatch) -> None:
    monkeypatch.setenv(_KEY, "twenty")

    with pytest.raises(SystemExit, match=f"{_KEY}='twenty' is not a number"):
        OpalServerConfig(prefix="OPAL_")


@pytest.mark.parametrize("value", ["0", "-1", "inf", "-inf", "nan"])
def test_a_value_that_is_not_above_0_and_finite_stops_the_settings_loading(
    monkeypatch, value
) -> None:
    monkeypatch.setenv(_KEY, value)

    with pytest.raises(SystemExit) as stopped:
        OpalServerConfig(prefix="OPAL_")

    assert str(stopped.value).startswith(
        f"Configuration error: {_KEY}={value!r} is not a finite number above 0. "
    )


@pytest.mark.parametrize(
    ("value", "seconds"), [(None, 20.0), ("20", 20.0), ("7.5", 7.5), ("1e1", 10.0)]
)
def test_the_value_is_read_as_seconds(monkeypatch, value, seconds) -> None:
    if value is not None:
        monkeypatch.setenv(_KEY, value)

    timeout = OpalServerConfig(prefix="OPAL_").STATISTICS_SERVER_KEEPALIVE_TIMEOUT

    assert type(timeout) is float
    assert timeout == seconds


class _FailingEndpoint:
    """A pub/sub endpoint whose publish fails _FAILED_ROUNDS times, then
    cancels the keepalive task as OpalStatistics.stop() would (which also ends
    a task that never sleeps).
    """

    def __init__(self, events) -> None:
        self._events = events
        self._calls = 0

    def publish(self, topics, data) -> Never:
        self._calls += 1
        if self._calls > _FAILED_ROUNDS:
            raise asyncio.CancelledError
        self._events.append("publish failed")
        msg = "the broadcaster is down"
        raise ConnectionError(msg)


@pytest.mark.asyncio
async def test_a_failed_round_is_logged_once_and_the_next_waits_the_interval(
    monkeypatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "STATISTICS_SERVER_KEEPALIVE_TIMEOUT", 20.0)
    events = []

    async def recording_sleep(delay, *args, **kwargs) -> None:
        events.append(f"sleep {delay}")

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)
    stats = OpalStatistics(endpoint=_FailingEndpoint(events))

    with capture_records() as logs:
        await stats._periodic_server_keepalive()

    assert events == ["publish failed", "sleep 10.0"] * _FAILED_ROUNDS
    failures = starting_with(logs.deployed, _FAILED)
    assert len(failures) == _FAILED_ROUNDS
    assert {record["level"].name for record in failures} == {"ERROR"}
    assert all(record["exception"] is not None for record in failures)
