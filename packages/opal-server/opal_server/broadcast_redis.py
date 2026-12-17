"""OPAL's Redis broadcast backend, on redis-py's asyncio client.

The broadcaster library's own Redis backend reconnects and subscribes again by
itself, with no backoff, so OPAL's reconnecting reader never learns that a
connection was lost: it cannot back off, count the attempt toward
``BROADCAST_RECONNECT_MAX_RETRIES``, or resync clients after the gap. This
backend turns redis-py's own retries off and hands every lost connection to
its caller.

``EndOnLossBroadcast`` is the ``broadcast_type`` of OPAL's reconnecting
broadcaster: a lost subscriber connection ends the subscription, and the
reader reconnects through a new instance (every connection authenticates
when it connects, before it is used). ``ResubscribingBroadcast`` is for the
stock broadcaster (``BROADCAST_RECONNECT_ENABLED`` off), whose reader stops
for good when its subscription ends: there the backend reconnects and
subscribes again itself, backing off, and nothing resyncs clients after the
gap. Both use the library's own backends for every other scheme.

A ``rediss://`` URL connects over TLS, and the server's certificate and its
host name are verified.

The library opens a new ``Broadcast`` for every publish, so the backends of
one event loop share a pool of connections per URL: a publish reuses an idle
connection instead of opening (and authenticating, and with TLS handshaking)
a new one, and the reader's subscriber connection comes from the same pool.
A pooled connection is replaced once it is ``POOL_CONNECTION_MAX_AGE_SECONDS``
old, so that after a failover that leaves old connections open, publishes
reach the new primary.

Nothing the backend does waits forever, with fixed limits that the URL
cannot change: connecting (with AUTH), subscribing and publishing each time
out, every connection has TCP keepalive, and a subscriber that hears nothing
for ``PING_INTERVAL_SECONDS`` sends PING and counts no answer within
``PING_TIMEOUT_SECONDS`` as a lost connection.
"""

import asyncio
import random
import socket
import ssl
import weakref
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, override
from urllib.parse import urlparse

from broadcaster import Broadcast, Event
from broadcaster._backends.base import BroadcastBackend
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.asyncio.connection import (
    AbstractConnection,
    BlockingConnectionPool,
    Connection,
    ConnectionPool,
    SSLConnection,
    parse_url,
)
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import AuthenticationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from redis.typing import EncodableT

REDIS_SCHEMES = ("redis", "rediss")

CONNECT_TIMEOUT_SECONDS = 10.0
PUBLISH_TIMEOUT_SECONDS = 10.0
PING_INTERVAL_SECONDS = 15.0
PING_TIMEOUT_SECONDS = 10.0
KEEPALIVE_IDLE_SECONDS = 30
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3
POOL_MAX_CONNECTIONS = 10
POOL_CONNECTION_MAX_AGE_SECONDS = 60.0

RESUBSCRIBE_BACKOFF_MIN_SECONDS = 0.5
RESUBSCRIBE_BACKOFF_MAX_SECONDS = 30.0


def is_redis_url(url: str) -> bool:
    """Whether ``url`` is a ``redis://`` or ``rediss://`` URL."""
    return urlparse(url).scheme in REDIS_SCHEMES


