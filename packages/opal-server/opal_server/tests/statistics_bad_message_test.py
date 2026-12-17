"""A statistics message that is not what its channel carries is refused.

With ``OPAL_STATISTICS_ENABLED`` on, each worker hands the messages of the
statistics channels to its handlers. A message is whatever its publisher
sent, and any token may publish on the add-client channel. A message that is
not a JSON object (a list, a string, null), a keepalive without a worker id,
or a remove-client message that is not a channel id, gets the handler's
WARNING and changes nothing. The WARNING says what is wrong, not what the
message held, and stays short however many problems the message has or
however long its keys are. The handler takes the next message as before,
and the publisher keeps its connection.

A client record that is kept gets an INFO line that stays short as well: it
names at most ten of the record's topics, each cut when long, and counts
them when there are more, and cuts a long client id or channel id. The
record keeps every topic and its ids whole. A record past the per-client
limit gets a WARNING that cuts them the same way.
"""

import logging
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi_websocket_pubsub.event_notifier import Subscription
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_server import statistics
from opal_server.config import opal_server_config
from opal_server.statistics import (
    ChannelStats,
    OpalStatistics,
    ServerKeepalive,
    SyncRequest,
    SyncResponse,
)
from opal_server.tests.scope_fakes import UNUSED_PUBSUB_ENDPOINT
from opal_server.tests.scoped_topic_subscriptions_test import _peer, _response, _token, _wait_for
from opal_server.tests.statistics_record_per_peer_test import (
    _serving_with_statistics,
)

if TYPE_CHECKING:
    from fastapi_websocket_pubsub import PubSubEndpoint

pytestmark = pytest.mark.filterwarnings("ignore:The `copy` method is deprecated:DeprecationWarning")

LIST = ["list-content"]
STRING = "string-content"
NOT_OBJECTS = [
    pytest.param(LIST, id="list"),
    pytest.param(STRING, id="string"),
    pytest.param(None, id="null"),
]
NOT_STRINGS = [
    pytest.param(LIST, id="list"),
    pytest.param({"rpc_id": "object-content"}, id="object"),
    pytest.param(None, id="null"),
]
CONTENT = ("list-content", "string-content", "object-content")

ADD_CLIENT = "Got invalid statistics message from client"
SYNC_REQUEST = "Got invalid statistics sync request from another server"
SYNC_RESPONSE = "Got invalid statistics sync response from another server"
KEEPALIVE = "Got invalid statistics keepalive from another server"
REMOVE_CLIENT = "Got invalid statistics remove-client message from another server"
SET_CLIENT = "Set client statistics"

# The pub/sub library logs a handler's exception here, with its traceback.
NOTIFIER_LOGGER = "fastapi_ws_rpc.pubsub.EventNotifier"

# The longest a refusal's WARNING may be, whatever the message.
WARNING_CHARS_AT_MOST = 2048
# The longest the INFO line for a kept record may be when it names ten topics
# that are each cut.
CUT_TOPICS_LINE_CHARS_AT_MOST = 2048
# The longest a record's INFO or WARNING line may be when an id is cut.
CUT_ID_LINE_CHARS_UNDER = 2000
LONG_ID_CHARS = 500_000


def _subscription(topic: str) -> Subscription:
    """What a statistics handler is handed with a message on ``topic``; it does not read it."""
    return Subscription(id=topic, subscriber_id="this-worker", topic=topic)


ON_ADD_CLIENT = _subscription(opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL)
ON_REMOVE_CLIENT = _subscription(opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL)
ON_SYNC_REQUEST = _subscription(opal_server_config.STATISTICS_WAKEUP_CHANNEL)
ON_SYNC_RESPONSE = _subscription(opal_server_config.STATISTICS_STATE_SYNC_CHANNEL)
ON_KEEPALIVE = _subscription(opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL)


class _Endpoint:
    """Records what the statistics publish."""

    def __init__(self) -> None:
        self.published: list[tuple[list[str], object]] = []

    async def publish(self, topics: list[str], data: object = None) -> None:
        self.published.append((topics, data))


def _record(number: int = 0) -> dict[str, Any]:
    return {
        "rpc_id": f"rpc-{number}",
        "client_id": f"client-{number}",
        "topics": [f"topic-{number}"],
    }


def _topics_not_strings(count: int) -> dict[str, Any]:
    """A client record with ``count`` topics that are not strings: one problem each."""
    return {**_record(), "topics": [1] * count}


def _sync_response(clients: dict[str, Any]) -> dict[str, Any]:
    return {
        "requesting_worker_id": "worker-1",
        "clients": clients,
        "rpc_id_to_client_id": {},
    }


