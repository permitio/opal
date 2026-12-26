"""Conditional fetches by the HTTP fetch provider (HttpFetcherConfig.conditional_requests).

With the setting on, a GET whose data is processed sends the validators on the event
(If-None-Match, If-Modified-Since), returns the data with the response's validators as
ValidatedData, and NotModified for a 304 to the validators it sent. With it off, the default,
the provider sends and returns what it did before, whatever validators the event has.
"""

from collections.abc import AsyncIterator

import aiohttp
import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from tenacity import stop_after_attempt

DATA = {"alice": {"role": "admin"}}
ETAG = '"v1"'
LAST_MODIFIED = "Thu, 24 Dec 2026 10:00:00 GMT"
# later than LAST_MODIFIED, so that the source's data cannot have changed in its second since
DATE = "Thu, 24 Dec 2026 10:00:05 GMT"
VALIDATORS = CacheValidators(etag=ETAG, last_modified=LAST_MODIFIED)
CONDITIONAL_HEADERS = ("If-None-Match", "If-Modified-Since")


class Source:
    """Serves DATA with an ETag and a Last-Modified, and 304 to a request with its ETag.

    /start redirects to /data.
    """

    def __init__(self) -> None:
        self.received: list[dict[str, str | None]] = []
        self.etag = ETAG
        self.date = DATE
        self.validators_on_304 = True
        self.always_304 = False
        self.redirect_to: str | None = None
        self.server = TestServer(self._app())

    def _app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/data", self._data)
        app.router.add_route("*", "/start", self._start)
        return app

    def _record(self, request: web.Request) -> None:
        names = (*CONDITIONAL_HEADERS, "Authorization")
        self.received.append({name: request.headers.get(name) for name in names})

    async def _start(self, request: web.Request) -> web.StreamResponse:
        self._record(request)
        return web.Response(status=307, headers={"Location": "/data"})

    async def _data(self, request: web.Request) -> web.StreamResponse:
        self._record(request)
        if self.redirect_to is not None:
            return web.Response(status=307, headers={"Location": self.redirect_to})
        date = {"Date": self.date}
        validators = {"ETag": self.etag, "Last-Modified": LAST_MODIFIED}
        if self.always_304 or request.headers.get("If-None-Match") == self.etag:
            return web.Response(
                status=304,
                headers={**date, **validators} if self.validators_on_304 else date,
                content_type="application/json",
            )
        return web.json_response(DATA, headers={**date, **validators})

    @property
    def url(self) -> str:
        return str(self.server.make_url("/data"))

    @property
    def start_url(self) -> str:
        return str(self.server.make_url("/start"))


@pytest_asyncio.fixture
async def source() -> AsyncIterator[Source]:
    data_source = Source()
    await data_source.server.start_server()
    try:
        yield data_source
    finally:
        await data_source.server.close()


async def _fetch(
    url: str, config: HttpFetcherConfig, validators: CacheValidators | None = None
) -> object:
    """One fetch of ``url`` with ``validators`` on the event, and what the provider makes of it."""
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=config, validators=validators))
    provider.set_retry_config({"stop": stop_after_attempt(1), "reraise": True})
    async with provider:
        return await provider.process(await provider.fetch())


