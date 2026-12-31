"""How the client connects to the OPAL server's pub/sub endpoint.

The pub/sub library reconnects with a random backoff of up to 120 seconds, waits up to 30
seconds after the server refused the client (close codes 1008 and 1013), and logs each failed
attempt and each close in one line.
"""

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import aiohttp
from fastapi_websocket_pubsub import PubSubClient
from fastapi_websocket_pubsub.callbacks import run_callback
from fastapi_websocket_rpc.rpc_channel import RpcChannel, RpcChannelClosedException
from opal_client.config import opal_client_config
from opal_common.logger import logger
from websockets.frames import CloseCode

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


def warn_of_a_message_too_big(channel: RpcChannel) -> None:
    """Logs a WARNING that names the settings to raise when ``channel`` closed with 1009.

    The client closes its connection with 1009 on a message from the server over
    OPAL_PUBSUB_MAX_MESSAGE_BYTES. The server, or a proxy, closes it with 1009 on a message from
    the client over its own limit: code that embeds the client may publish on an updater's
    connection. Either way the message is lost. The channel does not tell which side closed, so
    the WARNING covers both, and the limit that the reason names tells them apart.

    Args:
        channel: the channel of a connection that ended.
    """
    if channel.close_code != CloseCode.MESSAGE_TOO_BIG:
        return
    logger.warning(
        "The pub/sub connection closed on a message too big for one side (code 1009): "
        "{reason}. The message is lost; the client reconnects and reloads. If the reason names "
        "the limit that OPAL_PUBSUB_MAX_MESSAGE_BYTES sets ({limit} bytes), the client refused "
        "a message from the server: keep OPAL_PUBSUB_MAX_MESSAGE_BYTES above the server's "
        "limits, OPAL_PUBSUB_CLIENT_MAX_PUBLISH_BYTES and OPAL_DATA_UPDATE_MAX_BYTES (the limit "
        "of datasource updates; 0 sets none), and raise them together. Otherwise the server, or "
        "a proxy, refused a message that the client published: publish less at once.",
        limit=opal_client_config.PUBSUB_MAX_MESSAGE_BYTES,
        reason=channel.close_reason,
    )


def with_extra_callbacks(
    on_connect: PubSubConnectCallback, extra: Sequence[PubSubConnectCallback]
) -> PubSubConnectCallback:
    """Joins an updater's own connect callback, which loads what it keeps, and the extra ones.

    They all run at the same time. The pub/sub library connects again when a connect callback
    raises, and cancels those that still run. So an error of an extra callback is held until the
    updater's own one has ended: the load runs to its end also when an extra callback fails on
    each connection.

    Args:
        on_connect: the updater's own callback. Its error ends the extra ones at once.
        extra: the callbacks that code which embeds the client added.

    Returns:
        The one connect callback to give the ``PubSubClient``.
    """

    async def run(client: PubSubClient, channel: RpcChannel) -> None:
        async with asyncio.TaskGroup() as tasks:
            # A task that only ended as cancelled would be no error to the group
            loading = tasks.create_task(run_callback(on_connect, client, channel))

            async def run_extra(callback: PubSubConnectCallback) -> None:
                [error] = await asyncio.gather(
                    run_callback(callback, client, channel), return_exceptions=True
                )
                if isinstance(error, Exception):
                    await asyncio.wait({loading})
                    # In a group: raised as it is, the library would log this line as its place.
                    msg = "An extra connect callback failed"
                    raise ExceptionGroup(msg, [error])

            for callback in extra:
                tasks.create_task(run_extra(callback))

    return run


async def wait_before_reconnect_reload(stopping: asyncio.Event) -> bool:
    """Waits before the full reload that follows a reconnect, when a setting asks for it.

    The wait is uniform between 0 and OPAL_RECONNECT_RELOAD_JITTER_SECONDS,
    so that clients the server dropped together, as in a server restart,
    spread their reloads over that time. With 0, the default, there is none.

    A connection that closes meanwhile ends the wait too: the pub/sub library
    cancels its connect callbacks, which run this wait, and connects again.

    Args:
        stopping: set when the updater stops; it ends the wait at once.

    Returns:
        Whether to reload: False once ``stopping`` is set.
    """
    max_delay = opal_client_config.RECONNECT_RELOAD_JITTER_SECONDS
    if max_delay > 0 and not stopping.is_set():
        delay = random.uniform(0, max_delay)  # noqa: S311  # jitter, not cryptography
        logger.info(
            "Reconnected to the server; reloading in {delay:.1f}s "
            "(OPAL_RECONNECT_RELOAD_JITTER_SECONDS)",
            delay=delay,
        )
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await stopping.wait()
    return not stopping.is_set()


# What a request to the server raises when the server goes away meanwhile, or does not answer
# in time: aiohttp raises TimeoutError at its total timeout, and the RPC library
# RpcChannelClosedException for a connection that closed.
_SERVER_LOST: tuple[type[Exception], ...] = (
    ConnectionError,
    TimeoutError,
    aiohttp.ClientConnectionError,
    RpcChannelClosedException,
)


def lost_server(error: BaseException) -> bool:
    """Whether ``error`` is the loss of the connection to the server, not a fault.

    The data updater logs such a failure to load the data sources configuration in one line,
    and a fault with its traceback. A TLS failure is a fault of the setup.
    """
    return isinstance(error, _SERVER_LOST) and not isinstance(error, aiohttp.ClientSSLError)
