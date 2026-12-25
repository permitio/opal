"""Cancelling the client's pub/sub connection task stops it.

The updaters run the pub/sub library's PubSubClient with OPAL's connection arguments. A
cancelled connection task makes no further attempt, and the CancelledError propagates, even
while the server refuses the client and the library waits to try again.
"""

import asyncio
import http
from collections.abc import AsyncIterator
from typing import Never

import pytest
import pytest_asyncio
from fastapi_websocket_pubsub import PubSubClient
from opal_client.pubsub_connection import pubsub_connect_kwargs
from websockets.asyncio.server import ServerConnection, serve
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


async def _on_update(**_kwargs: object) -> None:
    """What the updaters do with an update; no update comes here."""


@pytest.mark.asyncio
async def test_cancelling_the_connection_task_stops_it(
    refusing_server: tuple[str, asyncio.Event],
) -> None:
    url, attempted = refusing_server
    client = PubSubClient(["policy_data"], _on_update, **pubsub_connect_kwargs())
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
