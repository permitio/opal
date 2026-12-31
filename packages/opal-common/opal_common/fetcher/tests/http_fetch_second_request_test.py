"""A second request beside one that stays silent (OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER).

Silence ends nothing but a second request: a new one takes its place, after twice the time, four
times the time and so on. The first goes on, and the first whole answer is used, so a source is
never slower than without the setting. The request that is not used is ended, with its connection.

Whatever ends the first request ends the attempt, as when it is the only one. An error to a later
one does not: the first goes on, and so do the later ones.

The test gives each answer itself, and moves the clock. The silence in the middle of an answer is
in http_fetch_pausing_answer_test.py.
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any, Self, override

import aiohttp
import httpx
import pytest
import pytest_asyncio
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.fetch_targets import EntryFetchGuard
from opal_common.fetcher.providers import http_fetch_provider
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
    HttpMethods,
)
from opal_common.http_utils import FetchedResponseTooLargeError
from opal_common.tests.loop_clock import LoopClock, loop_turns
from tenacity import stop_after_attempt, wait_none

DATA = {"alice": {"role": "admin"}}
BODY = json.dumps(DATA).encode()
# Both are far longer than any test runs, so they end only when the test moves the clock.
AFTER = 1000
REQUEST_LIMIT = 100_000
# An error that is no answer.
LOST = "connection lost"
# Longer than any wait a test expects to end.
STUCK_AFTER = 30


class Request:
    """A request that the source got, and the connection it came on."""

    def __init__(self, head: str, body: bytes, connection: asyncio.StreamWriter) -> None:
        self.head = head
        self.line = head.partition("\r\n")[0]
        self.body = body
        self.connection = connection
        self.closed = asyncio.Event()
        # how many bytes of the answer were sent
        self.sent = 0

    def begin(
        self,
        status: str = "200 OK",
        headers: str = "",
        body: bytes = b"",
        content_type: str = "application/json",
    ) -> None:
        """Send the status and the headers of an answer with ``body``, which is still to come."""
        self.send(
            f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n{headers}"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
        )

    def answer(self, status: str = "200 OK", headers: str = "") -> None:
        """Send a whole answer: DATA, or nothing with another status than 200."""
        body = BODY if status == "200 OK" else b""
        self.begin(status, headers, body)
        self.send(body)

    def send(self, body: bytes) -> None:
        self.sent += len(body)
        self.connection.write(body)

    def drop(self) -> None:
        """Close the connection without an answer."""
        self.connection.close()

    async def end(self) -> None:
        """Wait until the connection is closed."""
        async with asyncio.timeout(STUCK_AFTER):
            await self.closed.wait()


class Source:
    """A source that leaves its answers to the test.

    Asked over https, it takes the connection and stays silent in the TLS handshake.
    """

    def __init__(self) -> None:
        self._requests: asyncio.Queue[Request] = asyncio.Queue()
        self.port = 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        requests: list[Request] = []
        try:
            while True:
                first = await reader.readexactly(1)
                head = body = b""
                # the first byte of a TLS handshake is no letter
                if first.isalpha():
                    head = first + await reader.readuntil(b"\r\n\r\n")
                    length = re.search(rb"(?i)\r\ncontent-length: (\d+)", head)
                    body = await reader.readexactly(int(length[1]) if length else 0)
                requests.append(Request(head.decode(), body, writer))
                self._requests.put_nowait(requests[-1])
                if not first.isalpha():
                    await reader.read()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            for request in requests:
                request.closed.set()
            writer.close()

    @asynccontextmanager
    async def serving(self) -> AsyncGenerator[Self]:
        server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        try:
            yield self
        finally:
            server.close()
            server.close_clients()

    async def next_request(self) -> Request:
        async with asyncio.timeout(STUCK_AFTER):
            return await self._requests.get()

    async def asked_no_more(self) -> bool:
        """Whether no request came but those that the test has taken."""
        await loop_turns()
        return self._requests.empty()

    def url(self, path: str = "/data", scheme: str = "http", host: str = "127.0.0.1") -> str:
        return f"{scheme}://{host}:{self.port}{path}"


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="opal.fetcher")
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_SECOND_REQUEST_AFTER", AFTER)
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", REQUEST_LIMIT)


def _own_lines(caplog: pytest.LogCaptureFixture) -> str:
    """OPAL's records: another test can have switched on those of the HTTP libraries."""
    records = [record for record in caplog.records if record.name.startswith("opal")]
    assert records
    return "\n".join(record.getMessage() for record in records)


