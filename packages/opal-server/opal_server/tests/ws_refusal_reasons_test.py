"""A ``/ws`` peer whose call the server refuses is told why as its connection closes.

The server closes it with code 1008 and a reason of at most 123 bytes, the most a websocket close
takes, which opal-client logs. The reason names the setting or the claim to change, and never what
the peer sent.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
import websockets
from fastapi_websocket_pubsub import ALL_TOPICS
from fastapi_websocket_rpc import logger as rpc_logger
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest
from opal_common.authentication.types import JWTClaims
from opal_common.config import opal_common_config
from opal_common.utils import get_authorization_header
from opal_server import pubsub as pubsub_module
from opal_server.config import opal_server_config
from opal_server.pubsub import PubSub
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    B_DATA,
    PUBSUB_SERVER_LOGGER,
    TIMEOUT,
    _app,
    _log_as_a_running_server,
    _pubsub,
    _serving,
    _token,
)

CLIENT = {"peer_type": "client"}
SCOPED_CLIENT = {"peer_type": "client", "allowed_scopes": ["tenant-a"]}
DATASOURCE = {"peer_type": "datasource"}


@dataclass
class Refused:
    """A call the server refuses, and what the peer must be told."""

    method: str
    topics: object
    claims: JWTClaims
    told: str
    data: object = None
    settings: dict[str, Any] = field(default_factory=dict)
    #: The level the server logs it at, when it logs no such refusal at DEBUG.
    level: str = "WARNING"
    #: Whether the peer waits for its publish.
    sync: bool = True

    def message(self) -> str:
        """The call, as the peer sends it."""
        arguments = {"topics": self.topics}
        if self.method == "publish":
            arguments |= {"data": self.data, "sync": self.sync}
        call = RpcRequest(method=self.method, arguments=arguments, call_id="1")
        return RpcMessage(request=call).model_dump_json()

    def server(self, monkeypatch: pytest.MonkeyPatch) -> PubSub:
        """A server with the settings that have it refuse the call."""
        for setting, value in self.settings.items():
            if setting != "BROADCAST_URI":
                monkeypatch.setattr(opal_server_config, setting, value)
        pubsub = _pubsub()
        # Read at each publish too; set once the server is made, which would connect to it.
        if "BROADCAST_URI" in self.settings:
            monkeypatch.setattr(opal_server_config, "BROADCAST_URI", self.settings["BROADCAST_URI"])
        return pubsub


REFUSED = {
    "publish on a topic of no scope": Refused("publish", ["policy_data"], CLIENT, "datasource"),
    "publish on another scope's topic": Refused(
        "publish", [B_DATA], SCOPED_CLIENT, "OPAL_SCOPE_ID"
    ),
    "publish on its own scope's topic": Refused(
        "publish",
        [A_DATA],
        SCOPED_CLIENT,
        "OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE",
        settings={"WS_CLIENT_PUBLISH_IN_OWN_SCOPE": False},
    ),
    "publish too large for a client": Refused(
        "publish",
        [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL],
        CLIENT,
        "OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES",
        data="x" * 100,
        settings={"PUBSUB_CLIENT_MAX_PUBLISH_BYTES": 100},
    ),
    "update too large": Refused(
        "publish",
        ["policy_data"],
        DATASOURCE,
        "OPAL_DATA_UPDATE_MAX_BYTES",
        data="x" * 100,
        settings={"DATA_UPDATE_MAX_BYTES": 100},
    ),
    "update too large for the backbone": Refused(
        "publish",
        ["policy_data"],
        DATASOURCE,
        "Postgres",
        data="x" * 8000,
        settings={"BROADCAST_URI": "postgres://db.example/opal"},
        level="ERROR",
    ),
    "publish outside permitted_topics": Refused(
        "publish",
        ["policy_data"],
        {"peer_type": "datasource", "permitted_topics": ["other"]},
        "permitted_topics",
    ),
    "publish on the purge channel": Refused(
        "publish", [opal_server_config.SCOPES_PURGE_CHANNEL], DATASOURCE, "opal-server's own"
    ),
    "subscribe to a scope without the claim": Refused(
        "subscribe", [A_DATA], CLIENT, "allowed_scopes", settings={"SCOPES": True}
    ),
    "subscribe to another scope": Refused("subscribe", [B_DATA], SCOPED_CLIENT, "OPAL_SCOPE_ID"),
    "subscribe outside every scope": Refused(
        "subscribe", ["policy_data"], SCOPED_CLIENT, "OPAL_SCOPE_ID"
    ),
    "a claim that is no list": Refused(
        "subscribe", [A_DATA], {"allowed_scopes": "tenant-a"}, "allowed_scopes claim is not a list"
    ),
    "subscribe outside permitted_topics": Refused(
        "subscribe", ["policy_data"], {"permitted_topics": ["other"]}, "permitted_topics"
    ),
    "subscribe to a server topic": Refused(
        "subscribe", [opal_server_config.POLICY_REPO_WEBHOOK_TOPIC], CLIENT, "opal-server's own"
    ),
    "subscribe to the purge channel": Refused(
        "subscribe", [opal_server_config.SCOPES_PURGE_CHANNEL], DATASOURCE, "opal-server's own"
    ),
    "subscribe to every topic": Refused("subscribe", [ALL_TOPICS], DATASOURCE, "opal-server's own"),
    "topics that are no list": Refused("subscribe", {"policy_data": 1}, CLIENT, "list of strings"),
    "a long topic": Refused(
        "subscribe",
        ["policy_data"],
        CLIENT,
        "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH",
        settings={"PUBSUB_CLIENT_MAX_TOPIC_LENGTH": 5},
    ),
    "too many topics in a call": Refused(
        "unsubscribe",
        ["a", "b"],
        CLIENT,
        "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE",
        settings={"PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE": 1},
    ),
    "too many topics held": Refused(
        "subscribe",
        ["a", "b"],
        CLIENT,
        "OPAL_PUBSUB_CLIENT_MAX_TOPICS ",
        settings={"PUBSUB_CLIENT_MAX_TOPICS": 1},
    ),
    "a publish of more topics than a peer may hold": Refused(
        "publish",
        ["policy_data", "policy_data/more"],
        DATASOURCE,
        "OPAL_PUBSUB_CLIENT_MAX_TOPICS ",
        settings={"PUBSUB_CLIENT_MAX_TOPICS": 1, "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE": 0},
    ),
}
REFUSED |= {
    f"a permitted_topics claim of {claim!r}": Refused(
        "subscribe",
        ["policy_data"],
        {"permitted_topics": claim},
        "permitted_topics claim is not a list",
    )
    for claim in (None, 5, "policy_data", [["policy_data"]])
}
REFUSED |= {
    f"{name}, without waiting": replace(refused, sync=False)
    for name, refused in REFUSED.items()
    if refused.method == "publish"
}


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", REFUSED.values(), ids=REFUSED.keys())
async def test_a_refused_peer_is_told_what_to_change(
    monkeypatch: pytest.MonkeyPatch, refused: Refused
) -> None:
    _log_as_a_running_server(monkeypatch)
    token = _token(**refused.claims)

    async with (
        _serving(_app(refused.server(monkeypatch))) as host,
        websockets.connect(
            f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
        ) as peer,
    ):
        await peer.send(refused.message())
        await asyncio.wait_for(peer.wait_closed(), TIMEOUT)

    assert peer.close_code == 1008
    reason = peer.close_reason
    assert reason is not None
    assert refused.told in reason
    assert len(reason.encode()) <= 123
    assert "tenant-" not in reason


REFUSED_SUBSCRIBES = {
    name: refused for name, refused in REFUSED.items() if refused.method == "subscribe"
}


def _library_logs(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """Have the pub/sub library log through loguru (``WS_RPC_LOGGING=LOGURU``), or not at all.

    Set before the server is made: the library picks its logger then.
    """
    if how == "loguru":
        monkeypatch.setattr(rpc_logger.logging_config, "_mode", rpc_logger.LoggingModes.LOGURU)
    else:
        monkeypatch.setattr(logging.getLogger(PUBSUB_SERVER_LOGGER), "disabled", True)


CLOSED = "closed"


async def _answer(peer: websockets.ClientConnection) -> object:
    """The server's answer to the peer's call, or ``CLOSED`` when it closes the connection first."""
    try:
        while True:
            message = json.loads(await asyncio.wait_for(peer.recv(), TIMEOUT))
            response = message.get("response") or {}
            if response.get("call_id") == "1":
                return response.get("result")
    except websockets.ConnectionClosed:
        return CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["loguru", "logger off"])
@pytest.mark.parametrize("refused", REFUSED_SUBSCRIBES.values(), ids=REFUSED_SUBSCRIBES.keys())
async def test_a_refused_subscribe_closes_the_connection_however_the_library_logs(
    monkeypatch: pytest.MonkeyPatch, refused: Refused, how: str
) -> None:
    """OPAL refuses the subscribe before the library's own, which would answer it False.

    An opal-client 0.9 takes no heed of that answer, and would wait on a
    connection that gets none of the topics.
    """
    _library_logs(monkeypatch, how)
    token = _token(**refused.claims)

    async with (
        _serving(_app(refused.server(monkeypatch))) as host,
        websockets.connect(
            f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
        ) as peer,
    ):
        await peer.send(refused.message())
        assert await _answer(peer) == CLOSED

    assert peer.close_code == 1008
    assert peer.close_reason is not None
    assert refused.told in peer.close_reason


async def _close_after(call: RpcRequest, pubsub: PubSub) -> tuple[int | None, str | None]:
    """The code and reason the server closes a client peer's connection with after ``call``."""
    token = _token(**CLIENT)
    async with (
        _serving(_app(pubsub)) as host,
        websockets.connect(
            f"ws://{host}/ws", additional_headers=[get_authorization_header(token)]
        ) as peer,
    ):
        await peer.send(RpcMessage(request=call).model_dump_json())
        await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    return peer.close_code, peer.close_reason


@pytest.mark.asyncio
async def test_a_call_of_a_method_the_server_does_not_have_gets_a_fixed_reason() -> None:
    """The pub/sub library refuses it, and the reason names nothing the peer sent."""
    call = RpcRequest(method="no_such_method", arguments={}, call_id="1")

    closed = await _close_after(call, _pubsub())

    assert closed == (1008, "The requested RPC method is not available.")


@pytest.mark.asyncio
async def test_a_call_that_fails_on_the_server_tells_the_peer_nothing_of_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connection closes with 1011 and a fixed reason; the error stays in the server's log."""

    def fail(*_args: object) -> None:
        msg = "the server's own detail"
        raise RuntimeError(msg)

    monkeypatch.setattr(pubsub_module, "refuse_too_big_for_the_backbone", fail)
    arguments = {"topics": [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL], "data": {}}
    call = RpcRequest(method="publish", arguments=arguments, call_id="1")

    closed = await _close_after(call, _pubsub())

    assert closed == (1011, "internal error")
