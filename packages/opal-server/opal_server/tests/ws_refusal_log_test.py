"""The server logs each ``/ws`` handshake and call it refuses, and no peer fills the log with them.

A refusal is a WARNING (an ERROR for a token that is not valid, and for an update too big for the
backbone) that says what was refused and what to change. It comes once a minute for a reason and a
token, or an address when there is no valid token: each refusal ends the connection, and a refused
client may connect again many times a second. The refusals between log at DEBUG. The RPC
library's own line for each connection it closes with a refusal is limited the same way.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

import pytest
import websockets
from fastapi_websocket_pubsub import ALL_TOPICS
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest
from opal_common.authentication.types import JWTClaims
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.utils import get_authorization_header
from opal_server import ws_refusals
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.tests.git_clone import ManualClock, TimeWith
from opal_server.tests.scoped_topic_subscriptions_test import (
    TIMEOUT,
    _app,
    _log_as_a_running_server,
    _pubsub,
    _serving,
    _token,
)
from opal_server.tests.ws_refusal_reasons_test import REFUSED, Refused
from websockets.asyncio.client import ClientConnection
from websockets.typing import Origin

PURGE_CHANNEL = opal_server_config.SCOPES_PURGE_CHANNEL
PERMITTED = {"peer_type": "datasource", "permitted_topics": ["policy_data", PURGE_CHANNEL]}
DATASOURCE = {"peer_type": "datasource"}
LIBRARY_REFUSAL = "RPC connection refused"


@pytest.fixture(autouse=True)
def running_server_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refusals close the connection, as in a running server."""
    _log_as_a_running_server(monkeypatch)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock by which the server remembers the refusals it logged."""
    clock = ManualClock()
    monkeypatch.setattr(ws_refusals, "time", TimeWith(clock))
    return clock


@asynccontextmanager
async def _connected(host: str, token: str, query: str = "") -> AsyncGenerator[ClientConnection]:
    async with websockets.connect(
        f"ws://{host}/ws{query}", additional_headers=[get_authorization_header(token)]
    ) as peer:
        yield peer


async def _call(
    peer: ClientConnection, method: str, topics: list[str], **arguments: object
) -> None:
    call = RpcRequest(method=method, arguments={"topics": topics, **arguments}, call_id="1")
    await peer.send(RpcMessage(request=call).model_dump_json())


async def _refused(peer: ClientConnection, method: str, topics: list[str]) -> None:
    """Make a call that the server refuses, and wait until it has closed the connection."""
    await _call(peer, method, topics, **({"data": {}} if method == "publish" else {}))
    await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    assert peer.close_code == 1008


def _library_levels(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The level of each line the RPC library logged for a connection it refused."""
    return [r.levelname for r in caplog.records if r.getMessage().startswith(LIBRARY_REFUSAL)]


def _levels(logs: CapturedRecords) -> list[str]:
    """The level of each refusal that the server's own modules logged."""
    modules = ("opal_server.pubsub", "opal_server.data.data_update_publisher")
    return [
        line["level"].name
        for line in logs.emitted
        if line["name"] in modules and "refused" in line["message"].lower()
    ]


