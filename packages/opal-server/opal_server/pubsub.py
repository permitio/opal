import asyncio
import hashlib
import random
import sys
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import partial
from itertools import batched
from threading import Lock
from typing import TYPE_CHECKING, Annotated, NoReturn, override
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from fastapi_websocket_pubsub import (
    ALL_TOPICS,
    EventBroadcaster,
    TopicList,
)
from fastapi_websocket_pubsub.event_notifier import SubscriberId, TopicLimits
from fastapi_websocket_pubsub.rpc_event_methods import (
    NOT_TOPICS,
    RpcEventServerMethods,
    parse_topics,
)
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    CLOSE_TIMEOUT,
    DeliveryLimits,
    PendingDeliveries,
    WebSocketRpcEventNotifier,
)
from fastapi_websocket_rpc import RpcRefusedError
from fastapi_websocket_rpc.connection_manager import ConnectionManager
from opal_common.authentication.authz import (
    is_unscoped_datasource,
    require_unscoped_datasource,
)
from opal_common.authentication.deps import (
    JWTAuthenticator,
    WebsocketPeerAuthenticator,
)
from opal_common.authentication.types import JWTClaims  # noqa: TC002  # FastAPI reads it at runtime
from opal_common.authentication.verifier import Unauthorized
from opal_common.confi.confi import load_conf_if_none
from opal_common.config import opal_common_config
from opal_common.http_utils import is_sensitive_name
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.security import PeerType
from opal_common.topics.utils import scope_ids_in
from opal_server.backbone import FreezingPubSubEndpoint, topic_for_log, topics_for_log
from opal_server.config import opal_server_config
from opal_server.data.data_update_publisher import (
    DataUpdateTooLarge,
    TooBigForTheBackbone,
    check_data_update_size,
    json_size,
    refuse_too_big_for_the_backbone,
)
from opal_server.publisher import (
    pulsar_uri_for_the_broadcaster,
    redis_uri_for_the_broadcaster,
    warn_on_unescaped_percent_in_uri,
)
from opal_server.ws_refusals import (
    PeerRefusals,
    current_refusals,
    limit_library_refusal_lines,
    log_refusal,
)
from pydantic import BaseModel
from starlette.websockets import WebSocketDisconnect, WebSocketState

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Sequence

    from fastapi_websocket_rpc import RpcChannel
    from opal_common.authentication.signer import JWTSigner
    from starlette.datastructures import QueryParams

OPAL_CLIENT_INFO_PARAM_PREFIX = "__opal_"
OPAL_CLIENT_INFO_CLIENT_ID = f"{OPAL_CLIENT_INFO_PARAM_PREFIX}client_id"

NOTIFY_CHANNEL_CLOSED_METRIC = "opal_server.pubsub.notify_channel_closed"

# The close code of a resync after a backbone gap: "service restart", connect again.
_CLOSE_SERVICE_RESTART = 1012
# The longest wait between two of the closes of a resync, or of close_refused_peers, so that
# clients do not all reconnect at once.
_RESYNC_CLOSE_INTERVAL_SECONDS = 0.2

# How long a refused /ws handshake waits for its answer. opal-client 0.9 connects again as
# soon as it is refused, hundreds of times a second. It gives a handshake up after 10 s.
_REFUSAL_HOLD_SECONDS = 5.0
# How many of them wait in one worker: half of the 1024 open files that a process may have
# where nothing raises that limit.
_MAX_HELD_REFUSALS = 512

# Reasons that more than one check gives (see _RefusedError).
_SERVER_TOPIC_REFUSED = "the token may not use opal-server's own topics"
_SCOPE_TOPIC_REFUSED = (
    "the token may use only the topics of its allowed_scopes: check the client's OPAL_SCOPE_ID"
)


class _RefusedError(RpcRefusedError):
    """A ``/ws`` call the server refuses, and the ``reason`` the peer's connection closes with.

    The pub/sub library closes the connection with code 1008 and the reason, and logs it. A
    websocket close takes a reason of at most 123 bytes. It goes to the peer's log: it names
    what to change, and nothing the peer sent. The server's own line (``log_refusal``) says
    what was refused.
    """


class ClientInfo(BaseModel):
    """A connected client: its connection and the topics it subscribed to."""

    client_id: str
    # NOTE: the ``= None`` defaults are load-bearing. Under pydantic v1 a bare
    # ``Optional[X]`` annotation implied a ``None`` default; under v2 it is a
    # REQUIRED field. Without them these two become required and the model (and
    # its OpenAPI contract) changes behaviour.
    source_host: str | None = None
    source_port: int | None = None
    connect_time: float
    subscribed_topics: set[str] = set()
    refcount: int = 0  # Only change this while locking ClientTracker._client_lock
    query_params: dict[str, str]


current_client: ContextVar[ClientInfo] = ContextVar("current_client")


def _client_id_for_log() -> object:
    """The id of the client whose call this is, as a log line names it; None for no client's."""
    client = current_client.get(None)
    return None if client is None else topic_for_log(client.client_id)


def _mask_sensitive_query_params(query_params: QueryParams) -> dict[str, str]:
    """Copy a client's websocket query params, masking sensitive values.

    The copy is what ``ClientInfo`` keeps and ``/pubsub_client_info``
    returns, so a ``?token=...`` or ``?client_secret=...`` on a client's
    pubsub URL is reported with ``***`` for its value. A key is sensitive by
    the rule OPAL's log redaction uses (``is_sensitive_name``). Keys are kept
    so the parameter is still visible.
    """
    return {key: "***" if is_sensitive_name(key) else value for key, value in query_params.items()}


class ClientTracker:
    """The clients connected to this worker's ``/ws``, by client id."""

    def __init__(self) -> None:
        """Start with no client."""
        self._clients_by_ids: dict[str, ClientInfo] = {}
        self._client_lock = Lock()

    def clients(self) -> dict[str, ClientInfo]:
        """A copy of the connected clients, by client id."""
        return dict(self._clients_by_ids)

    @contextmanager
    def new_client(
        self,
        source_host: str | None,
        source_port: int | None,
        query_params: QueryParams,
    ) -> Generator[ClientInfo]:
        """Track a client while its connection is open, however it ends.

        The client id is the ``__opal_client_id`` query parameter, else the
        connection's address, else a new id. Connections with the same id
        share one record, which goes with the last of them.

        Args:
            source_host: The connection's host, if known.
            source_port: The connection's port, if known.
            query_params: The connection's query parameters.

        Yields:
            The client's record.
        """
        client_id = f"opal:{uuid4().hex}"
        if OPAL_CLIENT_INFO_CLIENT_ID in query_params:
            client_id = query_params[OPAL_CLIENT_INFO_CLIENT_ID]
        elif source_host is not None and source_port is not None:
            client_id = f"host:{source_host}:{source_port}"
        with self._client_lock:
            client_info = self._clients_by_ids.pop(client_id, None)
            if client_info is None:
                client_info = ClientInfo(
                    client_id=client_id,
                    source_host=source_host,
                    source_port=source_port,
                    connect_time=time.time(),
                    query_params=_mask_sensitive_query_params(query_params),
                )
            client_info.refcount += 1
            self._clients_by_ids[client_id] = client_info
        try:
            yield client_info
        finally:
            with self._client_lock:
                client_info = self._clients_by_ids.pop(client_id)
                client_info.refcount -= 1
                if client_info.refcount >= 1:
                    self._clients_by_ids[client_id] = client_info

    async def on_subscribe(
        self,
        _subscriber_id: SubscriberId,
        topics: TopicList | str,
    ) -> None:
        """Add ``topics`` to the current client's subscribed topics."""
        client_info = current_client.get(None)

        # on_subscribe is sometimes called for the broadcaster, when there is no "current client"
        if client_info is not None:
            client_info.subscribed_topics.update(_client_topics(topics))

    async def on_unsubscribe(
        self,
        _subscriber_id: SubscriberId,
        topics: TopicList | str,
    ) -> None:
        """Take ``topics`` off the current client's subscribed topics."""
        client_info = current_client.get(None)

        # on_subscribe is sometimes called for the broadcaster, when there is no "current client"
        if client_info is not None:
            client_info.subscribed_topics.difference_update(_client_topics(topics))


