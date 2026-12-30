"""A ``/ws`` connection ends when a cutoff refuses the token it was opened with.

A peer's token is checked when it connects. When the token cutoffs of the scopes change, the
worker checks the tokens of its open connections again, and closes with code 1008 those that were
issued before the cutoff of a scope they name. The clients of other scopes, and those with a newer
token, stay connected.
"""

import asyncio
import time
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, cast, override

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.utils import get_authorization_header
from opal_server import pubsub as pubsub_module
from opal_server.tests.pubsub_resync_test import _Connection, _LongestWaits, _StopsReading
from opal_server.tests.scoped_topic_subscriptions_test import (
    TIMEOUT,
    _app,
    _pubsub,
    _serving,
    _token,
    _wait_for,
)
from opal_server.tests.token_cutoff_fakes import CutoffHash, cutoffs_of
from opal_server.tests.ws_peer_leaves_logging_test import _scope, _Uvicorn
from opal_server.tests.ws_token_expiry_test import _connect, _connections, _still_open
from websockets.exceptions import InvalidStatus

if TYPE_CHECKING:
    from fastapi import WebSocket
    from starlette.types import Message

# Issued long before the test, and refused by a cutoff that is before the test too.
OLD = int(time.time()) - 1000
CUTOFF = OLD + 500
OLD_CLAIMS = {"iat": OLD, "allowed_scopes": ["a"]}
_TEN_MINUTES = 600.0


def _client_token(iat: int, *scope_ids: str) -> str:
    return _token(peer_type="client", iat=iat, allowed_scopes=list(scope_ids))


class _Worker:
    """A worker's ``/ws``, and its token cutoffs on a stand-in for Redis."""

    def __init__(self) -> None:
        self.pubsub = _pubsub()
        self.store = CutoffHash()
        self.cutoffs = cutoffs_of(self.store, on_change=self.pubsub.close_refused_peers)
        self.pubsub._signer.set_cutoff_check(self.cutoffs.refuses)

    def add(self, connection: _Connection | _StopsReading) -> None:
        """Have ``connection`` be an open one, of a client of scope a with an old token."""
        self.pubsub._peers[cast("WebSocket", connection)] = OLD_CLAIMS

    async def all_closed(self) -> None:
        """Wait until no close is under way."""
        await _wait_for(lambda: not self.pubsub._closes_of_refused)


@pytest.fixture
def at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """No wait between two closes, so one that is due has come when the test looks for it."""
    monkeypatch.setattr(pubsub_module, "_RESYNC_CLOSE_INTERVAL_SECONDS", 0.0)


@pytest.mark.asyncio
async def test_a_token_issued_before_the_cutoff_is_refused_at_the_handshake() -> None:
    worker = _Worker()
    await worker.cutoffs.put("a", CUTOFF)
    async with _serving(_app(worker.pubsub)) as host:
        with pytest.raises(InvalidStatus) as refused:
            await _connect(host, _client_token(OLD, "a"))
        assert refused.value.response.status_code == 403
        async with await _connect(host, _client_token(CUTOFF, "a")) as newer:
            await _still_open(newer)


@pytest.mark.usefixtures("at_once")
@pytest.mark.asyncio
async def test_a_cutoff_closes_the_connections_of_its_scopes_older_tokens_alone() -> None:
    """Without the check of the open connections, the first two would stay until they expire."""
    worker = _Worker()
    with capture_records() as logs:
        async with (
            _serving(_app(worker.pubsub)) as host,
            await _connect(host, _client_token(OLD, "a")) as old,
            await _connect(host, _client_token(OLD, "b", "a")) as old_of_two_scopes,
            await _connect(host, _client_token(CUTOFF, "a")) as newer,
            await _connect(host, _client_token(OLD, "b")) as of_another_scope,
            await _connect(host, _token(peer_type="client", iat=OLD)) as unscoped,
        ):
            await _wait_for(lambda: _connections(worker.pubsub) == 5)

            await worker.cutoffs.put("a", CUTOFF)

            for peer in (old, old_of_two_scopes):
                await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
                assert (peer.close_code, peer.close_reason) == (1008, "token cutoff")
            await worker.all_closed()
            for peer in (newer, of_another_scope, unscoped):
                await _still_open(peer)
            await _wait_for(lambda: _connections(worker.pubsub) == 3)
            assert len(worker.pubsub._peers) == 3
    lines = starting_with(logs.emitted, "Closed a /ws connection")
    assert [line["level"].name for line in lines] == ["INFO", "INFO"]
    assert all("before the token cutoff" in line["message"] for line in lines)


