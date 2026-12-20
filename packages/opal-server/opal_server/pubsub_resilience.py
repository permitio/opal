"""Resilience wrappers around the pub/sub layer used by the OPAL server.

That layer is ``fastapi_websocket_pubsub`` / ``fastapi_websocket_rpc``.

Two upstream issues let a *transient* broadcaster-backbone disconnect
(Postgres ``LISTEN/NOTIFY``, Redis, Kafka) escalate into a self-sustaining,
fleet-wide client connection-drop storm that only a worker restart clears:

1. ``EventBroadcaster``'s reader task runs to completion when the backbone
   connection drops and is never restarted while clients remain connected
   (``_subscription_task`` is reset only when the listener count reaches 0).
   Because OPAL runs with ``ignore_broadcaster_disconnected=False``, every
   client websocket waits on that shared reader task; once it is *done* every
   client is cancelled and dropped, indefinitely.
2. ``ConnectionManager.disconnect`` is not idempotent; the RPC endpoint can
   call it twice for the same socket, raising
   ``ValueError('list.remove(x): x not in list')``.

``ReconnectingBroadcaster`` keeps the reader task *pending* across transient
backbone losses by reconnecting with bounded exponential backoff, and adds two
consistency mechanisms so a backbone gap does not silently desync instances:

* **(B) outbound replay buffer** — broadcasts that fail to reach the backbone
  for a transport reason (it is down, unreachable, or does not answer in time)
  are kept in a FIFO bounded by entries and by bytes. A broadcast made while the
  buffer holds any, or while a replay is sending them, goes behind them, so the
  backbone gets a worker's broadcasts in the order they were made. When the
  listener subscribes again after a gap, or first subscribes, it waits the
  settle time and replays the buffer, so peers that re-subscribe in time catch
  up without a refetch. A broadcast that finds the buffer holding some while no
  replay is due and no listener waits to subscribe (no listener runs on the
  worker, or its subscription held while a publish failed) replays them at
  once, ahead of itself (one too big for the buffer goes first, and they
  follow it). Until then, such a worker keeps them.
  This narrows the staleness window; it is *not* a delivery guarantee (the
  backbone keeps no replay of its own and a slow peer may not have re-subscribed
  at flush time). A broadcast the backbone refuses for any other reason (e.g. a
  payload over Postgres's NOTIFY limit) would be refused again on replay, so it
  is dropped with a warning instead.
* **(A) resync on recovery** — the *guarantee*. After **any** gap the broadcaster
  fires the registered ``on_reconnect`` callback. OPAL uses it to make this
  worker's own clients re-run their full (scope-aware) policy + data
  reconciliation. Every worker experiences the same gap, so every worker
  reconciles its own clients (a worker's clients may have missed *incoming* peer
  updates during the gap — independent of what this worker published), and the
  fleet converges to current truth.

``SafeConnectionManager`` makes ``disconnect`` idempotent and can close a
worker's client connections (staggered) to drive the resync. All of this is a
stop-gap until the fixes land in the upstream libraries (see Phase 2 of the plan).
"""

import asyncio
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast, override

import aiokafka.errors
import asyncpg.exceptions
import redis.exceptions
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from fastapi_websocket_rpc.connection_manager import ConnectionManager
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_common.topics.utils import POLICY_PREFIX
from pydantic import ValidationError
from starlette.websockets import WebSocketState

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from broadcaster import Broadcast, Event
    from fastapi import WebSocket
    from fastapi_websocket_pubsub.event_notifier import Subscription, Topic, TopicList

ReconnectCallback = Callable[[], Awaitable[None]]

# Postgres's NOTIFY takes a payload shorter than this many bytes.
POSTGRES_NOTIFY_MAX_BYTES = 8000

# One count per publish a backbone gap froze, tagged with its kind
# (frozen_publish_kind).
FROZEN_PUBLISHES_METRIC = "opal_server.broadcast.frozen_publishes"

# A backbone subscription that held this long, and at least the maximum
# reconnect backoff, before it was lost is a reconnect that worked, even when
# it carried no broadcast: a quiet backbone is not a failing one.
MIN_HELD_SUBSCRIPTION_SECONDS = 1.0


def backbone_is_postgres(uri: object) -> bool:
    """Whether the broadcaster backbone at ``uri`` is Postgres.

    Its NOTIFY takes payloads shorter than ``POSTGRES_NOTIFY_MAX_BYTES``.
    """
    if not isinstance(uri, str):
        return False
    return uri.split("://", 1)[0].lower() in ("postgres", "postgresql")


# How many characters of a topic a log line names.
TOPIC_CHARS_SHOWN = 100
# How many topics of a list a log line names (topics_for_log).
TOPICS_SHOWN = 10

# What a replay's log lines say it followed, when not a gap.
FIRST_SUBSCRIPTION = "the listener's first subscription"
NEW_BROADCAST = "a new broadcast"

# What the backbone clients raise when the backbone cannot be reached, the
# connection is lost, or the backbone does not answer in time. OSError covers
# ConnectionError and TimeoutError (asyncio.TimeoutError is TimeoutError).
_TRANSPORT_ERRORS = (
    OSError,
    asyncpg.exceptions.PostgresConnectionError,
    asyncpg.exceptions.InterfaceError,
    asyncpg.exceptions.OperatorInterventionError,
    asyncpg.exceptions.TooManyConnectionsError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    aiokafka.errors.KafkaConnectionError,
    aiokafka.errors.KafkaTimeoutError,
)


def is_transport_error(error: BaseException) -> bool:
    """Whether a publish to the backbone that raised ``error`` failed for a transport reason.

    Then the same publish may go through later.

    That is: the backbone could not be reached, the connection was lost or
    refused, or the backbone did not answer in time (``_TRANSPORT_ERRORS``), or
    Kafka answered with an error it marks retriable (e.g. no leader for the
    partition right now). Anything else, such as Postgres refusing a NOTIFY
    payload of 8000 bytes or more, or a payload that cannot be serialized, would
    fail the same way again.
    """
    if isinstance(error, _TRANSPORT_ERRORS):
        return True
    return isinstance(error, aiokafka.errors.KafkaError) and error.retriable


def topic_for_log(topic: object) -> object:
    """``topic`` as a log line names it, cut to ``TOPIC_CHARS_SHOWN`` characters.

    It is whole when it is at most ``TOPIC_CHARS_SHOWN`` characters long (its
    ``repr`` for a topic that is not a string), else its first
    ``TOPIC_CHARS_SHOWN`` characters and its length.
    """
    text = topic if isinstance(topic, str) else repr(topic)
    if len(text) <= TOPIC_CHARS_SHOWN:
        return topic
    return f"{text[:TOPIC_CHARS_SHOWN]}...({len(text)} chars)"


def _is_policy_topic(topic: object) -> bool:
    return isinstance(topic, str) and (
        topic.startswith(POLICY_PREFIX) or f":{POLICY_PREFIX}" in topic
    )


def frozen_publish_kind(topics: str | Sequence[object] | None) -> str:
    """What a publish on ``topics`` carries, read from the topics' shape.

    It is the ``kind`` tag of ``opal_server.broadcast.frozen_publishes``.

    ``policy`` when every topic is a policy topic (``policy:<dir>``, or a
    scope's ``<scope_id>:policy:<dir>``); ``data`` when none is, as the only
    other topics a gap freezes are data topics, which take any name; ``other``
    for a mix of both, or no topics.
    """
    if isinstance(topics, str):
        topics = [topics]
    if topics is None or len(topics) == 0:
        return "other"
    policy = [_is_policy_topic(topic) for topic in topics]
    if all(policy):
        return "policy"
    if not any(policy):
        return "data"
    return "other"


def topics_for_log(topics: Sequence[object]) -> str:
    """``topics`` as a log line names them, so that the line stays short.

    It stays short however many topics, and however long, the list holds:
    all of them when there are at most ``TOPICS_SHOWN``, else the first
    ``TOPICS_SHOWN`` and how many there are, each cut by ``topic_for_log``.
    """
    shown = [topic_for_log(topic) for topic in topics[:TOPICS_SHOWN]]
    if len(topics) <= TOPICS_SHOWN:
        return repr(shown)
    return f"{shown!r} (the first {TOPICS_SHOWN} of {len(topics)})"