def connection_options(url: str) -> dict[str, Any]:
    """The redis-py connection options for a broadcaster URL.

    The URL's own options (user, password, database and redis-py's query
    parameters) are kept. The password is the one written in the URL:
    redis-py would percent-decode it, but OPAL's Redis backend before 0.10
    sent it as written, and a password that was right then stays right.
    For ``rediss://``, redis-py verifies the certificate but not the host
    name unless asked, so the host name is verified unless the URL says
    ``ssl_check_hostname=false``. Whatever the URL says, redis-py retries
    nothing and reconnects nothing by itself (OPAL makes every reconnect
    itself), every connection speaks RESP2, and the timeouts, TCP keepalive,
    pool size and connection age are the backend's.

    Args:
        url: The broadcaster URL.

    Returns:
        The keyword arguments of a redis-py connection pool.
    """
    options: dict[str, Any] = dict(parse_url(url))
    password = urlparse(url).password
    if password is not None and password != "":
        options["password"] = password
    options.pop("max_connections", None)
    if options.get("connection_class") is SSLConnection:
        options.setdefault("ssl_check_hostname", True)
        options["connection_class"] = _AgedSSLConnection
    else:
        options["connection_class"] = _AgedConnection
    options.update(
        decode_responses=True,
        # redis-py 8 defaults to RESP3, under which it can move connections to
        # another endpoint by itself, and opens each connection with HELLO.
        protocol=2,
        # No error is retried and no failure handler runs: a pub/sub's
        # failure handler reconnects and subscribes again even when no retry
        # is left.
        retry=Retry(NoBackoff(), 0, supported_errors=()),
        retry_on_error=[],
        retry_on_timeout=False,
        socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_keepalive=True,
        socket_keepalive_options=_keepalive_options(),
        health_check_interval=0,
    )
    return options


def _keepalive_options() -> dict[int, int]:
    # macOS names the idle timer TCP_KEEPALIVE.
    idle = _socket_option("TCP_KEEPIDLE") or _socket_option("TCP_KEEPALIVE")
    return {
        option: value
        for option, value in (
            (idle, KEEPALIVE_IDLE_SECONDS),
            (_socket_option("TCP_KEEPINTVL"), KEEPALIVE_INTERVAL_SECONDS),
            (_socket_option("TCP_KEEPCNT"), KEEPALIVE_PROBES),
        )
        if option is not None
    }


def _socket_option(name: str) -> int | None:
    """The ``socket`` module's constant ``name``, or None on a platform without it."""
    option = getattr(socket, name, None)
    return option if isinstance(option, int) else None


@asynccontextmanager
async def _time_limit(seconds: float, failure: str) -> AsyncGenerator[None]:
    """Run the block within ``seconds``.

    Yields:
        Nothing; the block runs.

    Raises:
        redis.exceptions.TimeoutError: the block, or a socket timeout inside
            it, ran out of time; the message is ``failure`` and the limit.
        redis.exceptions.ConnectionError: the block failed to connect. For a
            failed TLS handshake the message gives the TLS error, which
            redis-py's own message leaves out.
    """
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError, RedisTimeoutError:
        msg = f"{failure} within {seconds:g} s"
        raise RedisTimeoutError(msg) from None
    except RedisConnectionError as error:
        if isinstance(error.__context__, ssl.SSLError):
            msg = f"TLS with Redis failed: {error.__context__}"
            raise RedisConnectionError(msg) from error
        raise


@asynccontextmanager
async def _credentials_refused_explained() -> AsyncGenerator[None]:
    """Explain a connection Redis refuses for its credentials.

    The error says what the refusal means and where to fix it.

    Yields:
        Nothing; the block runs.

    Raises:
        redis.exceptions.AuthenticationError: Redis refused the URL's user
            name or password, or wants them and the URL has none.
    """
    try:
        yield
    except AuthenticationError as error:
        msg = (
            f"Redis refused the credentials in OPAL_BROADCAST_URI ({error}): this "
            "worker is not subscribed to the broadcast channel, so it gets no other "
            "worker's updates until it authenticates. Check the user name and "
            "password in the URI; the password is sent as written, not "
            "percent-decoded"
        )
        raise AuthenticationError(msg) from error


_PoolsByUrl = dict[str, ConnectionPool]
_pools: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _PoolsByUrl] = (
    weakref.WeakKeyDictionary()
)


def _new_pool(options: dict[str, Any]) -> ConnectionPool:
    """A pool of at most ``POOL_MAX_CONNECTIONS``.

    With all of them in use, a caller waits for one, within its own time
    limit.
    """
    return _AgingConnectionPool(max_connections=POOL_MAX_CONNECTIONS, timeout=None, **options)


def _shared_pool(url: str, options: dict[str, Any]) -> ConnectionPool:
    """The connection pool of every backend for ``url`` on the running event loop."""
    pools = _pools.setdefault(asyncio.get_running_loop(), {})
    pool = pools.get(url)
    if pool is None:
        pool = _new_pool(options)
        pools[url] = pool
    return pool