def _client_topics(topics: TopicList | str) -> list[str]:
    """The topics of a (un)subscribe that are a client's own.

    The broadcaster subscribes to ``ALL_TOPICS`` when the first client of a
    worker connects, in that client's task, so the call sees that client as
    the current one. No client may subscribe to ``ALL_TOPICS`` itself (the
    permission check refuses it), so it is never a client's topic.
    """
    listed = [topics] if isinstance(topics, str) else topics
    return [topic for topic in listed if topic != ALL_TOPICS]


def _is_topic_of_scopes(topic: object, allowed_scopes: Sequence[object]) -> bool:
    """Whether ``topic`` belongs to a scope, and every scope it may belong to is allowed.

    Every scope it may belong to (``scope_ids_in``) must be in
    ``allowed_scopes``, compared whole.
    """
    if not isinstance(topic, str):
        return False
    scope_ids = scope_ids_in(topic)
    return bool(scope_ids) and all(scope_id in allowed_scopes for scope_id in scope_ids)


def foreign_topics_for_log(
    topics: Sequence[object], allowed_scopes: Sequence[object]
) -> str | None:
    """The topics of ``topics`` that are not topics of the scopes ``allowed_scopes`` lists.

    Those are ``<scope_id>:policy:...`` and ``<scope_id>:data:...``. The
    topics are named as a refusal names them; None when every topic is one.
    A topic that belongs to no scope is not one of them.

    Args:
        topics: The topics a call names.
        allowed_scopes: The token's ``allowed_scopes`` claim.

    Returns:
        The foreign topics as a log line names them, or None.
    """
    foreign = [t for t in topics if not _is_topic_of_scopes(t, allowed_scopes)]
    if not foreign:
        return None
    return topics_for_log(foreign)


def _may_publish_on(topic: object, allowed_scopes: Sequence[object]) -> bool:
    """Whether a token held to its own topics, with ``allowed_scopes``, may publish on ``topic``.

    The publish check holds the token to its own topics.
    """
    if topic == opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL:
        return True
    return _is_topic_of_scopes(topic, allowed_scopes)


def _refuse_publishes_outside_peer_topics(topics: object, claims: JWTClaims) -> None:
    """Refuse a ``/ws`` publish the peer's token does not allow.

    A ``datasource`` token without an ``allowed_scopes`` claim may publish on
    any topic, as it may call ``POST /data/config``. Any other token
    (``client``, ``listener``, one without a valid ``peer_type`` claim, or a
    ``datasource`` token with an ``allowed_scopes`` claim) may publish only
    on the channel an opal-client reports its connection on
    (``OPAL_STATISTICS_ADD_CLIENT_CHANNEL``) and, when it carries an
    ``allowed_scopes`` claim, on its own scopes' topics
    (``<scope_id>:policy:...`` and ``<scope_id>:data:...``): not on
    ``webhook``, which asks the server to sync scopes, nor on a topic that
    belongs to no scope. A publish that names any other topic is refused
    whole. A token that is not a ``datasource`` token needs
    ``OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE`` for its own scopes' topics too
    (``_PeerRpcMethods._refuse_publishes_in_own_scope``).

    Args:
        topics: the topics of the publish, as the peer sent them.
        claims: the claims of the token the peer connected with.

    Raises:
        RpcRefusedError: a topic is not one the token may publish on.
    """
    if is_unscoped_datasource(claims):
        return
    peer_type = claims.get("peer_type")
    allowed_scopes = claims.get("allowed_scopes")
    if not isinstance(allowed_scopes, list):
        allowed_scopes = []
    topic_list = topics if isinstance(topics, list) else [topics]
    refused_topics = [topic for topic in topic_list if not _may_publish_on(topic, allowed_scopes)]
    if not refused_topics:
        return
    shown_topics = topics_for_log(refused_topics)
    log_refusal(
        "a publish outside the token's topics",
        "Refused a pub/sub publish on topics {topics}: a token with peer_type "
        "{peer_type!r} and allowed_scopes {allowed_scopes!r} may publish only on "
        "{statistics_channel} and, if it is a datasource token or "
        "OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE is on, on its own scopes' topics. Only "
        "a datasource token without an allowed_scopes claim may publish on other "
        "topics",
        topics=shown_topics,
        peer_type=peer_type,
        allowed_scopes=claims.get("allowed_scopes"),
        statistics_channel=opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL,
    )
    raise _RefusedError(
        reason=(
            _SCOPE_TOPIC_REFUSED
            if "allowed_scopes" in claims
            else "the token may not publish on these topics: use a datasource token"
        ),
    )


def _refuse_large_publishes(
    topics: list[str], data: object, claims: JWTClaims, max_bytes: int | None
) -> None:
    """Refuse a ``/ws`` publish whose data is more than ``max_bytes`` bytes as JSON.

    A ``datasource`` token without an ``allowed_scopes`` claim is not
    refused here.

    The server delivers a publish to every subscriber of its topics, and
    opal-client takes messages of at most 1 MiB on its websocket by default,
    so a subscriber would drop its connection rather than get a bigger
    update; the message around the data takes some of that, hence the
    default limit of 1 MiB less 64 KiB. A
    ``datasource`` token without the claim is held to
    ``OPAL_DATA_UPDATE_MAX_BYTES`` instead, as on ``POST /data/config``; one
    with the claim is limited as a scoped client's token is.

    Args:
        topics: the topics of the publish.
        data: the data of the publish, as the peer sent it.
        claims: the claims of the token the peer connected with.
        max_bytes: the most bytes of data the token may publish; None for no
            limit.

    Raises:
        RpcRefusedError: the data is bigger than ``max_bytes``.
    """
    if max_bytes is None or is_unscoped_datasource(claims):
        return
    size = json_size(data)
    if size <= max_bytes:
        return
    shown_topics = topics_for_log(topics)
    log_refusal(
        "OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES",
        "Refused a pub/sub publish on topics {topics}: its data is {size} bytes, "
        "and a token with peer_type {peer_type!r} and allowed_scopes "
        "{allowed_scopes!r} may publish at most {max_bytes} bytes "
        "(OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES). Publish large data updates with "
        "a datasource token without an allowed_scopes claim",
        topics=shown_topics,
        size=size,
        peer_type=claims.get("peer_type"),
        allowed_scopes=claims.get("allowed_scopes"),
        max_bytes=max_bytes,
    )
    raise _RefusedError(
        reason=(
            "the publish is larger than the server's "
            f"OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES ({max_bytes})"
        ),
    )


def _refuse_scope_topics_to_unscoped_tokens(
    topics: str | Iterable[object], claims: JWTClaims
) -> None:
    """Refuse a ``/ws`` call on a scope's topics by a token with no ``allowed_scopes`` claim.

    A token that is not a ``datasource`` token gets a scope's policy and data
    only when its ``allowed_scopes`` claim names the scope, as
    ``GET /scopes/{scope_id}/policy`` and ``/data`` require. Without the claim
    it may not subscribe to any scope's topics (``<scope_id>:policy:...`` and
    ``<scope_id>:data:...``) either, and a call that names one is refused
    whole. Topics that belong to no scope, ``datasource`` tokens, and tokens
    with the claim (``PubSub._restrict_scope_topics_to_allowed_scopes`` checks
    those) are not affected. Only a server with scopes runs this check
    (``_restrict_scope_topics_to_scoped_tokens``).

    Args:
        topics: the topics of the call, as the peer sent them.
        claims: the claims of the token the peer connected with.

    Raises:
        RpcRefusedError: a topic belongs to a scope.
    """
    peer_type = claims.get("peer_type")
    if "allowed_scopes" in claims or peer_type == PeerType.datasource:
        return
    topic_list = [topics] if isinstance(topics, str) else list(topics)
    scope_topics = [topic for topic in topic_list if isinstance(topic, str) and scope_ids_in(topic)]
    if not scope_topics:
        return
    shown_topics = topics_for_log(scope_topics)
    log_refusal(
        "a scope's topics without an allowed_scopes claim",
        "Refused a pub/sub call on scope topics {topics}: a token with peer_type "
        "{peer_type!r} and no allowed_scopes claim may not use a scope's topics",
        topics=shown_topics,
        peer_type=peer_type,
    )
    raise _RefusedError(
        reason="the token needs an allowed_scopes claim that names the scope",
    )


