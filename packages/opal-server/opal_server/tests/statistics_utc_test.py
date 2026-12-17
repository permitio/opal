"""The server statistics' clock: another worker's keepalive keeps it in this
worker's server list until the keepalive timeout passes, and the uptime reports
when this worker started, in naive UTC as it always has.

Each test runs with the process's local time five hours east, then west, of
UTC (``local_time_off_utc``): a keepalive stamped by the local clock and
checked against the UTC clock is then five hours off, one way or the other.
"""

import time
from datetime import UTC, datetime

import pytest
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.statistics import OpalStatistics


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    """The time of day the statistics read.

    It stands still until the test moves ``seconds``, the time since the epoch, on.
    """

    class _Clock(datetime):
        seconds = time.time()

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cls.seconds, tz)

    monkeypatch.setattr(statistics, "datetime", _Clock)
    return _Clock


@pytest.mark.asyncio
@pytest.mark.usefixtures("local_time_off_utc", "clock")
async def test_a_worker_just_heard_from_stays_listed() -> None:
    stats = OpalStatistics(endpoint=None)

    await stats._receive_other_worker_keepalive_message(None, {"worker_id": "other"})
    await stats._expire_old_servers()

    assert "other" in stats.state.servers


@pytest.mark.asyncio
@pytest.mark.usefixtures("local_time_off_utc")
async def test_a_worker_not_heard_from_within_the_timeout_is_dropped(clock) -> None:
    stats = OpalStatistics(endpoint=None)

    await stats._receive_other_worker_keepalive_message(None, {"worker_id": "other"})
    clock.seconds += opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT + 1
    await stats._expire_old_servers()

    assert stats.state.servers == {stats._worker_id}


@pytest.mark.usefixtures("local_time_off_utc")
def test_the_uptime_is_naive_utc_from_the_start() -> None:
    before = datetime.now(UTC).replace(tzinfo=None)
    stats = OpalStatistics(endpoint=None)
    after = datetime.now(UTC).replace(tzinfo=None)

    assert stats.state.uptime.tzinfo is None
    assert before <= stats.state.uptime <= after
    assert stats.state_brief.uptime == stats.state.uptime