@pytest.mark.usefixtures("at_once")
@pytest.mark.asyncio
async def test_a_cutoff_set_on_another_worker_closes_them_at_the_next_look() -> None:
    """So does the first look of a worker that took clients before it could read the cutoffs."""
    worker = _Worker()
    worker.store.write({"a": CUTOFF})
    async with (
        _serving(_app(worker.pubsub)) as host,
        await _connect(host, _client_token(OLD, "a")) as peer,
    ):
        await _wait_for(lambda: _connections(worker.pubsub) == 1)
        await worker.cutoffs.refresh()
        await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
    assert peer.close_code == 1008


class _CutoffWhileAccepting(_Uvicorn):
    """The ASGI side of a client during whose accept a cutoff comes into force."""

    def __init__(self, set_cutoff: Callable[[], None]) -> None:
        super().__init__()
        self._set_cutoff = set_cutoff

    @override
    async def send(self, message: Message) -> None:
        await super().send(message)
        if message["type"] == "websocket.accept":
            self._set_cutoff()


@pytest.mark.asyncio
async def test_a_cutoff_that_comes_while_the_peer_is_accepted_closes_it() -> None:
    """Its token was checked, and the worker does not find the peer among the open ones yet.

    Mutation: without the second check, after the accept, the peer is served as before.
    """
    worker = _Worker()

    def set_cutoff() -> None:
        worker.cutoffs._cutoffs = {"a": CUTOFF}
        worker.pubsub.close_refused_peers()

    client = _CutoffWhileAccepting(set_cutoff)
    name, value = get_authorization_header(_client_token(OLD, "a"))
    scope = {**_scope(), "headers": [(name.lower().encode(), value.encode())]}

    await asyncio.wait_for(_app(worker.pubsub)(scope, client.receive, client.send), TIMEOUT)

    accept, close = client.sent
    assert accept["type"] == "websocket.accept"
    assert close == {"type": "websocket.close", "code": 1008, "reason": "token cutoff"}
    assert worker.pubsub._peers == {}


@pytest.mark.usefixtures("at_once")
@pytest.mark.asyncio
async def test_a_peer_that_does_not_read_delays_the_close_of_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its own close ends after a while.

    Mutation: with one close after the other, the second waits for the end of the first, which
    comes only when the test moves the clock on.
    """
    clock = LoopClock()
    monkeypatch.setattr(pubsub_module, "CLOSE_TIMEOUT", _TEN_MINUTES)
    worker = _Worker()
    stuck = _StopsReading()
    worker.add(stuck)
    with capture_records() as logs:
        async with (
            _serving(_app(worker.pubsub)) as host,
            await _connect(host, _client_token(OLD, "a")) as peer,
        ):
            await _wait_for(lambda: len(worker.pubsub._peers) == 2)
            await worker.cutoffs.put("a", CUTOFF)
            await asyncio.wait_for(stuck.closing.wait(), TIMEOUT)
            await asyncio.wait_for(peer.wait_closed(), TIMEOUT)
        assert peer.close_code == 1008
        clock.advance(_TEN_MINUTES)
        await worker.all_closed()
    assert len(starting_with(logs.emitted, "Closed a /ws connection")) == 1


class _Peer(_Connection):
    """An open connection of no client, which notes the codes it was closed with."""

    client = None


@pytest.mark.asyncio
async def test_the_closes_are_spaced_out_and_each_peer_is_closed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So the clients of a scope do not all connect again at once."""
    clock = LoopClock()
    monkeypatch.setattr(pubsub_module, "random", _LongestWaits())
    monkeypatch.setattr(pubsub_module, "_RESYNC_CLOSE_INTERVAL_SECONDS", _TEN_MINUTES)
    worker = _Worker()
    peers = [_Peer(), _Peer(), _Peer()]
    for peer in peers:
        worker.add(peer)

    await worker.cutoffs.put("a", CUTOFF)
    # While two closes are still to come.
    await worker.cutoffs.put("a", CUTOFF + 1)

    for last in range(3):
        await _wait_for(partial(getattr, peers[last], "close_codes"))
        await loop_turns()
        closed = [peer.close_codes for peer in peers]
        assert closed == [[1008]] * (last + 1) + [[]] * (2 - last)
        clock.advance(_TEN_MINUTES)
    await worker.all_closed()
    assert [peer.close_codes for peer in peers] == [[1008]] * 3


@pytest.mark.asyncio
async def test_a_peer_that_leaves_is_not_kept() -> None:
    worker = _Worker()
    async with _serving(_app(worker.pubsub)) as host:
        peer = await _connect(host, _client_token(OLD, "a"))
        await _wait_for(lambda: len(worker.pubsub._peers) == 1)
        await peer.close()
        await _wait_for(lambda: _connections(worker.pubsub) == 0)
        await _wait_for(lambda: worker.pubsub._peers == {})

        with capture_records() as logs:
            await worker.cutoffs.put("a", CUTOFF)
            await loop_turns()
    assert starting_with(logs.emitted, "Closed a /ws connection") == []
