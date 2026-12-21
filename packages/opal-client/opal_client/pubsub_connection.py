"""How the client connects to the OPAL server's pub/sub endpoint."""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, override

import aiohttp
import websockets
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_rpc.rpc_channel import RpcChannel, RpcChannelClosedException
from fastapi_websocket_rpc.websocket_rpc_client import WebSocketsClientHandler
from opal_client.config import opal_client_config
from opal_common.http_utils import redact_url, redact_url_in_text
from opal_common.logger import logger
from tenacity import RetryCallState, retry_if_exception, wait_random_exponential

# what the pub/sub library calls on each connection (with the client and the
# connection's channel) and on each disconnection (with the channel)
PubSubConnectCallback = Callable[[PubSubClient, RpcChannel], Awaitable[None]]
PubSubDisconnectCallback = Callable[[RpcChannel], Awaitable[None]]

HANDSHAKE_REFUSED_STATUSES = (401, 403)
# the close code a websocket endpoint sends for a message over its size limit
CLOSE_MESSAGE_TOO_BIG = 1009
# the close code opal-server gives a reason with: the token expired, or the
# server refused what the client subscribed to or published
_CLOSE_POLICY_VIOLATION = 1008
# the close code of a server that cannot serve any client now, with the reason
_CLOSE_TRY_AGAIN_LATER = 1013
# the longest wait after a refusal: a client refused for what it publishes still
# gets its updates in between
_MAX_REFUSAL_WAIT_SECONDS = 30
# a refusal that follows a connection that lasted longer is a first one again
_SETTLED_CONNECTION_SECONDS = 60


def handshake_refused_status(error: BaseException) -> int | None:
    """The HTTP status of a refused websocket handshake (401 or 403), or None.

    websockets >= 14 raises ``InvalidStatus`` with the status on its
    ``response``; older websockets and websocket-client carry
    ``status_code`` on the error itself.
    """
    response = getattr(error, "response", error)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and status in HANDSHAKE_REFUSED_STATUSES:
        return status
    return None


def _retry_on_errors_only(error: BaseException) -> bool:
    # cancellation and interpreter exits end the retries
    return isinstance(error, Exception)


class _Refusals:
    """The server's refusals of one pub/sub client, whose every connection is a handler of its own.

    The library connects again at once when a connection closes. After a
    refusal the client waits first, up to a second and then twice as long each
    time. Each refusal is logged with the wait that follows it: here, or in
    place of the attempt to connect that it fails.
    """

    def __init__(self, server_url: str) -> None:
        self._server_url = server_url
        self._longest_wait = 1
        # the reason and the wait of a refusal that the client has not waited for yet
        self._last: tuple[str, float] | None = None

    def add(self, reason: str) -> None:
        """Sets the wait that follows a refusal."""
        longest = self._longest_wait
        wait = random.uniform(longest / 2, longest)  # noqa: S311  # jitter, not cryptography
        self._last = (reason, wait)
        self._longest_wait = min(longest * 2, _MAX_REFUSAL_WAIT_SECONDS)

    def forget(self) -> None:
        """Has the next refusal be a first one."""
        self._longest_wait = 1

    def shortest_wait(self) -> float:
        """The wait after the last refusal, 0 when the client has waited for it."""
        return 0 if self._last is None else self._last[1]

    def log_last(self, wait: float) -> bool:
        """Logs the last refusal, which the client now waits ``wait`` seconds for.

        Returns:
            False when the client has waited for it, and nothing is logged.
        """
        if self._last is None:
            return False
        reason, _ = self._last
        self._last = None
        logger.warning(
            "The server closed the pub/sub connection to {url}: {reason}; retrying in {wait:.1f}s.",
            url=redact_url(self._server_url),
            reason=reason,
            wait=wait,
        )
        return True

    async def wait(self) -> None:
        """Waits until the client may connect again."""
        wait = self.shortest_wait()
        if self.log_last(wait):
            await asyncio.sleep(wait)