def _conditional(**fields: object) -> HttpFetcherConfig:
    return HttpFetcherConfig.model_validate({"conditional_requests": True, **fields})


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_first_fetch_sends_no_validators_and_gets_them(source: Source) -> None:
    result = await _fetch(source.url, _conditional())

    assert result == ValidatedData(data=DATA, validators=VALIDATORS)
    assert source.received == [
        {"If-None-Match": None, "If-Modified-Since": None, "Authorization": None}
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_validators_are_sent_and_a_304_is_not_modified(source: Source) -> None:
    result = await _fetch(source.url, _conditional(), VALIDATORS)

    assert result == NotModified(validators=VALIDATORS)
    assert source.received[0]["If-None-Match"] == ETAG
    assert source.received[0]["If-Modified-Since"] == LAST_MODIFIED


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_304_without_validators_keeps_those_sent(source: Source) -> None:
    source.validators_on_304 = False

    assert await _fetch(source.url, _conditional(), VALIDATORS) == NotModified(
        validators=VALIDATORS
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_changed_data_comes_with_its_new_validators(source: Source) -> None:
    source.etag = '"v2"'

    result = await _fetch(source.url, _conditional(), VALIDATORS)

    assert result == ValidatedData(
        data=DATA, validators=CacheValidators(etag='"v2"', last_modified=LAST_MODIFIED)
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize("etag", ['"café"', ""], ids=["not-ascii", "empty"])
async def test_an_etag_that_cannot_be_sent_back_is_not_kept(source: Source, etag: str) -> None:
    """A non-ASCII ETag cannot go back through httpx, and an empty one validates nothing."""
    source.etag = etag

    first = await _fetch(source.url, _conditional())
    assert first == ValidatedData(
        data=DATA, validators=CacheValidators(last_modified=LAST_MODIFIED)
    )
    assert isinstance(first, ValidatedData)
    second = await _fetch(source.url, _conditional(), first.validators)

    assert second == first
    assert source.received[1] == {
        "If-None-Match": None,
        "If-Modified-Since": LAST_MODIFIED,
        "Authorization": None,
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize(
    ("date", "kept"),
    [
        ("Thu, 24 Dec 2026 10:00:01 GMT", LAST_MODIFIED),
        ("Thu, 24 Dec 2026 10:00:00 GMT", None),
        ("Thu, 24 Dec 2026 09:59:59 GMT", None),
        ("not a date", None),
    ],
    ids=["a-second-later", "same-second", "earlier", "unreadable"],
)
async def test_a_last_modified_is_kept_only_a_second_or_more_before_the_date(
    source: Source, date: str, kept: str | None
) -> None:
    """Data may change again in the second of its Last-Modified, which then stays the same."""
    source.date = date

    result = await _fetch(source.url, _conditional())

    assert result == ValidatedData(
        data=DATA, validators=CacheValidators(etag=ETAG, last_modified=kept)
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_empty_validators_send_nothing(source: Source) -> None:
    result = await _fetch(source.url, _conditional(), CacheValidators())

    assert isinstance(result, ValidatedData)
    assert source.received == [
        {"If-None-Match": None, "If-Modified-Since": None, "Authorization": None}
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_last_modified_alone_makes_the_request_conditional(source: Source) -> None:
    await _fetch(source.url, _conditional(), CacheValidators(last_modified=LAST_MODIFIED))

    assert source.received == [
        {"If-None-Match": None, "If-Modified-Since": LAST_MODIFIED, "Authorization": None}
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_weak_etag_is_sent_as_it_came(source: Source) -> None:
    source.etag = 'W/"v1"'

    result = await _fetch(source.url, _conditional(), CacheValidators(etag='W/"v1"'))

    assert result == NotModified(
        validators=CacheValidators(etag='W/"v1"', last_modified=LAST_MODIFIED)
    )
    assert source.received[0]["If-None-Match"] == 'W/"v1"'


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_the_entry_headers_go_with_the_validators(source: Source) -> None:
    config = _conditional(headers={"Authorization": "Bearer entry-token"})

    await _fetch(source.url, config, VALIDATORS)

    assert source.received[0] == {
        "If-None-Match": ETAG,
        "If-Modified-Since": LAST_MODIFIED,
        "Authorization": "Bearer entry-token",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_off_by_default_the_request_and_the_result_are_as_before(source: Source) -> None:
    result = await _fetch(source.url, HttpFetcherConfig(), VALIDATORS)

    assert result == DATA
    assert source.received == [
        {"If-None-Match": None, "If-Modified-Since": None, "Authorization": None}
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_post_is_not_conditional(source: Source) -> None:
    result = await _fetch(source.url, _conditional(method="post"), VALIDATORS)

    assert result == DATA
    assert source.received[0]["If-None-Match"] is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
async def test_a_raw_result_is_not_conditional(source: Source) -> None:
    result = await _fetch(source.url, _conditional(process_data=False), VALIDATORS)

    assert isinstance(result, aiohttp.ClientResponse | httpx.Response)
    assert source.received[0]["If-None-Match"] is None


@pytest.mark.asyncio
async def test_a_304_to_aiohttp_without_validators_is_empty_data_as_before(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    source.always_304 = True

    result = await _fetch(source.url, _conditional())

    assert result == ValidatedData(data=None, validators=VALIDATORS)


@pytest.mark.asyncio
async def test_a_304_to_httpx_without_validators_fails_as_before(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "httpx")
    source.always_304 = True

    with pytest.raises(httpx.HTTPStatusError):
        await _fetch(source.url, _conditional())


@pytest.mark.asyncio
async def test_a_304_after_a_redirect_on_the_same_origin_is_not_modified(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")

    result = await _fetch(source.start_url, _conditional(), VALIDATORS)

    assert result == NotModified(validators=VALIDATORS)
    assert [hop["If-None-Match"] for hop in source.received] == [ETAG, ETAG]


@pytest.mark.asyncio
async def test_a_redirect_to_another_origin_drops_the_validators(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")
    other = Source()
    await other.server.start_server()
    try:
        # another port is another origin
        source.redirect_to = other.url
        result = await _fetch(source.url, _conditional(), VALIDATORS)
    finally:
        await other.server.close()

    assert result == ValidatedData(data=DATA, validators=VALIDATORS)
    assert source.received[0]["If-None-Match"] == ETAG
    assert other.received[0]["If-None-Match"] is None
