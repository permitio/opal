"""Which broadcasts the replay buffer keeps, and how much of them.

A server shares each publish with the other workers through the
backbone. When that fails because the backbone cannot be reached (its
connection is lost or refused, or it does not answer in time), the
broadcaster keeps the broadcast and replays it once the backbone is
back. A broadcast the backbone refuses for any other reason, such as
Postgres refusing a NOTIFY payload of 8000 bytes or more, would be
refused again on every replay: it is dropped, with a WARNING naming its
topic and its size but not its data.

The buffer holds at most BROADCAST_REPLAY_BUFFER_SIZE broadcasts and
BROADCAST_REPLAY_BUFFER_MAX_BYTES bytes of them, and drops its oldest to
stay within both. A replay goes on past a broadcast the backbone
refuses, and stops at a transport failure, keeping what it has not sent
for the next replay.

The backbone is broadcaster's in-memory backend with Postgres's NOTIFY
payload limit emulated; no Postgres is contacted.
"""

import json
from typing import TYPE_CHECKING, Protocol, cast, override

import aiokafka.errors
import asyncpg.exceptions
import pytest
import redis.exceptions
from broadcaster import Broadcast
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.pubsub_resilience import ReconnectingBroadcaster
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    _app,
    _peer,
    _pubsub,
    _serving,
    _token,
)

if TYPE_CHECKING:
    from opal_common.tests.redaction_fixtures import CapturedLogs
    from opal_server.pubsub import PubSub

# fastapi_websocket_pubsub calls pydantic's deprecated BaseModel.copy on each
# delivery: the library's code, not what these tests are about.
pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

PG_NOTIFY_MAX_PAYLOAD = 8000
# Data whose broadcast Postgres's NOTIFY refuses, and data well under that.
BIG = 10_000
SMALL = 100
# Marks the data of a broadcast, to check that no log line quotes it.
DATA_MARK = "data-that-is-never-logged"

TRANSPORT_ERRORS = [
    pytest.param(ConnectionError("backbone is down"), id="ConnectionError"),
    pytest.param(ConnectionResetError(), id="ConnectionResetError"),
    pytest.param(TimeoutError(), id="TimeoutError"),
    pytest.param(OSError("network is unreachable"), id="OSError"),
    pytest.param(
        asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed"),
        id="asyncpg ConnectionDoesNotExistError",
    ),
    pytest.param(
        asyncpg.exceptions.InterfaceError("connection is closed"),
        id="asyncpg InterfaceError",
    ),
    pytest.param(
        asyncpg.exceptions.AdminShutdownError("terminating connection"),
        id="asyncpg AdminShutdownError",
    ),
    pytest.param(
        asyncpg.exceptions.CannotConnectNowError("the database system is starting"),
        id="asyncpg CannotConnectNowError",
    ),
    pytest.param(
        asyncpg.exceptions.TooManyConnectionsError("too many clients"),
        id="asyncpg TooManyConnectionsError",
    ),
    pytest.param(
        redis.exceptions.ConnectionError("Connection closed by server."),
        id="redis ConnectionError",
    ),
    pytest.param(
        redis.exceptions.TimeoutError("Redis did not complete a PUBLISH within 10 s"),
        id="redis TimeoutError",
    ),
    pytest.param(
        redis.exceptions.BusyLoadingError("Redis is loading the dataset in memory"),
        id="redis BusyLoadingError",
    ),
    pytest.param(aiokafka.errors.KafkaConnectionError(), id="aiokafka KafkaConnectionError"),
    pytest.param(aiokafka.errors.KafkaTimeoutError(), id="aiokafka KafkaTimeoutError"),
    pytest.param(aiokafka.errors.NodeNotReadyError(), id="aiokafka NodeNotReadyError"),
    pytest.param(aiokafka.errors.RequestTimedOutError(), id="aiokafka RequestTimedOutError"),
]

REFUSALS = [
    pytest.param(
        asyncpg.exceptions.InvalidParameterValueError("payload string too long"),
        id="asyncpg InvalidParameterValueError",
    ),
    pytest.param(
        aiokafka.errors.MessageSizeTooLargeError(),
        id="aiokafka MessageSizeTooLargeError",
    ),
    pytest.param(
        redis.exceptions.ResponseError("ERR unknown command"),
        id="redis ResponseError",
    ),
    pytest.param(ValueError("bad payload"), id="ValueError"),
]