@pytest_asyncio.fixture
async def source() -> AsyncIterator[Source]:
    async with Source().serving() as served:
        yield served


@asynccontextmanager
async def _opened(
    url: str,
    config: HttpFetcherConfig | None = None,
    *,
    attempts: int = 1,
    validators: CacheValidators | None = None,
    guard: EntryFetchGuard | None = None,
) -> AsyncGenerator[HttpFetchProvider]:
    """A provider that stays open, so that only the fetch can have closed a connection."""
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=config, validators=validators))
    provider.set_retry_config(
        {"stop": stop_after_attempt(attempts), "wait": wait_none(), "reraise": True}
    )
    provider.set_entry_guard(guard)
    async with provider:
        yield provider


async def _fetch(provider: HttpFetchProvider) -> object:
    return await provider.process(await provider.fetch())


async def _result(fetch: asyncio.Task[object]) -> object:
    async with asyncio.timeout(STUCK_AFTER):
        return await fetch


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(STUCK_AFTER):
        while not condition():
            await loop_turns(1)


async def _requests(source: Source, clock: LoopClock, beside: int) -> list[Request]:
    """The first request, and those sent ``beside`` it, one after the other, as none is answered."""
    requests = [await source.next_request()]
    waited = 0.0
    for number in range(beside):
        after = AFTER * 2**number
        clock.advance(after - waited - AFTER / 2)
        assert await source.asked_no_more()
        clock.advance(AFTER / 2)
        requests.append(await source.next_request())
        waited = after
    return requests


async def _two_requests(source: Source, clock: LoopClock) -> tuple[Request, Request]:
    """The first request, and the one that comes once it has stayed silent."""
    first, second = await _requests(source, clock, 1)
    return first, second


async def _first_goes_on_alone() -> None:
    """Wait until the request beside the first is over."""
    await _until(lambda: len(_requests_under_way()) == 1)


async def _fail(source: Source, request: Request, error: str) -> None:
    """Answer ``request`` with the status ``error``, or close its connection when it is LOST."""
    if error != LOST:
        request.answer(error)
        return
    request.drop()
    if opal_common_config.HTTP_FETCHER_PROVIDER_CLIENT == "aiohttp":
        # it sends a GET whose connection was lost once more by itself
        (await source.next_request()).drop()


def _requests_under_way() -> list[str]:
    """The provider's own tasks."""
    names = [getattr(task.get_coro(), "__qualname__", "") for task in asyncio.all_tasks()]
    return [name for name in names if name.startswith("HttpFetchProvider.")]


def _status(error: BaseException) -> int | None:
    if isinstance(error, aiohttp.ClientResponseError):
        return error.status
    return error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_silent_request_gets_a_second_one_beside_it(
    source: Source, caplog: pytest.LogCaptureFixture
) -> None:
    clock = LoopClock()
    url = source.url("/in-the-path?token=in-the-query").replace("//", "//user:in-the-host@")
    async with _opened(url, HttpFetcherConfig(headers={"Cache-Control": "no-cache"})) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        assert not first.closed.is_set()
        second.answer()

        assert await _result(fetch) == DATA
        await first.end()
        assert _requests_under_way() == []

    assert second.head == first.head
    assert "no-cache" in first.head
    [line] = [line for line in caplog.records if "second request" in line.getMessage()]
    assert line.levelno == logging.INFO
    told = re.search(r" from (\S+) for (\d+\.\d) seconds: ", line.getMessage())
    assert told is not None
    assert told[1] == f"http://127.0.0.1:{source.port}"
    assert float(told[2]) >= AFTER
    assert "in-the-host" not in _own_lines(caplog)
    assert "in-the-query" not in _own_lines(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [2, 3, 4])