class SafeConnectionManager(ConnectionManager):
    """A ``ConnectionManager`` whose ``disconnect`` is idempotent.

    It can drop its connections on demand.

    The upstream ``disconnect`` calls ``self.active_connections.remove(websocket)``
    unconditionally, so a second disconnect for the same socket raises
    ``ValueError('list.remove(x): x not in list')`` — which escapes
    ``WebsocketRPCEndpoint.main_loop`` as an unretrieved task exception and, under a
    reconnect storm, is logged thousands of times. Guarding the removal turns a
    double disconnect into a no-op. ``close_all_staggered`` additionally lets the
    server intentionally recycle its client connections (e.g. to force a post-outage
    resync) without a thundering herd.
    """

    @override
    async def connect(self, websocket: WebSocket) -> None:
        """Track ``websocket``, accepting it first unless it is already.

        OPAL's ``/ws`` route accepts the socket itself before the RPC
        endpoint's main loop calls this.
        """
        if websocket.application_state != WebSocketState.CONNECTED:
            await websocket.accept()
        self.active_connections.append(websocket)

    @override
    def disconnect(self, websocket: WebSocket) -> None:
        """Stop tracking ``websocket``; a second disconnect of it does nothing."""
        try:
            self.active_connections.remove(websocket)
        except ValueError:
            logger.debug("Ignoring duplicate websocket disconnect")

    async def close_all_staggered(
        self, min_interval: float = 0.0, max_interval: float = 0.2
    ) -> int:
        """Close every currently-tracked client websocket, spaced out with jitter.

        Clients reconnect on their own and re-run their on-connect reconciliation,
        so this is how a worker forces its clients back to a consistent state after
        a broadcaster gap. Close code 1012 ("Service Restart") signals a reconnect.

        Note: the broadcaster's reader task is tied to the per-client listening
        context, so the caller MUST pin a listening context around this call (see
        ``opal_server.pubsub``) — otherwise closing the last client cancels the
        reader we just worked to keep alive.
        """
        connections = list(self.active_connections)
        if not connections:
            return 0
        logger.info(
            "Resync: closing {} client connection(s) to trigger client-side reconciliation",
            len(connections),
        )
        closed = 0
        for index, websocket in enumerate(connections):
            try:
                await websocket.close(code=1012)
                closed += 1
            except Exception as e:  # noqa: BLE001  # a failed close must not stop the others
                logger.warning("Error closing a client websocket during resync: {!r}", e)
            # Jitter between closes (but not after the last one).
            if max_interval > 0 and index < len(connections) - 1:
                jitter = random.uniform(min_interval, max_interval)  # noqa: S311  # no secret
                await asyncio.sleep(jitter)
        return closed


class BroadcasterDownError(ConnectionError):
    """The stock broadcaster could not connect to its backbone."""


#: How long the stock broadcaster's first listener waits for the backbone to take its
#: subscription; past it the backbone counts as down.
LISTEN_TIMEOUT_SECONDS = 10.0


class _ForwardingBroadcaster(EventBroadcaster):
    """A broadcaster that hands each incoming broadcast to the internal notifier."""

    async def _handle_broadcast_event(self, event: Event) -> None:
        """Forward one incoming broadcast to the internal notifier.

        The library's own handling would log a malformed broadcast with its
        payload, which can carry DataUpdate fetcher headers.
        """
        try:
            notification = BroadcastNotification.model_validate_json(event.message)
        except ValidationError as exc:
            # The ValidationError text quotes the rejected input, i.e. the raw
            # broadcast payload, which can carry DataUpdate fetcher headers.
            # Log only where and why validation failed.
            logger.error(  # noqa: TRY400  # the error, and so a traceback, quotes the payload
                "Dropping malformed incoming broadcast: {count} validation error(s) at {errors}",
                count=exc.error_count(),
                errors=[(error["loc"], error["type"]) for error in exc.errors()],
            )
            return
        try:
            # Avoid re-publishing our own broadcasts
            if notification.notifier_id != self._id:
                logger.debug(
                    "Handling incoming broadcast event: {}",
                    {"topics": notification.topics, "src": notification.notifier_id},
                )
                task = asyncio.create_task(
                    self._notifier.notify(
                        notification.topics,
                        notification.data,
                        notifier_id=self._id,
                    )
                )
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except Exception:
            logger.exception("Failed handling incoming broadcast")