class _Backbone:
    """broadcaster's in-memory backbone, refusing what Postgres's NOTIFY refuses.

    Postgres's NOTIFY refuses a payload of 8000 bytes or more.

    With ``error`` set, a publish raises it instead of going through: every
    publish, or, with ``fail_after`` set too, every publish once that many
    have gone through.
    """

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.fail_after: int | None = None
        self.published: list[dict[str, dict[str, int]]] = []

    def channel(self, url: str) -> Broadcast:
        return _PgLikeChannel(url, self)

    def numbers(self) -> list[int]:
        """The numbers of the broadcasts that reached the backbone, in order."""
        return [note["data"]["n"] for note in self.published]


class _PgLikeChannel(Broadcast):
    def __init__(self, url: str, backbone: _Backbone) -> None:
        super().__init__(url)
        self._backbone = backbone

    @override
    async def publish(self, channel: str, message: str) -> None:
        backbone = self._backbone
        if backbone.error is not None and (
            backbone.fail_after is None or len(backbone.published) >= backbone.fail_after
        ):
            raise backbone.error
        if len(message.encode()) >= PG_NOTIFY_MAX_PAYLOAD:
            msg = "payload string too long"
            raise asyncpg.exceptions.InvalidParameterValueError(msg)
        backbone.published.append(json.loads(message))
        await super().publish(channel, message)


class _SetBounds(Protocol):
    def __call__(self, broadcasts: int = ..., max_bytes: int = ...) -> None: ...


@pytest.fixture
def bounds(monkeypatch: pytest.MonkeyPatch) -> _SetBounds:
    """Set the replay buffer's bounds for the servers a test builds."""

    def set_bounds(broadcasts: int = 10_000, max_bytes: int = 64 * 1024 * 1024) -> None:
        monkeypatch.setattr(opal_server_config, "BROADCAST_REPLAY_BUFFER_SIZE", broadcasts)
        monkeypatch.setattr(opal_server_config, "BROADCAST_REPLAY_BUFFER_MAX_BYTES", max_bytes)

    set_bounds()
    return set_bounds


def _broadcaster(pubsub: PubSub) -> ReconnectingBroadcaster:
    """The server's broadcaster, a ReconnectingBroadcaster as BROADCAST_RECONNECT_ENABLED is on."""
    broadcaster = pubsub.broadcaster
    assert isinstance(broadcaster, ReconnectingBroadcaster)
    return broadcaster


def _server(backbone: _Backbone) -> PubSub:
    pubsub = _pubsub(broadcaster_uri="memory://")
    _broadcaster(pubsub)._broadcast_type = backbone.channel
    return pubsub


def _data(number: int, size: int) -> dict[str, int | str]:
    """Data numbered ``number`` whose broadcast takes about ``size`` bytes."""
    return {"n": number, "mark": DATA_MARK, "pad": "x" * size}


async def _publish(pubsub: PubSub, number: int, size: int = SMALL, topic: str = "t") -> None:
    """Publish the way the server's own code does."""
    await pubsub.endpoint.publish([topic], _data(number, size))


def _held(pubsub: PubSub) -> list[int]:
    """The numbers of the broadcasts the replay buffer holds, oldest first."""
    return [cast("dict[str, int]", data)["n"] for _, data in _broadcaster(pubsub)._outbound_buffer]


async def _replay(pubsub: PubSub) -> None:
    await _broadcaster(pubsub)._flush_outbound_buffer()


def _lines(logs: CapturedLogs, text: str) -> list[str]:
    return [line for line in logs.text if text in line]


def _names(line: str, error: Exception) -> bool:
    """Whether ``line`` names ``error``'s class and gives its message.

    From redis-py 7.2 on, a Redis error's repr is its kind and class alone
    (``network:ConnectionError``), without the message.
    """
    return type(error).__name__ in line and str(error) in line