class _AgingConnectionPool(BlockingConnectionPool):
    """A pool that replaces a connection once it is ``POOL_CONNECTION_MAX_AGE_SECONDS`` old.

    TCP keepalive can hold a pooled connection open for good. After a
    failover that demotes the primary without closing its connections, a
    publish on such a connection still succeeds on the old node and reaches
    nobody subscribed on the new primary. The pool checks a connection each
    time it hands one out; one that is too old is closed there and opened
    again, which resolves the host again. The subscriber's connection is
    handed out once and kept, so it is never replaced this way.
    """

    @override
    async def ensure_connection(self, connection: AbstractConnection) -> None:
        """Replace ``connection`` when it is too old, then check it as redis-py does."""
        if (
            isinstance(connection, _AgedConnectionMixin)
            and connection.is_connected
            and connection.age_seconds() > POOL_CONNECTION_MAX_AGE_SECONDS
        ):
            await connection.disconnect(nowait=True)
        await super().ensure_connection(connection)


class _AgedConnectionMixin(AbstractConnection):
    """A connection that knows how long ago it connected, for ``_AgingConnectionPool``."""

    _connected_at = 0.0

    @override
    async def on_connect_check_health(self, check_health: bool = True) -> None:
        self._connected_at = asyncio.get_running_loop().time()
        await super().on_connect_check_health(check_health=check_health)

    def age_seconds(self) -> float:
        """How many seconds ago the connection connected."""
        return asyncio.get_running_loop().time() - self._connected_at


class _AgedConnection(_AgedConnectionMixin, Connection):
    pass


class _AgedSSLConnection(_AgedConnectionMixin, SSLConnection):
    pass


async def close_shared_pools() -> None:
    """Close the connections the backends of the running event loop share."""
    for pool in _pools.pop(asyncio.get_running_loop(), {}).values():
        await pool.disconnect()


def check_redis_url(url: str) -> None:
    """Fail at startup on a Redis broadcaster URL redis-py cannot use.

    A ``rediss://`` URL that turns certificate or host name verification
    off is accepted, with a warning.

    Raises:
        ValueError: the URL names a query parameter redis-py does not know,
            or TLS settings that cannot make a TLS context (a CA file that
            does not exist, for example).
    """
    options = connection_options(url)
    try:
        connection = _new_pool(options).make_connection()
    except TypeError as error:
        msg = (
            f"OPAL_BROADCAST_URI has a query parameter the Redis client does not "
            f"accept: {error}. Remove it from the URI."
        )
        raise ValueError(msg) from None
    if isinstance(connection, SSLConnection):
        try:
            context = connection.ssl_context.get()
        except (OSError, ValueError) as error:
            msg = f"OPAL_BROADCAST_URI's TLS settings cannot be used: {error}"
            raise ValueError(msg) from None
        if context.verify_mode == ssl.CERT_NONE or not context.check_hostname:
            logger.warning(
                "OPAL_BROADCAST_URI turns TLS verification off (ssl_cert_reqs or "
                "ssl_check_hostname): the Redis broadcaster does not verify that it "
                "talks to the Redis the URI names"
            )


