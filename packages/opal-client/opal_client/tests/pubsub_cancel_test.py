"""Cancelling the client's pub/sub connection task stops it.

The pub/sub library's PubSubClient.run catches the CancelledError of a
connection attempt and tries again, so a cancelled connection task kept
reconnecting. The client's pub/sub client (the updaters use it) stops on
cancellation, makes no further attempt, and lets the CancelledError
propagate.
"""

import asyncio
import http

import pytest
import pytest_asyncio
from opal_client.pubsub_connection import OpalPubSubClient, pubsub_retry_config
from websockets.asyncio.server import serve


@pytest_asyncio.fixture
async def refusing_server():
    attempts = []

    def refuse(connection, request):
        attempts.append(request.path)
        return connection.respond(http.HTTPStatus.FORBIDDEN, "refused\n")

    async def never_called(websocket):
        raise AssertionError("the handshake should have been refused")

    async with serve(never_called, "127.0.0.1", 0, process_request=refuse) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/ws", attempts


@pytest.mark.asyncio
async def test_cancelling_the_connection_task_stops_it(refusing_server):
    url, attempts = refusing_server
    client = OpalPubSubClient(["policy_data"], retry_config=pubsub_retry_config(url))
    task = asyncio.create_task(client.run(url))
    while not attempts:
        await asyncio.sleep(0.05)

    task.cancel()
    # asyncio.wait, unlike wait_for, does not hang on a task that ignores cancel
    done, _ = await asyncio.wait({task}, timeout=3)
    assert task in done and task.cancelled()

    attempts_at_cancel = len(attempts)
    await asyncio.sleep(1.5)
    assert len(attempts) == attempts_at_cancel
