"""Conditional fetches by the HTTP fetch provider (HttpFetcherConfig.conditional_requests).

With the setting on, a GET whose data is processed sends the validators on the event
(If-None-Match, If-Modified-Since), returns the data with the response's validators as
ValidatedData, and NotModified for a 304 to the validators it sent. A 304 that names other
validators than those is for other data, and is followed by a full fetch, and a 304 to a request
without validators is a failed fetch. After a redirect, only the URL that gave the validators gets
them. With the setting off, the default, the provider sends and returns what it did before,
whatever validators the event has.
"""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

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
OTHER_DATA = {"alice": {"role": "viewer"}}
ETAG = '"v1"'
OLDER = "Thu, 24 Dec 2026 09:00:00 GMT"
LAST_MODIFIED = "Thu, 24 Dec 2026 10:00:00 GMT"
LATER = "Thu, 24 Dec 2026 10:00:02 GMT"
# later than all of them, so that the source's data cannot have changed in their second since
DATE = "Thu, 24 Dec 2026 10:00:05 GMT"
VALIDATORS = CacheValidators(etag=ETAG, last_modified=LAST_MODIFIED)
CONDITIONAL_HEADERS = ("If-None-Match", "If-Modified-Since")


class Source:
    """Serves DATA with an ETag and a Last-Modified, and 304 to a request with its ETag.

    /other serves OTHER_DATA with the same validators, and /start redirects to ``start_to``. With
    ``goes_by_any_validator``, every request with a validator gets a 304, as a source that went
    back to older data answers an If-Modified-Since.
    """

    def __init__(self) -> None:
        self.received: list[dict[str, str | None]] = []
        self.etag: str | None = ETAG
        self.last_modified: str | None = LAST_MODIFIED
        self.date = DATE
        self.validators_on_304 = True
        self.goes_by_any_validator = False
        self.always_304 = False
        self.redirect_to: str | None = None
        self.start_to = "/data"
        self.server = TestServer(self._app())

    def _app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/data", self._data)
        app.router.add_route("*", "/other", self._data)
        app.router.add_route("*", "/start", self._start)
        return app

    def _record(self, request: web.Request) -> None:
        names = (*CONDITIONAL_HEADERS, "Authorization")
        self.received.append({name: request.headers.get(name) for name in names})

    async def _start(self, request: web.Request) -> web.StreamResponse:
        self._record(request)
        return web.Response(status=307, headers={"Location": self.start_to})

    def _is_not_modified(self, request: web.Request) -> bool:
        if self.goes_by_any_validator:
            return any(name in request.headers for name in CONDITIONAL_HEADERS)
        return self.etag is not None and request.headers.get("If-None-Match") == self.etag

    async def _data(self, request: web.Request) -> web.StreamResponse:
        self._record(request)
        if self.redirect_to is not None:
            return web.Response(status=307, headers={"Location": self.redirect_to})
        date = {"Date": self.date}
        named = {"ETag": self.etag, "Last-Modified": self.last_modified}
        validators = {name: value for name, value in named.items() if value is not None}
        if self.always_304 or self._is_not_modified(request):
            return web.Response(
                status=304,
                headers={**date, **validators} if self.validators_on_304 else date,
                content_type="application/json",
            )
        body = OTHER_DATA if request.path == "/other" else DATA
        return web.json_response(body, headers={**date, **validators})

    @property
    def url(self) -> str:
        return str(self.server.make_url("/data"))

    @property
    def other_url(self) -> str:
        return str(self.server.make_url("/other"))

    @property
    def start_url(self) -> str:
        return str(self.server.make_url("/start"))