class RedisBroadcastBackend(BroadcastBackend):
    """A broadcaster backend on redis-py, for at most one subscribed channel.

    ``connect`` checks that a pooled connection works, opening (and
    authenticating, when the URL carries credentials) one when none is idle;
    ``subscribe`` subscribes on a pooled connection, which it keeps until
    ``disconnect``, and waits for Redis to confirm. When the subscriber
    connection is lost, ``next_published`` returns None from then on, or,
    with ``resubscribe``, reconnects and subscribes again itself, backing off
    from ``RESUBSCRIBE_BACKOFF_MIN_SECONDS`` to
    ``RESUBSCRIBE_BACKOFF_MAX_SECONDS``.
    It never raises: an exception would end the library's listener task
    without telling the subscribers, which then wait forever.
    """

    def __init__(self, url: str, *, resubscribe: bool = False) -> None:
        """Make a backend for ``url``; it connects in ``connect``.

        Args:
            url: The broadcaster URL, ``redis://`` or ``rediss://``.
            resubscribe: Whether a lost subscriber connection is reopened
                and subscribed again by the backend.
        """
        self._url = url
        self._options = connection_options(url)
        self._resubscribe = resubscribe
        self._pool: ConnectionPool | None = None
        self._pubsub: PubSub | None = None
        self._channel: str | None = None
        self._subscribed = asyncio.Event()
        self._lost = False

    @override
    async def connect(self) -> None:
        """Check that a pooled connection works, opening one when none is idle."""
        pool = _shared_pool(self._url, self._options)
        async with (
            _credentials_refused_explained(),
            _time_limit(CONNECT_TIMEOUT_SECONDS, "Redis did not connect"),
        ):
            connection = await pool.get_connection()
            await pool.release(connection)
        self._pool = pool

    @override
    async def disconnect(self) -> None:
        """Close the subscriber connection.

        The pool's other connections stay open for the next publish.
        """
        pubsub, self._pubsub = self._pubsub, None
        if pubsub is not None:
            await _close(pubsub)

    @override
    async def subscribe(self, group: str) -> None:
        """Subscribe to the channel ``group`` and wait for Redis to confirm.

        Raises:
            RuntimeError: the backend is subscribed to a channel already.
        """
        if self._channel is not None:
            msg = (
                f"The Redis broadcaster backend is already subscribed to "
                f"'{self._channel}'; it serves one channel"
            )
            raise RuntimeError(msg)
        self._channel = group
        self._pubsub = await self._open_subscription()
        self._subscribed.set()

    @override
    async def unsubscribe(self, group: str) -> None:
        """Do nothing.

        ``disconnect`` closes the subscriber connection, which ends the
        subscription, and the library drops events for channels nobody
        listens to.
        """

    @override
    async def publish(self, channel: str, message: EncodableT) -> None:
        """Publish ``message`` on ``channel``, on a pooled connection."""
        client = Redis(connection_pool=self._pool)
        async with _time_limit(PUBLISH_TIMEOUT_SECONDS, "Redis did not complete a PUBLISH"):
            try:
                await client.publish(channel, message)
            except RedisConnectionError:
                # A pooled connection that Redis closed while it sat idle (a
                # Redis restart, Redis' idle timeout) fails its first command.
                # redis-py has closed it, so this try opens a fresh one.
                await client.publish(channel, message)

    # The library's own listener takes None as the end of the subscription,
    # though its base class leaves None out of the return type.
    @override
    async def next_published(self) -> Event | None:  # ty: ignore[incompatible-method-override]
        """The next event published on the channel; None once the subscription ended."""
        await self._subscribed.wait()
        while not self._lost:
            try:
                message = await self._next_message()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001  # it never raises (see the class)
                logger.warning(
                    "Lost the Redis broadcaster's subscriber connection: {error}",
                    error=describe_error(error),
                )
                if not self._resubscribe:
                    self._lost = True
                    return None
                await self._subscribe_again()
                continue
            if message["type"] == "message":
                return Event(channel=message["channel"], message=message["data"])
        return None

    async def _next_message(self) -> dict[str, Any]:
        """The next message on the subscriber connection.

        Redis is PINGed after ``PING_INTERVAL_SECONDS`` of silence.

        Raises:
            redis.exceptions.TimeoutError: Redis did not answer the PING
                within ``PING_TIMEOUT_SECONDS``.
            redis.exceptions.ConnectionError: the backend has no subscriber
                connection.
        """
        pubsub = self._pubsub
        if pubsub is None:
            msg = "The Redis broadcaster has no subscriber connection"
            raise RedisConnectionError(msg)
        message = await pubsub.get_message(timeout=PING_INTERVAL_SECONDS)
        if message is not None:
            return message
        async with _time_limit(PING_TIMEOUT_SECONDS, "Sending PING to Redis did not end"):
            await pubsub.ping()
        message = await pubsub.get_message(timeout=PING_TIMEOUT_SECONDS)
        if message is None:
            msg = f"Redis did not answer PING within {PING_TIMEOUT_SECONDS:g} s"
            raise RedisTimeoutError(msg)
        return message

    async def _open_subscription(self) -> PubSub:
        """Subscribe to the channel on a pooled connection and read Redis' confirmation.

        A subscription Redis refuses fails here, with its reason.

        Raises:
            RuntimeError: the backend is not connected, or has no channel.
        """
        pool, channel = self._pool, self._channel
        if pool is None or channel is None:
            msg = "The Redis broadcaster backend subscribes only after connect and subscribe"
            raise RuntimeError(msg)
        pubsub = PubSub(pool)
        try:
            async with (
                _credentials_refused_explained(),
                _time_limit(CONNECT_TIMEOUT_SECONDS, "Redis did not confirm SUBSCRIBE"),
            ):
                await pubsub.subscribe(channel)
                await pubsub.get_message(timeout=None)
        except BaseException:
            await _close(pubsub)
            raise
        return pubsub

    async def _subscribe_again(self) -> None:
        """Reconnect and subscribe again until it works, backing off."""
        pubsub, self._pubsub = self._pubsub, None
        if pubsub is not None:
            await _close(pubsub)
        attempt = 0
        while True:
            await asyncio.sleep(_resubscribe_backoff_seconds(attempt))
            attempt += 1
            try:
                self._pubsub = await self._open_subscription()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001  # it tries again until it works
                logger.warning(
                    "Redis broadcaster: subscribing again failed (attempt {attempt}): {error}",
                    attempt=attempt,
                    error=describe_error(error),
                )
                continue
            logger.warning(
                "Redis broadcaster: subscribed again after {attempt} attempt(s); "
                "updates published meanwhile were not received",
                attempt=attempt,
            )
            return


