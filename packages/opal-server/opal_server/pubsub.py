import asyncio
import hashlib
import json
import random
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Any, override
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from fastapi_websocket_pubsub import (
    ALL_TOPICS,
    EventBroadcaster,
    TopicList,
)
from fastapi_websocket_pubsub.event_notifier import (
    EventNotifier,
    SubscriberId,
    Subscription,
)
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    WebSocketRpcEventNotifier,
)
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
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
from opal_server.broadcast_redis import (
    EndOnLossBroadcast,
    ResubscribingBroadcast,
    check_redis_url,
    is_redis_url,
)
from opal_server.config import opal_server_config
from opal_server.data.data_update_publisher import (
    DataUpdateTooLarge,
    TooBigForTheBackbone,
    check_data_update_size,
    json_size,
    refuse_too_big_for_the_backbone,
)
from opal_server.publisher import warn_on_unescaped_percent_in_uri
from opal_server.pubsub_resilience import (
    POSTGRES_NOTIFY_MAX_BYTES,
    BroadcasterDownError,
    FreezablePubSubEndpoint,
    ReconnectingBroadcaster,
    SafeConnectionManager,
    StockBroadcaster,
    backbone_is_postgres,
    topic_for_log,
    topics_for_log,
)
from opal_server.ws_refusals import PeerRefusals, current_refusals, is_new_to, log_refusal
from pydantic import BaseModel, ValidationError
from starlette.websockets import WebSocketDisconnect, WebSocketState

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Coroutine,
        Generator,
        Iterable,
        Sequence,
    )

    from fastapi_websocket_rpc import RpcChannel
    from opal_common.authentication.signer import JWTSigner
    from starlette.datastructures import QueryParams

# What a subscription calls with each message published on its topic, and the
# message's data: whatever the publisher sent.
type _EventCallback = Callable[[Subscription, Any], Awaitable[object]]

OPAL_CLIENT_INFO_PARAM_PREFIX = "__opal_"
OPAL_CLIENT_INFO_CLIENT_ID = f"{OPAL_CLIENT_INFO_PARAM_PREFIX}client_id"

NOTIFY_CHANNEL_CLOSED_METRIC = "opal_server.pubsub.notify_channel_closed"
# How long a subscriber whose connection closed is remembered: within it, its
# further unacknowledged messages log at DEBUG; after it, the next one logs a
# WARNING again.
_CLOSED_SUBSCRIBER_MEMORY_SECONDS = 60.0

# Reasons that more than one check gives (see _Refused).
_SERVER_TOPIC_REFUSED = "the token may not use opal-server's own topics"
_SCOPE_TOPIC_REFUSED = (
    "the token may use only the topics of its allowed_scopes: check the client's OPAL_SCOPE_ID"
)


class _Refused(Unauthorized):
    """A ``/ws`` call the server refuses, and the ``reason`` the peer's connection closes with.

    A websocket close takes a reason of at most 123 bytes. It goes to the peer's log: it names
    what to change, and nothing the peer sent.
    """

    def __init__(self, description: str, reason: str) -> None:
        super().__init__(description=description)
        self.reason = reason


async def _keep_refusals(channel: RpcChannel) -> None:
    """Have ``channel`` keep why a call was refused, for the close of its connection."""
    channel.register_error_handler([_keep_refusal, _refuse_unreadable])


async def _keep_refusal(channel: RpcChannel, error: Exception) -> None:
    """Put the reason of the refusal behind ``error``, if there is one, on the peer's websocket.

    The library drops the error of a call and ends the connection. A refusal can be the
    error's context, as when a library log line for it fails to format.
    """
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (_Refused, DataUpdateTooLarge, TooBigForTheBackbone)):
            reason = cause.reason if isinstance(cause, _Refused) else cause.detail
            channel.context["peer_websocket"].state.pubsub_refusal = reason
            return
        cause = cause.__context__


