"""How the client connects to the OPAL server's pub/sub endpoint.

The pub/sub library reconnects with a random backoff of up to 120 seconds, waits up to 30
seconds after the server refused the client (close codes 1008 and 1013), and logs each failed
attempt and each close in one line.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_rpc.rpc_channel import RpcChannel, RpcChannelClosedException
from opal_client.config import opal_client_config
from opal_common.logger import logger

# what the pub/sub library calls on each connection (with the client and the
# connection's channel) and on each disconnection (with the channel)
PubSubConnectCallback = Callable[[PubSubClient, RpcChannel], Awaitable[None]]
PubSubDisconnectCallback = Callable[[RpcChannel], Awaitable[None]]


def pubsub_connect_kwargs() -> dict[str, Any]:
    """Websocket arguments for a pub/sub client's connections to the server.

    Sets the largest message the client takes: OPAL_PUBSUB_MAX_MESSAGE_BYTES, 0 for none.

    Returns:
        Keyword arguments to give one ``PubSubClient``, which its connections share.
    """
    limit = opal_client_config.PUBSUB_MAX_MESSAGE_BYTES
    return {"max_size": limit if limit > 0 else None}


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
    which the library logs in one line.
    """


# What a connect callback raises when the server goes away meanwhile, or does not answer a
# call in time (the RPC library raises TimeoutError for that).
_SERVER_LOST: tuple[type[Exception], ...] = (
    ConnectionError,
    TimeoutError,
    aiohttp.ClientConnectionError,
    RpcChannelClosedException,
)


def lost_server(error: BaseException) -> bool:
    """Whether ``error`` is the loss of the connection to the server, not a fault.

    The pub/sub library connects again after it, and logs it in one line. A TLS failure is
    a fault of the setup.
    """
    return isinstance(error, _SERVER_LOST) and not isinstance(error, aiohttp.ClientSSLError)