@pytest.mark.usefixtures("http_client")
async def test_while_none_is_answered_a_new_one_takes_the_place_of_the_second(
    source: Source, silent: int
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, *replaced, second = await _requests(source, clock, silent)
        for request in replaced:
            await request.end()
        assert len(_requests_under_way()) == 2
        assert not first.closed.is_set()
        second.answer()

        assert await _result(fetch) == DATA
        await first.end()
        assert _requests_under_way() == []
    assert len(replaced) == silent - 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_slow_source_is_answered_by_its_first_request(source: Source) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, *others = await _requests(source, clock, 5)
        first.answer()

        assert await _result(fetch) == DATA
        for request in others:
            await request.end()
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(4))
@pytest.mark.usefixtures("http_client")
async def test_an_answer_at_the_moment_of_the_replacement_is_used_or_ended(
    source: Source, turns: int
) -> None:
    """The answer comes ``turns`` turns of the event loop after the time is up."""
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        clock.advance(AFTER)
        await loop_turns(turns)
        second.answer()
        await loop_turns()
        if not fetch.done():
            (await source.next_request()).answer()
            await second.end()

        assert await _result(fetch) == DATA
        await first.end()
        assert await source.asked_no_more()
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_attempt_ends_at_the_request_timeout_and_the_next_one_starts_anew(
    source: Source,
) -> None:
    clock = LoopClock()
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, *_, last = await _requests(source, clock, 7)
        # the next time, 128 times AFTER, is past the end of the attempt
        clock.advance(REQUEST_LIMIT - 65 * AFTER)
        assert await source.asked_no_more()
        assert not first.closed.is_set()
        assert not last.closed.is_set()
        clock.advance(2 * AFTER)
        await first.end()
        await last.end()
        first, second = await _two_requests(source, clock)
        second.answer()

        assert await _result(fetch) == DATA
        await first.end()


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [0, REQUEST_LIMIT, 2 * REQUEST_LIMIT])
@pytest.mark.usefixtures("http_client")
async def test_off_or_not_below_the_request_timeout_it_changes_nothing(
    source: Source, monkeypatch: pytest.MonkeyPatch, after: float
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_SECOND_REQUEST_AFTER", after)
    clock = LoopClock()
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        clock.advance(REQUEST_LIMIT - AFTER)
        assert await source.asked_no_more()
        assert not first.closed.is_set()
        assert _requests_under_way() == []
        clock.advance(2 * AFTER)
        await first.end()
        (await source.next_request()).answer()

        assert await _result(fetch) == DATA


class _OwnProvider(HttpFetchProvider):
    """A provider of somebody's own, which may read the answer itself."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["post", "put", "get with data", "get with empty data", "raw result", "own provider"]
)
@pytest.mark.usefixtures("http_client")
async def test_only_a_get_whose_answer_is_processed_here_gets_a_second_request(
    source: Source, case: str
) -> None:
    """The source may have carried out any other one."""
    clock = LoopClock()
    config = HttpFetcherConfig(process_data=case != "raw result")
    if case in ("post", "put"):
        config.method = HttpMethods(case)
    elif case.startswith("get with"):
        config.data = "" if "empty" in case else '{"query": 1}'
    kind = _OwnProvider if case == "own provider" else HttpFetchProvider
    async with kind(HttpFetchEvent(url=source.url(), config=config)) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        request = await source.next_request()
        clock.advance(REQUEST_LIMIT / 2 - AFTER)
        assert await source.asked_no_more()
        request.begin(body=BODY)
        clock.advance(REQUEST_LIMIT / 2 - AFTER)
        assert await source.asked_no_more()
        request.send(BODY)
        result = await _result(fetch)

        if isinstance(result, aiohttp.ClientResponse):
            result = await result.json()
        elif isinstance(result, httpx.Response):
            result = result.json()
        assert result == DATA
    assert request.body.decode() == (config.data or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["500 Internal Server Error", "404 Not Found", LOST])
@pytest.mark.usefixtures("http_client")
async def test_an_error_to_the_first_request_ends_the_attempt_and_the_second(
    source: Source, error: str
) -> None:
    """At once, as without the setting."""
    clock = LoopClock()
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        await _fail(source, first, error)
        await second.end()
        await _fail(source, await source.next_request(), error)

        with pytest.raises(
            (aiohttp.ClientResponseError, httpx.HTTPStatusError)
            if error != LOST
            else (aiohttp.ServerDisconnectedError, httpx.RemoteProtocolError)
        ) as raised:
            await _result(fetch)
        assert _status(raised.value) == (int(error[:3]) if error != LOST else None)
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", ["429 Too Many Requests", "503 Service Unavailable", "404 Not Found", LOST]
)
@pytest.mark.usefixtures("http_client")
async def test_an_error_to_each_later_request_leaves_a_slow_source_to_the_first(
    source: Source, error: str
) -> None:
    """A source may refuse a request because it comes beside another one."""
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        # at 1, 2, 4 and 8 times AFTER
        for wait in (AFTER, AFTER, 2 * AFTER, 4 * AFTER):
            clock.advance(wait)
            await _fail(source, await source.next_request(), error)
            await _first_goes_on_alone()
            assert await source.asked_no_more()
        assert not first.closed.is_set()
        first.answer()

        assert await _result(fetch) == DATA
        assert await source.asked_no_more()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_refused_second_request_is_closed_while_the_first_goes_on(source: Source) -> None:
    """Also when the body of the refusal has not come."""
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        second.begin("503 Service Unavailable", body=BODY)
        await second.end()
        assert not first.closed.is_set()
        first.answer()

        assert await _result(fetch) == DATA


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["503 Service Unavailable", LOST])
@pytest.mark.usefixtures("http_client")
async def test_after_an_error_to_the_second_request_the_next_one_brings_the_data(
    source: Source, caplog: pytest.LogCaptureFixture, error: str
) -> None:
    """It goes out at its time, while the first is still silent."""
    clock = LoopClock()
    config = HttpFetcherConfig(headers={"X-Mine": "in-a-header"})
    async with _opened(source.url(), config) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        await _fail(source, second, error)
        await _first_goes_on_alone()
        [line] = [line for line in caplog.records if "brought no data" in line.getMessage()]
        status = None if error == LOST else 503
        assert line.getMessage().endswith(f", status {status}")
        assert "in-a-header" not in _own_lines(caplog)
        clock.advance(AFTER / 2)
        assert await source.asked_no_more()
        clock.advance(AFTER / 2)
        (await source.next_request()).answer()

        assert await _result(fetch) == DATA
        await first.end()
        assert _requests_under_way() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_attempt_without_data_names_the_last_error_status_of_a_later_request(
    source: Source,
) -> None:
    """As a timeout: the status may be for a request beside another one only.

    An answer of 200 that is no data comes last, and is no error status.
    """
    page = b"<html>"
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        second.answer("503 Service Unavailable")
        for wait, error in ((AFTER, "403 Forbidden"), (2 * AFTER, LOST)):
            await _first_goes_on_alone()
            clock.advance(wait)
            await _fail(source, await source.next_request(), error)
        await _first_goes_on_alone()
        clock.advance(4 * AFTER)
        last = await source.next_request()
        last.begin(body=page, content_type="text/html")
        last.send(page)
        await _first_goes_on_alone()
        clock.advance(REQUEST_LIMIT)
        await first.end()

        with pytest.raises(TimeoutError, match=r"a second request was answered 403$"):
            await _result(fetch)


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_an_error_to_the_first_request_is_raised_as_it_is_after_one_to_a_later_request(
    source: Source,
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        second.answer("503 Service Unavailable")
        await _first_goes_on_alone()
        first.answer("404 Not Found")

        with pytest.raises((aiohttp.ClientResponseError, httpx.HTTPStatusError)) as raised:
            await _result(fetch)
    assert _status(raised.value) == 404


@pytest.mark.asyncio
async def test_a_redirect_of_a_later_request_is_an_error_with_httpx(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It follows none."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "httpx")
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        second.answer("307 Temporary Redirect", "Location: /moved\r\n")
        await _first_goes_on_alone()
        first.answer()

        assert await _result(fetch) == DATA


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [0, 1])
@pytest.mark.usefixtures("http_client")
async def test_both_requests_are_conditional_and_a_304_counts(
    source: Source, answered: int
) -> None:
    clock = LoopClock()
    validators = CacheValidators(etag='"v1"')
    config = HttpFetcherConfig(conditional_requests=True)
    async with _opened(source.url(), config, validators=validators) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        requests = await _two_requests(source, clock)
        requests[answered].answer("304 Not Modified", 'ETag: "v1"\r\n')

        assert await _result(fetch) == NotModified(validators=validators)
        await requests[1 - answered].end()

    assert requests[0].head == requests[1].head
    assert '"v1"' in requests[0].head


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_second_request_goes_on_in_full_after_a_wrong_304(source: Source) -> None:
    """As the first one does."""
    clock = LoopClock()
    config = HttpFetcherConfig(conditional_requests=True)
    validators = CacheValidators(etag='"v1"')
    async with _opened(source.url(), config, validators=validators) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        second.answer("304 Not Modified", 'ETag: "v2"\r\n')
        full = await source.next_request()
        assert not first.closed.is_set()
        full.answer(headers='ETag: "v2"\r\n')

        data = ValidatedData(data=DATA, validators=CacheValidators(etag='"v2"'))
        assert await _result(fetch) == data
        await first.end()
    assert '"v1"' in second.head
    assert '"v1"' not in full.head


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_request_that_fails_before_that_gets_no_second_one(source: Source) -> None:
    """Its attempt has failed, as without the setting."""
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        await _fail(source, await source.next_request(), LOST)

        with pytest.raises((aiohttp.ServerDisconnectedError, httpx.RemoteProtocolError)):
            await _result(fetch)
        clock.advance(AFTER)
        assert await source.asked_no_more()


@pytest.mark.asyncio
@pytest.mark.parametrize("breaks_off", [False, True])
@pytest.mark.usefixtures("http_client")
async def test_when_both_end_at_once_the_first_is_used_if_it_is_whole(
    source: Source, monkeypatch: pytest.MonkeyPatch, *, breaks_off: bool
) -> None:
    """In the same turn of the event loop."""
    waiting: list[str] = []
    may_end = asyncio.Event()

    async def read(*_: Any, **__: Any) -> bytes:
        waiting.append("first")
        await may_end.wait()
        if breaks_off:
            raise aiohttp.ClientPayloadError
        return b'"first"'

    async def fetch_alone(*_: Any) -> str:
        waiting.append("second")
        await may_end.wait()
        return "second"

    monkeypatch.setattr(http_fetch_provider, "read_limited_body", read)
    monkeypatch.setattr(HttpFetchProvider, "_fetch_alone", fetch_alone)
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        (await source.next_request()).begin(body=BODY)
        await _until(lambda: waiting == ["first"])
        clock.advance(AFTER)
        await _until(lambda: waiting == ["first", "second"])
        may_end.set()

        assert await _result(fetch) == ("second" if breaks_off else "first")


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_next_request_waits_until_the_one_before_it_is_closed(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So there are never three connections at the same time."""
    may_close = asyncio.Event()

    def held(close: Callable[..., Any]) -> Callable[..., Any]:
        async def wrapper(*args: Any, **kwargs: Any) -> object:
            await may_close.wait()
            return await close(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(aiohttp.ClientSession, "__aexit__", held(aiohttp.ClientSession.__aexit__))
    monkeypatch.setattr(httpx.AsyncClient, "__aexit__", held(httpx.AsyncClient.__aexit__))
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        clock.advance(AFTER)
        waits = await source.asked_no_more()
        may_close.set()
        assert waits
        await second.end()
        (await source.next_request()).answer()

        assert await _result(fetch) == DATA
        await first.end()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.usefixtures("http_client")
async def test_a_cancelled_fetch_ends_both(
    source: Source, monkeypatch: pytest.MonkeyPatch, scheme: str
) -> None:
    """Over https each is silent in the TLS handshake, the replaced one too."""
    # asyncio ends a handshake by itself after a minute, which is short on this test's clock
    monkeypatch.setattr("asyncio.constants.SSL_HANDSHAKE_TIMEOUT", REQUEST_LIMIT)
    clock = LoopClock()
    async with _opened(source.url(scheme=scheme)) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, replaced, second = await _requests(source, clock, 2)
        await replaced.end()
        assert not first.closed.is_set()
        fetch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await _result(fetch)

        assert _requests_under_way() == []
        await first.end()
        await second.end()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_cancelled_fetch_closes_the_connections_of_half_read_answers(
    source: Source,
) -> None:
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        requests = await _two_requests(source, clock)
        for request in requests:
            request.begin(body=BODY)
            request.send(BODY[:1])
        await _until(lambda: provider._received_bytes() == 1)
        fetch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await _result(fetch)

        assert _requests_under_way() == []
        for request in requests:
            await request.end()


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_second_request_has_a_connection_of_its_own(source: Source) -> None:
    """Also when the silent one went out on a connection that was open before."""
    clock = LoopClock()
    async with _opened(source.url(), attempts=2) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        (await source.next_request()).answer("500 Internal Server Error")
        first, second = await _two_requests(source, clock)
        assert second.connection is not first.connection
        second.answer()

        assert await _result(fetch) == DATA


@pytest.mark.asyncio
async def test_a_request_that_is_silent_after_a_redirect_gets_a_second_one(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the entry's URL on, with the same headers. Only aiohttp follows redirects."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    clock = LoopClock()
    config = HttpFetcherConfig(headers={"X-Key": "for-the-first-host"})
    async with Source().serving() as other, _opened(source.url(), config) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        entries, moved = [], []
        for wait in (AFTER / 2, AFTER):
            entries.append(await source.next_request())
            # a redirect is something that came
            clock.advance(wait if not moved else 0)
            assert await source.asked_no_more()
            entries[-1].answer("307 Temporary Redirect", f"Location: {other.url('/moved')}\r\n")
            moved.append(await other.next_request())
            if len(moved) == 1:
                clock.advance(AFTER / 2)
                assert await source.asked_no_more()
                clock.advance(AFTER / 2)
        moved[1].answer()

        assert await _result(fetch) == DATA
        await moved[0].end()
        assert await source.asked_no_more()
    assert entries[0].head == entries[1].head
    assert "for-the-first-host" in entries[0].head
    assert [request.line for request in moved] == ["GET /moved HTTP/1.1"] * 2
    assert "for-the-first-host" not in moved[0].head + moved[1].head


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["not JSON", "too large", "half of it"])
@pytest.mark.usefixtures("http_client")
async def test_a_second_request_that_brings_no_data_ends_only_itself(
    source: Source, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", len(BODY))
    body = {"not JSON": b"<html>", "too large": BODY + b" ", "half of it": BODY}[answer]
    clock = LoopClock()
    async with _opened(source.url("/data?token=in-the-query")) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first, second = await _two_requests(source, clock)
        second.begin(body=body)
        second.send(body[: len(BODY) // 2])
        if answer == "half of it":
            second.drop()
        await _first_goes_on_alone()
        await second.end()
        [line] = [line for line in caplog.records if "brought no data" in line.getMessage()]
        assert f" to http://127.0.0.1:{source.port} brought" in line.getMessage()
        first.answer()

        assert await _result(fetch) == DATA


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_first_answer_is_settled_as_without_the_setting(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that is not JSON or too large fails the fetch at once, and is not tried again."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_MAX_RESPONSE_BYTES", len(BODY))
    for body, error in (
        (b"<html>", json.JSONDecodeError),
        (BODY + b" ", FetchedResponseTooLargeError),
    ):
        clock = LoopClock()
        async with _opened(source.url(), attempts=2) as provider:
            fetch = asyncio.create_task(_fetch(provider))
            first, second = await _two_requests(source, clock)
            first.begin(body=body)
            first.send(body)

            with pytest.raises(error):
                await _result(fetch)
            await second.end()
            assert await source.asked_no_more()


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [0, 1])
async def test_an_empty_answer_is_a_whole_one(
    source: Source, monkeypatch: pytest.MonkeyPatch, answered: int
) -> None:
    """With aiohttp it is None."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    clock = LoopClock()
    async with _opened(source.url()) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        requests = await _two_requests(source, clock)
        requests[answered].begin()

        assert await _result(fetch) is None
        await requests[1 - answered].end()


class _Guard(EntryFetchGuard):
    """Refuses every address once ``refusal`` is set."""

    refusal: str | None = None

    @override
    def refused_url(self, url: str) -> str | None:
        return None

    @override
    async def refused_addresses(self, host: str, port: int, addresses: Iterable[str]) -> str | None:
        return self.refusal


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_entry_guard_checks_the_second_request_too(source: Source) -> None:
    clock = LoopClock()
    guard = _Guard("http://policy-store.example:8181")
    async with _opened(source.url(host="localhost"), guard=guard) as provider:
        fetch = asyncio.create_task(_fetch(provider))
        first = await source.next_request()
        guard.refusal = "the name leads to another address now"
        clock.advance(2 * AFTER)
        assert await source.asked_no_more()
        await _first_goes_on_alone()
        first.answer()

        assert await _result(fetch) == DATA
