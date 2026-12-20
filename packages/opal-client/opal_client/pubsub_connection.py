"""How the client connects to the OPAL server's pub/sub endpoint."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import Any, override

import websockets
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_rpc.rpc_channel import RpcChannel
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
# server refused what the client published
_CLOSE_POLICY_VIOLATION = 1008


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


def pubsub_retry_config(server_url: str) -> dict[str, Any]:
    """Tenacity arguments for the connection attempts of a pub/sub client.

    Every failed attempt, a refused handshake (401/403) included, is retried
    with exponential backoff and full jitter (attempt n waits a random time
    of up to 2**(n-1) seconds, 120 at most), as the RPC library does by
    default for other failures. Its default does not retry a refused
    handshake, and the pub/sub client then reconnects at once, in a loop.
    Each failed attempt is logged once, at WARNING, with the next wait: the
    library logs at INFO, which hides a server the client never reaches.

    Args:
        server_url: the pub/sub URL, named in the log (credentials masked).

    Returns:
        The ``retry_config`` to give ``PubSubClient``.
    """

    def log_failed_attempt(retry_state: RetryCallState) -> None:
        # tenacity sets both before it calls before_sleep
        outcome, next_action = retry_state.outcome, retry_state.next_action
        if outcome is None or next_action is None:
            return
        error = outcome.exception()
        if error is None:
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
        "wait": wait_random_exponential(min=0.1, max=120),
        "retry": retry_if_exception(_retry_on_errors_only),
        "before_sleep": log_failed_attempt,
        "reraise": True,
    }


class _PubSubWebSocketHandler(WebSocketsClientHandler):
    """The RPC library's websocket handler, logging why a connection was closed.

    It logs a message the client drops for its size, and the reason the server
    gives when it closes the connection itself.
    """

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
            if closed.rcvd is not None and closed.rcvd.code == _CLOSE_POLICY_VIOLATION:
                logger.warning(
                    "The server closed the pub/sub connection: {reason}",
                    reason=closed.rcvd.reason,
                )
            # as the library's handler: a closed connection ends the reader
            return None


def pubsub_connect_kwargs() -> dict[str, Any]:
    """Websocket arguments for a pub/sub client's connections to the server.

    Sets the largest message the client takes (OPAL_PUBSUB_MAX_MESSAGE_BYTES,
    0 for none) and a handler that logs a message dropped for its size, and the
    reason the server gives for refusing the client.

    Returns:
        Keyword arguments to give ``PubSubClient``.
    """
    limit = opal_client_config.PUBSUB_MAX_MESSAGE_BYTES
    return {
        "max_size": limit if limit > 0 else None,
        "websocket_client_handler_cls": _PubSubWebSocketHandler,
    }


async def wait_before_reconnect_reload(stopping: asyncio.Event, channel: RpcChannel) -> bool:
    """Waits a random time before the full reload that follows a reconnect.

    The wait is uniform between 0 and OPAL_RECONNECT_RELOAD_JITTER_SECONDS
    (no wait when it is 0), so that clients the server dropped together, as
    in a server restart, spread their reloads over that time.

    The pub/sub library reconnects only once its connect callbacks, which
    run this wait, are done. So a connection that closes meanwhile ends the
    wait with an error, and the library connects again: until it does, the
    client gets no update.

    Args:
        stopping: set when the updater stops; it ends the wait at once.
        channel: the new connection's channel.

    Returns:
        Whether to reload: False once ``stopping`` is set.

    Raises:
        ConnectionError: the connection closed during the wait.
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
            raise ConnectionError(msg)
    return not stopping.is_set()


class OpalPubSubClient(PubSubClient):
    """The pub/sub library's client, stopped by cancelling its task.

    The library's ``run`` catches the CancelledError of a connection attempt
    and tries again, so cancelling the task that runs it did not stop it.
    """

    @override
    async def run(self, uri: str, wait_on_reader: bool = True) -> None:
        """Runs the client as ``PubSubClient.run`` does until cancelled.

        On cancellation it sets the disconnect signal (as ``disconnect``
        does), so the library's loop ends instead of reconnecting, waits
        for it, and lets the CancelledError propagate.
        """
        self._init_event_objects()
        library_run = asyncio.ensure_future(super().run(uri, wait_on_reader))
        try:
            return await asyncio.shield(library_run)
        except asyncio.CancelledError:
            self._disconnect_signal.set()
            library_run.cancel()
            await asyncio.gather(library_run, return_exceptions=True)
            raise