async def _refuse_unreadable(channel: RpcChannel, error: Exception) -> None:
    """Refuse a message that is JSON but no RPC message, which ``error`` says.

    The library logs an ERROR for each and goes on, so a peer could fill the log.

    Raises:
        Unauthorized: ``error`` is that of such a message.
    """
    if not isinstance(error, ValidationError):
        return
    log_refusal(
        "a message that is no RPC message",
        "Refused a message of pub/sub client {client_id!r}: it is not a pub/sub RPC message; "
        "closing the peer's connection",
        client_id=_client_id_for_log(),
    )
    reason = "a message is not a pub/sub RPC message"
    refusal = _Refused(reason, reason=reason)
    await _keep_refusal(channel, refusal)
    raise refusal from error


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
        Unauthorized: a topic is not one the token may publish on.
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
    raise _Refused(
        description=(
            f"This token may not publish on topics {shown_topics}: only a "
            "datasource token without an 'allowed_scopes' claim may publish "
            "outside a token's own scopes' topics"
        ),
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
        Unauthorized: the data is bigger than ``max_bytes``.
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
    raise _Refused(
        description=(
            f"This token may publish at most {max_bytes} bytes of data; the publish "
            f"on topics {shown_topics} has {size}"
        ),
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
        Unauthorized: a topic belongs to a scope.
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
    raise _Refused(
        description=(
            f"A token without an 'allowed_scopes' claim may not use scope topics {shown_topics}"
        ),
        reason="the token needs an allowed_scopes claim that names the scope",
    )


def _server_topics() -> list[str]:
    """The topics opal-server publishes on for its own workers, by their configured names.

    They are the git webhook trigger and scope refreshes, the broadcaster
    keepalive, and the statistics channels.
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
    refused whole. The scope purge channel is refused to every peer
    (``PubSub._reject_external_purge_channel``).

    Args:
        topics: the topics of the subscribe, as the peer sent them.
        claims: the claims of the token the peer connected with.

    Raises:
        Unauthorized: a topic is one only opal-server may subscribe to.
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
    raise _Refused(
        description=(
            f"Topics {shown_topics} are server-internal: only a datasource token "
            "without an 'allowed_scopes' claim may subscribe to them"
        ),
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
        Unauthorized: a topic belongs to no scope.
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
    raise _Refused(
        description=(
            f"Topics {shown_topics} belong to no scope: a token with an "
            "'allowed_scopes' claim may subscribe only to its scopes' topics"
        ),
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


def _peer_left(channel: RpcChannel, error: Exception) -> bool:
    """Whether a send to ``channel``'s peer failed with ``error`` because the connection is closing.

    Either the peer left (uvicorn's ``ClientDisconnected`` is an
    ``OSError``, which starlette raises as ``WebSocketDisconnect``), or
    either side already closed it while the message was on its way (starlette
    raises a ``RuntimeError`` for a send after the close).

    The ``/ws`` route puts the peer's websocket in the channel's context.
    """
    if isinstance(error, (WebSocketDisconnect, OSError)):
        return True
    websocket = channel.context.get("peer_websocket")
    if not isinstance(error, RuntimeError) or websocket is None:
        return False
    return WebSocketState.DISCONNECTED in (
        websocket.application_state,
        websocket.client_state,
    )


async def _accept_unless_gone(websocket: WebSocket) -> bool:
    """Accept a ``/ws`` peer's websocket; False when the peer left during the handshake.

    A peer that leaves before the accept completes makes uvicorn raise
    ``ClientDisconnected`` (an ``OSError``). Accepted inside the RPC
    endpoint's main loop instead, that is logged as "Failed to serve", with a
    traceback.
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


async def _close_channel(channel: RpcChannel) -> None:
    if channel.isClosed():
        return
    try:
        await channel.close()
    except Exception as exc:  # noqa: BLE001  # best effort: the connection is dropped either way
        logger.debug("Closing a pub/sub peer's connection failed: {exc!r}", exc=exc)


class _PeerNotifier(WebSocketRpcEventNotifier):
    """The notifier, delivering to ``/ws`` peers without waiting for them.

    The library delivers a published message to each subscriber of a topic
    in turn, and each delivery to a peer waits for the peer's
    acknowledgement, so a peer that does not acknowledge would hold up the
    other subscribers of its topics and whatever waits for the publish (the
    publisher's tasks, the scope syncs). Here a delivery to a peer runs as
    a task of its own, and the publish goes on at once; the server's own
    subscriptions (those without a channel) are called as before.

    A peer that does not acknowledge a message within ``reply_timeout``
    seconds, or that has ``max_pending`` messages it has not acknowledged,
    or whose next message would take the data it has not acknowledged past
    ``max_pending_bytes`` (counted as compact JSON; a peer with nothing
    pending always gets one message), gets a WARNING and its connection
    closed, which ends its pending deliveries. opal-client acknowledges at
    once, and connects again when its connection closes. 0 (or None)
    disables any of these limits.

    A peer past ``max_pending`` or ``max_pending_bytes``, or whose
    deliveries time out, gets one WARNING and one close per connection,
    whichever comes first: until its connection is gone, the deliveries to
    it are dropped, with no log line and no task, and the later timeouts of
    its deliveries in flight log nothing and close nothing. The WARNING for
    a limit gives what the peer has pending and how long it has been
    silent: the seconds since its last acknowledgement, or since the first
    of its pending deliveries when it has acknowledged none of them.

    A peer whose connection closes with messages it has not acknowledged
    fails each of them with ``RpcChannelClosedException``; each counts
    ``opal_server.pubsub.notify_channel_closed``, the first for a subscriber
    logs one WARNING, and the rest within
    ``_CLOSED_SUBSCRIBER_MEMORY_SECONDS`` log at DEBUG. When the server
    closed the connection itself, past a limit or the reply timeout, that
    close's WARNING is the subscriber's one WARNING, and each of them logs
    at DEBUG.
    """

    def __init__(
        self,
        reply_timeout: float | None,
        max_pending: int | None,
        clock: Callable[[], float] = time.monotonic,
        max_pending_bytes: int | None = None,
    ) -> None:
        """Start with no delivery pending and no closed subscriber remembered.

        Args:
            reply_timeout: Seconds a peer has to acknowledge a message; 0 or
                None for no limit.
            max_pending: How many messages a peer may leave unacknowledged; 0
                or None for no limit.
            clock: Monotonic seconds, for the memory of closed subscribers
                and how long a peer has been silent.
            max_pending_bytes: How many bytes of data a peer may leave
                unacknowledged; 0 or None for no limit.
        """
        super().__init__()
        self._reply_timeout = reply_timeout or None
        self._max_pending = max_pending or None
        self._max_pending_bytes = max_pending_bytes or None
        self._tasks: set[asyncio.Task[None]] = set()
        self._pending: dict[str, int] = {}
        self._pending_bytes: dict[str, int] = {}
        # A /ws peer's channel id -> when it last acknowledged a message, or
        # was sent the first of its pending ones if it has acknowledged none
        # of them; kept while it has messages pending.
        self._silent_since: dict[str, float] = {}
        # The channel ids of /ws peers past a limit or the reply timeout whose
        # connection is closing; each goes when its peer's connection is gone.
        self._closing: set[str] = set()
        # The last data sized, and its size: a publish hands every subscriber
        # the same object, so it is serialized once, not once per peer.
        self._sized: tuple[object, int] = (None, 0)
        self._clock = clock
        # Subscriber id -> when its WARNING was logged, oldest first.
        self._closed_subscribers: dict[SubscriberId, float] = {}
        # Subscriber id -> the topics it is subscribed to.
        self._subscriber_topics: dict[SubscriberId, set[str]] = {}
        # A /ws peer's channel id -> the subscriber ids it subscribed as.
        self._channel_subscribers: dict[str, set[SubscriberId]] = {}
        # A subscriber id -> the channel id of the /ws peer it subscribed for.
        self._subscriber_channel: dict[SubscriberId, str] = {}
        # A /ws peer's channel id -> each topic its subscriber ids hold, and how
        # many of them hold it: the peer's topic count, kept as they subscribe
        # and unsubscribe, so counting costs nothing per topic held.
        self._channel_topics: dict[str, dict[str, int]] = {}

    async def restrict(self, topics: TopicList, channel: RpcChannel) -> None:
        """Run the channel restrictions on ``topics``, as a subscribe and a publish do.

        Raises:
            Unauthorized: ``channel``'s peer may not use one of the topics.
        """
        for restriction in self._channel_restrictions:
            await restriction(topics, channel)

    @override
    async def subscribe(
        self,
        subscriber_id: SubscriberId,
        topics: TopicList | str,
        callback: _EventCallback,
        channel: RpcChannel | None = None,
    ) -> list[Subscription]:
        """Subscribe ``subscriber_id`` to ``topics``; a peer's deliveries run apart.

        The topics each subscriber and each ``/ws`` peer holds are counted.
        """
        if channel is not None:
            callback = self._delivered_apart(callback, channel)
        subscriptions = await super().subscribe(subscriber_id, topics, callback, channel)
        held = self._subscriber_topics.setdefault(subscriber_id, set())
        added = {subscription.topic for subscription in subscriptions} - held
        held.update(added)
        if channel is not None:
            self._channel_subscribers.setdefault(channel.id, set()).add(subscriber_id)
            self._subscriber_channel[subscriber_id] = channel.id
            counts = self._channel_topics.setdefault(channel.id, {})
            for topic in added:
                counts[topic] = counts.get(topic, 0) + 1
        return subscriptions

    @override
    async def unsubscribe(
        self, subscriber_id: SubscriberId, topics: TopicList | None = None
    ) -> None:
        """Unsubscribe ``subscriber_id`` from ``topics``, or from every topic it holds when None.

        A topic's key goes with its last subscriber, so the topics of
        peers that left take no memory; the library keeps every key
        forever. A topic the subscriber is not subscribed to is skipped.
        """
        async with self._get_subscribers_lock():
            held = self._subscriber_topics.get(subscriber_id, set())
            if topics is None:
                topics = list(held)
            for topic in topics:
                subscribers = self._topics.get(topic)
                if subscribers is not None:
                    subscribers.pop(subscriber_id, None)
                    if not subscribers:
                        del self._topics[topic]
                if topic in held:
                    held.discard(topic)
                    self._uncount(subscriber_id, topic)
            if not held:
                self._subscriber_topics.pop(subscriber_id, None)
                self._subscriber_channel.pop(subscriber_id, None)
            await EventNotifier.trigger_events(self._on_unsubscribe_events, subscriber_id, topics)

    def _uncount(self, subscriber_id: SubscriberId, topic: str) -> None:
        """Take a topic ``subscriber_id`` no longer holds off its peer's topic count."""
        channel_id = self._subscriber_channel.get(subscriber_id)
        if channel_id is None:
            return
        counts = self._channel_topics.get(channel_id)
        if counts is None:
            return
        holders = counts.pop(topic, 0) - 1
        if holders > 0:
            counts[topic] = holders
        if not counts:
            del self._channel_topics[channel_id]

    def held_topics(self, subscriber_id: SubscriberId) -> set[str]:
        """The topics ``subscriber_id`` is subscribed to (the live set; do not change it)."""
        return self._subscriber_topics.get(subscriber_id, set())

    def channel_topic_count(self, channel: RpcChannel, more: Iterable[str] = ()) -> int:
        """How many topics the ``/ws`` peer on ``channel`` holds, and would hold with ``more``.

        That is how many topics it is subscribed to. Each topic counts once.

        It takes time in the topics of ``more``, not in those the peer
        holds.
        """
        counts = self._channel_topics.get(channel.id, {})
        return len(counts) + len({topic for topic in more if topic not in counts})

    async def forget_channel(self, channel: RpcChannel) -> None:
        """Unsubscribe a ``/ws`` peer that disconnected from every topic, then forget its channel.

        It is unsubscribed by the subscriber ids its channel subscribed as,
        and by its channel's id, which its statistics record is filed under,
        so the record goes too when the peer subscribed to nothing; then the
        channel is forgotten, and that it was closing.

        The endpoint's own unsubscribe of the peer may have run first;
        an id unsubscribed twice has nothing left the second time.
        """
        subscriber_ids = self._channel_subscribers.pop(channel.id, set())
        for subscriber_id in subscriber_ids | {channel.id}:
            await self.unsubscribe(subscriber_id)
        self._channel_topics.pop(channel.id, None)
        self._closing.discard(channel.id)

    def pending(self, channel: RpcChannel) -> int:
        """How many messages ``channel``'s peer has not acknowledged yet."""
        return self._pending.get(channel.id, 0)

    def _delivered_apart(self, callback: _EventCallback, channel: RpcChannel) -> _EventCallback:
        async def deliver(subscription: Subscription, data: object) -> None:
            if channel.isClosed() or channel.id in self._closing:
                return
            pending = self.pending(channel)
            if self._max_pending is not None and pending >= self._max_pending:
                self._close_past_limit(
                    channel,
                    "A pub/sub peer has {pending} messages it has not acknowledged; "
                    "closing its connection",
                )
                return
            size = self._size_of(data) if self._max_pending_bytes is not None else 0
            pending_bytes = self._pending_bytes.get(channel.id, 0)
            if (
                self._max_pending_bytes is not None
                and pending_bytes > 0
                and pending_bytes + size > self._max_pending_bytes
            ):
                self._close_past_limit(
                    channel,
                    "A pub/sub peer has {pending_bytes} bytes it has not acknowledged, "
                    "and a message of {size} bytes would take it past "
                    "{max_bytes} bytes (OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES); "
                    "closing its connection",
                    size=size,
                    max_bytes=self._max_pending_bytes,
                )
                return
            self._pending[channel.id] = pending + 1
            self._silent_since.setdefault(channel.id, self._clock())
            if size:
                self._pending_bytes[channel.id] = pending_bytes + size
            task = self._spawn(self._deliver(callback, channel, subscription, data))
            task.add_done_callback(lambda _: self._acknowledged(channel, size))

        return deliver

    def _close_past_limit(self, channel: RpcChannel, warning: str, **fields: Any) -> None:
        """Log ``warning`` for ``channel``'s peer, which is past a limit, and close its connection.

        Deliveries to the peer are dropped until it is gone.

        The WARNING has the fields ``pending`` (messages), ``pending_bytes``
        (None when ``max_pending_bytes`` is off, as bytes are not counted
        then) and ``silent_seconds``, besides ``fields``.
        """
        self._start_closing(channel)
        now = self._clock()
        silent_seconds = round(now - self._silent_since.get(channel.id, now), 1)
        if self._max_pending_bytes is None:
            pending_bytes = None
            held = "{pending} messages pending, bytes not counted"
        else:
            pending_bytes = self._pending_bytes.get(channel.id, 0)
            held = "{pending} messages and {pending_bytes} bytes pending"
        # Both parts are templates; the line's fields are filled in by the logger.
        template = f"{warning} ({held}; silent for {{silent_seconds}} seconds)"
        logger.warning(
            template,
            pending=self.pending(channel),
            pending_bytes=pending_bytes,
            silent_seconds=silent_seconds,
            **fields,
        )
        self._spawn(_close_channel(channel))

    def _start_closing(self, channel: RpcChannel) -> None:
        """Mark ``channel``'s peer as closing: deliveries to it are dropped until it is gone.

        The server is closing the peer and logs a WARNING for it. Its
        subscribers count as logged in the memory of closed subscribers, so a
        delivery in flight that then fails on the close logs at DEBUG, even
        once the peer is forgotten.
        """
        self._closing.add(channel.id)
        for subscriber_id in self._channel_subscribers.get(channel.id, set()):
            self._remember_closed(subscriber_id)

    def _size_of(self, data: object) -> int:
        """How many bytes ``data`` takes as compact JSON.

        It is measured once for the data of a publish.
        """
        sized, size = self._sized
        if data is not sized:
            text = json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)
            size = len(text.encode("utf-8", "surrogatepass"))
            self._sized = (data, size)
        return size

    async def _deliver(
        self,
        callback: _EventCallback,
        channel: RpcChannel,
        subscription: Subscription,
        data: object,
    ) -> None:
        try:
            await asyncio.wait_for(callback(subscription, data), self._reply_timeout)
        except TimeoutError:
            if channel.isClosed() or channel.id in self._closing:
                return
            self._start_closing(channel)
            logger.warning(
                "A pub/sub peer did not acknowledge a message on topic {topic} within "
                "{timeout} seconds; closing its connection",
                topic=topic_for_log(subscription.topic),
                timeout=self._reply_timeout,
            )
            await _close_channel(channel)
        except RpcChannelClosedException:
            self._note_channel_closed(subscription.subscriber_id, subscription.topic)
        except Exception as error:
            if _peer_left(channel, error):
                logger.debug(
                    "A pub/sub peer left before a message on topic {topic} reached it: {error!r}",
                    topic=topic_for_log(subscription.topic),
                    error=error,
                )
                return
            logger.exception(
                "Failed to deliver a message on topic {topic} to a pub/sub peer",
                topic=topic_for_log(subscription.topic),
            )
        else:
            if channel.id in self._silent_since:
                self._silent_since[channel.id] = self._clock()

    def _note_channel_closed(self, subscriber_id: SubscriberId, topic: object) -> None:
        """Count and log a message whose subscriber's connection closed before it was acknowledged.

        The log is a WARNING the first time for the subscriber, DEBUG while it
        is remembered.
        """
        metrics.increment(NOTIFY_CHANNEL_CLOSED_METRIC)
        if self._remember_closed(subscriber_id):
            logger.warning(
                "Pub/sub subscriber {subscriber_id} disconnected with messages "
                "still unacknowledged (first topic {topic})",
                subscriber_id=subscriber_id,
                topic=topic_for_log(topic),
            )
        else:
            logger.debug(
                "Pub/sub subscriber {subscriber_id} disconnected before "
                "acknowledging a message on topic {topic}",
                subscriber_id=subscriber_id,
                topic=topic_for_log(topic),
            )

    def _remember_closed(self, subscriber_id: SubscriberId) -> bool:
        """Whether this subscriber is new to the memory; it is in it after."""
        return is_new_to(
            self._closed_subscribers,
            subscriber_id,
            self._clock(),
            _CLOSED_SUBSCRIBER_MEMORY_SECONDS,
        )

    def _acknowledged(self, channel: RpcChannel, size: int = 0) -> None:
        left = self._pending.get(channel.id, 1) - 1
        if left > 0:
            self._pending[channel.id] = left
        else:
            self._pending.pop(channel.id, None)
            self._silent_since.pop(channel.id, None)
        if size:
            left_bytes = self._pending_bytes.get(channel.id, size) - size
            if left_bytes > 0:
                self._pending_bytes[channel.id] = left_bytes
            else:
                self._pending_bytes.pop(channel.id, None)

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        # Held until done: the event loop keeps only weak references to tasks.
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


def _topics_argument(topics: object) -> list[str]:
    """The ``topics`` a ``/ws`` peer sent, as a list of strings.

    The library iterates whatever it is given: a JSON object would be
    iterated by its keys, past checks that read the value as sent, so
    anything but a list of strings, or one string (one topic), is refused.

    Raises:
        Unauthorized: ``topics`` is not a list of strings or a string.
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
    not_a_list = "'topics' must be a list of strings"
    raise _Refused(not_a_list, reason=not_a_list)


class _PeerRpcMethods(RpcEventServerMethods):
    """The RPC methods a ``/ws`` peer calls, with checks on subscribe, unsubscribe and publish.

    The checks are on ``subscribe``, ``unsubscribe`` and ``publish``.

    Every call's ``topics`` must be a list of strings (``_topics_argument``),
    with authentication on or off, and every check gets that same list,
    de-duplicated. A subscribe leaves out of what it hands the library the
    topics the peer holds already.

    The notifier's channel restrictions run on subscribe and on publish
    alike, and are given only the topics and the channel, so a rule for
    subscribes or publishes alone runs here, before the notifier and its
    restrictions: which topics a token may publish on, and how much data
    (``max_publish_bytes``, None for no limit). With authentication off these
    rules check nothing, as ``require_peer_type`` checks nothing.

    A refused call raises ``Unauthorized`` out of the call, and the server
    closes the peer's connection. So the restrictions run here first, on
    subscribe and on publish: the library's subscribe catches a refusal and
    answers False, and it publishes in a task of its own when the peer does
    not wait for the publish (``sync``), where a refusal would end nothing.
    """

    def __init__(
        self,
        event_notifier: _PeerNotifier,
        authenticator: WebsocketPeerAuthenticator,
        *,
        max_publish_bytes: int | None = None,
        max_topics_per_subscribe: int | None = None,
        max_topics: int | None = None,
        max_topic_length: int | None = None,
        worker_id: str = "",
    ) -> None:
        """Serve a peer's calls on ``event_notifier``, with the limits given.

        Args:
            event_notifier: The server's notifier.
            authenticator: The ``/ws`` authenticator; its checks run only
                when it is enabled.
            max_publish_bytes: The most bytes of data a publish may carry;
                None for no limit.
            max_topics_per_subscribe: The most topics one call may name; None
                for no limit.
            max_topics: The most topics a peer may hold; None for no limit.
            max_topic_length: The most characters a topic may have; None for
                no limit.
            worker_id: This worker's id in the statistics, which the peer's
                statistics record names.
        """
        super().__init__(event_notifier)
        self._notifier = event_notifier
        self._authenticator = authenticator
        self._max_publish_bytes = max_publish_bytes
        self._max_topics_per_subscribe = max_topics_per_subscribe
        self._max_topics = max_topics
        self._max_topic_length = max_topic_length
        self._worker_id = worker_id

    @override
    async def subscribe(self, topics: TopicList | None = None) -> bool:
        """Subscribe the peer to ``topics``, de-duplicated, once every check has passed on all.

        The topics the peer holds already are then left out, and with none
        left nothing is subscribed.

        The library adds a subscription for every topic of every call, and
        a publish is sent once per subscription, so a topic named again
        would reach the peer once per copy and keep each copy in memory.

        Raises:
            Unauthorized: the call is past a limit, or names a topic the
                peer's token or a channel restriction refuses.
        """
        topics = list(dict.fromkeys(_topics_argument(topics)))
        self._refuse_long_topics(topics)
        self._refuse_too_many_topics(topics)
        if self._authenticator.enabled:
            claims = self.channel.context.get("claims", {})
            _refuse_server_topic_subscribes(topics, claims)
            _refuse_unscoped_subscribes_to_scoped_tokens(topics, claims)
        await self._notifier.restrict(topics, self.channel)
        held = self._notifier.held_topics(await self._get_channel_id_())
        topics = [topic for topic in topics if topic not in held]
        if not topics:
            return True
        return await super().subscribe(topics=topics)

    @override
    async def unsubscribe(self, topics: TopicList | None = None) -> bool:
        """Unsubscribe the peer from ``topics``, de-duplicated and held to a subscribe's limits.

        Those are the topics one call may name, and their length.

        Topics the peer is not subscribed to are skipped, with one DEBUG
        line for the call. The library's own unsubscribe logged a WARNING for
        each and removed it from the list it walked, so one call naming many
        such topics held the event loop.

        Raises:
            Unauthorized: the call is past a limit.
        """
        topics = list(dict.fromkeys(_topics_argument(topics)))
        self._refuse_long_topics(topics)
        self._refuse_too_many_topics(topics, call="unsubscribe")
        subscriber_id = await self._get_channel_id_()
        held = self._notifier.held_topics(subscriber_id)
        dropped = [topic for topic in topics if topic in held]
        if len(dropped) < len(topics):
            logger.debug(
                "A pub/sub peer unsubscribed from {count} topics it is not subscribed to; skipped",
                count=len(topics) - len(dropped),
            )
        if dropped:
            await self.event_notifier.unsubscribe(subscriber_id, dropped)
        return True

    def _refuse_long_topics(self, topics: list[str]) -> None:
        """Refuse a call that names a topic longer than ``max_topic_length`` characters.

        The call is a subscribe, unsubscribe or publish.

        A subscriber gets each message with its topic, and the notifier keeps
        every topic a peer holds, so a topic's length counts against the room
        the publish limit leaves in a client's message and against memory.
        Applies with authentication on or off, to every token.

        Raises:
            Unauthorized: a topic is longer than the limit.
        """
        limit = self._max_topic_length
        if limit is None:
            return
        for topic in topics:
            if len(topic) <= limit:
                continue
            log_refusal(
                "OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH",
                "Refused a pub/sub call naming the topic {topic}: it is {length} "
                "characters, more than the {limit} OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH "
                "allows; closing the peer's connection",
                topic=topic_for_log(topic),
                length=len(topic),
                limit=limit,
            )
            raise _Refused(
                description=f"A topic is {len(topic)} characters; at most {limit}",
                reason=(
                    "a topic is longer than the server's "
                    f"OPAL_PUBSUB_CLIENT_MAX_TOPIC_LENGTH ({limit}) allows"
                ),
            )

    def _refuse_too_many_topics(self, topics: list[str], call: str = "subscribe") -> None:
        """Refuse a call that names more topics than one call may, or holds the peer to too many.

        A subscribe is refused when it would leave the peer with more topics
        than it may hold.

        The notifier keeps every topic a peer holds until the peer leaves,
        whatever its token, so these limits apply with authentication on or
        off. Topics the peer holds already do not count twice.

        Args:
            topics: the call's topics, de-duplicated.
            call: "subscribe", "unsubscribe" or "publish"; only a subscribe
                is held to the topics a peer may hold.

        Raises:
            Unauthorized: the call is past a limit.
        """
        limit = self._max_topics_per_subscribe
        if limit is not None and len(topics) > limit:
            self._refuse_topics(
                call,
                len(topics),
                f"one {call} may name",
                limit,
                "OPAL_PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE",
            )
        limit = self._max_topics
        if limit is None or call != "subscribe":
            return
        count = self._notifier.channel_topic_count(self.channel, topics)
        if count > limit:
            self._refuse_topics(
                call, count, "a peer may hold", limit, "OPAL_PUBSUB_CLIENT_MAX_TOPICS"
            )

    def _refuse_topics(self, call: str, count: int, what: str, limit: int, setting: str) -> None:
        log_refusal(
            setting,
            "Refused a pub/sub {call}: it comes to {count} topics, and {what} at "
            "most {limit} ({setting}); closing the peer's connection",
            call=call,
            count=count,
            what=what,
            limit=limit,
            setting=setting,
        )
        raise _Refused(
            description=f"{count} topics, and {what} at most {limit}",
            reason=f"{count} topics are more than the server's {setting} ({limit}) allows",
        )

    @override
    async def publish(
        self,
        topics: TopicList | None = None,
        data: object = None,
        sync: bool = True,
        notifier_id: str | None = None,
    ) -> bool:
        """Publish ``data`` on ``topics``, de-duplicated, once every check has passed.

        It goes to this worker's subscribers and through the broadcaster.

        A data source's update (a ``datasource`` token without an
        ``allowed_scopes`` claim, or any peer with authentication off) is held
        to ``OPAL_DATA_UPDATE_MAX_BYTES``, as the data update routes hold it.
        Any publish is held, on a Postgres backbone, to what its NOTIFY takes,
        before any subscriber gets it: a bigger one would reach this worker's
        subscribers and no other's. A client's statistics record is no data
        update and is not held to NOTIFY: refusing it would close the
        client's connection each time it connects.

        Raises:
            Unauthorized: the call is past a limit, or names a topic the
                peer's token may not publish on.
            DataUpdateTooLarge: a data source's update is bigger than
                ``OPAL_DATA_UPDATE_MAX_BYTES`` allows.
            TooBigForTheBackbone: the publish is too big for a Postgres
                backbone's NOTIFY.
        """
        topics = list(dict.fromkeys(_topics_argument(topics)))
        self._refuse_long_topics(topics)
        self._refuse_too_many_topics(topics, call="publish")
        claims = self.channel.context.get("claims", {})
        if self._authenticator.enabled:
            _refuse_publishes_outside_peer_topics(topics, claims)
            self._refuse_publishes_in_own_scope(topics, claims)
            _refuse_large_publishes(topics, data, claims, self._max_publish_bytes)
        statistics_channel = opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL
        if not self._authenticator.enabled or is_unscoped_datasource(claims):
            # Not held to the client limit above: a data source's update.
            check_data_update_size(topics, json_size(data))
        refuse_too_big_for_the_backbone(
            [topic for topic in topics if topic != statistics_channel], data
        )
        await self._notifier.restrict(topics, self.channel)
        if statistics_channel in topics:
            topics = [topic for topic in topics if topic != statistics_channel]
            published = await super().publish(
                topics=[statistics_channel],
                data=self._own_statistics_record(data),
                sync=sync,
                notifier_id=notifier_id,
            )
            if not topics:
                return published
        return await super().publish(topics=topics, data=data, sync=sync, notifier_id=notifier_id)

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
            Unauthorized: a topic is one of the token's scopes' topics.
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
        raise _Refused(
            description=(
                f"This token may not publish on topics {shown_topics}: only a datasource "
                "token may publish updates while OPAL_WS_CLIENT_PUBLISH_IN_OWN_SCOPE is off"
            ),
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
) -> None:
    """Close a ``/ws`` connection, unless it is gone already.

    The server closed it itself when the peer did not acknowledge in time
    (``_PeerNotifier``), or the peer dropped or closed it first; a close
    then has nothing to close, and would raise into the ASGI server.
    """
    if WebSocketState.DISCONNECTED in (
        websocket.application_state,
        websocket.client_state,
    ):
        return
    try:
        await websocket.close(code, reason)
    except (WebSocketDisconnect, RuntimeError, OSError) as exc:
        logger.debug("A pub/sub peer's connection was gone at close: {exc!r}", exc=exc)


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
                PubSub use for broadcasting. Defaults to BROADCAST_URI. None
                means no broadcasting.
            client_reply_timeout (float, optional): Seconds a /ws peer has to
                acknowledge a message before its connection is closed; 0 waits
                without a limit. Defaults to PUBSUB_CLIENT_REPLY_TIMEOUT.
            client_max_pending (int, optional): How many messages a /ws peer may
                leave unacknowledged before its connection is closed; 0 for no
                limit. Defaults to PUBSUB_CLIENT_MAX_PENDING.
            client_max_pending_bytes (int, optional): How many bytes of data (as
                JSON) a /ws peer may leave unacknowledged before its connection
                is closed; 0 for no limit. Defaults to
                PUBSUB_CLIENT_MAX_PENDING_BYTES.

        Raises:
            RuntimeError: the pub/sub library's internals moved, so the
                connection manager cannot be replaced.
        """
        broadcaster_uri = load_conf_if_none(broadcaster_uri, opal_server_config.BROADCAST_URI)
        if broadcaster_uri is not None:
            warn_on_unescaped_percent_in_uri(broadcaster_uri)
        client_reply_timeout = load_conf_if_none(
            client_reply_timeout, opal_server_config.PUBSUB_CLIENT_REPLY_TIMEOUT
        )
        self.client_reply_timeout: float | None = client_reply_timeout or None
        client_max_pending = load_conf_if_none(
            client_max_pending, opal_server_config.PUBSUB_CLIENT_MAX_PENDING
        )
        self.client_max_pending: int | None = client_max_pending or None
        client_max_pending_bytes = load_conf_if_none(
            client_max_pending_bytes, opal_server_config.PUBSUB_CLIENT_MAX_PENDING_BYTES
        )
        self.client_max_pending_bytes: int | None = client_max_pending_bytes or None
        client_max_publish_bytes = opal_server_config.PUBSUB_CLIENT_MAX_PUBLISH_BYTES
        self.client_max_publish_bytes: int | None = (
            client_max_publish_bytes if client_max_publish_bytes > 0 else None
        )
        self.client_max_topics_per_subscribe: int | None = (
            opal_server_config.PUBSUB_CLIENT_MAX_TOPICS_PER_SUBSCRIBE or None
        )
        self.client_max_topics: int | None = opal_server_config.PUBSUB_CLIENT_MAX_TOPICS or None
        self.client_max_topic_length: int | None = (
            opal_server_config.PUBSUB_CLIENT_MAX_TOPIC_LENGTH or None
        )
        self.pubsub_router = APIRouter()
        self.api_router = APIRouter()
        # This worker's id in the statistics (OpalStatistics): the statistics record
        # of each /ws peer's channel names it.
        self.worker_id = uuid4().hex
        # See PeerRefusals.of_peers: this worker's connections share it.
        self._refusals_of_peers: dict[tuple[str, str], float] = {}
        # Pub/Sub Internals
        authenticator = WebsocketPeerAuthenticator(signer)
        self.notifier = _PeerNotifier(
            self.client_reply_timeout,
            self.client_max_pending,
            max_pending_bytes=self.client_max_pending_bytes,
        )
        self.notifier.add_channel_restriction(self._verify_permitted_topics)
        self.notifier.add_channel_restriction(self._reject_external_purge_channel)
        self.notifier.add_channel_restriction(self._restrict_scope_topics_to_allowed_scopes)
        self.notifier.add_channel_restriction(
            partial(_restrict_scope_topics_to_scoped_tokens, authenticator=authenticator)
        )
        self.client_tracker = ClientTracker()
        # The library types these callbacks as a Coroutine; it takes async functions.
        self.notifier.register_subscribe_event(
            self.client_tracker.on_subscribe  # ty: ignore[invalid-argument-type]
        )
        self.notifier.register_unsubscribe_event(
            self.client_tracker.on_unsubscribe  # ty: ignore[invalid-argument-type]
        )

        self.broadcaster = self._new_broadcaster(broadcaster_uri)
        freeze_on_disconnect = self._freeze_on_disconnect()
        # The server endpoint.
        #
        # ignore_broadcaster_disconnected=False races each client's main_loop against the
        # shared broadcaster reader task, so a completed reader surfaces the disconnect and
        # the client reconnects. That is only safe with ReconnectingBroadcaster, whose
        # reader stays *pending* across transient drops and completes only after
        # BROADCAST_RECONNECT_MAX_RETRIES is exhausted (the intended last resort). For the
        # stock EventBroadcaster (reconnect disabled) the reader dies on the first drop, so
        # we keep the library-safe default (True) to degrade to "stale but connected"
        # rather than the fleet-wide drop storm. (Replaces an earlier experimental
        # broadcast-connection-loss flag.)
        self.endpoint = FreezablePubSubEndpoint(
            methods_class=partial(
                _PeerRpcMethods,
                authenticator=authenticator,
                max_publish_bytes=self.client_max_publish_bytes,
                max_topics_per_subscribe=self.client_max_topics_per_subscribe,
                max_topics=self.client_max_topics,
                max_topic_length=self.client_max_topic_length,
                worker_id=self.worker_id,
            ),
            broadcaster=self.broadcaster,
            notifier=self.notifier,
            on_connect=[_keep_refusals],
            on_disconnect=[self.notifier.forget_channel],
            # The endpoint unsubscribes a peer that leaves by its connection's
            # own id, never by the channel id the peer reports, which could be
            # another peer's. Statistics records are filed under that own id.
            rpc_channel_get_remote_id=False,
            ignore_broadcaster_disconnected=not isinstance(
                self.broadcaster, ReconnectingBroadcaster
            ),
            # Freeze client-facing publishes during a backbone gap so a write that cannot
            # reach the whole fleet is not applied on a single worker (see
            # FreezablePubSubEndpoint). No-op unless the reconnecting broadcaster is in use.
            freeze_on_disconnect=freeze_on_disconnect,
            # Exempt: the git-webhook trigger (targets the server-side policy watcher, not
            # clients — freezing it would drop repo-pull triggers with nothing to replay
            # them) and the server-to-server coordination channels (statistics + broadcaster
            # keepalive — dropping those corrupts state no resync rebuilds). The coordination
            # channels are exempted by their CONFIGURED names: the endpoint's own "__" prefix
            # rule covers only the defaults, and every one of these is operator-overridable.
            # Worker-to-worker cache purge on scope delete/repoint.
            # Freezing it during a backbone gap would leave stale GitPolicyFetcher
            # caches fleet-wide with nothing to replay the purge. Exempt by its
            # CONFIGURED name because it is operator-overridable to a non-"__" value.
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
        # fastapi_websocket_rpc's ConnectionManager.disconnect is not idempotent: the RPC
        # endpoint can call it twice for one socket (handle_disconnect plus the outer
        # except in WebsocketRPCEndpoint.main_loop), raising
        # ValueError('list.remove(x): x not in list'). Swap in an idempotent manager
        # before any connection is served. Reaching into the wrapped endpoint is the
        # only injection point the library offers (PubSubEndpoint takes no manager),
        # so fail loudly if its internals ever move (a bare assert would be stripped
        # under python -O, silently restoring the storm).
        if not (hasattr(self.endpoint, "endpoint") and hasattr(self.endpoint.endpoint, "manager")):
            msg = (
                "Unexpected fastapi_websocket_pubsub internals: cannot install "
                "SafeConnectionManager (endpoint.endpoint.manager not found)"
            )
            raise RuntimeError(msg)
        manager = SafeConnectionManager()
        self.endpoint.endpoint.manager = manager

        if isinstance(self.broadcaster, ReconnectingBroadcaster):
            self._wire_broadcaster_resync(self.broadcaster, manager)

        self._add_routes(signer, authenticator)

    def _new_broadcaster(self, broadcaster_uri: str | None) -> EventBroadcaster | None:
        """The broadcaster for ``broadcaster_uri``; None without one.

        Raises:
            ValueError: a Redis URI that redis-py cannot use.
        """
        broadcaster: EventBroadcaster | None = None
        if broadcaster_uri is not None:
            if is_redis_url(broadcaster_uri):
                check_redis_url(broadcaster_uri)
            if opal_server_config.BROADCAST_RECONNECT_ENABLED:
                logger.info(
                    "Initializing reconnecting broadcaster for server<->server communication"
                )
                backoff_min = opal_server_config.BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS
                backoff_max = opal_server_config.BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS
                broadcaster = ReconnectingBroadcaster(
                    broadcaster_uri,
                    notifier=self.notifier,
                    channel=opal_server_config.BROADCAST_CHANNEL_NAME,
                    broadcast_type=EndOnLossBroadcast,
                    reconnect_max_retries=opal_server_config.BROADCAST_RECONNECT_MAX_RETRIES,
                    reconnect_backoff_min=backoff_min,
                    reconnect_backoff_max=backoff_max,
                    replay_buffer_size=opal_server_config.BROADCAST_REPLAY_BUFFER_SIZE,
                    replay_buffer_max_bytes=opal_server_config.BROADCAST_REPLAY_BUFFER_MAX_BYTES,
                    resync_settle_seconds=opal_server_config.BROADCAST_RESYNC_SETTLE_SECONDS,
                )
            else:
                logger.info("Initializing broadcaster for server<->server communication")
                if is_redis_url(broadcaster_uri):
                    logger.warning(
                        "BROADCAST_RECONNECT_ENABLED is off: the Redis broadcaster "
                        "reconnects and subscribes again by itself, with no resync "
                        "after a lost Redis connection, so clients can miss the "
                        "updates published meanwhile"
                    )
                if backbone_is_postgres(broadcaster_uri):
                    logger.warning(
                        "OPAL_BROADCAST_RECONNECT_ENABLED is off: the stock broadcaster "
                        "does not measure what it sends to this Postgres backbone, so a "
                        "broadcast of {limit} bytes or more, too big for NOTIFY, reaches "
                        "only the clients of the worker that publishes it. Publish big "
                        "data as a URL the clients fetch.",
                        limit=POSTGRES_NOTIFY_MAX_BYTES,
                    )
                broadcaster = StockBroadcaster(
                    broadcaster_uri,
                    notifier=self.notifier,
                    channel=opal_server_config.BROADCAST_CHANNEL_NAME,
                    broadcast_type=ResubscribingBroadcast,
                )
        else:
            logger.info("Pub/Sub broadcaster is off")
        return broadcaster

    def _freeze_on_disconnect(self) -> bool:
        """Whether the endpoint freezes client-facing publishes during a backbone gap."""
        # The reconnect resync is the freeze's ONLY recovery path (frozen publishes are
        # dropped, not buffered) — with the resync disabled the combination would silently
        # lose every update published during every gap, so refuse it rather than honor it.
        # Both guardrails apply only where a freeze can actually engage, i.e. when the
        # reconnecting broadcaster (the gap signal) was built above — warning a single-
        # worker or reconnect-disabled deployment about the resync would be misdirection.
        freeze_on_disconnect = opal_server_config.BROADCAST_FREEZE_ON_DISCONNECT
        if freeze_on_disconnect and isinstance(self.broadcaster, ReconnectingBroadcaster):
            if not opal_server_config.BROADCAST_RESYNC_ON_RECONNECT:
                logger.warning(
                    "BROADCAST_FREEZE_ON_DISCONNECT is enabled but BROADCAST_RESYNC_ON_RECONNECT "
                    "is disabled — the resync is the freeze's only recovery path, so freezing is "
                    "DISABLED to avoid silently losing updates published during a backbone gap. "
                    "Re-enable BROADCAST_RESYNC_ON_RECONNECT to get the fleet-consistency freeze."
                )
                freeze_on_disconnect = False
        elif freeze_on_disconnect and self.broadcaster is not None:
            logger.info(
                "BROADCAST_FREEZE_ON_DISCONNECT is enabled but BROADCAST_RECONNECT_ENABLED "
                "is disabled — the freeze engages only on the reconnecting broadcaster's "
                "backbone-gap signal, so it is a no-op with the stock broadcaster."
            )
        return freeze_on_disconnect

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
                # Left there by _keep_refusal when a refused call ended the connection.
                refusal = getattr(websocket.state, "pubsub_refusal", None)
                if refusal is None:
                    await _close_unless_gone(websocket)
                else:
                    await _close_unless_gone(websocket, code=1008, reason=refusal)

    async def _serve_peer(self, websocket: WebSocket, claims: JWTClaims | HTTPException) -> None:
        """Serve a ``/ws`` peer's connection until it ends; refused peers are not accepted.

        Args:
            websocket: The peer's websocket.
            claims: The claims of the peer's token, or why it is not valid.
        """
        if not self._origin_allowed(websocket):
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
            return
        if claims.get("peer_type") == PeerType.listener:
            log_refusal(
                "a listener token",
                "Refused a /ws connection from {address}: a listener token is for an "
                "opal-client's own API; connect with a client or datasource token",
                address=_address(websocket),
            )
            return
        expires_at = _expiry_of(claims)
        if not await _accept_unless_gone(websocket):
            return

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
                # The peer's websocket goes in its channel's context,
                # where a delivery reads whether the peer is leaving.
                await self.endpoint.main_loop(websocket, claims=claims, peer_websocket=websocket)
            except BroadcasterDownError as error:
                log_refusal(
                    "the broadcaster is down",
                    "Refused a /ws connection from {address}: could not connect to the "
                    "broadcaster: {error}",
                    level="ERROR",
                    address=_address(websocket),
                    error=error,
                )
                # 1013 is "try again later": nothing is wrong with the peer or its token.
                await _close_unless_gone(
                    websocket,
                    code=1013,
                    reason="the server cannot connect to its broadcaster; try again later",
                )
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
    def _wire_broadcaster_resync(
        broadcaster: ReconnectingBroadcaster, manager: SafeConnectionManager
    ) -> None:
        """Register the post-gap resync.

        After any backbone gap, force this worker's clients to reconnect
        so they re-run their full (scope-aware) policy + data
        reconciliation. Every worker hit the same gap, so each
        reconciles its own clients and the fleet converges — this is the
        consistency guarantee; the broadcaster's replay buffer only
        narrows the staleness window.

        Args:
            broadcaster: The server's reconnecting broadcaster.
            manager: The endpoint's connection manager, which closes the
                clients.
        """
        resync_enabled = opal_server_config.BROADCAST_RESYNC_ON_RECONNECT
        settle = opal_server_config.BROADCAST_RESYNC_SETTLE_SECONDS

        async def _on_broadcaster_reconnect() -> None:
            if not resync_enabled:
                logger.info("Broadcaster recovered after a gap; client resync disabled")
                return
            # Every worker hit the same gap; add a per-worker random delay so the
            # fleet does not recycle its clients in lockstep.
            if settle > 0:
                await asyncio.sleep(random.uniform(0, settle))  # noqa: S311  # a jitter, no secret
            logger.warning(
                "Broadcaster recovered after a gap; resyncing this worker's clients "
                "so they re-fetch current policy + data state"
            )
            # The reader is kept alive across this recycle by the listening context the
            # broadcaster pins around the whole recovery (see _recover_after_gap), so
            # closing every client here cannot cancel it.
            closed = await manager.close_all_staggered()
            logger.info(
                "Resynced this worker's clients: closed {closed} connection(s)",
                closed=closed,
            )
            if settle > 0:
                await asyncio.sleep(settle)

        broadcaster.set_reconnect_callback(_on_broadcaster_reconnect)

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
            raise _Refused(not_a_list, reason=not_a_list)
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
            raise _Refused(
                description=f"Invalid 'topics' to subscribe {shown_topics}",
                reason="the token's permitted_topics claim does not name every topic",
            )

    @staticmethod
    async def _reject_external_purge_channel(topics: TopicList | str, _channel: object) -> None:
        """Forbid external RPC peers from touching the scope-purge channel.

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
        # neither the purge channel nor ALL_TOPICS.
        topic_list = [topics] if isinstance(topics, str) else list(topics)
        server_topics = (ALL_TOPICS, opal_server_config.SCOPES_PURGE_CHANNEL)
        refused_topics = [topic for topic in topic_list if topic in server_topics]
        if refused_topics:
            log_refusal(
                "the purge channel",
                "Refused a pub/sub call of client {client_id!r} on topics {topics}: only "
                "opal-server itself may use them, whatever the token",
                client_id=_client_id_for_log(),
                topics=topics_for_log(refused_topics),
            )
            raise _Refused(
                description=(
                    f"Topic '{opal_server_config.SCOPES_PURGE_CHANNEL}' (and "
                    "ALL_TOPICS, which would receive it) is server-internal and "
                    "may not be published or subscribed by external peers"
                ),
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
            raise _Refused(
                description="The token's 'allowed_scopes' claim is not a list",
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
            raise _Refused(
                description=f"Topics outside the token's scopes: {shown_topics}",
                reason=_SCOPE_TOPIC_REFUSED,
            )