async def _close(pubsub: PubSub) -> None:
    """Close a subscriber connection that may already be broken, and return it to the shared pool.

    The socket is closed without waiting for the peer: a graceful close (a
    TLS close_notify) can wait on a Redis that went silent, or be cancelled,
    and ``aclose`` only returns the connection to the pool once the close is
    done. A connection that never returns holds one of the pool's
    ``POOL_MAX_CONNECTIONS`` for good. A failure to close is logged and not
    raised: the connection is abandoned either way, and the caller is
    already handling the error that broke it.
    """
    try:
        if pubsub.connection is not None:
            await pubsub.connection.disconnect(nowait=True)
        await pubsub.aclose()
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001  # the connection is abandoned either way
        logger.debug(
            "Redis broadcaster: closing a subscriber connection failed: {error}",
            error=describe_error(error),
        )


def _resubscribe_backoff_seconds(attempt: int) -> float:
    # The exponent stops growing long after the cap is reached, so an outage of
    # any length never overflows the float.
    base = min(
        RESUBSCRIBE_BACKOFF_MIN_SECONDS * (2.0 ** min(attempt, 32)),
        RESUBSCRIBE_BACKOFF_MAX_SECONDS,
    )
    # Equal jitter, so the workers of a fleet do not reconnect in lockstep.
    return base / 2 + random.uniform(0, base / 2)  # noqa: S311  # a jitter, no secret


class EndOnLossBroadcast(Broadcast):
    """A ``broadcaster.Broadcast`` on OPAL's Redis backend for ``redis://`` and ``rediss://``.

    Its subscription ends when its connection is lost. Other schemes keep
    the library's backends.
    """

    _resubscribe = False

    def __init__(self, url: str) -> None:
        if not is_redis_url(url):
            super().__init__(url)
            return
        self._backend = RedisBroadcastBackend(url, resubscribe=self._resubscribe)
        self._subscribers: dict[str, Any] = {}


class ResubscribingBroadcast(EndOnLossBroadcast):
    """Like ``EndOnLossBroadcast``, but the backend reopens a lost Redis connection.

    It subscribes again by itself, for a reader that does not reconnect by
    itself.
    """

    _resubscribe = True