def _retry_config(server_url: str, refusals: _Refusals) -> dict[str, Any]:
    """Tenacity arguments for the connection attempts of a pub/sub client.

    Every failed attempt, a refused handshake (401/403) included, is retried
    with exponential backoff and full jitter (attempt n waits a random time
    of up to 2**(n-1) seconds, 120 at most), as the RPC library does by
    default for other failures. Its default does not retry a refused
    handshake, and the pub/sub client then reconnects at once, in a loop.
    Each failed attempt is logged once, at WARNING, with the next wait: the
    library logs at INFO, which hides a server the client never reaches. An
    attempt that the server ended by refusing the client waits for that too.
    """
    backoff = wait_random_exponential(min=0.1, max=120)

    def wait(retry_state: RetryCallState) -> float:
        return max(backoff(retry_state), refusals.shortest_wait())

    def log_failed_attempt(retry_state: RetryCallState) -> None:
        # tenacity sets both before it calls before_sleep
        outcome, next_action = retry_state.outcome, retry_state.next_action
        if outcome is None or next_action is None:
            return
        error = outcome.exception()
        if error is None or refusals.log_last(next_action.sleep):
            return
        status = handshake_refused_status(error)
        if status is None:
            logger.warning(
                "The pub/sub connection to {url} failed ({error_type}: {error}); "
                "retrying in {wait:.1f}s.",
                url=redact_url(server_url),
                error_type=type(error).__name__,
                error=redact_url_in_text(str(error), server_url),
                wait=next_action.sleep,
            )
            return
        logger.warning(
            "The server refused the pub/sub connection to {url} (HTTP {status}); "
            "retrying in {wait:.1f}s. Check that OPAL_CLIENT_TOKEN is valid for "
            "this server: not expired, not revoked, signed with the server's key.",
            url=redact_url(server_url),
            status=status,
            wait=next_action.sleep,
        )

    return {
        "wait": wait,
        "retry": retry_if_exception(_retry_on_errors_only),
        "before_sleep": log_failed_attempt,
        "reraise": True,
    }


class _PubSubWebSocketHandler(WebSocketsClientHandler):
    """The RPC library's websocket handler, which minds why a connection was closed.

    It logs a message the client drops for its size, and has the client wait
    before it connects again to a server that refused it.
    """

    def __init__(self, refusals: _Refusals) -> None:
        super().__init__()
        self._refusals = refusals
        self._connected_at = 0.0

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """Connects to ``uri``, after the wait that follows a refusal."""
        await self._refusals.wait()
        await super().connect(uri, **connect_kwargs)
        self._connected_at = asyncio.get_running_loop().time()

    @override
    async def recv(self) -> str | bytes | None:
        """Returns the next message, or None once the connection is closed.

        Raises:
            RuntimeError: if the handler has not connected.
        """
        websocket = self._websocket
        if websocket is None:
            msg = "Websocket connect() must be called before."
            raise RuntimeError(msg)
        try:
            return await websocket.recv()
        except websockets.exceptions.ConnectionClosed as closed:
            lasted = asyncio.get_running_loop().time() - self._connected_at
            if lasted > _SETTLED_CONNECTION_SECONDS:
                self._refusals.forget()
            if closed.sent is not None and closed.sent.code == CLOSE_MESSAGE_TOO_BIG:
                logger.warning(
                    "Closed the pub/sub connection on a message from the server "
                    "larger than OPAL_PUBSUB_MAX_MESSAGE_BYTES ({limit} bytes): "
                    "{reason}. The message is lost; the client reconnects and "
                    "reloads. Keep OPAL_PUBSUB_MAX_MESSAGE_BYTES above the "
                    "server's limits, OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES and "
                    "OPAL_DATA_UPDATE_MAX_BYTES (the limit of datasource updates; "
                    "0 sets none), and raise them together.",
                    limit=opal_client_config.PUBSUB_MAX_MESSAGE_BYTES,
                    reason=closed.sent.reason,
                )
            if closed.rcvd is not None and closed.rcvd.code in (
                _CLOSE_POLICY_VIOLATION,
                _CLOSE_TRY_AGAIN_LATER,
            ):
                self._refusals.add(closed.rcvd.reason)
            # as the library's handler: a closed connection ends the reader
            return None


def pubsub_connect_kwargs(server_url: str) -> dict[str, Any]:
    """Websocket arguments for a pub/sub client's connections to the server.

    Sets the largest message the client takes (OPAL_PUBSUB_MAX_MESSAGE_BYTES,
    0 for none), how it retries an attempt to connect that failed, and a
    handler that logs a message dropped for its size, and waits after a refusal.

    Args:
        server_url: the pub/sub URL, named in the log (credentials masked).

    Returns:
        Keyword arguments to give one ``PubSubClient``, which its connections share.
    """
    limit = opal_client_config.PUBSUB_MAX_MESSAGE_BYTES
    refusals = _Refusals(server_url)
    return {
        "max_size": limit if limit > 0 else None,
        "retry_config": _retry_config(server_url, refusals),
        "websocket_client_handler_cls": partial(_PubSubWebSocketHandler, refusals),
    }