def _server_topics() -> list[str]:
    """The topics opal-server publishes on for its own workers, by their configured names.

    They are the git webhook trigger, which scope refreshes and announced
    commits use too, the broadcaster keepalive, and the statistics channels.
    """
    return [
        opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
        opal_server_config.BROADCAST_KEEPALIVE_TOPIC,
        opal_server_config.STATISTICS_WAKEUP_CHANNEL,
        opal_server_config.STATISTICS_STATE_SYNC_CHANNEL,
        opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL,
        opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL,
        opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL,
    ]


def _refuse_server_topic_subscribes(topics: object, claims: JWTClaims) -> None:
    """Refuse a ``/ws`` subscribe to a topic opal-server uses itself.

    A ``datasource`` token without an ``allowed_scopes`` claim is not
    refused.

    What the server publishes on these topics (``_server_topics``) is meant
    for its own workers and names other clients' scopes and topics. An
    opal-client publishes its statistics on ``OPAL_STATISTICS_ADD_CLIENT_CHANNEL``
    but never subscribes to it. A subscribe that names any of these topics is
    refused whole. The scope purge channel and the topic of refused scopes are
    refused to every peer (``PubSub._reject_external_purge_channel``).

    Args:
        topics: the topics of the subscribe, as the peer sent them.
        claims: the claims of the token the peer connected with.

    Raises:
        RpcRefusedError: a topic is one only opal-server may subscribe to.
    """
    if is_unscoped_datasource(claims):
        return
    peer_type = claims.get("peer_type")
    server_topics = _server_topics()
    topic_list = topics if isinstance(topics, list) else [topics]
    refused_topics = [topic for topic in topic_list if topic in server_topics]
    if not refused_topics:
        return
    shown_topics = topics_for_log(refused_topics)
    log_refusal(
        "a server topic",
        "Refused a pub/sub subscribe on server topics {topics}: a token with "
        "peer_type {peer_type!r} and allowed_scopes {allowed_scopes!r} may not "
        "subscribe to the topics opal-server uses itself",
        topics=shown_topics,
        peer_type=peer_type,
        allowed_scopes=claims.get("allowed_scopes"),
    )
    raise _RefusedError(
        reason=_SERVER_TOPIC_REFUSED,
    )


def _refuse_unscoped_subscribes_to_scoped_tokens(topics: object, claims: JWTClaims) -> None:
    """Refuse a ``/ws`` subscribe naming a topic of no scope by a token with ``allowed_scopes``.

    The token has an ``allowed_scopes`` claim, and the topic belongs to no
    scope.

    Such a token is held to its scopes: ``GET /data/config`` refuses it the
    server-wide data config, and the server-wide policy and data updates go
    out on topics outside every scope (``policy_data``, ``policy:.``). A
    scoped opal-client prefixes every topic it subscribes to with its scope
    id. A subscribe that names such a topic is refused whole; publishes
    (an opal-client's statistics) and tokens without the claim are not
    affected here.

    Args:
        topics: the topics of the subscribe, as the peer sent them.
        claims: the claims of the token the peer connected with.

    Raises:
        RpcRefusedError: a topic belongs to no scope.
    """
    if "allowed_scopes" not in claims:
        return
    topic_list = topics if isinstance(topics, list) else [topics]
    unscoped_topics = [
        topic for topic in topic_list if isinstance(topic, str) and not scope_ids_in(topic)
    ]
    if not unscoped_topics:
        return
    shown_topics = topics_for_log(unscoped_topics)
    log_refusal(
        "a topic of no scope",
        "Refused a pub/sub subscribe on topics {topics}: they belong to no scope, "
        "and a token with allowed_scopes {allowed_scopes!r} may subscribe only to "
        "its scopes' topics",
        topics=shown_topics,
        allowed_scopes=claims.get("allowed_scopes"),
    )
    raise _RefusedError(
        reason=_SCOPE_TOPIC_REFUSED,
    )


async def _restrict_scope_topics_to_scoped_tokens(
    topics: TopicList | str,
    channel: RpcChannel,
    authenticator: WebsocketPeerAuthenticator,
) -> None:
    """The notifier's channel restriction that runs ``_refuse_scope_topics_to_unscoped_tokens``.

    It runs on a server with scopes (``OPAL_SCOPES``).

    A server without scopes serves no scope and publishes on no scope's
    topics, so there a topic shaped like one (``tenant:data:users``) is an
    ordinary topic, and nothing is checked. With authentication off nothing
    is checked either: every peer's claims are empty then.
    """
    if authenticator.enabled and opal_server_config.SCOPES:
        _refuse_scope_topics_to_unscoped_tokens(topics, channel.context.get("claims", {}))


async def _accept_unless_gone(websocket: WebSocket) -> bool:
    """Accept a ``/ws`` peer's websocket; False when the peer left during the handshake.

    A peer that leaves before the accept completes makes uvicorn raise
    ``ClientDisconnected`` (an ``OSError``), which is no error of the server.
    """
    try:
        await websocket.accept()
    except (WebSocketDisconnect, OSError) as error:
        logger.debug(
            "A pub/sub peer {address} left during the websocket handshake: {error!r}",
            address=_address(websocket),
            error=error,
        )
        return False
    return True


def _address(websocket: WebSocket) -> str:
    client = websocket.client
    return "unknown" if client is None else f"{client.host}:{client.port}"


def _peer_of(websocket: WebSocket, claims: JWTClaims | HTTPException) -> str:
    """What tells a ``/ws`` peer from others when it is refused (``PeerRefusals.peer``)."""
    if not isinstance(claims, HTTPException) and "sub" in claims:
        return repr((claims["sub"], claims.get("allowed_scopes")))
    return "unknown" if websocket.client is None else websocket.client.host


def _topics_argument(topics: object) -> list[str]:
    """The ``topics`` a ``/ws`` peer sent, as a list of strings: a list of them, one, or None.

    Raises:
        RpcRefusedError: ``topics`` is anything else.
    """
    if topics is None:
        return []
    if isinstance(topics, str):
        return [topics]
    if isinstance(topics, list) and all(isinstance(topic, str) for topic in topics):
        return list(topics)
    log_refusal(
        "topics that are not a list of strings",
        "Refused a pub/sub call whose topics are not a list of strings: {kind}",
        kind=type(topics).__name__,
    )
    raise _RefusedError(reason=NOT_TOPICS)


def _refuse_long_topics(topics: list[str], limit: int | None) -> None:
    """Refuse a call that names a topic longer than ``limit`` characters; None for no limit.

    The limit is ``OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH``. A subscriber gets each message with its
    topic, and the notifier keeps every topic a peer holds, so a topic's length counts against
    the room the publish limit leaves in a client's message and against memory.

    Raises:
        RpcRefusedError: a topic is longer than the limit.
    """
    if limit is None:
        return
    topic = next((topic for topic in topics if len(topic) > limit), None)
    if topic is None:
        return
    log_refusal(
        "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH",
        "Refused a pub/sub call naming the topic {topic}: it is {length} characters, more than "
        "the {limit} OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH allows; closing the peer's connection",
        topic=topic_for_log(topic),
        length=len(topic),
        limit=limit,
    )
    raise _RefusedError(
        reason=(
            f"a topic is longer than the server's OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH ({limit}) "
            "allows"
        )
    )


def _refuse_topics(call: str, count: int, *, what: str, limit: int, setting: str) -> NoReturn:
    """Refuse a ``call`` that comes to ``count`` topics, where ``what`` at most ``limit``.

    Args:
        call: "subscribe", "unsubscribe" or "publish".
        count: The topics the call comes to.
        what: Which limit, as the log line reads it.
        limit: The most topics the setting allows.
        setting: The setting that sets the limit.

    Raises:
        RpcRefusedError: always.
    """
    log_refusal(
        setting,
        "Refused a pub/sub {call}: it comes to {count} topics, and {what} at most {limit} "
        "({setting}); closing the peer's connection",
        call=call,
        count=count,
        what=what,
        limit=limit,
        setting=setting,
    )
    raise _RefusedError(
        reason=f"{count} topics are more than the server's {setting} ({limit}) allows"
    )


