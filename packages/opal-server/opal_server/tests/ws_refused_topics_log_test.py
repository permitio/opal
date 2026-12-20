"""The server logs a WARNING when it refuses a ``/ws`` peer a topic its token may not name.

That is a topic outside the token's ``permitted_topics`` claim, or the scope purge channel, which no
peer may use. The WARNING names the topics, the reason and the client, and comes at most once for a
connection and a reason, and once a minute for a token and a reason: a refused client may call
again, or connect again, many times a second. The refusals between log at DEBUG.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
import websockets
from fastapi_websocket_pubsub import ALL_TOPICS
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest
from opal_common.authentication.types import JWTClaims
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.utils import get_authorization_header
from opal_server import pubsub as pubsub_module
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import (
    TIMEOUT,
    _app,
    _log_as_a_running_server,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)
from websockets.asyncio.client import ClientConnection

PURGE_CHANNEL = opal_server_config.SCOPES_PURGE_CHANNEL
PERMITTED = {"peer_type": "datasource", "permitted_topics": ["policy_data", PURGE_CHANNEL]}
DATASOURCE = {"peer_type": "datasource"}


@pytest.fixture(autouse=True)
def running_server_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refusals close the connection, as in a running server."""
    _log_as_a_running_server(monkeypatch)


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


def _levels(logs: CapturedRecords) -> list[str]:
    """The level of each refusal logged."""
    return [line["level"].name for line in starting_with(logs.emitted, "Refused a pub/sub call")]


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
    assert not [record for record in logs.emitted if token in record["message"]]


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
async def test_a_connection_gets_one_warning_for_each_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when each refusal comes over a minute after the one before.

    A publish that does not wait is refused once the call has been answered, so the connection
    stays open and the client can go on.
    """
    monkeypatch.setattr(pubsub_module, "_REFUSED_TOKEN_MEMORY_SECONDS", 0)

    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host, _connected(host, _token(**PERMITTED)) as peer:
            for calls, topic in enumerate(["other", "another", PURGE_CHANNEL, PURGE_CHANNEL], 1):
                await _call(peer, "publish", [topic], data={}, sync=False)
                await _wait_for(lambda calls=calls: len(_levels(logs)) == calls)

    assert _levels(logs) == ["WARNING", "DEBUG", "WARNING", "DEBUG"]


@pytest.mark.asyncio
async def test_a_client_that_connects_again_at_once_gets_no_second_warning() -> None:
    """As a 0.9 client does; another token's refusal is a WARNING of its own."""
    token = _token(**PERMITTED)

    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host:
            for used in [token, token, token, _token(**PERMITTED)]:
                async with _connected(host, used) as peer:
                    await _refused(peer, "subscribe", ["other"])

    assert _levels(logs) == ["WARNING", "DEBUG", "DEBUG", "WARNING"]


@pytest.mark.asyncio
async def test_a_permitted_topic_is_not_logged() -> None:
    with capture_records() as logs:
        async with _serving(_app(_pubsub())) as host, _connected(host, _token(**PERMITTED)) as peer:
            await _call(peer, "subscribe", ["policy_data"])
            answer = RpcMessage.model_validate_json(await asyncio.wait_for(peer.recv(), TIMEOUT))

    assert answer.response is not None
    assert answer.response.result is True
    assert _levels(logs) == []