async def wait_before_reconnect_reload(stopping: asyncio.Event, channel: RpcChannel) -> bool:
    """Waits a random time before the full reload that follows a reconnect.

    The wait is uniform between 0 and OPAL_RECONNECT_RELOAD_JITTER_SECONDS
    (no wait when it is 0), so that clients the server dropped together, as
    in a server restart, spread their reloads over that time.

    The pub/sub library reconnects only once its connect callbacks, which
    run this wait, are done. So a connection that closes meanwhile ends the
    wait with ClosedBeforeReloadError, and the library connects again: until
    it does, the client gets no update.

    Args:
        stopping: set when the updater stops; it ends the wait at once.
        channel: the new connection's channel.

    Returns:
        Whether to reload: False once ``stopping`` is set.

    Raises:
        ClosedBeforeReloadError: the connection closed during the wait.
    """
    max_delay = opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS
    if max_delay > 0 and not stopping.is_set():
        delay = random.uniform(0, max_delay)  # noqa: S311  # jitter, not cryptography
        logger.info(
            "Reconnected to the server; reloading in {delay:.1f}s "
            "(OPAL_RECONNECT_RELOAD_JITTER_SECONDS)",
            delay=delay,
        )
        stopped = asyncio.ensure_future(stopping.wait())
        closed = asyncio.ensure_future(channel.wait_until_closed())
        try:
            await asyncio.wait(
                {stopped, closed},
                timeout=delay,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stopped.cancel()
            closed.cancel()
        if channel.isClosed() and not stopping.is_set():
            msg = (
                "The server closed the connection before the reload that follows "
                "a reconnect; connecting again"
            )
            raise ClosedBeforeReloadError(msg)
    return not stopping.is_set()


class ClosedBeforeReloadError(ConnectionError):
    """The server closed a new connection before the reload that follows a reconnect.

    Raised from a connect callback, it makes the pub/sub library connect again,
    which OPAL logs in one line (see ``log_failed_attempt``).
    """


# What a connect callback raises when the server goes away meanwhile.
_SERVER_LOST: tuple[type[Exception], ...] = (
    ConnectionError,
    aiohttp.ClientConnectionError,
    RpcChannelClosedException,
)


def lost_server(error: BaseException) -> bool:
    """Whether ``error`` is the loss of the connection to the server, not a fault.

    The pub/sub library connects again after it, which OPAL logs in one line
    (see ``log_failed_attempt``). A TLS failure is a fault of the setup.
    """
    return isinstance(error, _SERVER_LOST) and not isinstance(error, aiohttp.ClientSSLError)


# The logger of the library's RPC client, when the library logs through the
# standard logging (its default; not with WS_RPC_LOGGING=LOGURU).
_RPC_CLIENT_LOGGER = logging.getLogger("fastapi_ws_rpc.RPC_CLIENT")


def _not_a_lost_server(record: logging.LogRecord) -> bool:
    """Leaves out the library's traceback of a connect callback that lost the server."""
    error = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
    return error is None or not lost_server(error)


class OpalPubSubClient(PubSubClient):
    """The pub/sub library's client, which stops at once.

    The library's ``run`` catches the CancelledError of a connection attempt
    and tries again, so cancelling the task that runs it did not stop it. Its
    ``disconnect`` waits for an attempt to connect, and the waits between them.
    """

    _library_run: asyncio.Task[None] | None = None

    @override
    async def disconnect(self) -> None:
        """Ends the connection, or the attempts to connect, and waits for the end.

        Also when the client was cancelled or failed. The library's raises what the client's task
        ended with: for a client that was cancelled, a CancelledError in the task that disconnects
        it.
        """
        self._init_event_objects()
        self._disconnect_signal.set()
        channel: RpcChannel | None = self._rpc_channel
        if self._library_run is not None and (channel is None or channel.isClosed()):
            self._library_run.cancel()
        if self._run_task is not None:  # ty: ignore[redundant-condition-strict]  # None before the start, which the library does not annotate
            await asyncio.gather(self._run_task, return_exceptions=True)
        self._run_task = None  # ty: ignore[invalid-assignment]  # as the library's disconnect

    @override
    async def run(self, uri: str, wait_on_reader: bool = True) -> None:
        """Runs the client as ``PubSubClient.run`` does until cancelled.

        On cancellation it sets the disconnect signal (as ``disconnect``
        does), so the library's loop ends instead of reconnecting, waits
        for it, and lets the CancelledError propagate.
        """
        self._init_event_objects()
        _RPC_CLIENT_LOGGER.addFilter(_not_a_lost_server)
        library_run = asyncio.ensure_future(super().run(uri, wait_on_reader))
        self._library_run = library_run
        try:
            await asyncio.wait({library_run})
        except asyncio.CancelledError:
            self._disconnect_signal.set()
            library_run.cancel()
            await asyncio.gather(library_run, return_exceptions=True)
            raise
        # disconnect cancels a run that has not started: it ends as any other
        if not library_run.cancelled():
            library_run.result()