class _PeerNotifier(WebSocketRpcEventNotifier):
    """The library's notifier, which counts the messages a ``/ws`` peer left unacknowledged.

    The library delivers to each peer apart, holds each to its ``DeliveryLimits`` and closes a
    peer past one with code 1013. A connection that ends with messages pending counts each of
    them in ``opal_server.pubsub.notify_channel_closed``, and logs one line.

    A peer that would hold more topics than ``OPAL_PUBSUB_CLIENT_MAX_TOPICS`` is refused with
    OPAL's line and reason, which name the setting.
    """

    @override
    def _limit_held(
        self, subscriber_id: SubscriberId, topics: TopicList, channel: RpcChannel
    ) -> None:
        """Refuse topics that would take the peer past ``OPAL_PUBSUB_CLIENT_MAX_TOPICS``.

        The library's check, which keeps a count of the topics each peer holds; the topics it
        holds already count once.

        Raises:
            RpcRefusedError: the peer would hold more topics than the limit.
        """
        try:
            super()._limit_held(subscriber_id, topics, channel)
        except RpcRefusedError:
            limit = self.topic_limits.max_topics
            if limit is None:
                raise
            # Counted again only for the refusal: the peer's topics are many by now.
            count = len(self.topics_of(subscriber_id) | set(topics))
            _refuse_topics(
                "subscribe",
                count,
                what="a peer may hold",
                limit=limit,
                setting="OPAL_PUBSUB_CLIENT_MAX_TOPICS",
            )

    @override
    def undelivered(self, channel: RpcChannel, pending: PendingDeliveries) -> None:
        """Count and log the messages that the peer on ``channel`` never acknowledged."""
        metrics.increment(NOTIFY_CHANNEL_CLOSED_METRIC, value=pending.messages)
        logger.info(
            "Pub/sub peer {channel} left with {count} messages unacknowledged",
            channel=channel.id,
            count=pending.messages,
        )


class _PeerRpcMethods(RpcEventServerMethods):
    """The RPC methods a ``/ws`` peer calls, with OPAL's checks on subscribe, unsubscribe, publish.

    Every call's topics must be a list of strings, none longer than
    ``OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH``, and one call may name at most
    ``OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE``; a subscribe may not take the peer past
    ``OPAL_PUBSUB_CLIENT_MAX_TOPICS``. These apply with authentication on or off, and run before
    the library's own checks, so that the line and the reason name the setting. Then the token's
    rules apply: which topics it may subscribe and publish to, and how much data it may publish
    (``max_publish_bytes``, None for no limit). With authentication off these rules check
    nothing, as ``require_peer_type`` checks nothing. The library runs the notifier's channel
    restrictions.

    A refused call raises ``RpcRefusedError``: the library closes the peer's connection with
    code 1008 and the reason.
    """

    def __init__(
        self,
        event_notifier: _PeerNotifier,
        authenticator: WebsocketPeerAuthenticator,
        *,
        max_publish_bytes: int | None = None,
        max_topics_per_call: int | None = None,
        worker_id: str = "",
    ) -> None:
        """Serve a peer's calls on ``event_notifier``, with the limits given.

        Args:
            event_notifier: The server's notifier.
            authenticator: The ``/ws`` authenticator; its checks run only
                when it is enabled.
            max_publish_bytes: The most bytes of data a publish may carry;
                None for no limit.
            max_topics_per_call: The most topics one call may name; None for no limit.
            worker_id: This worker's id in the statistics, which the peer's
                statistics record names.
        """
        super().__init__(event_notifier)
        self._authenticator = authenticator
        self._max_publish_bytes = max_publish_bytes
        self._max_topics_per_call = max_topics_per_call
        self._worker_id = worker_id

    def _topics(self, topics: object, call: str) -> list[str]:
        """The topics of a call, each once, once the limits on topics allow them.

        Args:
            topics: The topics, as the peer sent them.
            call: "subscribe", "unsubscribe" or "publish"; only a subscribe is held to the
                topics a peer may hold.

        Raises:
            RpcRefusedError: the topics are malformed or past a limit.
        """
        names = list(dict.fromkeys(_topics_argument(topics)))
        limits = self.event_notifier.topic_limits
        _refuse_long_topics(names, limits.max_length)
        per_call = self._max_topics_per_call
        if per_call is not None and len(names) > per_call:
            _refuse_topics(
                call,
                len(names),
                what=f"one {call} may name",
                limit=per_call,
                setting="OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE",
            )
        held = limits.max_topics
        if call == "subscribe" and held is not None and len(names) > held:
            # The library refuses such a call before it counts what the peer holds
            # (_PeerNotifier._limit_held).
            count = len(self.event_notifier.topics_of(self.subscriber_id) | set(names))
            _refuse_topics(
                call,
                count,
                what="a peer may hold",
                limit=held,
                setting="OPAL_PUBSUB_CLIENT_MAX_TOPICS",
            )
        # And the library's check of the text: an event cannot carry half of a surrogate pair.
        return parse_topics(names)

    @override
    async def subscribe(self, topics: TopicList | str | None = None) -> bool:
        """Subscribe the peer to ``topics`` once every check has passed on all of them.

        Raises:
            RpcRefusedError: the call is past a limit, or names a topic the
                peer's token or a channel restriction refuses.
        """
        names = self._topics(topics, "subscribe")
        if self._authenticator.enabled:
            claims = self.channel.context.get("claims", {})
            _refuse_server_topic_subscribes(names, claims)
            _refuse_unscoped_subscribes_to_scoped_tokens(names, claims)
        return await super().subscribe(names)

    @override
    async def unsubscribe(self, topics: TopicList | str | None = None) -> bool:
        """Unsubscribe the peer from ``topics``, held to the topics one call may name.

        Not through the library's unsubscribe, which holds a call to
        ``OPAL_PUBSUB_CLIENT_MAX_TOPICS`` too: that setting limits the topics a peer holds. Topics
        the peer does not hold are skipped, with one DEBUG line for the call.

        Raises:
            RpcRefusedError: the call is past a limit.
        """
        names = self._topics(topics, "unsubscribe")
        await self.event_notifier.unsubscribe(self.subscriber_id, names, self.channel)
        return True

    @override
    async def publish(
        self,
        topics: TopicList | str | None = None,
        data: object = None,
        *,
        sync: bool = True,
        notifier_id: str | None = None,
    ) -> bool:
        """Publish ``data`` on ``topics`` once every check has passed.

        It goes to this worker's subscribers and through the broadcaster.

        A data source's update (a ``datasource`` token without an
        ``allowed_scopes`` claim, or any peer with authentication off) is held
        to ``OPAL_DATA_UPDATE_MAX_BYTES``, as the data update routes hold it.
        Any publish is held, on a Postgres backbone, to what its NOTIFY takes,
        before any subscriber gets it: a bigger one would reach this worker's
        subscribers and no other's. A client's statistics record is no data
        update and is not held to NOTIFY: refusing it would close the
        client's connection each time it connects. As in 0.10.0, a publish is
        not held to ``OPAL_PUBSUB_CLIENT_MAX_TOPICS``, which limits the topics
        a peer subscribes to.

        Raises:
            RpcRefusedError: the call is past a limit, names a topic the peer's token
                may not publish on, or carries more data than a limit allows.
        """
        names = self._topics(topics, "publish")
        claims = self.channel.context.get("claims", {})
        if self._authenticator.enabled:
            _refuse_publishes_outside_peer_topics(names, claims)
            self._refuse_publishes_in_own_scope(names, claims)
            _refuse_large_publishes(names, data, claims, self._max_publish_bytes)
        statistics_channel = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
        try:
            if not self._authenticator.enabled or is_unscoped_datasource(claims):
                # Not held to the client limit above: a data source's update.
                check_data_update_size(names, json_size(data))
            refuse_too_big_for_the_backbone(
                [topic for topic in names if topic != statistics_channel], data
            )
        except (DataUpdateTooLarge, TooBigForTheBackbone) as error:
            raise _RefusedError(reason=str(error.detail)) from error
        # Every topic passes the restrictions before the statistics record is published.
        await self.event_notifier.restrict(names, self.channel)
        if statistics_channel in names:
            names = [topic for topic in names if topic != statistics_channel]
            published = await super().publish(
                [statistics_channel],
                self._own_statistics_record(data),
                sync=sync,
                notifier_id=notifier_id,
            )
            if not names:
                return published
        return await self._publish_through_the_library(
            names, data, sync=sync, notifier_id=notifier_id
        )

    async def _publish_through_the_library(
        self, topics: list[str], data: object, *, sync: bool, notifier_id: str | None
    ) -> bool:
        """Hand a publish that passed every check to the library, in calls it takes.

        The library refuses a call naming more topics than ``OPAL_PUBSUB_CLIENT_MAX_TOPICS``,
        so a publish naming more goes in parts of that many topics, in order. That happens
        only with ``OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE`` off or above it.
        """
        held = self.event_notifier.topic_limits.max_topics
        if held is None or len(topics) <= held:
            return await super().publish(topics, data, sync=sync, notifier_id=notifier_id)
        for part in batched(topics, held, strict=False):
            await super().publish(list(part), data, sync=sync, notifier_id=notifier_id)
        return True

    def _refuse_publishes_in_own_scope(self, topics: list[str], claims: JWTClaims) -> None:
        """Refuse a publish on the token's own scopes' topics, unless a setting allows it.

        The setting is ``OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE``; a
        ``datasource`` token needs none.

        What is on such a topic goes to every client of the scope, so without
        the setting only a ``datasource`` token may publish there, as on the
        routes that publish updates. ``_refuse_publishes_outside_peer_topics``
        runs first, so every topic but the statistics channel is one of the
        token's scopes'. The peer is told why as its connection closes.

        Args:
            topics: the topics of the publish.
            claims: the claims of the token the peer connected with.

        Raises:
            RpcRefusedError: a topic is one of the token's scopes' topics.
        """
        if (
            opal_server_config.WS_CLIENT_PUBLISH_IN_OWN_SCOPE
            or claims.get("peer_type") == PeerType.datasource
        ):
            return
        statistics_channel = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
        refused_topics = [topic for topic in topics if topic != statistics_channel]
        if not refused_topics:
            return
        shown_topics = topics_for_log(refused_topics)
        log_refusal(
            "OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE",
            "Refused a pub/sub publish on topics {topics}: a token with peer_type "
            "{peer_type!r} and allowed_scopes {allowed_scopes!r} may publish only on "
            "{statistics_channel} while OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE is off. Set "
            "it to true if this server's clients publish updates, or publish with a "
            "datasource token; closing the peer's connection",
            topics=shown_topics,
            peer_type=claims.get("peer_type"),
            allowed_scopes=claims.get("allowed_scopes"),
            statistics_channel=statistics_channel,
        )
        raise _RefusedError(
            reason=(
                "client tokens may not publish updates here unless the server sets "
                "OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE=true"
            ),
        )

    def _own_statistics_record(self, data: object) -> object:
        """The peer's statistics record, filed under the id of the peer's own connection.

        It names the peer's token as its ``reporter``, and this worker as its
        ``worker_id``, whatever ``rpc_id``, ``reporter`` and ``worker_id`` it
        names.

        The server removes a record by that id when the connection goes,
        so a peer holds one record, which its next one replaces, and
        cannot leave records behind under ids no connection has; the other
        workers remove it when this worker's keepalives stop. The
        statistics count ``OPAL_MAX_CHANNELS_PER_CLIENT`` per reporter, so
        one token's connections cannot use up the records of a client id
        that another token reports.
        """
        if not isinstance(data, dict):
            return data
        claims = self.channel.context.get("claims", {})
        return {
            **data,
            "rpc_id": self.channel.id,
            "reporter": _reporter(claims),
            "worker_id": self._worker_id,
        }