def _rpc_ids(stats: OpalStatistics) -> list[str]:
    return [r.rpc_id for records in stats.state.clients.values() for r in records]


def _assert_refused_once(logs: CapturedRecords, prefix: str) -> None:
    """One WARNING starting with ``prefix``, which quotes no message."""
    [warning] = starting_with(logs.emitted, prefix)
    assert warning["level"].name == "WARNING"
    assert not [content for content in CONTENT if content in warning["message"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", NOT_OBJECTS)
async def test_a_client_record_that_is_not_an_object_is_refused(message: object) -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        await stats._add_client(ON_ADD_CLIENT, message)

    _assert_refused_once(logs, ADD_CLIENT)
    assert stats.state.clients == {}
    assert stats._rpc_id_to_client_id == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("message", NOT_OBJECTS)
async def test_a_sync_response_that_is_not_an_object_is_refused(message: object) -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        await stats._receive_other_worker_synced_state(ON_SYNC_RESPONSE, message)

    _assert_refused_once(logs, SYNC_RESPONSE)
    assert stats._received_sync_messages == set()
    assert not stats._synced_after_wakeup.is_set()
    assert stats.state.clients == {}


@pytest.mark.asyncio
async def test_a_sync_response_after_ones_that_are_not_objects_is_applied() -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    response = SyncResponse(
        requesting_worker_id="worker-1",
        clients={"client-0": [ChannelStats(**_record())]},
        rpc_id_to_client_id={"rpc-0": "client-0"},
    )

    for message in (LIST, STRING, None):
        await stats._receive_other_worker_synced_state(ON_SYNC_RESPONSE, message)
    await stats._receive_other_worker_synced_state(ON_SYNC_RESPONSE, response.model_dump())

    assert _rpc_ids(stats) == ["rpc-0"]
    assert stats._received_sync_messages == {"worker-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message", [*NOT_OBJECTS, pytest.param({"id": "worker-1"}, id="no-worker-id")]
)
async def test_a_keepalive_that_is_not_an_object_with_a_worker_id_is_refused(
    message: object,
) -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        await stats._receive_other_worker_keepalive_message(ON_KEEPALIVE, message)

    _assert_refused_once(logs, KEEPALIVE)
    assert stats._seen_servers == {}
    assert stats.state.servers == {stats._worker_id}


@pytest.mark.asyncio
async def test_a_keepalive_after_ones_that_are_not_objects_is_counted() -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    for message in (LIST, STRING, None, {"id": "worker-1"}):
        await stats._receive_other_worker_keepalive_message(ON_KEEPALIVE, message)
    await stats._receive_other_worker_keepalive_message(
        ON_KEEPALIVE, ServerKeepalive(worker_id="worker-1").model_dump()
    )

    assert list(stats._seen_servers) == ["worker-1"]
    assert stats.state.servers == {stats._worker_id, "worker-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("message", NOT_OBJECTS)
async def test_a_sync_request_that_is_not_an_object_is_refused(message: object) -> None:
    endpoint = _Endpoint()
    stats = OpalStatistics(cast("PubSubEndpoint", endpoint))
    await stats._add_client(ON_ADD_CLIENT, _record())

    with capture_records() as logs:
        await stats._receive_other_worker_wakeup_message(ON_SYNC_REQUEST, message)
    await stats._publish_tasks.shutdown()

    _assert_refused_once(logs, SYNC_REQUEST)
    assert endpoint.published == []


@pytest.mark.asyncio
async def test_a_sync_request_after_ones_that_are_not_objects_is_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(statistics, "MAX_TIME_TO_WAIT", statistics.MIN_TIME_TO_WAIT)
    endpoint = _Endpoint()
    stats = OpalStatistics(cast("PubSubEndpoint", endpoint))
    await stats._add_client(ON_ADD_CLIENT, _record())

    for message in (LIST, STRING, None):
        await stats._receive_other_worker_wakeup_message(ON_SYNC_REQUEST, message)
    await stats._receive_other_worker_wakeup_message(
        ON_SYNC_REQUEST, SyncRequest(requesting_worker_id="worker-1").model_dump()
    )
    await stats._publish_tasks.shutdown()

    [(topics, data)] = endpoint.published
    assert topics == [opal_server_config.STATISTICS_STATE_SYNC_CHANNEL]
    assert isinstance(data, dict)
    assert SyncResponse(**data).requesting_worker_id == "worker-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", NOT_STRINGS)
async def test_a_remove_client_message_that_is_not_a_string_is_refused(message: object) -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    await stats._add_client(ON_ADD_CLIENT, _record())

    with capture_records() as logs:
        await stats._sync_remove_client(ON_REMOVE_CLIENT, message)

    _assert_refused_once(logs, REMOVE_CLIENT)
    assert _rpc_ids(stats) == ["rpc-0"]


@pytest.mark.asyncio
async def test_a_remove_client_message_after_ones_that_are_not_strings_removes() -> None:
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    await stats._add_client(ON_ADD_CLIENT, _record())

    for message in (LIST, {"rpc_id": "rpc-0"}, None):
        await stats._sync_remove_client(ON_REMOVE_CLIENT, message)
    await stats._sync_remove_client(ON_REMOVE_CLIENT, "rpc-0")

    assert stats.state.clients == {}
    assert stats._rpc_id_to_client_id == {}


@pytest.mark.asyncio
async def test_a_peer_that_publishes_records_that_are_not_objects_keeps_going(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A peer's records that are not objects are refused, and its connection is kept.

    Through the server's real ``/ws``: each record that is not an object
    gets the WARNING, the pub/sub library logs no handler failure, and the
    peer's connection and its next record are taken as before.
    """
    monkeypatch.setattr(logging.getLogger(NOTIFIER_LOGGER), "disabled", False)
    channel = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
    async with (
        _serving_with_statistics(monkeypatch) as (host, _pubsub, stats),
        _peer(host, _token(peer_type="client")) as peer,
    ):
        with (
            capture_records() as logs,
            caplog.at_level(logging.DEBUG, logger=NOTIFIER_LOGGER),
        ):
            answers = [
                _response(await peer.client.publish([channel], message)).result
                for message in (LIST, STRING, None, _record())
            ]
            await _wait_for(lambda: _rpc_ids(stats))
            kept = list(stats.state.clients)

    assert answers == [True, True, True, True]
    assert kept == ["client-0"]
    failures = [
        (record.levelname, record.getMessage(), repr(record.exc_info[1]))
        for record in caplog.records
        if record.name == NOTIFIER_LOGGER
        and record.exc_info is not None
        and record.exc_info is not False
    ]
    assert failures == []
    warnings = starting_with(logs.emitted, ADD_CLIENT)
    assert [w["level"].name for w in warnings] == ["WARNING"] * 3
    assert not [w for w in warnings for c in CONTENT if c in w["message"]]


@pytest.mark.asyncio
async def test_a_refusal_lists_its_problems_up_to_five() -> None:
    """Five problems are each named, where and how; six are only counted."""
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        await stats._add_client(ON_ADD_CLIENT, _topics_not_strings(5))
        await stats._add_client(ON_ADD_CLIENT, _topics_not_strings(6))

    five, six = (w["message"] for w in starting_with(logs.emitted, ADD_CLIENT))
    assert "5 validation errors for ChannelStats: " in five
    assert [five.count(f"topics.{i}: Input should be a valid string") for i in range(5)] == [1] * 5
    assert "6 validation errors for ChannelStats" in six
    assert "topics." not in six
    assert stats.state.clients == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clients", "expected"),
    [
        pytest.param(
            {"k" * 100_000: [1]},
            [
                "1 validation error for SyncResponse: clients.kkk",
                "Input should be a valid dictionary",
            ],
            id="one-problem",
        ),
        pytest.param(
            {"k" * 1_000: [1] * 1_000},
            ["1000 validation errors for SyncResponse"],
            id="many-problems",
        ),
    ],
)
async def test_a_sync_response_with_long_keys_is_refused_in_a_short_warning(
    clients: dict[str, list[int]], expected: list[str]
) -> None:
    """A problem's place holds the message's own dict keys, so it is cut.

    A problem's place holds the message's own dict keys, so it is cut; one
    problem is still named, where and how.
    """
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        await stats._receive_other_worker_synced_state(ON_SYNC_RESPONSE, _sync_response(clients))

    [warning] = starting_with(logs.emitted, SYNC_RESPONSE)
    assert warning["level"].name == "WARNING"
    assert len(warning["message"]) <= WARNING_CHARS_AT_MOST
    assert [text for text in expected if text not in warning["message"]] == []
    assert stats._received_sync_messages == set()
    assert stats.state.clients == {}


@pytest.mark.asyncio
async def test_a_peer_that_publishes_a_record_with_many_problems_gets_a_short_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record with many problems gets one short WARNING, and the next record is kept.

    Through the server's real ``/ws``, with a client's token: a record
    with 400000 topics that are not strings, under the publish limit, gets
    one WARNING that counts its problems, and the peer's next record is
    kept.
    """
    channel = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
    async with (
        _serving_with_statistics(monkeypatch) as (host, _pubsub, stats),
        _peer(host, _token(peer_type="client")) as peer,
    ):
        with capture_records() as logs:
            answers = [
                _response(await peer.client.publish([channel], message)).result
                for message in (_topics_not_strings(400_000), _record())
            ]
            await _wait_for(lambda: _rpc_ids(stats) and starting_with(logs.emitted, ADD_CLIENT))
            kept = list(stats.state.clients)

    assert answers == [True, True]
    assert kept == ["client-0"]
    [warning] = starting_with(logs.emitted, ADD_CLIENT)
    assert warning["level"].name == "WARNING"
    assert len(warning["message"]) <= WARNING_CHARS_AT_MOST
    assert "400000 validation errors for ChannelStats" in warning["message"]


def _topics(count: int) -> list[str]:
    return [f"topic-{i}" for i in range(count)]


async def _line_for(record: dict[str, Any]) -> dict[str, Any]:
    """The one INFO line that a kept ``record`` gets.

    As a sink at the deployed level receives it.
    """
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)

    with capture_records() as logs:
        await stats._add_client(ON_ADD_CLIENT, record)

    [kept] = stats.state.clients[record["client_id"]]
    assert kept == ChannelStats(**record)
    [line] = starting_with(logs.deployed, SET_CLIENT)
    assert line["level"].name == "INFO"
    return line


async def _set_client_line(topics: list[str]) -> dict[str, Any]:
    """The one INFO line that a kept record with ``topics`` gets."""
    return await _line_for({**_record(), "topics": topics})


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 10])
async def test_a_kept_record_with_at_most_ten_topics_is_logged_with_each(count: int) -> None:
    line = await _set_client_line(_topics(count))

    assert [t for t in _topics(count) if t not in line["message"]] == []
    assert "the first" not in line["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [11, 10_000])
async def test_a_kept_record_with_more_topics_is_logged_with_ten_and_their_count(
    count: int,
) -> None:
    """The line, and the fields a serializing sink writes, stay under 1000 characters.

    The line, and the fields a serializing sink writes beside it
    (``OPAL_LOG_SERIALIZE``), stay under 1000 characters.
    """
    line = await _set_client_line(_topics(count))

    message = line["message"]
    assert len(message) < 1000
    assert f"(the first 10 of {count})" in message
    assert [f"topic-{i}" in message for i in range(11)] == [True] * 10 + [False]
    assert len(repr(line["extra"])) < 1000


@pytest.mark.asyncio
async def test_a_kept_record_with_long_topics_is_logged_with_each_cut() -> None:
    """Each of ten topics of 100000 characters is logged cut to its first 100.

    Ten topics of 100000 characters each: each is named by its first 100
    characters and its length.
    """
    line = await _set_client_line([str(i) * 100_000 for i in range(10)])

    message = line["message"]
    assert len(message) <= CUT_TOPICS_LINE_CHARS_AT_MOST
    assert message.count("...(100000 chars)") == 10
    assert len(repr(line["extra"])) <= CUT_TOPICS_LINE_CHARS_AT_MOST


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["client_id", "rpc_id"])
async def test_a_kept_record_with_a_long_id_is_logged_with_it_cut(field: str) -> None:
    """A client id or channel id of 500000 characters is logged cut to its first 100.

    A client id or channel id of 500000 characters is named by its first
    100 characters and its length, in the line and in the fields a
    serializing sink writes beside it (``OPAL_LOG_SERIALIZE``).
    """
    line = await _line_for({**_record(), field: "i" * LONG_ID_CHARS})

    assert len(line["message"]) < CUT_ID_LINE_CHARS_UNDER
    assert f"...({LONG_ID_CHARS} chars)" in line["message"]
    assert len(repr(line["extra"])) < CUT_ID_LINE_CHARS_UNDER


@pytest.mark.asyncio
async def test_a_record_past_the_per_client_limit_gets_a_short_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It names the setting, and cuts the client id and the channel id."""
    monkeypatch.setattr(opal_server_config, "MAX_CHANNELS_PER_CLIENT", 1)
    stats = OpalStatistics(endpoint=UNUSED_PUBSUB_ENDPOINT)
    client_id = "c" * LONG_ID_CHARS

    with capture_records() as logs:
        for number in range(2):
            rpc_id = str(number) * LONG_ID_CHARS
            record = {**_record(number), "client_id": client_id, "rpc_id": rpc_id}
            await stats._add_client(ON_ADD_CLIENT, record)

    [warning] = [w for w in logs.deployed if w["level"].name == "WARNING"]
    assert "OPAL_MAX_CHANNELS_PER_CLIENT" in warning["message"]
    assert warning["message"].count(f"...({LONG_ID_CHARS} chars)") == 2
    assert len(warning["message"]) < CUT_ID_LINE_CHARS_UNDER
    assert len(repr(warning["extra"])) < CUT_ID_LINE_CHARS_UNDER
    assert len(stats.state.clients[client_id]) == 1