async def _levels_of(pubsub: PubSub, calls: Sequence[tuple[str, Refused]]) -> list[str]:
    """The level of each of ``calls``, a token and its refused call, each on its own connection."""
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            for token, refused in calls:
                async with _connected(host, token) as peer:
                    await peer.send(refused.message())
                    await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    return _levels(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", REFUSED.values(), ids=REFUSED.keys())
async def test_a_client_that_connects_again_at_once_logs_one_warning_a_minute(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    clock: ManualClock,
    refused: Refused,
) -> None:
    """As a 0.9 client does. Another token's refusal is a WARNING of its own.

    The RPC library's line for each of those connections is limited the same way.
    """
    caplog.set_level(logging.DEBUG, logger=ws_refusals.RPC_CHANNEL_LOGGER_NAME)
    pubsub = refused.server(monkeypatch)
    token = _token(**refused.claims)
    again = [(token, refused)]

    at_once = await _levels_of(pubsub, again * 3)
    clock.now += 59
    within_the_minute = await _levels_of(pubsub, again)
    clock.now += 1
    after_it = await _levels_of(pubsub, again * 2)
    of_another_token = await _levels_of(pubsub, [(_token(**refused.claims), refused)])

    assert at_once == [refused.level, "DEBUG", "DEBUG"]
    assert within_the_minute == ["DEBUG"]
    assert after_it == [refused.level, "DEBUG"]
    assert of_another_token == [refused.level]
    warning_then_debug = ["WARNING", "DEBUG", "DEBUG", "DEBUG", "WARNING", "DEBUG"]
    assert _library_levels(caplog) == [*warning_then_debug, "WARNING"]
    # nor do the pub/sub libraries log them
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []


LONG_TOPIC = REFUSED["a long topic"]
LARGE_PUBLISH = REFUSED["publish too large for a client"]
LARGE_UPDATE = REFUSED["update too large"]
TOO_BIG_FOR_THE_BACKBONE = REFUSED["update too large for the backbone"]
MANY_TOPICS = REFUSED["too many topics in a call"]
MANY_TOPICS_HELD = REFUSED["too many topics held"]
NO_LIST = REFUSED["topics that are no list"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "calls",
    [
        [replace(LONG_TOPIC, topics=["t" * length]) for length in (6, 7, 8)],
        [replace(LARGE_PUBLISH, data="x" * size) for size in (101, 102, 103)],
        [replace(LARGE_UPDATE, data="x" * size) for size in (101, 102, 103)],
        [replace(TOO_BIG_FOR_THE_BACKBONE, data="x" * size) for size in (8001, 8002, 8003)],
        [replace(MANY_TOPICS, topics=[f"t{n}" for n in range(count)]) for count in (2, 3, 4)],
        [replace(MANY_TOPICS_HELD, topics=[f"t{n}" for n in range(count)]) for count in (2, 3, 4)],
        [replace(NO_LIST, topics=topics) for topics in ({"t": 1}, 1, [1])],
    ],
    ids=[
        "topic lengths",
        "publish sizes",
        "update sizes",
        "broadcast sizes",
        "topics in a call",
        "topics held",
        "kinds of topics",
    ],
)
async def test_what_the_peer_sends_makes_no_new_reason(
    monkeypatch: pytest.MonkeyPatch, calls: list[Refused]
) -> None:
    """Else a peer could fill the log, and the server's memory, with a new number in each call."""
    token = _token(**calls[0].claims)

    levels = await _levels_of(calls[0].server(monkeypatch), [(token, call) for call in calls])

    assert levels == [calls[0].level, "DEBUG", "DEBUG"]


@pytest.mark.asyncio
async def test_each_reason_has_a_warning_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Such as the two limits of a peer's topics, whose lines read alike."""
    in_a_call = replace(MANY_TOPICS, method="subscribe", topics=["a", "b", "c"])
    held = replace(MANY_TOPICS_HELD, topics=["a", "b"])
    monkeypatch.setattr(opal_server_config, "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE", 2)
    pubsub = held.server(monkeypatch)
    token = _token(**held.claims)

    levels = await _levels_of(pubsub, [(token, in_a_call), (token, held), (token, in_a_call)])

    assert levels == ["WARNING", "WARNING", "DEBUG"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["subscribe", "publish"])
@pytest.mark.parametrize(
    ("claims", "topics", "refused", "why"),
    [
        (PERMITTED, ["policy_data", "other"], "['other']", "permitted_topics"),
        (DATASOURCE, ["policy_data", PURGE_CHANNEL], f"['{PURGE_CHANNEL}']", "only opal-server"),
        (DATASOURCE, [ALL_TOPICS], f"['{ALL_TOPICS}']", "only opal-server"),
    ],
    ids=["outside permitted_topics", "the purge channel", "all topics"],
)
async def test_a_refused_topic_is_a_warning_that_says_what_why_and_who(
    method: str, claims: JWTClaims, topics: list[str], refused: str, why: str
) -> None:
    token = _token(**claims)
    query = f"?__opal_client_id=client-1&token={token}"

    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host, _connected(host, token, query) as peer:
            await _refused(peer, method, topics)

    [line] = starting_with(logs.emitted, "Refused a pub/sub call")
    assert line["level"].name == "WARNING"
    assert f"on topics {refused}" in line["message"]
    assert why in line["message"]
    assert "'client-1'" in line["message"]
    # not the test's own client, whose DEBUG line of its request may be captured too
    server_lines = [r for r in logs.emitted if r["name"].startswith("opal_server")]
    assert not [record for record in server_lines if token in record["message"]]


@pytest.mark.asyncio
async def test_a_client_that_gives_no_id_is_named_by_its_address() -> None:
    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host, _connected(host, _token(**PERMITTED)) as peer:
            port = peer.local_address[1]
            await _refused(peer, "subscribe", ["other"])

    [line] = starting_with(logs.emitted, "Refused a pub/sub call")
    assert f"'host:127.0.0.1:{port}'" in line["message"]


@pytest.mark.asyncio
async def test_long_topics_and_a_long_client_id_are_cut() -> None:
    query = "?__opal_client_id=" + "c" * 2000
    topics = [f"{number}{'t' * 400}" for number in range(50)]

    with capture_records() as logs:
        async with (
            _serving(_app(_pubsub())) as host,
            _connected(host, _token(**PERMITTED), query) as peer,
        ):
            await _refused(peer, "subscribe", topics)

    [line] = starting_with(logs.emitted, "Refused a pub/sub call")
    assert "(the first 10 of 50)" in line["message"]
    assert len(line["message"]) < 2000


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["[]", '"text"', '{"request": {"arguments": 5}}'])
async def test_a_message_that_is_no_rpc_message_ends_the_connection(
    message: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The RPC library refuses it: a WARNING for the peer's first connection it ends, then DEBUG.

    Each line says that the next ones log at DEBUG. A second server in the process, as
    several in one test, does not limit the line twice.
    """
    caplog.set_level(logging.DEBUG, logger=ws_refusals.RPC_CHANNEL_LOGGER_NAME)
    token = _token(**DATASOURCE)
    _pubsub()

    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host:
            for _ in range(2):
                async with _connected(host, token) as peer:
                    await peer.send(message)
                    await asyncio.wait_for(peer.wait_closed(), TIMEOUT)

    assert (peer.close_code, peer.close_reason) == (1008, "a message is not an RPC message")
    assert _levels(logs) == []
    assert _library_levels(caplog) == ["WARNING", "DEBUG"]
    lines = [r.getMessage() for r in caplog.records]
    refusals = [line for line in lines if line.startswith(LIBRARY_REFUSAL)]
    assert all(line.endswith("seconds log at DEBUG.") for line in refusals), refusals


def test_outside_a_ws_connection_the_library_line_is_left_as_it_is() -> None:
    """As on an opal-client's connection to the server, in a process that serves ``/ws`` too."""
    line = f"{LIBRARY_REFUSAL} (1008): 'a reason'"
    record = logging.LogRecord(
        ws_refusals.RPC_CHANNEL_LOGGER_NAME, logging.WARNING, __file__, 1, line, None, None
    )

    assert ws_refusals.LibraryRefusalLimit().filter(record) is True

    assert (record.levelname, record.getMessage()) == ("WARNING", line)


@dataclass
class Handshake:
    """A connection that the server refuses before it is accepted."""

    #: What the log line says of it.
    logged: str
    level: str = "ERROR"
    #: None for no token.
    token: str | None = None
    origin: str | None = None
    #: The peer's address, as a proxy on the server's machine gives it.
    address: str = "192.0.2.1"

    async def refused_by(self, host: str) -> None:
        """Try to connect; the server must refuse it."""
        headers = [("X-Forwarded-For", self.address)]
        if self.token is not None:
            headers.append(get_authorization_header(self.token))
        origin = None if self.origin is None else Origin(self.origin)
        with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
            await websockets.connect(f"ws://{host}/ws", additional_headers=headers, origin=origin)
        assert refused.value.response.status_code == 403


NO_TOKEN = Handshake("access token was not provided")
BAD_TOKEN = Handshake("Could not decode access token", token="not-a-token")
BAD_ORIGIN = Handshake(
    "'https://other.example'",
    "WARNING",
    token=_token(**DATASOURCE),
    origin="https://other.example",
)
HANDSHAKES = {
    "no token": NO_TOKEN,
    "a bad token": BAD_TOKEN,
    "a listener token": Handshake(
        "a listener token", "WARNING", token=_token(peer_type="listener")
    ),
    "an origin that is not allowed": BAD_ORIGIN,
}


@pytest.fixture
def origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "WS_ALLOWED_ORIGINS", ["https://admin.example.com"])


