"""``OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES``: how much unacknowledged data a ``/ws`` peer may have.

``OPAL_PUBSUB_CLIENT_MAX_PENDING`` counts the messages a peer has not
acknowledged; this bounds their size: the data of each as compact JSON, its
topic, and 1 KiB, as the pub/sub library counts a message. A peer that has
unacknowledged messages, and whose next message would take it past the bound,
gets its connection closed with code 1013 and a warning, as with the count.
One message is always let through to a peer with nothing pending, so a
message bigger than the bound does not cut a peer off. 0 sets no limit.
"""

import logging

import pytest
from opal_server.config import OpalServerConfig
from opal_server.pubsub import PubSub
from opal_server.tests.pubsub_reply_timeout_test import (
    NEVER,
    STUCK_AFTER,
    _NeverAcknowledges,
    _scoped_peer,
    _signer,
)
from opal_server.tests.scoped_topic_subscriptions_test import (
    A_DATA,
    _app,
    _peer,
    _serving,
    _subscribed,
    _token,
    _wait_for,
)

# Data of exactly 1000 bytes as compact JSON: a string of 998 characters.
KB = "x" * 998
# What the library counts for a message of KB on A_DATA: the data, the topic and 1 KiB.
MESSAGE = 1000 + len(A_DATA) + 1024


def _pubsub(max_pending_bytes: int | None) -> PubSub:
    return PubSub(
        signer=_signer(),
        client_reply_timeout=NEVER,
        client_max_pending=0,
        client_max_pending_bytes=max_pending_bytes,
    )


async def _publish(pubsub: PubSub, data: object) -> None:
    await pubsub.endpoint.publish([A_DATA], data)


@pytest.mark.asyncio
async def test_a_peer_past_the_bound_is_disconnected(caplog: pytest.LogCaptureFixture) -> None:
    pubsub = _pubsub(3 * MESSAGE)
    caplog.set_level(logging.WARNING, logger="fastapi_ws_rpc")
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, _NeverAcknowledges()):
        for _ in range(3):
            await _publish(pubsub, KB)
        assert A_DATA in _subscribed(pubsub)
        await _publish(pubsub, KB)
        await _wait_for(lambda: A_DATA not in _subscribed(pubsub), STUCK_AFTER)
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Closing peer")]
    assert "too much data to acknowledge" in line
    assert f"3 messages and {3 * MESSAGE} bytes pending" in line


@pytest.mark.asyncio
async def test_one_message_bigger_than_the_bound_still_goes_to_an_idle_peer() -> None:
    pubsub = _pubsub(3 * MESSAGE)
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(allowed_scopes=["tenant-a"]), [A_DATA]) as peer,
    ):
        await _publish(pubsub, "y" * 10_000)
        assert await peer.topics_up_to(A_DATA) == [A_DATA]
        assert peer.connections == 1


@pytest.mark.asyncio
async def test_a_peer_that_acknowledges_stays_connected() -> None:
    pubsub = _pubsub(3 * MESSAGE)
    async with (
        _serving(_app(pubsub)) as host,
        _peer(host, _token(allowed_scopes=["tenant-a"]), [A_DATA]) as peer,
    ):
        for _ in range(20):
            await _publish(pubsub, KB)
            assert await peer.topics_up_to(A_DATA) == [A_DATA]
        assert peer.connections == 1


@pytest.mark.asyncio
async def test_zero_sets_no_limit() -> None:
    pubsub = _pubsub(0)
    async with _serving(_app(pubsub)) as host, _scoped_peer(host, _NeverAcknowledges()):
        for _ in range(20):
            await _publish(pubsub, KB)
        assert A_DATA in _subscribed(pubsub)


def test_the_bound_is_64_mib_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_PUBSUB_CLIENT_MAX_PENDING_BYTES", raising=False)
    assert OpalServerConfig(prefix="OPAL_").PUBSUB_CLIENT_MAX_PENDING_BYTES == 64 * 1024 * 1024
