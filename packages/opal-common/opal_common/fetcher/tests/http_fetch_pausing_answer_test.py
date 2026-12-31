"""An answer that pauses, with OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER set.

Silence in the middle of an answer does what silence before it does: a second request is sent, and
nothing is ended for it. The first answer that is whole is used. An answer that keeps coming,
however slowly, brings no second request.

The test gives each answer itself, piece by piece, and moves the clock.
"""

import asyncio
import gzip
import logging
import socket
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import httpx
import pytest
import pytest_asyncio
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified
from opal_common.fetcher.providers import http_fetch_provider
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.fetcher.tests.http_fetch_second_request_test import (
    AFTER,
    BODY,
    DATA,
    REQUEST_LIMIT,
    Request,
    Source,
    _fetch,
    _first_goes_on_alone,
    _opened,
    _requests_under_way,
    _result,
    _two_requests,
    _until,
)
from opal_common.http_utils import FetchedResponseTooLargeError
from opal_common.tests.loop_clock import LoopClock, loop_turns

HALF = len(BODY) // 2


class Received:
    """How many bytes came in at all sockets, so that a test can wait for what it has sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        recv = socket.socket.recv

        def counted(sock: socket.socket, size: int) -> bytes:
            data = recv(sock, size)
            self.count += len(data)
            return data

        monkeypatch.setattr(socket.socket, "recv", counted)

    async def send(self, request: Request, body: bytes, *, begins: bytes | None = None) -> None:
        """Send ``body``, after the headers of an answer with ``begins``, and let it be read."""
        came, sent = self.count, request.sent
        if begins is not None:
            request.begin(body=begins)
        request.send(body)
        await _until(lambda: self.count - came >= request.sent - sent)
        await loop_turns()


@pytest.fixture
def received(monkeypatch: pytest.MonkeyPatch) -> Received:
    return Received(monkeypatch)


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="opal.fetcher")
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_SECOND_REQUEST_AFTER", AFTER)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", REQUEST_LIMIT)


@pytest_asyncio.fixture
async def source() -> AsyncIterator[Source]:
    async with Source().serving() as served:
        yield served


async def _next_after_a_pause(
    source: Source, received: Received, clock: LoopClock, request: Request, after: float
) -> Request:
    """Answer ``request`` half way: another one comes ``after`` seconds later, and not before."""
    await received.send(request, BODY[:HALF], begins=BODY)
    clock.advance(after - AFTER / 2)
    assert await source.asked_no_more()
    clock.advance(AFTER / 2)
    return await source.next_request()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_answer_that_pauses_is_used_when_it_is_whole_first(
    source: Source, received: Received
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        second = await _next_after_a_pause(source, received, clock, first, AFTER)
        assert not first.closed.is_set()
        first.send(BODY[HALF:])

        assert await _result(fetch) == DATA
        await second.end()
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_after_an_answer_that_stops_that_of_the_second_request_is_used(
    source: Source, received: Received
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        (await _next_after_a_pause(source, received, clock, first, AFTER)).answer()

        assert await _result(fetch) == DATA
        await first.end()
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_beside_an_answer_that_pauses_a_304_is_used_too(
    source: Source, received: Received
) -> None:
    clock = LoopClock()
    validators = CacheValidators(etag='"v1"')
    config = HttpFetcherConfig(conditional_requests=True)
    async with _opened(source.url(), config, validators=validators) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        second = await _next_after_a_pause(source, received, clock, first, AFTER)
        second.answer("304 Not Modified", 'ETag: "v1"\r\n')

        assert await _result(fetch) == NotModified(validators=validators)
        await first.end()
    assert '"v1"' in second.head


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_second_answer_that_begins_and_stops_takes_nothing_from_the_first(
    source: Source, received: Received
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        await received.send(second, BODY[:HALF], begins=BODY)
        assert not first.closed.is_set()
        first.answer()

        assert await _result(fetch) == DATA
        await second.end()
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_when_each_answer_pauses_there_are_never_more_than_two(
    source: Source, received: Received
) -> None:
    """Each one beside the first may pause for twice as long as the one before it."""
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        beside = await _next_after_a_pause(source, received, clock, first, AFTER)
        for after in (AFTER, 2 * AFTER, 4 * AFTER):
            replaced = beside
            beside = await _next_after_a_pause(source, received, clock, replaced, after)
            await replaced.end()
            assert len(_requests_under_way()) == 2
        assert not first.closed.is_set()
        first.send(BODY[HALF:])

        assert await _result(fetch) == DATA
        await beside.end()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_headers_of_an_answer_end_a_silence_too(
    source: Source, received: Received
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        clock.advance(AFTER / 2)
        await received.send(first, b"", begins=BODY)
        clock.advance(AFTER / 2)
        assert await source.asked_no_more()
        clock.advance(AFTER / 2)
        (await source.next_request()).answer()

        assert await _result(fetch) == DATA
        await first.end()


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["", "Content-Encoding: gzip\r\n"])
@pytest.mark.parametrize("silent", [False, True])
@pytest.mark.usefixtures("http_client")
async def test_an_answer_that_keeps_coming_brings_no_other_request(
    source: Source, received: Received, encoding: str, *, silent: bool
) -> None:
    """However slowly, also beside a first one that is ``silent``.

    Of a compressed one the bytes count that come, not what they decode to.
    """
    clock = LoopClock()
    body = gzip.compress(BODY) if encoding else BODY
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        if silent:
            _, request = await _two_requests(source, clock)
        else:
            request = await source.next_request()
        request.begin(headers=encoding, body=body)
        for at in range(len(body)):
            await received.send(request, body[at : at + 1])
            clock.advance(AFTER / 2)

        assert await _result(fetch) == DATA
        assert await source.asked_no_more()


@pytest.mark.asyncio
@pytest.mark.parametrize("whole", [0, 1])
@pytest.mark.usefixtures("http_client")
async def test_the_other_answer_is_dropped_before_the_data_is_handed_on(
    source: Source, received: Received, whole: int
) -> None:
    """So that two of them are not kept in memory for longer than needed."""
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(provider.fetch())
        requests = await _two_requests(source, clock)
        await received.send(requests[1 - whole], BODY[:HALF], begins=BODY)
        requests[whole].answer()

        result: Any = await _result(fetch)
        assert _requests_under_way() == []
        await requests[1 - whole].end()
        assert await provider.process(result) == DATA


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_first_answer_that_breaks_off_fails_the_fetch(
    source: Source, received: Received, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At once, and without another attempt, as without the setting."""
    clock = LoopClock()
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        second = await _next_after_a_pause(source, received, clock, first, AFTER)
        first.drop()
        with pytest.raises((aiohttp.ClientPayloadError, httpx.RemoteProtocolError)):
            await _result(fetch)
        await second.end()
        assert await source.asked_no_more()

    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", len(BODY) - 1)
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        first.begin(body=BODY)
        with pytest.raises(FetchedResponseTooLargeError):
            await _result(fetch)
        await first.end()
        assert await source.asked_no_more()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_first_answer_that_is_not_whole_in_time_fails_the_fetch(
    source: Source, received: Received
) -> None:
    """As without the setting. The error names the status that a second request was answered."""
    clock = LoopClock()
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        second = await _next_after_a_pause(source, received, clock, first, AFTER)
        second.answer("503 Service Unavailable")
        await _first_goes_on_alone()
        clock.advance(REQUEST_LIMIT)
        with pytest.raises(TimeoutError, match="a second request was answered 503"):
            await _result(fetch)
        await first.end()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_error_status_fails_the_fetch_before_its_body_has_come(source: Source) -> None:
    """As without the setting."""
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        request = await source.next_request()
        request.begin("500 Internal Server Error", body=BODY)
        with pytest.raises((aiohttp.ClientResponseError, httpx.HTTPStatusError)):
            await _result(fetch)
        await request.end()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.usefixtures("http_client")
async def test_a_fetch_cancelled_in_a_pause_ends_both(
    source: Source, received: Received, monkeypatch: pytest.MonkeyPatch, cancels: int
) -> None:
    """Also when it is cancelled again while the first one is still about to end."""
    may_end = asyncio.Event()
    read = http_fetch_provider.read_limited_body

    async def held(*args: Any, **kwargs: Any) -> bytes:
        try:
            return await read(*args, **kwargs)
        finally:
            await may_end.wait()

    monkeypatch.setattr(http_fetch_provider, "read_limited_body", held)
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        second = await _next_after_a_pause(source, received, clock, first, AFTER)
        for _ in range(cancels):
            fetch.cancel()
            await loop_turns()
        may_end.set()
        with pytest.raises(asyncio.CancelledError):
            await _result(fetch)
        assert _requests_under_way() == []
        await first.end()
        await second.end()