@pytest.fixture(autouse=True)
def _request_timeout_of_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """The requests' own timeout (5 s by default) is then not reached on a slow machine."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_TIMEOUT", 3600.0)


@asynccontextmanager
async def _serving() -> AsyncGenerator[Source]:
    data_source = Source()
    await data_source.server.start_server()
    try:
        yield data_source
    finally:
        await data_source.server.close()


@pytest_asyncio.fixture
async def source() -> AsyncIterator[Source]:
    async with _serving() as data_source:
        yield data_source


@pytest_asyncio.fixture
async def other_origin() -> AsyncIterator[Source]:
    """Another source: another port is another origin."""
    async with _serving() as data_source:
        yield data_source


@pytest.fixture
def follows_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client that follows them: httpx does not."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", "aiohttp")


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
@pytest.mark.parametrize(
    ("etag", "last_modified", "sent"),
    [
        (None, OLDER, CacheValidators(last_modified=LAST_MODIFIED)),
        (None, OLDER, VALIDATORS),
        ('"v0"', LAST_MODIFIED, VALIDATORS),
        ('"v0"', None, CacheValidators(last_modified=LAST_MODIFIED)),
    ],
    ids=["older-date", "older-date-and-no-etag", "another-etag", "etag-the-data-came-without"],
)
async def test_a_304_that_names_other_validators_is_followed_by_a_full_fetch(
    source: Source, etag: str | None, last_modified: str | None, sent: CacheValidators
) -> None:
    """The source has other data then, such as an older version that was put back."""
    source.etag, source.last_modified = etag, last_modified
    source.goes_by_any_validator = True

    result = await _fetch(source.url, _conditional(), sent)

    assert result == ValidatedData(
        data=DATA, validators=CacheValidators(etag=etag, last_modified=last_modified)
    )
    assert [request["If-Modified-Since"] for request in source.received] == [LAST_MODIFIED, None]
    assert source.received[1]["If-None-Match"] is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize(
    ("etag", "last_modified"),
    [(ETAG, LATER), (f"W/{ETAG}", LAST_MODIFIED)],
    ids=["another-date", "weak-etag"],
)
async def test_a_304_with_an_equal_etag_is_not_modified_and_brings_its_validators(
    source: Source, etag: str, last_modified: str
) -> None:
    source.etag, source.last_modified = etag, last_modified
    source.goes_by_any_validator = True

    result = await _fetch(source.url, _conditional(), VALIDATORS)

    assert result == NotModified(validators=CacheValidators(etag=etag, last_modified=last_modified))
    assert len(source.received) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize("etag", [None, ETAG], ids=["no-etag", "etag-the-data-came-without"])
async def test_a_304_with_the_last_modified_sent_alone_is_not_modified(
    source: Source, etag: str | None
) -> None:
    """A proxy that compresses the data may leave the ETag out of the data's response only."""
    source.etag = etag
    source.goes_by_any_validator = True

    result = await _fetch(source.url, _conditional(), CacheValidators(last_modified=LAST_MODIFIED))

    assert result == NotModified(validators=CacheValidators(etag=etag, last_modified=LAST_MODIFIED))
    assert len(source.received) == 1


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
        ("Thu, 24 Dec 2026 10:00:01 GMT", VALIDATORS),
        ("Thu, 24 Dec 2026 10:00:00 GMT", CacheValidators()),
        ("Thu, 24 Dec 2026 09:59:59 GMT", CacheValidators()),
        ("not a date", CacheValidators(etag=ETAG)),
    ],
    ids=["a-second-later", "same-second", "earlier", "unreadable"],
)
async def test_validators_are_kept_only_a_second_or_more_after_the_last_modified(
    source: Source, date: str, kept: CacheValidators
) -> None:
    """Data may change again in the second of its Last-Modified, which then stays the same.

    So does an ETag that the source makes of that second, as nginx does.
    """
    source.date = date

    result = await _fetch(source.url, _conditional())

    assert result == ValidatedData(data=DATA, validators=kept)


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
@pytest.mark.usefixtures("http_client")
@pytest.mark.parametrize("is_json", [True, False], ids=["json", "text"])
async def test_a_304_to_a_request_without_validators_is_a_failed_fetch(
    source: Source, *, is_json: bool
) -> None:
    """It has no data, and empty text would be kept as the data by each 304 after it."""
    source.always_304 = True

    with pytest.raises((aiohttp.ClientResponseError, httpx.HTTPStatusError), match="304"):
        await _fetch(source.url, _conditional(is_json=is_json))


@pytest.mark.asyncio
@pytest.mark.usefixtures("follows_redirects")
async def test_after_a_redirect_only_the_url_that_gave_the_validators_gets_them(
    source: Source,
) -> None:
    """Equal validators of another URL would say that its data is what was fetched before."""
    first = await _fetch(source.start_url, _conditional())
    assert isinstance(first, ValidatedData)
    same_target = await _fetch(source.start_url, _conditional(), first.validators)
    source.start_to = "/other"
    new_target = await _fetch(source.start_url, _conditional(), first.validators)

    assert first.validators == VALIDATORS.model_copy(update={"url": source.url})
    assert same_target == NotModified(validators=first.validators)
    assert new_target == ValidatedData(
        data=OTHER_DATA, validators=VALIDATORS.model_copy(update={"url": source.other_url})
    )
    sent = [request["If-None-Match"] for request in source.received]
    assert sent == [None, None, None, ETAG, None, None]


@pytest.mark.asyncio
@pytest.mark.usefixtures("follows_redirects")
async def test_a_redirect_to_another_origin_gets_only_validators_of_its_own(
    source: Source, other_origin: Source
) -> None:
    config = _conditional(headers={"Authorization": "Bearer entry-token"})
    source.redirect_to = other_origin.url

    first = await _fetch(source.url, config, VALIDATORS)
    assert isinstance(first, ValidatedData)
    second = await _fetch(source.url, config, first.validators)

    assert first == ValidatedData(
        data=DATA, validators=VALIDATORS.model_copy(update={"url": other_origin.url})
    )
    assert second == NotModified(validators=first.validators)
    assert [request["If-None-Match"] for request in source.received] == [ETAG, None]
    assert other_origin.received == [
        {"If-None-Match": None, "If-Modified-Since": None, "Authorization": None},
        {"If-None-Match": ETAG, "If-Modified-Since": LAST_MODIFIED, "Authorization": None},
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("follows_redirects")
async def test_a_304_from_a_redirect_target_that_got_no_validators_is_a_failed_fetch(
    source: Source, other_origin: Source
) -> None:
    """The entry's URL got them, and it is not the one that answered 304."""
    source.redirect_to = other_origin.url
    other_origin.always_304 = True

    with pytest.raises(aiohttp.ClientResponseError, match="304"):
        await _fetch(source.url, _conditional(), VALIDATORS)

    assert source.received[0]["If-None-Match"] == ETAG
    assert other_origin.received[0]["If-None-Match"] is None


def test_the_url_of_validators_is_shown_without_its_credentials() -> None:
    validators = CacheValidators(etag=ETAG, url="https://cdn.example/users?token=fake-secret")

    assert "cdn.example/users" in repr(validators)
    assert "fake-secret" not in repr(validators)
    assert "fake-secret" not in str(NotModified(validators=validators))
