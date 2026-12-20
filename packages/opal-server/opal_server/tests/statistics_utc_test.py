"""The server statistics' clock keeps UTC whatever the local time zone.

Another worker's keepalive keeps it in this worker's server list until the
keepalive timeout passes, and the uptime reports when this worker started,
in naive UTC as it always has.

Each test runs with the process's local time five hours east, then west, of
UTC (``local_time_off_utc``): a keepalive stamped by the local clock and
checked against the UTC clock is then five hours off, one way or the other.
"""

import time
from datetime import UTC, datetime, tzinfo
from typing import ClassVar, override

import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.statistics import OpalStatistics
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT

# What the broadcaster hands the keepalive callback with each message.
KEEPALIVES = Subscription(
    id="keepalives",
    subscriber_id="this-worker",
    topic=opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL,
)


class _StillClock(datetime):
    """A ``datetime`` whose ``now`` is ``seconds`` since the epoch."""

    seconds: ClassVar[float]

    @override
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return cls.fromtimestamp(cls.seconds, tz)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> type[_StillClock]:
    """The time of day the statistics read.

    It stands still until the test moves ``seconds``, the time since the epoch, on.
    """

    class _Clock(_StillClock):
        seconds = time.time()

    monkeypatch.setattr(statistics, "datetime", _Clock)
    return _Clock


@pytest.mark.asyncio
@pytest.mark.usefixtures("local_time_off_utc", "clock")
async def test_a_worker_just_heard_from_stays_listed() -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    await stats._receive_other_worker_keepalive_message(KEEPALIVES, {"worker_id": "other"})
    await stats._expire_old_servers()

    assert "other" in stats.state.servers


@pytest.mark.asyncio
@pytest.mark.usefixtures("local_time_off_utc")
async def test_a_worker_not_heard_from_within_the_timeout_is_dropped(
    clock: type[_StillClock],
) -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    await stats._receive_other_worker_keepalive_message(KEEPALIVES, {"worker_id": "other"})
    clock.seconds += opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT + 1
    await stats._expire_old_servers()

    assert stats.state.servers == {stats._worker_id}


@pytest.mark.usefixtures("local_time_off_utc")
def test_the_uptime_is_naive_utc_from_the_start() -> None:
    before = datetime.now(UTC).replace(tzinfo=None)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    after = datetime.now(UTC).replace(tzinfo=None)

    assert stats.state.uptime.tzinfo is None
    assert before <= stats.state.uptime <= after
    assert stats.state_brief.uptime == stats.state.uptime