# --- which broadcasts are kept --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
async def test_a_broadcast_the_backbone_refuses_is_dropped_not_kept() -> None:
    backbone = _Backbone()
    pubsub = _server(backbone)
    with capture_logs() as logs:
        await _publish(pubsub, 1, BIG, topic="policy_data")
    assert _held(pubsub) == []
    assert backbone.published == []
    (line,) = _lines(logs, "Dropped a broadcast")
    assert "WARNING" in line
    assert "'policy_data'" in line
    assert "bytes" in line
    assert "payload string too long" in line
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
@pytest.mark.parametrize("error", REFUSALS)
async def test_a_broadcast_refused_for_a_reason_other_than_transport_is_dropped(
    error: Exception,
) -> None:
    backbone = _Backbone()
    backbone.error = error
    pubsub = _server(backbone)
    with capture_logs() as logs:
        await _publish(pubsub, 1)
    assert _held(pubsub) == []
    assert len(_lines(logs, "Dropped a broadcast")) == 1
    (line,) = _lines(logs, "backbone failed")
    assert _names(line, error)
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
@pytest.mark.parametrize("error", TRANSPORT_ERRORS)
async def test_a_broadcast_that_fails_for_a_transport_reason_is_kept(error: Exception) -> None:
    backbone = _Backbone()
    backbone.error = error
    pubsub = _server(backbone)
    with capture_logs() as logs:
        await _publish(pubsub, 1)
        await _publish(pubsub, 2, BIG)
    assert _held(pubsub) == [1, 2]
    assert not _lines(logs, "Dropped")
    (line,) = _lines(logs, "backbone failed")
    assert _names(line, error)
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
async def test_data_that_cannot_be_serialized_is_not_kept() -> None:
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    await pubsub.endpoint.publish(["t"], {"n": object()})
    await _publish(pubsub, 2)
    assert _held(pubsub) == [2]


# --- how much is kept -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_buffer_drops_its_oldest_to_stay_within_its_byte_bound(
    bounds: _SetBounds,
) -> None:
    # Each broadcast takes about 1,100 bytes: four fit in 5,000, five do not.
    bounds(max_bytes=5000)
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    with capture_logs() as logs:
        for number in range(10):
            await _publish(pubsub, number, 1000)
    assert _held(pubsub) == [6, 7, 8, 9]
    assert _lines(logs, "dropped 1 oldest")


@pytest.mark.asyncio
async def test_a_broadcast_bigger_than_the_byte_bound_is_not_kept(bounds: _SetBounds) -> None:
    bounds(max_bytes=5000)
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    with capture_logs() as logs:
        await _publish(pubsub, 1)
        await _publish(pubsub, 2, 6000, topic="big-topic")
    assert _held(pubsub) == [1]
    (line,) = _lines(logs, "not kept for replay")
    assert "WARNING" in line
    assert "'big-topic'" in line
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
async def test_a_byte_bound_of_0_bounds_the_buffer_by_count_only(bounds: _SetBounds) -> None:
    bounds(broadcasts=3, max_bytes=0)
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    for number in range(5):
        await _publish(pubsub, number, 100_000)
    assert _held(pubsub) == [2, 3, 4]


@pytest.mark.asyncio
async def test_the_count_bound_still_drops_the_oldest(bounds: _SetBounds) -> None:
    bounds(broadcasts=2)
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    for number in range(4):
        await _publish(pubsub, number)
    assert _held(pubsub) == [2, 3]


@pytest.mark.asyncio
async def test_what_a_failed_replay_puts_back_stays_within_the_byte_bound(
    bounds: _SetBounds,
) -> None:
    """What a replay stopped by a transport failure puts back stays within the byte bound.

    The replay puts back what it did not send, ahead of what was buffered
    meanwhile, and drops the oldest past the bound.
    """
    bounds(max_bytes=4000)
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    await _publish(pubsub, 3, 1000)
    await _publish(pubsub, 4, 1000)
    unsent: list[tuple[str, object]] = [("t", _data(1, 1000)), ("t", _data(2, 1000))]
    with capture_logs() as logs:
        await _broadcaster(pubsub)._requeue_unsent(unsent)
    assert _held(pubsub) == [2, 3, 4]
    assert _lines(logs, "dropped 1 oldest")