async def _levels_of_refused(pubsub: PubSub, handshakes: Sequence[Handshake]) -> list[str]:
    """The level of the one line that the server logs for each of ``handshakes``."""
    with capture_records() as logs:
        async with _serving(_app(pubsub)) as host:
            for handshake in handshakes:
                await handshake.refused_by(host)
    lines = [
        line
        for line in logs.emitted
        if line["name"].startswith("opal_") and line["level"].name != "INFO"
    ]
    for handshake, line in zip(handshakes, lines, strict=True):
        assert handshake.logged in line["message"]
        assert handshake.address in line["message"]
    return [line["level"].name for line in lines]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origins")
@pytest.mark.parametrize("handshake", HANDSHAKES.values(), ids=HANDSHAKES.keys())
async def test_a_client_refused_at_each_handshake_is_logged_once_a_minute(
    clock: ManualClock, handshake: Handshake
) -> None:
    pubsub = _pubsub()

    at_once = await _levels_of_refused(pubsub, [handshake] * 3)
    clock.now += 60
    after_a_minute = await _levels_of_refused(pubsub, [handshake])

    assert at_once == [handshake.level, "DEBUG", "DEBUG"]
    assert after_a_minute == [handshake.level]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origins")
async def test_each_refused_address_and_each_reason_is_logged() -> None:
    elsewhere = replace(NO_TOKEN, address="192.0.2.2")

    levels = await _levels_of_refused(_pubsub(), [NO_TOKEN, BAD_TOKEN, elsewhere, BAD_ORIGIN])

    assert levels == ["ERROR", "ERROR", "ERROR", "WARNING"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origins")
@pytest.mark.parametrize(
    "handshakes",
    [
        [replace(BAD_TOKEN, token=token) for token in ("a", "b", "c")],
        [
            replace(BAD_ORIGIN, origin=f"https://{site}.example", logged=site)
            for site in ("a", "b", "c")
        ],
    ],
    ids=["tokens", "origins"],
)
async def test_what_a_refused_handshake_sends_makes_no_new_line(
    handshakes: list[Handshake],
) -> None:
    levels = await _levels_of_refused(_pubsub(), handshakes)

    assert levels == [handshakes[0].level, "DEBUG", "DEBUG"]


@pytest.mark.asyncio
async def test_many_addresses_fill_neither_the_log_nor_the_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a caller can name any address to a server that trusts every proxy.

    Past the limit the addresses share one line a minute for each reason.
    """
    monkeypatch.setattr(ws_refusals, "_MAX_REMEMBERED", 2)
    pubsub = _pubsub()
    addresses = [f"192.0.2.{number}" for number in range(5)]

    levels = await _levels_of_refused(
        pubsub,
        [
            *(replace(NO_TOKEN, address=address) for address in addresses),
            replace(BAD_TOKEN, address=addresses[0]),
        ],
    )

    assert levels == ["ERROR", "ERROR", "ERROR", "DEBUG", "DEBUG", "ERROR"]
    assert len(pubsub._refusals_of_peers) == 4


@pytest.mark.asyncio
async def test_a_permitted_topic_is_not_logged() -> None:
    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host, _connected(host, _token(**PERMITTED)) as peer:
            await _call(peer, "subscribe", ["policy_data"])
            answer = RpcMessage.model_validate_json(await asyncio.wait_for(peer.recv(), TIMEOUT))

    assert answer.response is not None
    assert answer.response.result is True
    assert _levels(logs) == []