def _reporter(claims: JWTClaims) -> str:
    """The ``reporter`` of a peer's statistics records.

    That is the first 16 hex digits of the SHA-256 of its token's ``sub``
    claim, so the statistics tell tokens apart without showing their ids.
    Empty with authentication off, where every peer's claims are empty.
    """
    subject = claims.get("sub")
    if not subject:
        return ""
    return hashlib.sha256(str(subject).encode()).hexdigest()[:16]


async def _close_unless_gone(
    websocket: WebSocket, code: int = 1000, reason: str | None = None
) -> bool:
    """Close a ``/ws`` connection, unless it is gone already; whether this closed it.

    The server closed it itself when the peer did not acknowledge in time
    (``_PeerNotifier``), or the peer dropped or closed it first; a close
    then has nothing to close, and would raise into the ASGI server.

    A peer that stopped reading can keep the close frame from being written, so the close
    gets at most the library's ``CLOSE_TIMEOUT``, as the library's own closes do; past it
    the connection counts as not closed.
    """
    if WebSocketState.DISCONNECTED in (
        websocket.application_state,
        websocket.client_state,
    ):
        return False
    try:
        async with asyncio.timeout(CLOSE_TIMEOUT):
            await websocket.close(code, reason)
    # Before OSError, which TimeoutError is a subclass of.
    except TimeoutError:
        logger.debug(
            "A pub/sub peer's connection took no close within {seconds}s",
            seconds=CLOSE_TIMEOUT,
        )
        return False
    except (WebSocketDisconnect, RuntimeError, OSError) as exc:
        logger.debug("A pub/sub peer's connection was gone at close: {exc!r}", exc=exc)
        return False
    return True


async def _close_when_expired(websocket: WebSocket, expires_at: float) -> None:
    """Close a ``/ws`` connection with code 1008 at ``expires_at``.

    ``expires_at`` is its token's ``exp``, in seconds since the epoch.

    The token is checked when the peer connects; this holds the
    connection to the token's lifetime, so the peer has to connect again
    with a token that is still valid.
    """
    await asyncio.sleep(max(expires_at - time.time(), 0))
    logger.info(
        "Closing a /ws connection from {address}: its token expired",
        address=_address(websocket),
    )
    await _close_unless_gone(websocket, code=1008, reason="token expired")


async def _close_refused(websocket: WebSocket, after: float = 0) -> None:
    """Close a ``/ws`` connection with code 1008 ``after`` that many seconds.

    Its token was accepted when the peer connected, and is refused since for when it was issued.
    """
    await asyncio.sleep(after)
    if await _close_unless_gone(websocket, code=1008, reason="token cutoff"):
        logger.info(
            "Closed a /ws connection from {address}: its token was issued before the token "
            "cutoff of its scope",
            address=_address(websocket),
        )


def _expiry_of(claims: JWTClaims) -> int | None:
    """The token's ``exp`` as the verifier reads it, ``int(exp)``.

    It is a number or a numeric string, in whole seconds since the epoch.
    None for a token without one.

    Raises:
        ValueError: ``exp`` is something ``int()`` cannot read, which the
            verifier refuses before a connection gets here.
    """
    if "exp" not in claims:
        return None
    try:
        return int(claims["exp"])
    except (TypeError, ValueError, OverflowError) as err:
        msg = f"Cannot read the token's exp claim as seconds: {claims['exp']!r}"
        raise ValueError(msg) from err


def _client_limit[Limit: (int, float)](setting: str, value: Limit) -> Limit | None:
    """The ``/ws`` peer limit that ``OPAL_<setting>`` sets to ``value``: None for 0, no limit.

    Raises:
        ValueError: ``value`` is negative. The pub/sub library refuses such a limit with a
            message that names no setting, and a negative limit on the topics of one call
            would refuse every call of every peer.
    """
    if value < 0:
        msg = f"OPAL_{setting} must be 0 (no limit) or more, got {value}"
        raise ValueError(msg)
    return value or None