class StockBroadcaster(_ForwardingBroadcaster):
    """The library's broadcaster, for a server with BROADCAST_RECONNECT_ENABLED off.

    The library counts a listener before it starts the reader for the first
    one. When that start fails it leaves the count, and the channel that did
    not connect, as they are: no later listener is the first then, and the
    worker gets no update from the other workers until it restarts. Here a
    failed start leaves neither, so the next listener starts the reader.

    The library also forgets the reader it cancels as the last listener
    leaves, and a reader that ends closes the broadcaster's channel, whoever
    uses it. So a reader started meanwhile would lose its channel: here it
    starts once the old one has ended.

    The library subscribes to the backbone in the reader, after the listener
    is let in. A pooled connection (Postgres) can look open and be dead, so
    the listener was let in with a reader that never read. Here the first
    listener waits until the backbone has taken the subscription.
    """

    # The reader task, which the library leaves unannotated.
    _subscription_task: asyncio.Task[None] | None
    # The last reader started, which may still be ending when the library forgot it.
    _last_reader: asyncio.Task[None] | None = None

    @override
    async def start_reader_task(self) -> asyncio.Task[None] | None:
        """Connect to the backbone and start the reader, unless it runs already.

        A start that fails, or is cancelled, raises and leaves no listener
        counted: the only one counted is the one it is for.

        Raises:
            BroadcasterDownError: the backbone cannot be reached.
        """
        if self._subscription_task is not None:
            return self._subscription_task
        try:
            if self._last_reader is not None:
                await asyncio.wait({self._last_reader})
            channel = self.listening_broadcast_channel
            if channel is None:
                # Here rather than in the library, which logs each failure at ERROR.
                channel = await self._connect_listening_channel()
            reader = await self._start_reader(channel)
        except BaseException:
            self._listen_count = 0
            raise
        self._subscription_task = reader
        return reader

    async def _connect_listening_channel(self) -> Broadcast:
        channel = cast("Broadcast", self._broadcast_type(self._broadcast_url))
        try:
            await channel.connect()
        except Exception as error:
            raise BroadcasterDownError(describe_error(error)) from error
        self.listening_broadcast_channel = channel
        return channel

    async def _start_reader(self, channel: Broadcast) -> asyncio.Task[None]:
        """A reader on ``channel``, once the backbone has taken its subscription.

        Raises:
            BroadcasterDownError: the backbone refused the subscription, or did not
                take it in time.
        """
        subscribed = cast("asyncio.Future[None]", asyncio.get_running_loop().create_future())
        reader = asyncio.create_task(self._read(channel, subscribed))
        self._last_reader = reader
        try:
            await asyncio.wait({subscribed}, timeout=LISTEN_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            reader.cancel()
            raise
        if not subscribed.done():
            reader.cancel()
            message = f"the backbone took no subscription in {LISTEN_TIMEOUT_SECONDS:g} seconds"
            raise BroadcasterDownError(message)
        error = subscribed.exception()
        if error is not None:
            raise error
        return reader

    async def _read(self, channel: Broadcast, subscribed: asyncio.Future[None]) -> None:
        """Subscribe, say so on ``subscribed``, and hand on each broadcast until the end.

        Like the library's reader, it disconnects the channel as it ends.
        """
        try:
            async with channel.subscribe(channel=self._channel) as subscriber:
                subscribed.set_result(None)
                # The library annotates Subscriber.__aiter__ as returning an Optional.
                async for event in subscriber:  # ty: ignore[not-iterable]
                    await self._handle_broadcast_event(event)
                logger.info("No more events to read from subscriber (underlying connection closed)")
        except Exception as error:
            if subscribed.done():
                raise
            subscribed.set_exception(BroadcasterDownError(describe_error(error)))
        finally:
            if self.listening_broadcast_channel is channel:
                self.listening_broadcast_channel = None
            try:
                await channel.disconnect()
            except Exception as error:  # noqa: BLE001  # its connection may be dead already
                logger.debug(
                    "Disconnecting the broadcast listening channel failed: {error}",
                    error=describe_error(error),
                )


class ReconnectingBroadcaster(_ForwardingBroadcaster):
    """An ``EventBroadcaster`` whose listener reconnects instead of dying.

    It also buffers outbound broadcasts that failed for a transport reason,
    and fires a resync hook after a gap.

    The base reader coroutine (``__read_notifications__``) returns when the backbone
    connection closes and is not restarted while clients stay connected, leaving
    ``get_reader_task()`` permanently *done* — which cancels every client websocket
    loop. This subclass wraps the connect/subscribe/read cycle in a reconnect loop
    with bounded exponential backoff, so the reader task stays *pending* across
    transient outages. The task only completes on clean shutdown (cancellation) or
    after ``reconnect_max_retries`` consecutive failures (give-up), in which case it
    fires the registered give-up hook so OPAL graceful-restarts the worker; it gives
    up no sooner than ``reconnect_backoff_max`` after it started (see ``_give_up``).
    """

    # The reader task; this class starts it from __read_notifications__, which returns None.
    _subscription_task: asyncio.Task[None] | None

    def __init__(
        self,
        *args: Any,
        reconnect_max_retries: int = 0,
        reconnect_backoff_min: float = 0.5,
        reconnect_backoff_max: float = 30.0,
        replay_buffer_size: int = 10000,
        replay_buffer_max_bytes: int = 64 * 1024 * 1024,
        resync_settle_seconds: float = 2.0,
        **kwargs: Any,
    ) -> None:
        """Make the broadcaster; ``args`` and ``kwargs`` go to ``EventBroadcaster``.

        Args:
            *args: ``EventBroadcaster``'s positional arguments.
            reconnect_max_retries: Failed reconnects in a row before the reader
                gives up; 0 retries forever.
            reconnect_backoff_min: The first reconnect backoff, in seconds.
            reconnect_backoff_max: The longest reconnect backoff, in seconds.
            replay_buffer_size: How many failed broadcasts are kept for replay;
                0 keeps none.
            replay_buffer_max_bytes: How many bytes of payload the replay
                buffer holds; 0 (or less) bounds it by ``replay_buffer_size``
                only.
            resync_settle_seconds: How long a recovery waits for peers to
                subscribe again before it replays.
            **kwargs: ``EventBroadcaster``'s keyword arguments.
        """
        super().__init__(*args, **kwargs)
        self._reconnect_max_retries = reconnect_max_retries
        self._reconnect_backoff_min = reconnect_backoff_min
        self._reconnect_backoff_max = reconnect_backoff_max
        self._replay_buffer_size = replay_buffer_size
        # 0 (or less) bounds the buffer by replay_buffer_size only.
        self._replay_buffer_max_bytes = max(replay_buffer_max_bytes, 0)
        self._resync_settle_seconds = resync_settle_seconds
        # (B) outbound replay buffer of (topic, data), oldest first. _hold drops the
        # oldest before it appends, to stay within replay_buffer_size entries and
        # replay_buffer_max_bytes bytes, so maxlen never drops an entry on its own and
        # _outbound_sizes stays in step.
        self._outbound_buffer: deque[tuple[str, object]] = deque(
            maxlen=replay_buffer_size if replay_buffer_size > 0 else None
        )
        # The size in bytes of each buffered broadcast's payload, in step with
        # _outbound_buffer, and their total.
        self._outbound_sizes: deque[int] = deque()
        self._outbound_bytes = 0
        # Single lock serialises buffer mutation and the flush, so a concurrent
        # broadcast cannot race the flush's drain.
        self._buffer_lock = asyncio.Lock()
        # One replay sends at a time, so two never interleave their broadcasts.
        self._replay_lock = asyncio.Lock()
        # Set, with _buffer_lock held, when a replay is started or takes what the
        # buffer holds, and cleared when the replay ends: it found the buffer empty
        # or stopped at a transport failure. Meanwhile a new broadcast goes behind
        # the ones it is sending.
        self._replaying = False
        # Set while a scheduled recovery has yet to replay the buffer: it waits the
        # settle time first, and sends what goes behind the held ones meanwhile.
        self._replay_due = False
        # For a gap that came while a recovery was in flight: the end of the settle
        # time after that gap's subscription. Until then the replay is due, as
        # above; then a timer replays the buffer, without waiting for the in-flight
        # recovery's resync (see _replay_after_rerun_settle).
        self._rerun_replay_due_until: float | None = None
        # The replays a new broadcast started, kept until they end (asyncio holds
        # only weak references to tasks).
        self._queued_replays: set[asyncio.Task[None]] = set()
        # (A) single-flight resync hook. Gap detection itself is reader-task-local
        # (see __read_notifications__), not an instance flag.
        self._recovery_task: asyncio.Task[None] | None = None
        # Set when a gap arrives while a recovery is already in flight (single-flight),
        # so the in-flight recovery loops once more rather than dropping that gap.
        self._recovery_rerun_requested = False
        self._on_reconnect: ReconnectCallback | None = None
        # Run after it, in the order added; see add_reconnect_listener.
        self._reconnect_listeners: list[ReconnectCallback] = []
        # Fired once if the reader gives up (exhausts reconnect retries) and returns,
        # so OPAL can graceful-restart the worker even with statistics disabled.
        self._on_give_up: ReconnectCallback | None = None
        # Live backbone-subscription state; see is_in_backbone_gap(). True only while
        # actively subscribed — i.e. a publish right now would actually reach peer
        # workers. Deliberately a separate signal from is_reader_healthy(): that one
        # stays True across a transient reconnect (so the k8s probe does not flap the
        # pod), which is exactly the wrong signal for gating delivery.
        # Instance attrs (not task-local): FreezablePubSubEndpoint reads them from outside
        # the reader task.
        self._backbone_connected = False
        # The reader task whose subscription set _backbone_connected; only it clears
        # the flag. A reader cancelled when the last listener left can still be ending
        # after the next listener's reader has subscribed.
        self._subscribed_reader: asyncio.Task[None] | None = None
        # Monotonic gap counter, bumped on every connected -> disconnected edge in the
        # reader; see backbone_gap_generation().
        self._gap_generation = 0
        # Whether this broadcaster ever held a backbone subscription — distinguishes a real
        # GAP (had a session, lost it) from "never connected yet" (boot, or backbone down
        # from the start), where freezing would be wrong: no resync fires on a FIRST
        # connect, so anything frozen before it would be lost, not deferred.
        self._had_backbone_connection = False
        # For the INFO lines of a gap (lines for the 0.10 rollout, see the
        # monitoring docs): when the subscription was last lost, how long the
        # last gap lasted, and how many buffered broadcasts the full replay
        # buffer dropped since its last replay.
        self._gap_started_at: float | None = None
        self._last_gap_seconds: float | None = None
        self._replay_overflowed = 0
        self._replay_full_logged = False

    def set_reconnect_callback(self, callback: ReconnectCallback | None) -> None:
        """Register an ``async () -> None`` callback fired once after each gap.

        A gap is a reconnect that follows a previously-established connection.
        """
        self._on_reconnect = callback

    def add_reconnect_listener(self, listener: ReconnectCallback) -> Callable[[], None]:
        """Run ``listener``, an ``async () -> None``, after each gap's recovery.

        It runs once the reconnect callback has run.

        Listeners run in the order added; one that raises is logged and the
        next still runs. A listener should not wait long: the recovery, and
        the replay of a gap that comes meanwhile, wait for it.

        Returns:
            A function that removes the listener; calling it again does
            nothing.
        """
        self._reconnect_listeners.append(listener)

        def _remove() -> None:
            if listener in self._reconnect_listeners:
                self._reconnect_listeners.remove(listener)

        return _remove

    def set_give_up_callback(self, callback: ReconnectCallback | None) -> None:
        """Register an ``async () -> None`` callback fired once if the reader gives up.

        It gives up after exhausting ``reconnect_max_retries``.

        Fires only when the reader task completes by *returning* (give-
        up), never on cancellation (clean shutdown), so OPAL can wire it
        to a graceful worker restart without normal shutdown re-
        triggering it.
        """
        self._on_give_up = callback

    @override
    async def start_reader_task(self) -> asyncio.Task[None]:
        """Spawn the reconnecting reader task once.

        Unlike the base implementation we do not connect the channel
        here — the reader loop owns (re)connection, so a backbone that
        is already down at startup is retried rather than raised to the
        first connecting client.
        """
        if self._subscription_task is not None:
            logger.debug("No need for listen task, already started")
            return self._subscription_task
        logger.debug("Spawning reconnecting broadcast listen task")
        # Scope gap detection to THIS reader task: a stale True from a previous task
        # (reader cancelled when the last listener left, then restarted later) would make
        # is_in_backbone_gap() freeze publishes before the new task's FIRST subscribe —
        # but a first connect fires no resync, so those publishes would be lost, not
        # deferred. Same task-scoping rationale as ``had_prior_connection`` in
        # ``__read_notifications__``.
        self._had_backbone_connection = False
        self._subscription_task = asyncio.create_task(self.__read_notifications__())
        return self._subscription_task

    def is_reader_healthy(self) -> bool:
        """Report whether the reconnecting reader can still serve connected clients.

        Used by the server ``/healthcheck`` so a k8s readiness/liveness probe can
        route away from (or restart) a worker whose reader is wedged while clients
        depend on it — defense in depth on top of the reconnect loop itself.

        Health is judged against the listener count, not the backbone connection:

        * No listeners (``_listen_count <= 0``): healthy. The reader is started lazily
          when the count goes 0->1 and reset to ``None`` when it returns to 0, so its
          absence here is expected idleness, not a fault — nothing depends on it.
        * Listeners present: healthy only while the reader task is a live, *pending*
          task. A pending task INCLUDES the case where it is mid-reconnect through a
          backbone outage: ``ReconnectingBroadcaster`` deliberately keeps the reader
          pending across a drop, so a transient reconnect must NOT read as unhealthy
          (otherwise the probe would flap the pod during every normal backbone blip).
          It reads unhealthy only in the two wedged states — the task is ``None``
          (never started / leaked listen-count) or ``done`` (crashed, or gave up after
          ``reconnect_max_retries``) — which is exactly when clients are stuck.

        This is a cheap, non-blocking attribute read (no await, no lock); any rare race
        against a reconnect is absorbed by the probe's ``failureThreshold``.

        Returns:
            bool: True if idle or the reader is live and pending; False if listeners
            depend on a missing or completed reader task.
        """
        if self._listen_count <= 0:
            return True
        return self._subscription_task is not None and not self._subscription_task.done()

    def backbone_gap_generation(self) -> int:
        """Monotonic count of backbone gaps.

        It is bumped each time an established subscription drops (the
        connected -> disconnected edge in the reader).

        Lets ``FreezablePubSubEndpoint`` tell two back-to-back gaps apart even when no
        publish is delivered between them (recovery itself never publishes — the resync
        closes client sockets and clients refetch), so each gap opens its own freeze
        episode instead of merging into the previous one.
        """
        return self._gap_generation

    def is_in_backbone_gap(self) -> bool:
        """Whether the broadcaster is mid-GAP.

        It *had* a live backbone subscription, lost it, and the reader is still
        trying to get it back.

        This — not mere "not connected" — is the publish-freeze condition used by
        ``FreezablePubSubEndpoint``, because only a real gap has the recovery path the
        freeze relies on (the ``on_reconnect`` resync fires exclusively for reconnects
        that follow an established session). The two excluded states must NOT freeze:

        * **Reader not running** (no listeners yet / worker idle / last client left and
          the upstream cancelled the reader): the backbone may be perfectly healthy —
          freezing here would silently drop publishes fleet-wide with nothing to ever
          reconcile them. Delegating preserves the pre-freeze behavior (share-context
          broadcast + local delivery).
        * **Never connected in this reader's lifetime** (boot, or backbone already down
          at startup): a FIRST successful connect fires no gap recovery, so a publish
          frozen in this window would be lost, not deferred. Pre-freeze behavior
          (deliver locally, buffer outbound for replay) is strictly better here.
        """
        return (
            self._subscription_task is not None
            and not self._subscription_task.done()
            and self._had_backbone_connection
            and not self._backbone_connected
        )

    @override
    async def __broadcast_notifications__(self, subscription: Subscription, data: object) -> None:
        """Share a local notification with the backbone; buffer it for replay if that fails.

        It is buffered when it fails for a transport reason.

        ``__broadcast_notifications__`` ends in a double underscore (not name-mangled),
        so this override is what ``_subscribe_to_all_topics`` dispatches to. The local
        delivery to this worker's own clients is independent of this publish (it runs
        as a sibling notifier callback), so a failure here means only "peers may miss
        this". A transport failure (``is_transport_error``) may not recur once the
        backbone is back, so the broadcast is kept for replay; one that failed for any
        other reason (e.g. the backbone refused its size) would fail the same way on
        replay, so it is dropped. While older broadcasts are held, this one goes
        behind them instead (see ``_queue_behind_held``). One sent while some are
        held (it was too big to go behind them, or they failed meanwhile) starts
        their replay.
        """
        if self._too_big_for_the_backbone(subscription.topic, data):
            return
        if await self._queue_behind_held(subscription.topic, data):
            return
        try:
            await super().__broadcast_notifications__(subscription, data)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  # each failure is buffered or dropped, by its kind
            if is_transport_error(e):
                await self._buffer_outbound(subscription.topic, data, e)
            else:
                self._drop_refused(subscription.topic, data, e)
            return
        if self._outbound_buffer:
            async with self._buffer_lock:
                self._replay_unless_planned()

    async def _queue_behind_held(self, topic: str, data: object) -> bool:
        """Put a broadcast in the replay buffer behind the held ones; return whether it did.

        It goes behind the ones the buffer holds, or behind those a replay is
        sending.

        Sent on its own, it would reach the other workers before the older
        ones, which they would then apply over it. A broadcast that cannot be
        serialized, or that is bigger than the buffer holds, is not put there:
        it is published as when nothing is held. One put there may start the
        replay (see ``_replay_unless_planned``).
        """
        if not self._outbound_buffer and not self._replaying:
            return False
        try:
            size = self._payload_bytes(topic, data)
        except Exception:  # noqa: BLE001  # one that cannot be serialized is sent on its own
            return False
        max_bytes = self._replay_buffer_max_bytes
        if max_bytes and size > max_bytes:
            return False
        async with self._buffer_lock:
            if not self._outbound_buffer and not self._replaying:
                return False
            dropped = self._hold(topic, data, size)
            if dropped:
                self._note_full_buffer()
                self._replay_overflowed += dropped
            log = logger.warning if dropped else logger.debug
            log(
                "Queued a broadcast on topic {topic!r} behind the held ones, to keep "
                "their order ({count}/{max_count} broadcasts, {held} bytes"
                "{bound}{dropped})",
                topic=topic_for_log(topic),
                count=len(self._outbound_buffer),
                max_count=self._replay_buffer_size,
                held=self._outbound_bytes,
                bound=f" of {max_bytes}" if max_bytes else "",
                dropped=f", dropped {dropped} oldest" if dropped else "",
            )
            self._replay_unless_planned()
        return True

    def _replay_unless_planned(self) -> None:
        """Start a replay of the held broadcasts now, without a settle wait, unless one is planned.

        No replay starts when one is under way, a recovery is due to run one,
        or a running listener is not subscribed (it runs one once it
        subscribes, see ``__read_notifications__``).

        Call with ``_buffer_lock`` held, so that the next broadcast sees the
        replay under way.
        """
        if not self._replay_may_start():
            return
        self._replaying = True
        task = asyncio.create_task(self._flush_outbound_buffer(after=NEW_BROADCAST))
        self._queued_replays.add(task)
        task.add_done_callback(self._queued_replays.discard)

    def _replay_may_start(self) -> bool:
        """Whether a replay of the held broadcasts may start now.

        It may when some are held, none is under way, no recovery is due to run
        one, and no running listener waits to subscribe.
        """
        reader = self._subscription_task
        listener_waits = reader is not None and not reader.done() and not self._backbone_connected
        rerun_replay_due = (
            self._rerun_replay_due_until is not None
            and time.monotonic() < self._rerun_replay_due_until
        )
        return bool(self._outbound_buffer) and not (
            self._replaying or self._replay_due or rerun_replay_due or listener_waits
        )

    def _too_big_for_the_backbone(self, topic: str, data: object) -> bool:
        """Whether a broadcast is too big for a Postgres backbone's NOTIFY, which would refuse it.

        Then it is dropped before it is sent, with an ERROR naming its size
        and the limit. Clients of other workers miss it. Other backbones are
        not checked.
        """
        if not backbone_is_postgres(self._broadcast_url):
            return False
        try:
            size = self._payload_bytes(topic, data)
        except Exception:  # noqa: BLE001  # one that cannot be serialized is not checked here
            return False
        if size < POSTGRES_NOTIFY_MAX_BYTES:
            return False
        logger.error(
            "Dropped a broadcast on topic {topic!r} ({size} bytes) unsent: Postgres's "
            "NOTIFY takes less than {limit} bytes, so it would not reach the other "
            "workers and pods. Clients of other workers miss it.",
            topic=topic_for_log(topic),
            size=size,
            limit=POSTGRES_NOTIFY_MAX_BYTES,
        )
        return True

    def _drop_refused(self, topic: str, data: object, error: Exception) -> None:
        """Log a broadcast dropped because publishing it failed for a reason other than transport.

        The line gives its topic and size, never its data.
        """
        try:
            size = f"{self._payload_bytes(topic, data)} bytes"
        except Exception:  # noqa: BLE001  # the size is only for the log line
            size = "cannot be serialized"
        logger.warning(
            "Dropped a broadcast on topic {topic!r} ({size}): publishing it to the "
            "backbone failed for a reason other than transport ({error}), so a "
            "replay would fail too. Clients of other workers miss it.",
            topic=topic_for_log(topic),
            size=size,
            error=describe_error(error),
        )

    def _payload(self, topic: str, data: object) -> str:
        """The message a broadcast of ``data`` on ``topic`` publishes to the backbone."""
        notification = BroadcastNotification(notifier_id=self._id, topics=[topic], data=data)
        return notification.model_dump_json()

    def _payload_bytes(self, topic: str, data: object) -> int:
        return len(self._payload(topic, data).encode())

    async def _buffer_outbound(self, topic: str, data: object, error: Exception) -> None:
        """Keep a broadcast that failed for a transport reason for replay.

        The oldest buffered ones are dropped to stay within the buffer's
        bounds. The resync on reconnect still reconciles clients, so a drop only
        widens the staleness window.
        """
        if self._replay_buffer_size <= 0:
            # buffering disabled — the gap resync is the only recovery path.
            logger.warning(
                "Broadcast to backbone failed ({error}); replay buffer disabled",
                error=describe_error(error),
            )
            return
        try:
            size = self._payload_bytes(topic, data)
        except Exception as e:  # one that cannot be serialized is not kept
            logger.exception(
                "Broadcast to backbone failed ({error}); not kept for replay, as it "
                "cannot be serialized ({reason!r}). Topic {topic!r}",
                error=describe_error(error),
                reason=e,
                topic=topic_for_log(topic),
            )
            return
        max_bytes = self._replay_buffer_max_bytes
        if max_bytes and size > max_bytes:
            logger.warning(
                "Broadcast to backbone failed ({error}); not kept for replay, as its "
                "{size} bytes are more than the replay buffer holds ({max_bytes} "
                "bytes). Topic {topic!r}",
                error=describe_error(error),
                size=size,
                max_bytes=max_bytes,
                topic=topic_for_log(topic),
            )
            return
        async with self._buffer_lock:
            dropped = self._hold(topic, data, size)
            if dropped:
                self._note_full_buffer()
                self._replay_overflowed += dropped
            logger.warning(
                "Broadcast to backbone failed ({error}); buffered for replay "
                "({count}/{max_count} broadcasts, {held} bytes{bound}{dropped})",
                error=describe_error(error),
                count=len(self._outbound_buffer),
                max_count=self._replay_buffer_size,
                held=self._outbound_bytes,
                bound=f" of {max_bytes}" if max_bytes else "",
                dropped=f", dropped {dropped} oldest" if dropped else "",
            )

    def _hold(self, topic: str, data: object, size: int) -> int:
        """Append a broadcast whose payload is ``size`` bytes to the replay buffer.

        The oldest are dropped first as needed to stay within its bounds; it
        returns how many were dropped.

        Call with ``_buffer_lock`` held, and with ``size`` within
        ``replay_buffer_max_bytes``.
        """
        max_bytes = self._replay_buffer_max_bytes
        dropped = 0
        while self._outbound_buffer and (
            len(self._outbound_buffer) >= self._replay_buffer_size
            or (max_bytes and self._outbound_bytes + size > max_bytes)
        ):
            self._outbound_buffer.popleft()
            self._outbound_bytes -= self._outbound_sizes.popleft()
            dropped += 1
        self._outbound_buffer.append((topic, data))
        self._outbound_sizes.append(size)
        self._outbound_bytes += size
        return dropped

    def _take_outbound(self) -> list[tuple[str, object]]:
        """Empty the replay buffer; return what it held, oldest first.

        Call with ``_buffer_lock`` held.
        """
        held = list(self._outbound_buffer)
        self._outbound_buffer.clear()
        self._outbound_sizes.clear()
        self._outbound_bytes = 0
        return held

    @override
    async def __read_notifications__(self) -> None:
        """Read incoming broadcasts, reconnecting on backbone disconnect.

        ``had_prior_connection`` is deliberately a task-local, not an instance
        attribute: gap recovery must fire only for a reconnect *within this
        reader task's own loop* (a real backbone gap). When the last client
        disconnects, the upstream cancels this task and clears
        ``_subscription_task``; the next client starts a *fresh* reader task,
        which must start clean — an instance flag would carry a stale ``True``
        into that fresh task and schedule a spurious full recovery (flush +
        client-recycling resync) on its very first connect, a churn loop that
        also hits stats-off deployments. A first connect only replays what
        the buffer holds, if anything (see ``_recover_after_gap``).

        The cancelled task can still be ending (waiting for the tasks it
        started) when the next client's fresh task subscribes, so a task
        touches only what is its own: each connection opens its own channel,
        a task clears the subscription flag only if its own subscription set
        it, and it keeps the tasks it starts (deliveries to this worker's
        clients, its recovery, the timer of a rerun's replay) in a set of its
        own. Cancelled at any point, it cancels those tasks and ends only once
        they have ended.
        """
        own_tasks: set[asyncio.Task[None]] = set()
        # Where _handle_broadcast_event and _schedule_recovery add the tasks they
        # start, until the next reader starts.
        self._tasks = own_tasks
        try:
            await self._read_and_reconnect(own_tasks)
        except asyncio.CancelledError:
            logger.info("Broadcaster listener cancelled; stopping")
            await self._cancel_pending_tasks(own_tasks)
            raise

    async def _read_and_reconnect(self, own_tasks: set[asyncio.Task[None]]) -> None:
        """The reader's loop (see ``__read_notifications__``).

        It returns once the reader gives up.
        """
        reader = asyncio.current_task()
        attempt = 0
        had_prior_connection = False
        reader_started = time.monotonic()
        while True:
            channel = None
            try:
                channel = self._broadcast_type(self._broadcast_url)
                await channel.connect()
                logger.info("Broadcaster listener connected to channel '{}'", self._channel)
                async with channel.subscribe(channel=self._channel) as subscriber:
                    self._note_subscribed(
                        reader, attempt, had_prior_connection=had_prior_connection
                    )
                    had_prior_connection = True
                    # A connect that ends without sustaining (no read, and lost
                    # before it held) is a flap, not a healthy session, so only a
                    # sustained subscriber resets the attempt counter — otherwise a
                    # connect-OK/instant-close loop would never increment ``attempt``
                    # and ``reconnect_max_retries`` could never trip.
                    subscribed_at = time.monotonic()
                    sustained = False
                    # The library annotates Subscriber.__aiter__ as returning an Optional.
                    async for event in subscriber:  # ty: ignore[not-iterable]
                        if not sustained:
                            sustained = True
                            attempt = 0
                        await self._handle_broadcast_event(event)
                if not sustained and self._held(time.monotonic() - subscribed_at):
                    sustained = True
                    attempt = 0
                if sustained:
                    logger.warning(
                        "Broadcast subscriber ended (backbone connection closed); reconnecting"
                    )
                else:
                    attempt += 1
                    logger.warning(
                        "Broadcast subscriber ended immediately without sustaining "
                        "(attempt {}); treating as a failed reconnect",
                        attempt,
                    )
                    if self._gave_up(attempt):
                        await self._give_up(reader_started)
                        return
            except asyncio.CancelledError:
                # Stop this reader's tasks before it gives up its subscription and
                # closes its connection (below); a cancel anywhere else stops them
                # in __read_notifications__.
                await self._cancel_pending_tasks(own_tasks)
                raise
            except Exception as e:  # noqa: BLE001  # every failure is a failed attempt
                attempt += 1
                logger.error(  # noqa: TRY400  # one line per failed attempt, no traceback
                    "Broadcaster listener error (attempt {attempt}): {error}",
                    attempt=attempt,
                    error=describe_error(e),
                )
                if self._gave_up(attempt):
                    await self._give_up(reader_started)
                    return
            finally:
                self._note_unsubscribed(reader)
                await self._safe_disconnect_channel(channel)
            await asyncio.sleep(self._backoff_seconds(attempt))

    def _note_subscribed(
        self, reader: asyncio.Task[None] | None, attempt: int, *, had_prior_connection: bool
    ) -> None:
        """Open the publish gate for ``reader``'s new subscription, and start its recovery.

        Args:
            reader: The reader task that subscribed.
            attempt: The failed attempts before the subscription.
            had_prior_connection: Whether the reader had a subscription before
                this one, so this one ends a gap.
        """
        # Subscribed: the backbone is reachable, so publishes will fan out to
        # peers again — reopen the publish gate (see FreezablePubSubEndpoint).
        self._backbone_connected = True
        self._subscribed_reader = reader
        self._had_backbone_connection = True
        # We are subscribed again; recover concurrently so we keep reading
        # (and can receive peers' replays) during the settle window.
        if had_prior_connection:
            self._log_reconnect(attempt)
            self._schedule_gap_recovery()
        elif self._outbound_buffer or self._replaying:
            # A replay under way may fail and keep what it took.
            self._schedule_recovery(first_subscription=True)

    def _note_unsubscribed(self, reader: asyncio.Task[None] | None) -> None:
        """Close the publish gate after ``reader``'s read cycle, if its subscription opened it."""
        # Any exit from the read cycle (backbone closed, error, or cancel) means we
        # are no longer subscribed — close the publish gate until we re-subscribe, so
        # a write during the gap is not applied on this worker alone. An established
        # subscription ending here is a NEW gap: bump the generation so freeze
        # episodes never span two gaps. Once another reader has subscribed, the
        # flag is that reader's, and this one leaves it.
        if self._subscribed_reader is reader:
            self._subscribed_reader = None
            self._gap_generation += 1
            self._gap_started_at = time.monotonic()
            self._backbone_connected = False

    def _held(self, seconds: float) -> bool:
        """Whether a subscription that lasted ``seconds`` held.

        It held when it lasted at least the maximum reconnect backoff, and
        ``MIN_HELD_SUBSCRIPTION_SECONDS``.

        A subscription that flaps no faster than that reconnects at most as
        often as a worker that gives up restarts (see ``_give_up``).
        """
        return seconds >= max(self._reconnect_backoff_max, MIN_HELD_SUBSCRIPTION_SECONDS)

    def _log_reconnect(self, attempt: int) -> None:
        """The INFO line of a reconnect after a gap.

        It gives the failed attempts and how long the backbone subscription was
        lost.
        """
        gap = None
        if self._gap_started_at is not None:
            gap = time.monotonic() - self._gap_started_at
        self._last_gap_seconds = gap
        logger.info(
            "Broadcaster listener subscribed to channel {channel!r} again after "
            "{gap} without a subscription and {attempts} failed attempts",
            channel=self._channel,
            gap="an unknown time" if gap is None else f"{gap:.1f}s",
            attempts=attempt,
        )

    def _gave_up(self, attempt: int) -> bool:
        """Return whether ``reconnect_max_retries`` is exhausted (0 = retry forever)."""
        if self._reconnect_max_retries and attempt >= self._reconnect_max_retries:
            logger.error(
                "Broadcaster reconnect exhausted after {} attempts; "
                "giving up so the worker can restart",
                attempt,
            )
            return True
        return False

    async def _give_up(self, reader_started: float) -> None:
        """Fire the give-up hook, once the reader has run for at least ``reconnect_backoff_max``.

        The worker that replaces this one counts its attempts from 0 and
        makes the first without a backoff. With few retries and the
        backbone down, giving up at once restarted each worker several
        times a second; waiting bounds that to one restart per maximum
        backoff. A reader that ran longer, such as one that lost a
        backbone it had, gives up at once.
        """
        wait = self._reconnect_backoff_max - (time.monotonic() - reader_started)
        if wait > 0:
            logger.info(
                "Restarting the worker in {wait:.1f}s: while the backbone is down, "
                "a worker restarts at most once every {interval:g}s "
                "(OPAL_BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS)",
                wait=wait,
                interval=self._reconnect_backoff_max,
            )
            await asyncio.sleep(wait)
        await self._fire_give_up()

    async def _cancel_pending_tasks(self, tasks: set[asyncio.Task[None]]) -> None:
        """Cancel a reader's ``tasks`` and wait until each has ended.

        They unwind (releasing a recovery's pinned listening context) before
        the reader's own cancel ends. ``gather`` waits for them even when the
        reader is cancelled again meanwhile.
        """
        pending = list(tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _schedule_gap_recovery(self) -> None:
        self._schedule_recovery(first_subscription=False)

    def _schedule_recovery(self, *, first_subscription: bool) -> None:
        # Single-flight: a flap during a recovery must not spawn a second concurrent
        # recovery (concurrent flushes corrupt the buffer; double resync re-storms).
        # Instead, request a rerun so a gap that lands while a recovery is in flight —
        # including during the late ``_fire_reconnect`` phase, after the flush — is still
        # flushed/resynced by one more loop of the in-flight recovery rather than dropped.
        # A first subscription requests none: a rerun resyncs, and the in-flight
        # recovery, or the next one, replays the buffer.
        if self._recovery_task is not None and not self._recovery_task.done():
            if not first_subscription:
                logger.debug("Gap recovery already in progress; requesting a rerun")
                self._recovery_rerun_requested = True
                self._schedule_rerun_replay()
            return
        self._recovery_rerun_requested = False
        self._replay_due = True
        self._recovery_task = asyncio.create_task(
            self._recover_after_gap(first_subscription=first_subscription)
        )
        self._tasks.add(self._recovery_task)
        self._recovery_task.add_done_callback(self._tasks.discard)

    def _schedule_rerun_replay(self) -> None:
        """Replay the buffer once the settle time is over after a gap that came during a recovery.

        That is a gap that came while a recovery was in flight.

        The in-flight recovery's rerun replays only after its resync, which
        closes the worker's clients one by one, about a tenth of a second
        apart; meanwhile each new broadcast would wait behind the held ones.
        """
        settle = max(self._resync_settle_seconds, 0)
        self._rerun_replay_due_until = time.monotonic() + settle
        task = asyncio.create_task(self._replay_after_rerun_settle())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _replay_after_rerun_settle(self) -> None:
        """Wait until the rerun's replay is due, then replay the buffer unless a replay is planned.

        It waits as long as a later gap moves that time. No replay starts when
        one is under way or planned. A recovery that ends clears the time, and
        then this waits no more.
        """
        while self._rerun_replay_due_until is not None:
            wait = self._rerun_replay_due_until - time.monotonic()
            if wait <= 0:
                break
            await asyncio.sleep(wait)
        async with self._buffer_lock:
            if not self._replay_may_start():
                return
            self._replaying = True
        await self._flush_outbound_buffer()

    async def _recover_after_gap(self, *, first_subscription: bool = False) -> None:
        """Recover after reconnecting following a gap: settle, replay (B), then resync (A).

        It lets peers re-subscribe, replays the buffer (B), then fires the
        resync hook (A).

        With ``first_subscription``, the reader has just subscribed for the first
        time, and the buffer holds broadcasts that failed before that, such as a
        data update published while the backbone could not be reached yet at
        start. With no gap to follow, only this replay sends them. It settles and
        replays as after a gap, but does not fire the resync hook: recycling the
        clients on a first subscription loops (see ``__read_notifications__``).

        The whole recovery runs inside a pinned listening context so the reader task
        cannot be cancelled mid-recovery — neither by the resync hook closing every
        client nor by an unrelated drop to zero listeners during the settle window.

        Loops once more whenever a gap arrives during an iteration (single-flight rerun):
        the rerun flag is cleared at the top of each iteration and re-checked after the
        full pin -> settle -> flush -> fire body, so a gap landing at any point during the
        body — clear happens first, check happens last — is captured and triggers exactly
        one more iteration (single-threaded asyncio, no lock needed). That iteration
        fires the resync hook, also after a first subscription's replay.

        Until its replay, a broadcast goes behind the held ones (``_replay_due``).
        A gap that comes meanwhile gets its replay after the settle time from its
        own subscription (``_schedule_rerun_replay``), so a broadcast does not
        wait for this recovery's resync; the rerun's replay sends what is left.
        """
        try:
            while True:
                self._recovery_rerun_requested = False
                async with self.get_listening_context():
                    if self._resync_settle_seconds > 0:
                        await asyncio.sleep(self._resync_settle_seconds)
                    await self._flush_outbound_buffer(
                        after=FIRST_SUBSCRIPTION if first_subscription else None
                    )
                    self._replay_due = False
                    if not first_subscription:
                        await self._fire_reconnect()
                if not self._recovery_rerun_requested:
                    break
                first_subscription = False
                logger.info("Gap arrived during recovery; rerunning flush + resync once")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error during post-reconnect broadcast recovery")
        finally:
            self._replay_due = False
            self._rerun_replay_due_until = None

    async def _flush_outbound_buffer(self, after: str | None = None) -> None:
        """Replay buffered broadcasts to the backbone (best-effort), oldest first.

        It goes on until the buffer is empty or a transport failure stops it.

        One replay sends at a time. Each pass drains the buffer into a local snapshot
        under ``_buffer_lock`` and then publishes it WITHOUT the lock, so a concurrent
        broadcast can still buffer (and a slow/hung publish can't wedge the buffer
        lock); a broadcast that went behind the snapshot meanwhile is sent by the next
        pass. A broadcast that can no longer be serialized, or that the backbone
        refuses for a reason other than transport, is dropped and the replay goes on,
        so one such broadcast cannot hold back the ones after it. A transport failure
        stops the replay and re-enqueues the unsent (older) tail ahead of any
        concurrent refill (newer) for the next replay (see ``_requeue_unsent``).

        ``after`` names what the replay follows in its log lines; ``None`` is a
        gap.
        """
        async with self._replay_lock:
            try:
                while await self._replay_pass(after):
                    pass
            finally:
                self._replaying = False

    async def _replay_pass(self, after: str | None) -> bool:
        """Replay what the buffer holds now; return whether the replay goes on.

        It goes on to what went behind it meanwhile. A pass marks the replay
        under way (``_replaying``) while it holds what it took from the buffer.
        """
        async with self._buffer_lock:
            unsent = deque(self._take_outbound())
            overflowed, self._replay_overflowed = self._replay_overflowed, 0
            self._replay_full_logged = False
            self._replaying = bool(unsent)
        if not unsent:
            return False
        buffered = len(unsent)
        logger.info(
            "Replaying {buffered} buffered broadcast(s) after {after}",
            buffered=buffered,
            after=after or "recovery",
        )
        unserializable = 0
        refused = 0
        no_room = 0
        stopped = False
        try:
            async with self._broadcast_type(self._broadcast_url) as channel:
                while unsent:
                    topic, data = unsent[0]
                    outcome = await self._replay(channel, topic, data)
                    unsent.popleft()
                    if outcome == "unserializable":
                        unserializable += 1
                    elif outcome == "refused":
                        refused += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  # the replay stops and keeps the rest
            stopped = True
            # Started by a broadcast, it fails as that broadcast would have on its
            # own, which logs a WARNING.
            log = logger.warning if after == NEW_BROADCAST else logger.error
            log(
                "Failed to replay buffered broadcasts ({left} left, kept for the next "
                "replay): {error}",
                left=len(unsent),
                error=describe_error(e),
            )
            no_room = await self._requeue_unsent(list(unsent))
        if after is None:
            gap = self._last_gap_seconds
            after = "a backbone gap of " + ("an unknown time" if gap is None else f"{gap:.1f}s")
        logger.info(
            "Replayed {replayed} of {buffered} buffered broadcasts after {after}: "
            "{failed} failed (kept for the next replay), {dropped} "
            "dropped ({overflowed} by the full buffer, {no_room} failed with no "
            "room left to keep them, {unserializable} not serializable, {refused} "
            "refused by the backbone)",
            replayed=buffered - unserializable - refused - len(unsent),
            buffered=buffered,
            after=after,
            failed=len(unsent) - no_room,
            dropped=overflowed + no_room + unserializable + refused,
            overflowed=overflowed,
            no_room=no_room,
            unserializable=unserializable,
            refused=refused,
        )
        return not stopped

    async def _replay(self, backbone: Broadcast, topic: str, data: object) -> str:
        """Publish one buffered broadcast on ``backbone``: "sent", "unserializable" or "refused".

        A broadcast that cannot be serialized, or that the backbone
        refuses for a reason other than transport, is dropped with a log
        line naming its topic. A transport failure raises.
        """
        try:
            payload = self._payload(topic, data)
        except Exception as e:  # one that cannot be serialized is dropped
            logger.exception(
                "Dropping un-serializable buffered broadcast on topic {topic!r}: {error!r}",
                topic=topic_for_log(topic),
                error=e,
            )
            return "unserializable"
        try:
            await backbone.publish(self._channel, payload)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if is_transport_error(e):
                raise
            logger.warning(
                "Dropped a buffered broadcast on topic {topic!r} ({size} bytes) on "
                "replay: the backbone refused it for a reason other than transport "
                "({error}), so a later replay would fail too. Clients of other "
                "workers miss it.",
                topic=topic_for_log(topic),
                size=len(payload.encode()),
                error=describe_error(e),
            )
            return "refused"
        return "sent"

    async def _requeue_unsent(self, unsent: list[tuple[str, object]]) -> int:
        """Re-enqueue the unsent (older) tail ahead of any concurrent refill (newer).

        It returns how many the buffer's bounds could not keep.

        The publish above ran WITHOUT the lock, so concurrent failed broadcasts may have
        refilled the buffer meanwhile. Rebuild under the lock as ``unsent + refill``,
        dropping from the FRONT (oldest) to stay within the buffer's bounds — the
        unsent tail before the newest refill. Each payload's size is measured again,
        as the snapshot the replay took carries no sizes.
        """
        async with self._buffer_lock:
            dropped = 0
            for topic, data in list(unsent) + self._take_outbound():
                try:
                    size = self._payload_bytes(topic, data)
                except Exception as e:  # one that cannot be serialized is dropped
                    logger.exception(
                        "Dropping un-serializable buffered broadcast on topic {topic!r}: {error!r}",
                        topic=topic_for_log(topic),
                        error=e,
                    )
                    continue
                dropped += self._hold(topic, data, size)
            if dropped:
                self._note_full_buffer()
                logger.warning(
                    "Replay buffer over its bounds after a failed replay; dropped "
                    "{dropped} oldest broadcast(s)",
                    dropped=dropped,
                )
        return dropped

    def _note_full_buffer(self) -> None:
        """The INFO line of a full replay buffer, once until the next replay empties it.

        It is a line for the 0.10 rollout, see the monitoring docs.
        """
        if self._replay_full_logged:
            return
        self._replay_full_logged = True
        max_bytes = self._replay_buffer_max_bytes
        logger.info(
            "Broadcast replay buffer full ({size} broadcasts{bound}): the oldest are "
            "dropped until the backbone is back",
            size=self._replay_buffer_size,
            bound=f" or {max_bytes} bytes" if max_bytes else "",
        )

    async def _fire_reconnect(self) -> None:
        if self._on_reconnect is not None:
            try:
                await self._on_reconnect()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Broadcaster on_reconnect callback failed")
        for listener in list(self._reconnect_listeners):
            try:
                await listener()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Broadcaster reconnect listener failed")

    async def _fire_give_up(self) -> None:
        """Fire the give-up hook so OPAL can graceful-restart the worker.

        Called only from the give-up (returning) path of the reader
        loop, never on cancellation, so a clean shutdown does not re-
        trigger the restart. If no hook is wired, log loudly that this
        worker now depends on the liveness probe.
        """
        if self._on_give_up is None:
            logger.error(
                "Broadcaster gave up reconnecting and no give-up hook is wired; this "
                "worker now requires the liveness probe (/healthcheck) to be restarted"
            )
            return
        try:
            await self._on_give_up()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Broadcaster on_give_up callback failed")

    async def _safe_disconnect_channel(self, channel: Broadcast | None) -> None:
        if channel is not None:
            try:
                await channel.disconnect()
            except Exception:  # noqa: BLE001  # best effort: the channel is dropped either way
                logger.debug("Error while disconnecting broadcast channel; ignoring")

    def _backoff_seconds(self, attempt: int) -> float:
        # The exponent stops growing long after the maximum is reached, so any
        # number of attempts (hours of a backbone down, retrying forever) never
        # overflows the float.
        exponent = min(max(attempt - 1, 0), 32)
        base = min(self._reconnect_backoff_min * (2.0**exponent), self._reconnect_backoff_max)
        # Equal jitter, so a fleet of pods does not reconnect to the backbone in lockstep.
        return base / 2 + random.uniform(0, base / 2)  # noqa: S311  # a jitter, no secret


class FreezablePubSubEndpoint(PubSubEndpoint):
    """A ``PubSubEndpoint`` that *freezes* client-facing publishes during a backbone GAP.

    The GAP is a broadcaster backbone's; freezing keeps a multi-worker fleet
    consistent through an outage.

    The problem: a server-side ``publish`` fans out two independent ways — local in-process
    delivery to *this* worker's own clients, and (via the broadcaster) to peer workers. Only
    the outbound path is buffered when the backbone is down; local delivery still fires. So a
    data/policy update that reaches one worker during a backbone gap is applied to that
    worker's clients but not the fleet — a transient split (some PDPs new, others old) that
    lasts the whole outage.

    With freeze enabled, while the ``ReconnectingBroadcaster`` reports a real gap
    (``is_in_backbone_gap()`` — an established backbone session was lost and is being
    re-acquired; see its docstring for why "never connected" and "reader not running" must
    NOT freeze), ``publish`` is skipped entirely: neither local clients nor the outbound
    buffer see it. The write still lands in the source of truth, and the reconnect *resync*
    makes every worker's clients refetch on recovery — the whole fleet moves together.
    Skipping the whole publish also means nothing is buffered for replay during the freeze,
    so recovery converges purely via the resync refetch.

    **Exempt topics** keep the pre-freeze behavior (local delivery + outbound replay buffer)
    even mid-gap: topics prefixed ``__`` (the statistics protocol and the broadcaster
    keepalive under their default names — dropping those corrupts server-to-server state
    that no resync rebuilds: ghost clients, workers that never stat-sync) and any topic in
    ``freeze_exempt_topics``. OPAL passes the git-webhook trigger topic (it targets the
    server-side policy watcher, not clients, and a dropped trigger means the repo pull it
    requests simply never happens — the resync would then refetch from a clone that was
    never advanced) plus the *configured* statistics/keepalive channel names, since those
    are operator-overridable and the ``__`` prefix rule only covers the defaults.

    Delegates straight to the base when: freeze is disabled; there is no broadcaster
    (single worker); or the broadcaster is the stock ``EventBroadcaster``.

    **Recovery scope** (what "reconciled by the resync" actually covers): data the clients
    re-fetch on reconnect, i.e. their configured data sources (``OPAL_DATA_CONFIG_SOURCES``
    or scope config) and the policy bundle. One-off updates outside that set — an inline
    ``data`` payload, or a fetch URL that is not part of the configured sources — are
    dropped by a freeze, not deferred. Accepted trade: consistency over freshness, and such
    updates are the legacy path.

    **Known limitations** (all degrade to the PRE-freeze behavior, never worse):
    * If the reader's subscription is alive but an individual outbound broadcast fails
      (separate per-publish channel), the gate does not engage — that publish is delivered
      locally and buffered, and the worker's next broadcast replays it ahead of itself:
      the pre-existing split-until-replay behavior.
    * The gate reopens when the subscription is re-established, before the session proves
      "sustained" — during a rare connect-then-instant-close flap a publish can slip
      through (deliver locally + buffer). Gating on sustained instead would wrongly freeze
      quiet channels forever (a session only proves sustained on its first inbound event).
    * Client-originated RPC publishes (``RpcEventServerMethods.publish``) notify the local
      subscribers directly, bypassing this override.
    """

    def __init__(
        self,
        *args: Any,
        freeze_on_disconnect: bool = True,
        freeze_exempt_topics: Iterable[str] = (),
        **kwargs: Any,
    ) -> None:
        """Make the endpoint; ``args`` and ``kwargs`` go to ``PubSubEndpoint``.

        Args:
            *args: ``PubSubEndpoint``'s positional arguments.
            freeze_on_disconnect: Whether publishes freeze during a backbone gap.
            freeze_exempt_topics: Topics whose publishes never freeze, besides
                those prefixed ``__``.
            **kwargs: ``PubSubEndpoint``'s keyword arguments.
        """
        super().__init__(*args, **kwargs)
        self._freeze_on_disconnect = freeze_on_disconnect
        self._freeze_exempt_topics = frozenset(freeze_exempt_topics)
        # Publishes suppressed in the current freeze episode — first one logs at WARNING,
        # the rest at DEBUG (a long outage would otherwise emit an unbounded WARNING per
        # frozen stats keepalive), and the first delivered publish afterwards logs a
        # summary count.
        self._frozen_in_episode = 0
        # Which backbone gap (backbone_gap_generation()) the open episode belongs to:
        # a gap can end and a NEW one open before any out-of-gap publish is delivered
        # (recovery itself never publishes), so publish() flushes the previous gap's
        # pending summary when it sees a frozen publish from a different generation.
        self._frozen_gap_generation: int | None = None

    def _is_exempt(self, topics: str | Sequence[str] | None) -> bool:
        if isinstance(topics, str):
            topics = [topics]
        if topics is None or len(topics) == 0:
            # all([]) is True — an empty (or None) topic list must not slip past the
            # gate as "exempt".
            return False
        return all(
            topic.startswith("__") or topic in self._freeze_exempt_topics for topic in topics
        )

    def would_freeze(self, topics: str | Sequence[str] | None) -> bool:
        """Whether a publish on ``topics`` made now would be frozen: no client gets it.

        A route asks before it publishes, to tell its caller so; a gap that
        opens between the question and the publish still freezes the
        publish, which is then only logged and counted.
        """
        return self._in_frozen_gap() and not self._is_exempt(topics)

    def _in_frozen_gap(self) -> bool:
        return self._gap_broadcaster() is not None

    def _gap_broadcaster(self) -> ReconnectingBroadcaster | None:
        """The broadcaster, while it is in a backbone gap that freezes publishes; else None."""
        broadcaster = self.broadcaster
        if (
            self._freeze_on_disconnect
            and isinstance(broadcaster, ReconnectingBroadcaster)
            and broadcaster.is_in_backbone_gap()
        ):
            return broadcaster
        return None

    @override
    async def publish(self, topics: TopicList | Topic, data: object = None) -> None:
        """Publish ``data`` on ``topics``, unless a backbone gap freezes the publish.

        A frozen publish reaches no client; it is logged and counted.
        """
        gap_broadcaster = self._gap_broadcaster()
        in_gap = gap_broadcaster is not None
        if gap_broadcaster is not None and not self._is_exempt(topics):
            # A new gap can open before the previous episode's summary got out
            # (recovery itself never publishes) — flush it first, so each gap gets
            # its own leading WARNING and its own summary count.
            generation = gap_broadcaster.backbone_gap_generation()
            if self._frozen_in_episode and generation != self._frozen_gap_generation:
                self._log_episode_summary()
            self._frozen_gap_generation = generation
            self._frozen_in_episode += 1
            metrics.increment(FROZEN_PUBLISHES_METRIC, tags={"kind": frozen_publish_kind(topics)})
            log = logger.warning if self._frozen_in_episode == 1 else logger.debug
            log(
                "Broadcaster backbone gap; freezing publish to preserve fleet consistency "
                "(not delivered to clients; reconciled via resync on reconnect). "
                "topics={topics} (suppressed {count} so far this gap)",
                topics=topics,
                count=self._frozen_in_episode,
            )
            return
        # Emit the episode summary only once the gap is actually over — an EXEMPT publish
        # mid-gap also reaches this point and must not reset the counter or claim recovery.
        if self._frozen_in_episode and not in_gap:
            self._log_episode_summary()
        await super().publish(topics, data)

    def _log_episode_summary(self) -> None:
        count, self._frozen_in_episode = self._frozen_in_episode, 0
        logger.warning(
            "Backbone recovered; froze {count} publish(es) during the gap — clients "
            "reconcile via the reconnect resync",
            count=count,
        )

    # The library aliases ``notify = publish`` at class level (backward-compat canonical
    # name), which binds the BASE publish — re-bind it here or ``endpoint.notify(...)``
    # would silently bypass the freeze gate.
    notify = publish
