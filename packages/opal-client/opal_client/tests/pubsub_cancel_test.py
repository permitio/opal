"""Cancelling the client's pub/sub connection task stops it.

The pub/sub library's PubSubClient.run catches the CancelledError of a
connection attempt and tries again, so a cancelled connection task kept
reconnecting. The client's pub/sub client (the updaters use it) stops on
cancellation, makes no further attempt, and lets the CancelledError
propagate.
"""

import asyncio
import http
from typing import TYPE_CHECKING, Never

import pytest
import pytest_asyncio
from opal_client.pubsub_connection import OpalPubSubClient, pubsub_retry_config
from websockets.asyncio.server import ServerConnection, serve

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from websockets.http11 import Request, Response


@pytest_asyncio.fixture
async def refusing_server() -> AsyncIterator[tuple[str, asyncio.Event]]:
    attempted = asyncio.Event()

    def refuse(connection: ServerConnection, _request: Request) -> Response:
        attempted.set()
        return connection.respond(http.HTTPStatus.FORBIDDEN, "refused\n")

    async def never_called(_websocket: ServerConnection) -> Never:
        msg = "the handshake should have been refused"
        raise AssertionError(msg)

    async with serve(never_called, "127.0.0.1", 0, process_request=refuse) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/ws", attempted


@pytest.mark.asyncio
async def test_cancelling_the_connection_task_stops_it(
    refusing_server: tuple[str, asyncio.Event],
) -> None:
    url, attempted = refusing_server
    client = OpalPubSubClient(["policy_data"], retry_config=pubsub_retry_config(url))
    before = asyncio.all_tasks()
    task = asyncio.create_task(client.run(url))
    try:
        async with asyncio.timeout(30):
            await attempted.wait()

        task.cancel()
        # asyncio.wait, unlike wait_for, does not hang on a task that ignores cancel
        done, _ = await asyncio.wait({task}, timeout=30)
        assert task in done
        assert task.cancelled()

        # A further attempt needs a task to make it, and none is left once the
        # server has closed the connections it refused.
        async with asyncio.timeout(30):
            while started := asyncio.all_tasks() - before:
                await asyncio.wait(started)
    finally:
        # ends a client that still reconnects, which no cancel stops
        await client.disconnect()