class PubSub:
    """Wrapper for the Pub/Sub channel used for both policy and data updates."""

    def __init__(
        self,
        signer: JWTSigner,
        broadcaster_uri: str | None = None,
        client_reply_timeout: float | None = None,
        client_max_pending: int | None = None,
        client_max_pending_bytes: int | None = None,
    ) -> None:
        """Set up the notifier, the broadcaster, the ``/ws`` endpoint and their routes.

        Args:
            signer: Verifies the tokens of ``/ws`` peers and of the client info
                route's callers.
            broadcaster_uri (str, optional): Which server/medium should the
                PubSub use for broadcasting. Defaults to BROADCAST_URI. With
                neither, or a blank one, there is no broadcasting.
            client_reply_timeout (float, optional): Seconds a /ws peer with
                messages pending may go without acknowledging any before its
                connection is closed; 0 waits without a limit. Defaults to
                PUBSUB_CLIENT_REPLY_TIMEOUT.
            client_max_pending (int, optional): How many messages a /ws peer may
                leave unacknowledged before its connection is closed; 0 for no
                limit. Defaults to PUBSUB_CLIENT_MAX_PENDING.
            client_max_pending_bytes (int, optional): How many bytes of messages
                (each its data as JSON, its topic and 1 KiB) a /ws peer may leave
                unacknowledged before its connection is closed; 0 for no limit. Defaults to
                PUBSUB_CLIENT_MAX_PENDING_BYTES.

        Raises:
            ValueError: no broadcaster backend takes ``broadcaster_uri``, the driver of its
                backend is not installed, or one of the ``OPAL_PUBSUB_CLIENT_*`` limits is
                negative.
        """
        broadcaster_uri = load_conf_if_none(broadcaster_uri, opal_server_config.BROADCAST_URI)
        client_reply_timeout = load_conf_if_none(
            client_reply_timeout, opal_server_config.PUBSUB_CLIENT_REPLY_TIMEOUT
        )
        self.client_reply_timeout: float | None = _client_limit(
            "PUBSUB_CLIENT_REPLY_TIMEOUT", client_reply_timeout
        )
        client_max_pending = load_conf_if_none(
            client_max_pending, opal_server_config.PUBSUB_CLIENT_MAX_PENDING
        )
        self.client_max_pending: int | None = _client_limit(
            "PUBSUB_CLIENT_MAX_PENDING", client_max_pending
        )
        client_max_pending_bytes = load_conf_if_none(
            client_max_pending_bytes, opal_server_config.PUBSUB_CLIENT_MAX_PENDING_BYTES
        )
        self.client_max_pending_bytes: int | None = _client_limit(
            "PUBSUB_CLIENT_MAX_PENDING_BYTES", client_max_pending_bytes
        )
        client_max_publish_bytes = opal_server_config.PUBSUB_CLIENT_MAX_PUBLISH_BYTES
        self.client_max_publish_bytes: int | None = (
            client_max_publish_bytes if client_max_publish_bytes > 0 else None
        )
        self.client_max_topics_per_subscribe: int | None = _client_limit(
            "PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE",
            opal_server_config.PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE,
        )
        self.client_max_topics: int | None = _client_limit(
            "PUBSUB_CLIENT_MAX_TOPICS", opal_server_config.PUBSUB_CLIENT_MAX_TOPICS
        )
        self.client_max_topic_length: int | None = _client_limit(
            "PUBSUB_CLIENT_MAX_TOPIC_LENGTH", opal_server_config.PUBSUB_CLIENT_MAX_TOPIC_LENGTH
        )
        self.pubsub_router = APIRouter()
        self.api_router = APIRouter()
        # This worker's id in the statistics (OpalStatistics): the statistics record
        # of each /ws peer's channel names it.
        self.worker_id = uuid4().hex
        # See PeerRefusals.of_peers: this worker's connections share it.
        self._refusals_of_peers: dict[tuple[str, str], float] = {}
        limit_library_refusal_lines()
        # How many refused handshakes wait for their answer (_hold_refused).
        self._held_refusals = 0
        self._signer = signer
        # The claims of this worker's peers, for close_refused_peers.
        self._peers: dict[WebSocket, JWTClaims] = {}
        # Held, so that none is collected while it runs.
        self._closes_of_refused: set[asyncio.Task[None]] = set()
        # Pub/Sub Internals
        authenticator = WebsocketPeerAuthenticator(signer)
        self.notifier = _PeerNotifier(
            DeliveryLimits(
                reply_timeout=self.client_reply_timeout,
                max_pending=self.client_max_pending,
                max_pending_bytes=self.client_max_pending_bytes,
            ),
            topic_limits=TopicLimits(
                max_topics=self.client_max_topics, max_length=self.client_max_topic_length
            ),
        )
        self.notifier.add_channel_restriction(self._verify_permitted_topics)
        self.notifier.add_channel_restriction(self._reject_external_purge_channel)
        self.notifier.add_channel_restriction(self._restrict_scope_topics_to_allowed_scopes)
        self.notifier.add_channel_restriction(
            partial(_restrict_scope_topics_to_scoped_tokens, authenticator=authenticator)
        )
        self.client_tracker = ClientTracker()
        self.notifier.register_subscribe_event(self.client_tracker.on_subscribe)
        self.notifier.register_unsubscribe_event(self.client_tracker.on_unsubscribe)

        self.broadcaster = self._new_broadcaster(broadcaster_uri)
        # Kept to close the clients of this worker for a resync after a backbone gap.
        self.connection_manager = ConnectionManager()
        self.endpoint = FreezingPubSubEndpoint(
            methods_class=partial(
                _PeerRpcMethods,
                authenticator=authenticator,
                max_publish_bytes=self.client_max_publish_bytes,
                max_topics_per_call=self.client_max_topics_per_subscribe,
                worker_id=self.worker_id,
            ),
            broadcaster=self.broadcaster,
            notifier=self.notifier,
            connection_manager=self.connection_manager,
            # The endpoint unsubscribes a peer that leaves by its connection's
            # own id, never by the channel id the peer reports, which could be
            # another peer's. Statistics records are filed under that own id.
            rpc_channel_get_remote_id=False,
            # The reader ends only when it gives up (BROADCAST_RECONNECT_MAX_RETRIES): then
            # the clients are closed with 1013, and the worker restarts (see OpalServer).
            ignore_broadcaster_disconnected=False,
            freeze_on_disconnect=self._freeze_on_disconnect(),
            # Never frozen: the git-webhook trigger (it targets the server-side policy
            # watcher, and a dropped trigger, scope refresh or announced commit is never
            # replayed), and the coordination of the servers, which no resync rebuilds:
            # statistics, the broadcaster keepalive and the scopes' cache purge. By their
            # configured names, as each can be renamed.
            freeze_exempt_topics=[
                opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
                opal_server_config.BROADCAST_KEEPALIVE_TOPIC,
                opal_server_config.STATISTICS_WAKEUP_CHANNEL,
                opal_server_config.STATISTICS_STATE_SYNC_CHANNEL,
                opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL,
                opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL,
                opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL,
                opal_server_config.SCOPES_PURGE_CHANNEL,
            ],
        )
        if self.broadcaster is not None:
            self.broadcaster.on_reconnect(self._resync_clients)

        self._add_routes(signer, authenticator)

    def _new_broadcaster(self, broadcaster_uri: str | None) -> EventBroadcaster | None:
        """The broadcaster for ``broadcaster_uri``; None without one, or with a blank one.

        A variable that is present and empty, as a compose file's ``${BROADCAST_URI:-}`` leaves
        it, counts as unset: ``scripts/start.sh`` starts one worker with it too.

        Raises:
            ValueError: no backend takes the URI, its backend refuses it, or the driver of
                its backend is not installed. The message names OPAL_BROADCAST_URI, and
                never holds the URI's password.
        """
        if broadcaster_uri is None or not broadcaster_uri.strip():
            logger.info("Pub/Sub broadcaster is off")
            return None
        warn_on_unescaped_percent_in_uri(broadcaster_uri)
        if not opal_server_config.BROADCAST_RECONNECT_ENABLED:
            logger.warning(
                "OPAL_BROADCAST_RECONNECT_ENABLED=false has no effect since OPAL 0.10.1: the "
                "broadcaster always reconnects to the backbone. Remove the setting."
            )
        logger.info("Initializing broadcaster for server<->server communication")
        buffer_max_bytes = opal_server_config.BROADCAST_REPLAY_BUFFER_MAX_BYTES
        try:
            return EventBroadcaster(
                pulsar_uri_for_the_broadcaster(redis_uri_for_the_broadcaster(broadcaster_uri)),
                self.notifier,
                channel=opal_server_config.BROADCAST_CHANNEL_NAME,
                max_retries=opal_server_config.BROADCAST_RECONNECT_MAX_RETRIES,
                backoff_min=opal_server_config.BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS,
                backoff_max=opal_server_config.BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS,
                settle_seconds=max(opal_server_config.BROADCAST_RESYNC_SETTLE_SECONDS, 0.0),
                buffer_size=opal_server_config.BROADCAST_REPLAY_BUFFER_SIZE,
                # 0 bounds the buffer by its size only, where the library's 0 turns it off.
                buffer_max_bytes=buffer_max_bytes if buffer_max_bytes > 0 else sys.maxsize,
            )
        except (ImportError, ValueError) as error:
            # The broadcaster's message names no setting ("the Redis URL"), and no password.
            msg = f"OPAL_BROADCAST_URI cannot be used: {error}"
            raise ValueError(msg) from error

    def _freeze_on_disconnect(self) -> bool:
        """Whether the endpoint freezes client-facing publishes during a backbone gap.

        The resync after the gap is the freeze's only recovery: a frozen publish is dropped,
        not held. So with the resync off, the server does not freeze.
        """
        freeze_on_disconnect = opal_server_config.BROADCAST_FREEZE_ON_DISCONNECT
        if (
            freeze_on_disconnect
            and self.broadcaster is not None
            and not opal_server_config.BROADCAST_RESYNC_ON_RECONNECT
        ):
            logger.warning(
                "BROADCAST_FREEZE_ON_DISCONNECT is enabled but BROADCAST_RESYNC_ON_RECONNECT "
                "is disabled — the resync is the freeze's only recovery path, so freezing is "
                "DISABLED to avoid silently losing updates published during a backbone gap. "
                "Re-enable BROADCAST_RESYNC_ON_RECONNECT to get the fleet-consistency freeze."
            )
            return False
        return freeze_on_disconnect

    async def _resync_clients(self) -> None:
        """Have this worker's clients fetch their policy and data again, after a backbone gap.

        The broadcaster calls it once it sent what it held. Each worker that had the gap
        resyncs its own clients, after a random wait up to BROADCAST_RESYNC_SETTLE_SECONDS so
        that the workers do not all at once. Each client is closed with 1012, without a reason
        as before 0.10.1, and connects again; the closes are spaced out too. A close that a
        peer does not take in time (``_close_unless_gone``) counts as not closed, so the next
        clients, and the broadcaster's reconnect hooks after this one, do not wait for it.
        """
        if not opal_server_config.BROADCAST_RESYNC_ON_RECONNECT:
            logger.info("Broadcaster recovered after a gap; client resync disabled")
            return
        settle = opal_server_config.BROADCAST_RESYNC_SETTLE_SECONDS
        if settle > 0:
            await asyncio.sleep(random.uniform(0, settle))  # noqa: S311  # a jitter, no secret
        connections = list(self.connection_manager.active_connections)
        logger.warning(
            "Broadcaster recovered after a gap; resyncing this worker's {count} clients "
            "so they re-fetch current policy + data state",
            count=len(connections),
        )
        closed = 0
        for index, websocket in enumerate(connections):
            if index > 0:
                await asyncio.sleep(random.uniform(0, _RESYNC_CLOSE_INTERVAL_SECONDS))  # noqa: S311  # a jitter, no secret
            closed += await _close_unless_gone(websocket, code=_CLOSE_SERVICE_RESTART)
        logger.info("Resynced this worker's clients: closed {closed} connection(s)", closed=closed)

    def close_refused_peers(self) -> None:
        """Close the connections of this worker's peers whose token was issued before a cutoff.

        For when the cutoffs changed: a peer's token is checked only when it connects. Each is
        closed with 1008, in the background and in a task of its own, so that a peer that does
        not read holds up no other. The closes start one after the other, as in
        ``_resync_clients``.
        """
        after = 0.0
        for websocket, claims in list(self._peers.items()):
            if not self._signer.is_before_cutoff(claims):
                continue
            # Closed once, also when the cutoffs change again meanwhile.
            del self._peers[websocket]
            closing = asyncio.create_task(_close_refused(websocket, after))
            self._closes_of_refused.add(closing)
            closing.add_done_callback(self._closes_of_refused.discard)
            after += random.uniform(0, _RESYNC_CLOSE_INTERVAL_SECONDS)  # noqa: S311  # a jitter, no secret

    def _add_routes(self, signer: JWTSigner, authenticator: WebsocketPeerAuthenticator) -> None:
        """Add ``/pubsub_client_info`` to ``api_router`` and ``/ws`` to ``pubsub_router``."""
        http_authenticator = JWTAuthenticator(signer)

        @self.api_router.get("/pubsub_client_info", response_model=dict[str, ClientInfo])
        async def client_info(
            claims: Annotated[JWTClaims, Depends(http_authenticator)],
        ) -> dict[str, ClientInfo]:
            """Every connected client's topics and connection query params.

            With authentication on, only a ``datasource`` token without
            an ``allowed_scopes`` claim may read them, as only it may list
            every scope.
            """
            try:
                require_unscoped_datasource(http_authenticator, claims)
            except Unauthorized as ex:
                logger.error("Unauthorized to get pub/sub client info: {!r}", ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
                raise
            return self.client_tracker.clients()

        @self.pubsub_router.websocket("/ws")
        async def websocket_rpc_endpoint(
            websocket: WebSocket,
            claims: Annotated[JWTClaims | HTTPException, Depends(authenticator)],
        ) -> None:
            """This is the main websocket endpoint the sidecar uses to register on policy updates.

            as you can see, this endpoint is protected by an HTTP
            Authorization Bearer token.
            """
            refusals = PeerRefusals(_peer_of(websocket, claims), self._refusals_of_peers)
            try:
                with current_refusals.set(refusals):
                    await self._serve_peer(websocket, claims)
            finally:
                await _close_unless_gone(websocket)

    async def _serve_peer(self, websocket: WebSocket, claims: JWTClaims | HTTPException) -> None:
        """Serve a ``/ws`` peer's connection until it ends; refused peers are not accepted.

        A refused peer has its answer after a while (``_hold_refused``).

        Args:
            websocket: The peer's websocket.
            claims: The claims of the peer's token, or why it is not valid.
        """
        if not self._origin_allowed(websocket):
            await self._hold_refused(websocket)
            return
        if isinstance(claims, HTTPException):
            log_refusal(
                # One of the verifier's few descriptions: none repeats the token.
                str(claims.detail),
                "Authentication failed with {status_code} due to error: {error}; refused the "
                "/ws connection from {address}",
                level="ERROR",
                status_code=claims.status_code,
                error=claims.detail,
                address=_address(websocket),
            )
            await self._hold_refused(websocket)
            return
        if claims.get("peer_type") == PeerType.listener:
            log_refusal(
                "a listener token",
                "Refused a /ws connection from {address}: a listener token is for an "
                "opal-client's own API; connect with a client or datasource token",
                address=_address(websocket),
            )
            await self._hold_refused(websocket)
            return
        expires_at = _expiry_of(claims)
        if not await _accept_unless_gone(websocket):
            return
        # Checked again: a cutoff that came since the handshake did not find this peer in _peers.
        # One that comes later does, as nothing is awaited from here until the peer is in it.
        if self._signer.is_before_cutoff(claims):
            await _close_refused(websocket)
            return
        self._peers[websocket] = claims
        try:
            await self._serve_accepted_peer(websocket, claims, expires_at)
        finally:
            self._peers.pop(websocket, None)

    async def _hold_refused(self, websocket: WebSocket) -> None:
        """Keep a refused ``/ws`` peer waiting for its answer, for ``_REFUSAL_HOLD_SECONDS``.

        A client that connects again as soon as it is refused then asks once in that time. The
        wait ends early when the peer leaves or the server stops. With ``_MAX_HELD_REFUSALS``
        waiting already, the peer has its answer at once.
        """
        if self._held_refusals >= _MAX_HELD_REFUSALS:
            of_worker = PeerRefusals("", self._refusals_of_peers)
            if of_worker.is_new("refused handshakes past the limit"):
                logger.warning(
                    "{count} refused /ws connections wait for their answer, the most that a "
                    "worker keeps waiting: further ones are refused at once, and their clients may "
                    "connect again at once. The lines of the refused connections say what to "
                    "change. This line comes once a minute at most.",
                    count=self._held_refusals,
                )
            return
        self._held_refusals += 1
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(_REFUSAL_HOLD_SECONDS):
                    while (await websocket.receive())["type"] != "websocket.disconnect":
                        pass
        finally:
            self._held_refusals -= 1

    async def _serve_accepted_peer(
        self, websocket: WebSocket, claims: JWTClaims, expires_at: int | None
    ) -> None:
        """Serve a ``/ws`` peer's connection until it ends, at ``expires_at`` at the latest."""
        source_host = None
        source_port = None
        if websocket.client is not None:
            source_host = websocket.client.host
            source_port = websocket.client.port
        expiry = None
        if expires_at is not None:
            expiry = asyncio.create_task(_close_when_expired(websocket, expires_at))
        with self.client_tracker.new_client(
            source_host, source_port, websocket.query_params
        ) as client_info:
            token = current_client.set(client_info)
            try:
                await self.endpoint.main_loop(websocket, claims=claims)
            finally:
                current_client.reset(token)
                if expiry is not None:
                    expiry.cancel()

    @staticmethod
    def _origin_allowed(websocket: WebSocket) -> bool:
        """Whether a ``/ws`` handshake's ``Origin``, when it has one, is allowed.

        It is allowed when it is one of ``OPAL_WS_ALLOWED_ORIGINS``; every
        handshake is when the setting is empty.
        """
        allowed = opal_server_config.WS_ALLOWED_ORIGINS
        origin = websocket.headers.get("origin")
        if not allowed or origin is None or origin in allowed:
            return True
        log_refusal(
            "an Origin that is not allowed",
            "Refused a /ws connection from {address}: its Origin {origin!r} is not "
            "one of OPAL_WS_ALLOWED_ORIGINS",
            address=_address(websocket),
            origin=origin,
        )
        return False

    @staticmethod
    async def _verify_permitted_topics(topics: TopicList | str, channel: RpcChannel) -> None:
        claims = channel.context.get("claims", {})
        if "permitted_topics" not in claims:
            return
        claim = claims["permitted_topics"]
        if not isinstance(claim, list) or not all(isinstance(topic, str) for topic in claim):
            log_refusal(
                "a permitted_topics claim that is not a list",
                "Refused a pub/sub call of client {client_id!r}: the token's permitted_topics "
                "claim is not a list of topics: {claim!r}",
                client_id=_client_id_for_log(),
                claim=topic_for_log(claim),
            )
            not_a_list = "the token's permitted_topics claim is not a list of topics"
            raise _RefusedError(reason=not_a_list)
        permitted = set(claim)
        topic_list = [topics] if isinstance(topics, str) else topics
        refused_topics = [topic for topic in topic_list if topic not in permitted]
        if refused_topics:
            shown_topics = topics_for_log(refused_topics)
            log_refusal(
                "a topic outside permitted_topics",
                "Refused a pub/sub call of client {client_id!r} on topics {topics}: the token's "
                "permitted_topics claim does not list them; give the client a token that does",
                client_id=_client_id_for_log(),
                topics=shown_topics,
            )
            raise _RefusedError(
                reason="the token's permitted_topics claim does not name every topic",
            )

    @staticmethod
    async def _reject_external_purge_channel(topics: TopicList | str, _channel: object) -> None:
        """Forbid external RPC peers from touching the server's own scope topics.

        ``SCOPES_PURGE_CHANNEL`` is a server-internal control channel: a purge
        command evicts every worker's ``GitPolicyFetcher`` caches fleet-wide.
        The only legitimate publishers
        are opal-server itself (delete / repoint) and the
        cross-server broadcaster relay — both call ``notify()`` with
        ``channel=None``, and channel restrictions run **only when a channel is
        present** (see ``EventNotifier.notify``/``subscribe``: ``if channel:``).
        So this restriction never fires for legitimate server traffic; it only
        sees an external websocket peer (a client/PDP).

        Without this gate any connected peer could forge a purge and churn the
        whole fleet's caches, because ``_verify_permitted_topics`` above
        default-allows tokens that carry no ``permitted_topics`` claim (the
        common case). No legitimate client ever names this channel — clients
        only publish to ``STATISTICS_ADD_CLIENT_CHANNEL`` — so rejecting it here
        blocks the forgery without affecting any real client (publish or
        subscribe); no client change/redeploy is required.

        ``SCOPES_REFUSED_TOPIC`` is refused for the same reasons: a message on
        it has the leader tell the clients of the scopes it names to fetch
        their whole policy.

        ``ALL_TOPICS`` is rejected too. It is exempt for *publish* (a publish
        never fans out to a specific-topic subscriber through it), but the same
        callback also guards *subscribe*, and ``EventNotifier.notify`` fans
        every published topic — the purge channel included — to the
        ``ALL_TOPICS`` subscriber bucket. So a peer subscribing to
        ``ALL_TOPICS`` would still receive purge traffic. No opal-client ever
        subscribes to ``ALL_TOPICS`` (only the broadcaster does, and that is
        ``channel=None`` so it never reaches this callback), so rejecting it
        from external peers is safe.
        """
        # Normalize: the notifier may hand us a single topic (str), a list, or
        # the ALL_TOPICS sentinel (also a str). An external peer may name
        # neither of the server's own topics nor ALL_TOPICS.
        topic_list = [topics] if isinstance(topics, str) else list(topics)
        server_topics = (
            ALL_TOPICS,
            opal_server_config.SCOPES_PURGE_CHANNEL,
            opal_server_config.SCOPES_REFUSED_TOPIC,
        )
        refused_topics = [topic for topic in topic_list if topic in server_topics]
        if refused_topics:
            log_refusal(
                "the purge channel",
                "Refused a pub/sub call of client {client_id!r} on topics {topics}: only "
                "opal-server itself may use them, whatever the token",
                client_id=_client_id_for_log(),
                topics=topics_for_log(refused_topics),
            )
            raise _RefusedError(
                reason=_SERVER_TOPIC_REFUSED,
            )

    @staticmethod
    async def _restrict_scope_topics_to_allowed_scopes(
        topics: TopicList | str, channel: RpcChannel
    ) -> None:
        """Keep a peer whose token lists its scopes to those scopes' topics.

        A scope's topics are ``<scope_id>:policy:<directory>`` and
        ``<scope_id>:data:<topic>``: what the server publishes for a scope and
        what a client with ``OPAL_SCOPE_ID`` subscribes to. When the token
        carries an ``allowed_scopes`` claim, a call naming a topic of any other
        scope is refused whole, as ``GET /scopes/{scope_id}/policy`` and
        ``/data`` refuse that token another scope.

        Scope ids may contain ``:``, so a topic is checked at every
        ``:policy:`` and ``:data:`` in it, and the text before each must be one
        of the token's scopes: ``a:data:b:data:x`` is both scope ``a``'s topic
        ``b:data:x`` and scope ``a:data:b``'s topic ``x``. Topics that belong to
        no scope (an unscoped client's topics, the statistics channel) and
        tokens without the claim are not affected here; a token with the claim
        may not subscribe to such topics
        (``_refuse_unscoped_subscribes_to_scoped_tokens``), and on a server
        with scopes a token without it that is not a ``datasource`` token may
        use no scope's topics at all (``_refuse_scope_topics_to_unscoped_tokens``).

        A refusal is logged here: the notifier's own log line for it fails to
        format.
        """
        claims = channel.context.get("claims", {})
        if "allowed_scopes" not in claims:
            return
        allowed_scopes = claims["allowed_scopes"]
        if not isinstance(allowed_scopes, list):
            log_refusal(
                "an allowed_scopes claim that is not a list",
                "Refused a pub/sub call: the token's allowed_scopes claim is not a "
                "list: {allowed_scopes!r}",
                allowed_scopes=allowed_scopes,
            )
            raise _RefusedError(
                reason="the token's allowed_scopes claim is not a list",
            )
        topic_list = [topics] if isinstance(topics, str) else list(topics)
        foreign_topics = [
            topic
            for topic in topic_list
            if any(scope_id not in allowed_scopes for scope_id in scope_ids_in(topic))
        ]
        if foreign_topics:
            shown_topics = topics_for_log(foreign_topics)
            log_refusal(
                "a topic outside the token's scopes",
                "Refused a pub/sub call on topics outside the token's scopes "
                "{allowed_scopes}: {topics}",
                allowed_scopes=allowed_scopes,
                topics=shown_topics,
            )
            raise _RefusedError(
                reason=_SCOPE_TOPIC_REFUSED,
            )