# --- the replay after a gap -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
async def test_the_replay_goes_on_past_a_broadcast_the_backbone_refuses() -> None:
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    await _publish(pubsub, 1)
    await _publish(pubsub, 2, BIG, topic="refused-topic")
    await _publish(pubsub, 3)
    assert _held(pubsub) == [1, 2, 3]

    backbone.error = None
    with capture_logs() as logs:
        await _replay(pubsub)
    assert backbone.numbers() == [1, 3]
    assert _held(pubsub) == []
    (line,) = _lines(logs, "Dropped a buffered broadcast")
    assert "WARNING" in line
    assert "'refused-topic'" in line
    assert "payload string too long" in line
    assert DATA_MARK not in logs.combined


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
async def test_a_transport_failure_stops_the_replay_and_keeps_the_rest() -> None:
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    for number in (1, 2, 3):
        await _publish(pubsub, number)

    backbone.fail_after = 1
    await _replay(pubsub)
    assert backbone.numbers() == [1]
    assert _held(pubsub) == [2, 3]

    backbone.error = None
    await _replay(pubsub)
    assert backbone.numbers() == [1, 2, 3]
    assert _held(pubsub) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
async def test_a_replay_past_a_refused_broadcast_still_stops_at_a_transport_failure() -> None:
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    await _publish(pubsub, 1)
    await _publish(pubsub, 2, BIG)
    await _publish(pubsub, 3)
    await _publish(pubsub, 4)

    backbone.fail_after = 2
    await _replay(pubsub)
    assert backbone.numbers() == [1, 3]
    assert _held(pubsub) == [4]


# --- what the log lines say -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["buffer off", "too big for the buffer"])
async def test_the_line_on_a_failed_broadcast_not_kept_names_the_error(
    bounds: _SetBounds, bound: str
) -> None:
    if bound == "buffer off":
        bounds(broadcasts=0)
    else:
        bounds(max_bytes=5000)
    error = redis.exceptions.ConnectionError("Connection closed by server.")
    backbone = _Backbone()
    backbone.error = error
    pubsub = _server(backbone)
    with capture_logs() as logs:
        await _publish(pubsub, 1, 6000)
    assert _held(pubsub) == []
    (line,) = _lines(logs, "backbone failed")
    assert _names(line, error)


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
@pytest.mark.parametrize("error", TRANSPORT_ERRORS + REFUSALS)
async def test_the_line_on_a_failed_replay_names_the_error_and_its_message(
    error: Exception,
) -> None:
    backbone = _Backbone()
    backbone.error = ConnectionError("backbone is down")
    pubsub = _server(backbone)
    await _publish(pubsub, 1)
    backbone.error = error
    with capture_logs() as logs:
        await _replay(pubsub)
    (line,) = _lines(logs, "Failed to replay") + _lines(logs, "Dropped a buffered broadcast")
    assert _names(line, error)


# --- end to end, on the server's /ws route --------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("bounds")
async def test_a_client_publish_the_backbone_refuses_is_not_kept() -> None:
    """A client publish that the backbone refuses for its size is not kept.

    A scoped client's publish on its own scope's topic that the backbone
    refuses for its size is not kept, while the client is connected or after it
    has gone.
    """
    backbone = _Backbone()
    pubsub = _server(backbone)
    token = _token(peer_type="client", allowed_scopes=["tenant-a"])
    async with _serving(_app(pubsub)) as host, _peer(host, token) as publisher:
        for number in range(3):
            accepted = await publisher.client.publish([A_DATA], _data(number, BIG))
            # PubSubClient.publish is typed bool, but returns the server's RpcResponse.
            assert accepted.result is True  # ty: ignore[missing-attribute]  # see above
        assert _held(pubsub) == []
    assert _held(pubsub) == []
    assert backbone.published == []


# --- configuration --------------------------------------------------------------


def test_the_byte_bound_is_64_mib_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_BROADCAST_REPLAY_BUFFER_MAX_BYTES", raising=False)
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.BROADCAST_REPLAY_BUFFER_MAX_BYTES == 64 * 1024 * 1024


def test_the_byte_bound_is_read_from_its_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPAL_BROADCAST_REPLAY_BUFFER_MAX_BYTES", "1234")
    clean = OpalServerConfig(prefix="OPAL_")
    assert clean.BROADCAST_REPLAY_BUFFER_MAX_BYTES == 1234
