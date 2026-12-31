"""Simple HTTP get data fetcher using requests supports."""

import asyncio
import ipaddress
import itertools
import json
import socket
import ssl
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import Enum
from http import HTTPStatus
from types import TracebackType  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from typing import Any, ClassVar, Self, cast, override

import httpx
from aiohttp import (
    ClientConnectorCertificateError,
    ClientResponse,
    ClientResponseError,
    ClientSession,
    ClientTimeout,
    TCPConnector,
    TooManyRedirects,
)
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver
from opal_common.config import opal_common_config
from opal_common.fetcher.conditional import CacheValidators, NotModified, ValidatedData
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.fetch_targets import (
    EntryFetchGuard,
    FetchTargetRefusedError,
    check_resolved,
    refused_host,
)
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    aiohttp_body_encoding,
    certificate_failure,
    decode_aiohttp_json,
    env_proxy_options,
    is_http_error_response,
    read_limited_body,
    redact_url,
)
from opal_common.security.sslcontext import get_custom_ssl_context
from pydantic import ConfigDict, Field, field_validator
from yarl import URL

logger = get_logger("http_fetch_provider")


_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# aiohttp's default
_MAX_REDIRECTS = 10


class _CheckedResolver(AbstractResolver):
    """aiohttp's default resolver, with the entry guard's refusals.

    It refuses a host name that resolves to an address the entry guard refuses, before aiohttp
    connects to any of them.

    aiohttp resolves no IP address (HttpFetchProvider checks those before
    each request), and, for a request through a proxy, only the proxy's name:
    ``checking`` is off for such a request, as the proxy resolves the entry's
    host.
    """

    def __init__(self, guard: EntryFetchGuard) -> None:
        self._resolver = DefaultResolver()
        self._guard = guard
        self.checking = True

    @override
    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        found = await self._resolver.resolve(host, port, family)
        if self.checking:
            refusal = await self._guard.refused_addresses(
                host, port, [entry["host"] for entry in found]
            )
            if refusal is not None:
                raise FetchTargetRefusedError(refusal)
        return found

    @override
    async def close(self) -> None:
        await self._resolver.close()


def _connect_check(
    guard: EntryFetchGuard, request: httpx.Request
) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    """An httpcore trace hook for ``request``.

    It refuses a connection to an address ``guard`` refuses, before the request is sent.

    The host name is resolved and checked before connecting, and the address
    connected to is checked once connected, as the connection resolves the
    name again. A connection to a proxy is not checked: the proxy resolves
    the entry's host.
    """
    target = request.url.raw_host.decode("ascii")
    direct = False

    async def trace(event: str, info: dict[str, Any]) -> None:
        nonlocal direct
        if event == "connection.connect_tcp.started":
            direct = info["host"] == target
            if direct:
                await check_resolved(guard, info["host"], info["port"])
        elif event == "connection.connect_tcp.complete" and direct:
            stream = info["return_value"]
            peer = stream.get_extra_info("server_addr")
            refusal = (
                await guard.refused_addresses(target, peer[1], [peer[0]])
                if peer
                else "the address connected to could not be read"
            )
            if refusal is not None:
                await stream.aclose()
                raise FetchTargetRefusedError(refusal)

    return trace


def _note_opened(
    opened: list[Any], check: Callable[[str, dict[str, Any]], Awaitable[None]] | None
) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    """An httpcore trace hook that adds each TCP stream to ``opened``, then calls ``check``."""

    async def trace(event: str, info: dict[str, Any]) -> None:
        if event == "connection.connect_tcp.complete":
            opened.append(info["return_value"])
        if check is not None:
            await check(event, info)

    return trace


class _Processed:
    """What process() gives for the answer to a second request, which was read and decoded."""

    def __init__(self, data: object) -> None:
        self.data = data


def _is_answered(request: asyncio.Task[Any] | None) -> bool:
    """Whether ``request`` ended with an answer, and with no error."""
    return (
        request is not None
        and request.done()
        and not request.cancelled()
        and request.exception() is None
    )


async def _end(*requests: asyncio.Task[Any] | None) -> None:
    """Ends ``requests``, answered or not, and waits until their connections are closed."""
    sent = [request for request in requests if request is not None]
    for request in sent:
        request.cancel()
    await asyncio.gather(*sent, return_exceptions=True)


def _with_refusal(error: BaseException, statuses: list[int]) -> BaseException:
    """``error`` of the first request, or one that names the last of ``statuses`` too.

    They are the error statuses that second requests got. They are named when the first request
    was not answered in time, in an error that is a timeout as well: a caller may take a status
    for final, and it may have been only for a request beside another one.
    """
    if not statuses or not isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return error
    named = TimeoutError(f"Not answered in time, and a second request was answered {statuses[-1]}")
    named.__cause__ = error
    return named


def _sendable(value: str | None) -> str | None:
    """A validator as a request can send it back: none for one that is empty or not ASCII.

    httpx sends only ASCII header values, and an empty one validates nothing.
    """
    if value is None or value == "" or not value.isascii():
        return None
    return value


def _http_date(value: str | None) -> datetime | None:
    """The time an HTTP date says, or None for one that is missing or cannot be read."""
    if value is None:
        return None
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    # an HTTP date is in GMT: one without a time zone cannot be compared with another
    return when if when.tzinfo is not None else None


def _received_validators(headers: Mapping[str, str], url: str | None) -> CacheValidators:
    """The validators in a response's ``headers`` that a later request can send back.

    Neither when the response's Date is less than a second after its Last-Modified: the data may
    change again within that second, under the same Last-Modified, and a 304 to it would keep
    the older data (RFC 9110, section 8.8.2.2). The ETag may stay the same too: nginx makes it
    of that time, in seconds, and the length. No Last-Modified without a Date to compare it with.

    Args:
        headers: The response's headers.
        url: The URL a redirect led to, if one did (see CacheValidators.url).
    """
    etag = _sendable(headers.get("ETag"))
    last_modified = _sendable(headers.get("Last-Modified"))
    modified_at = _http_date(last_modified)
    date = _http_date(headers.get("Date"))
    if modified_at is None or date is None:
        last_modified = None
    elif date - modified_at < timedelta(seconds=1):
        etag = last_modified = None
    return CacheValidators(etag=etag, last_modified=last_modified, url=url)


def _is_for(sent: CacheValidators, headers: Mapping[str, str]) -> bool:
    """Whether a 304 with ``headers`` is for the data that came with the ``sent`` validators.

    Not when it names others (RFC 9111, section 4.3.4). A source answers 304 to every
    If-Modified-Since that is not before its Last-Modified, so also once it went back to older
    data. Equal ETags settle it, whatever the dates. A 304 that names no validator cannot be
    checked.
    """
    etag = _sendable(headers.get("ETag"))
    last_modified = _sendable(headers.get("Last-Modified"))
    if etag is not None and sent.etag is not None:
        # as If-None-Match compares them: a proxy that compresses the data makes an ETag weak
        return etag.removeprefix("W/") == sent.etag.removeprefix("W/")
    if last_modified is not None and sent.last_modified is not None:
        return last_modified == sent.last_modified
    # an ETag that the data came without is one of other data
    return etag is None


def _is_not_modified(response: ClientResponse | httpx.Response) -> bool:
    """Whether the source answered 304."""
    status = response.status if isinstance(response, ClientResponse) else response.status_code
    return status == HTTPStatus.NOT_MODIFIED


class HttpMethods(Enum):
    """The HTTP methods HttpFetchProvider fetches with."""

    GET = "get"
    POST = "post"
    PUT = "put"
    PATCH = "patch"
    HEAD = "head"
    DELETE = "delete"


class HttpFetcherConfig(FetcherConfig):
    """Config for HttpFetchProvider's Adding HTTP headers."""

    # ``headers`` carries Authorization tokens and ``data`` the (possibly
    # sensitive) payload - mask both in repr/str so they never leak into logs.
    _redacted_repr_fields: ClassVar[set[str]] = {"headers", "data"}

    model_config = ConfigDict(use_enum_values=True)

    headers: dict[Any, Any] | None = None
    is_json: bool = True
    process_data: bool = True
    method: HttpMethods = HttpMethods.GET
    data: Any = None
    # For a GET whose data is processed: send the validators of the last fetch (If-None-Match,
    # If-Modified-Since), and return NotModified on a 304 and ValidatedData otherwise (see
    # opal_common.fetcher.conditional), for a caller that keeps the validators, such as the data
    # updater. Off by default, and then left out of a dump, so that the wire form stays as it was.
    conditional_requests: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("method")
    @classmethod
    def force_enum(cls, v: object) -> HttpMethods:
        """Make the method an ``HttpMethods`` member again.

        ``use_enum_values`` hands the validator the member's value; any other type is refused.
        """
        if isinstance(v, str):
            return HttpMethods(v)
        if isinstance(v, HttpMethods):
            return v
        msg = f"invalid value: {v}"
        raise ValueError(msg)


class HttpFetchEvent(FetchEvent):
    """A fetch event for HttpFetchProvider, with its HTTP config."""

    fetcher: str = "HttpFetchProvider"
    # a pydantic subclass narrows the field to the provider's own config model
    config: HttpFetcherConfig | None = None  # ty: ignore[incompatible-attribute-override]


class HttpFetchProvider(BaseFetchProvider):
    """Fetches a URL over HTTP, with aiohttp or httpx (OPAL_HTTP_FETCHER_PROVIDER_CLIENT)."""

    def __init__(self, event: HttpFetchEvent) -> None:
        self._event: HttpFetchEvent
        if event.config is None:
            event.config = HttpFetcherConfig()
        super().__init__(event)
        self._session: httpx.AsyncClient | ClientSession | None = None
        self._resolver: _CheckedResolver | None = None
        self._aiohttp_response: ClientResponse | None = None
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs = (
            {"ssl": self._custom_ssl_context} if self._custom_ssl_context is not None else {}
        )
        validators = self._event.validators
        # what a conditional fetch sends: nothing without validators, as for the first fetch
        self._validators_to_send = (
            validators
            if self._is_conditional and validators is not None and not validators.is_empty()
            else None
        )
        # those the last request had: only one to the URL they came from has them
        self._sent_validators: CacheValidators | None = None
        # the URL of the last request, when a redirect led to it
        self._redirected_to: str | None = None
        # the body, or why it could not be read, when the attempt has read it (_send_and_read)
        self._body: bytes | BaseException | None = None
        # when something last came from the network, on the event loop's clock, and the bytes of
        # the body by then
        self._heard_at = 0.0
        self._heard_bytes = 0
        # the answer whose body is being read
        self._reading: ClientResponse | httpx.Response | None = None

    @property
    def _http_config(self) -> HttpFetcherConfig:
        """The event's HTTP config."""
        # __init__ gives an event without a config the default one, and
        # parse_event validates any other into an HttpFetcherConfig
        return cast("HttpFetcherConfig", self._event.config)

    @property
    def _is_conditional(self) -> bool:
        """Whether the fetch is conditional: see HttpFetcherConfig.conditional_requests."""
        config = self._http_config
        return (
            config.conditional_requests and config.process_data and config.method == HttpMethods.GET
        )

    def _next_conditional_headers(self) -> dict[str, str]:
        """The headers that make the next request conditional, if it is.

        It is when it goes to the URL that the validators came from: an equal ETag, or a later
        date, says nothing about the data at another URL.
        """
        validators = self._validators_to_send
        if validators is None or validators.url != self._redirected_to:
            self._sent_validators = None
            return {}
        self._sent_validators = validators
        return validators.request_headers()

    @property
    def _opened_session(self) -> httpx.AsyncClient | ClientSession:
        """The session __aenter__ opened."""
        # __aenter__ opens the session before any fetch, and before __aexit__
        return cast("httpx.AsyncClient | ClientSession", self._session)

    @override
    def parse_event(self, event: FetchEvent) -> HttpFetchEvent:
        """The event as an HttpFetchEvent, its config validated as an HttpFetcherConfig."""
        return HttpFetchEvent(**event.model_dump(exclude={"config"}), config=event.config)

    @override
    async def __aenter__(self) -> Self:
        headers: dict[Any, Any] = {}
        timeout = opal_common_config.HTTP_FETCHER_TIMEOUT
        if self._http_config.headers is not None:
            headers = self._http_config.headers
        if opal_common_config.HTTP_FETCHER_PROVIDER_CLIENT == "httpx":
            # httpx takes the ssl context per client, not per request; True is
            # httpx's default
            verify = self._custom_ssl_context if self._custom_ssl_context is not None else True
            self._session = httpx.AsyncClient(
                headers=headers, timeout=timeout, trust_env=True, verify=verify
            )
        else:
            # headers go per request: _aiohttp_fetch drops them off the origin
            # no trust_env: it would also send ~/.netrc credentials to whatever
            # host an entry names; _aiohttp_fetch takes proxies from the env itself
            connector = None
            if self._entry_guard is not None:
                self._resolver = _CheckedResolver(self._entry_guard)
                # no cache: each connection's name is resolved, and checked,
                # unless that request goes through a proxy
                connector = TCPConnector(resolver=self._resolver, use_dns_cache=False)
            self._session = ClientSession(
                connector=connector,
                raise_for_status=True,
                timeout=ClientTimeout(total=timeout),
            )
        self._session = await self._session.__aenter__()
        return self

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        tb: TracebackType | None = None,
    ) -> None:
        # a raw result (process_data=False), as of a callback, whose body has not all arrived:
        # nobody can read it once the session ends
        if self._aiohttp_response is not None and self._aiohttp_response.connection is not None:
            self._aiohttp_response.release()
        await self._opened_session.__aexit__(exc_type, exc_val, tb)
        if self._resolver is not None:
            await self._resolver.close()

    @override
    async def _fetch_(self) -> ClientResponse | httpx.Response | _Processed:
        logger.debug("%s fetching from %s", self.__class__.__name__, redact_url(self._url))
        silence = self._longest_silence
        try:
            if silence > 0:
                return await self._fetch_with_a_second_request(silence)
            return await self._send()
        except FetchTargetRefusedError as refusal:
            logger.warning("Refused to fetch %s: %s", redact_url(self._url), refusal)
            raise
        except (
            ClientConnectorCertificateError,
            ssl.SSLCertVerificationError,
            httpx.ConnectError,
        ) as error:
            failure = certificate_failure(error, self._url)
            if failure is None:
                raise
            raise failure from error

    async def _check_ip_address(self, url: URL) -> None:
        """With an entry guard, refuse ``url`` when it names an IP address the guard refuses.

        That is, an IP address the guard refuses to connect to on its port: aiohttp connects to
        an IP address without asking the resolver. aiohttp takes any host with a colon for an
        IPv6 address, so the guard checks each such host, and refuses one that ipaddress cannot
        read.
        """
        host = url.raw_host
        if self._entry_guard is None or host is None or url.port is None:
            return
        if ":" not in host:
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return
        refusal = await self._entry_guard.refused_addresses(host, url.port, [host])
        if refusal is not None:
            raise FetchTargetRefusedError(refusal)

    def _check_entry_target(self, url: str) -> None:
        """With an entry guard, refuse ``url`` when the guard refuses it as written."""
        if self._entry_guard is None:
            return
        refusal = self._entry_guard.refused_url(url)
        if refusal is not None:
            raise FetchTargetRefusedError(refusal)

    @property
    def _longest_silence(self) -> float:
        """OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER, or 0 for a fetch that it is not for.

        It is for a GET without data only, as the source may carry out any other request twice,
        and for an answer that is processed here: not for a raw result, nor for a subclass, which
        may process it itself.
        """
        config = self._http_config
        after = opal_common_config.HTTP_FETCHER_SECOND_REQUEST_AFTER
        if (
            after >= opal_common_config.HTTP_FETCHER_TIMEOUT
            or config.method != HttpMethods.GET
            or config.data is not None
            or not config.process_data
            or type(self) is not HttpFetchProvider
        ):
            return 0
        return after

    def _hear(self) -> None:
        """Something has come from the network."""
        self._heard_at = asyncio.get_running_loop().time()
        self._heard_bytes = self._received_bytes()

    def _received_bytes(self) -> int:
        """How many bytes of the body have come, as they were sent: compressed or not."""
        if self._reading is None:
            return 0
        if isinstance(self._reading, httpx.Response):
            return self._reading.num_bytes_downloaded
        return self._reading.content.total_raw_bytes

    def _silent_since(self) -> float:
        """When something last came from the network, on the event loop's clock."""
        if self._received_bytes() != self._heard_bytes:
            # too little for the decompressor to give anything yet
            self._hear()
        return self._heard_at

    async def _fetch_with_a_second_request(
        self, silence: float
    ) -> ClientResponse | httpx.Response | _Processed:
        """Fetches, and once more beside it while nothing comes. The first whole answer is used.

        See OPAL_HTTP_FETCHER_SECOND_REQUEST_AFTER. Silence ends nothing but a second request, in
        whose place the next one comes, so there are two requests at most. The first one goes on
        until it is answered, or fails, and either settles the attempt, as when it is the only
        one. A second one that fails, or whose answer is an error or cannot be processed, does
        not: a source may refuse a request only because it comes beside another one.

        Args:
            silence: The seconds without a byte after which a second request is sent. It may be
                silent for as long itself, the next one for twice as long, and so on.
        """
        loop = asyncio.get_running_loop()
        statuses: list[int] = []
        second: asyncio.Task[object] | None = None
        second_provider, sent_at, patience = self, 0.0, 0.0
        patiences = (silence * 2**sent for sent in itertools.count())
        self._hear()
        first = asyncio.create_task(self._send_and_read())
        try:
            while not first.done() and not _is_answered(second):
                due = self._silent_since() + silence
                if second is not None:
                    # the place of one that failed is free when it would be if that were silent
                    since = sent_at if second.done() else second_provider._silent_since()
                    due = max(due, since + patience)
                left = due - loop.time()
                if left > 0:
                    under_way = [task for task in (first, second) if task and not task.done()]
                    await asyncio.wait(under_way, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                    continue
                await _end(second)
                logger.info(
                    "Nothing has come from %s for %.1f seconds: sending a second request beside "
                    "the first",
                    URL(self._url).origin(),
                    loop.time() - self._silent_since(),
                )
                second_provider = HttpFetchProvider(self._event)
                second_provider.set_entry_guard(self._entry_guard)
                second_provider._hear()
                sent_at = second_provider._heard_at
                second = asyncio.create_task(second_provider._fetch_alone(statuses))
                patience = next(patiences)
            if second is not None and _is_answered(second) and not self._has_whole_answer(first):
                await _end(first)
                return _Processed(second.result())
            await _end(second)
        except BaseException:
            await _end(first, second)
            raise
        if isinstance(self._body, BaseException):
            self._body = _with_refusal(self._body, statuses)
        error = first.exception()
        if error is not None:
            raise _with_refusal(error, statuses)
        return first.result()

    def _has_whole_answer(self, request: asyncio.Task[Any]) -> bool:
        """Whether this provider's own ``request`` brought an answer, and all of it."""
        return _is_answered(request) and not isinstance(self._body, BaseException)

    async def _send_and_read(self) -> ClientResponse | httpx.Response:
        """Sends the request and reads the body, for _process_ to go on with.

        It is told there too why the body could not be read: that is not tried again.
        """
        response = await self._send()
        if not _is_not_modified(response):
            try:
                self._body = await self._read_body(response)
            except Exception as error:  # noqa: BLE001  # _process_ raises it
                self._body = error
        return response

    async def _fetch_alone(self, statuses: list[int]) -> object:
        """Fetches and processes the data with one request, in a session of its own.

        Args:
            statuses: Gets the error status that the source answers with, if it does.
        """
        try:
            async with self:
                return await self._process_(await self._send())
        except Exception as error:
            status = None
            if isinstance(error, httpx.HTTPStatusError):
                status = error.response.status_code
            elif isinstance(error, ClientResponseError):
                status = error.status
            if status is not None and status >= HTTPStatus.BAD_REQUEST:
                statuses.append(status)
            logger.debug(
                "A second request to %s brought no data: %s, status %s",
                URL(self._url).origin(),
                type(error).__name__,
                status,
            )
            raise

    async def _send(self) -> ClientResponse | httpx.Response:
        """Sends the request, and again in full when its 304 is for other data."""
        self._check_entry_target(self._url)
        response = await self._send_once()
        sent = self._sent_validators
        if sent is None or not _is_not_modified(response) or _is_for(sent, response.headers):
            return response
        logger.info(
            "%s answered 304 with an ETag or a Last-Modified of other data than was fetched "
            "before: fetching it in full",
            redact_url(self._url),
        )
        if isinstance(response, ClientResponse):
            response.release()
        self._validators_to_send = None
        return await self._send_once()

    async def _send_once(self) -> ClientResponse | httpx.Response:
        session = self._opened_session
        if isinstance(session, httpx.AsyncClient):
            data = self._http_config.data
            # httpx takes form fields as data= and a raw body (a callback's
            # report) as content=
            body = {"data": data} if isinstance(data, Mapping) else {"content": data}
            conditional = self._next_conditional_headers()
            if conditional:
                # the client's own headers, the entry's, go too
                body["headers"] = conditional
            # streamed, so that _process_ can stop reading at the size limit
            request = session.build_request(
                self._http_config.method.value.upper(), self._url, **body
            )
            guard = self._entry_guard
            opened: list[Any] = []
            request.extensions["trace"] = _note_opened(
                opened, None if guard is None else _connect_check(guard, request)
            )
            try:
                result = await session.send(request, stream=self._http_config.process_data)
            except BaseException:
                # httpcore closes a connection that fails, but not one cancelled in its TLS
                # handshake
                for stream in opened:
                    await stream.aclose()
                raise
            self._hear()
            if self._sent_validators is not None and _is_not_modified(result):
                # not an error, which httpx would raise for it as for any status that is not a
                # success; there is no body to read
                await result.aclose()
                return result
            if result.is_error:
                await result.aclose()
            result.raise_for_status()
            return result
        response = self._aiohttp_response = await self._aiohttp_fetch()
        response.raise_for_status()
        if self._is_conditional and self._sent_validators is None and _is_not_modified(response):
            # it brings no data, and its validators would keep that for good
            response.release()
            raise ClientResponseError(
                response.request_info,
                response.history,
                status=response.status,
                message="Not Modified, to a request without validators",
                headers=response.headers,
            )
        return response

    async def _aiohttp_fetch(self) -> ClientResponse:
        """Sends the request with aiohttp, following redirects as aiohttp does.

        Except that the entry's headers go only to the entry URL's origin: from the first hop to
        another origin on, none is sent. With OPAL_DATA_UPDATE_ALLOWED_HOSTS set, a redirect to a
        host it does not list is not followed. With an entry guard, neither is one the guard
        refuses, and, but through a proxy, the address each request connects to is checked: an
        IP address as written, a host name as it resolves.

        aiohttp would drop only Authorization and Cookie there. The headers of a conditional
        request go only to the URL that its validators came from.
        """
        method = self._http_config.method
        data = self._http_config.data
        headers = self._http_config.headers or {}
        url = URL(self._url)
        origin = url.origin()
        self._redirected_to = None
        for _ in range(_MAX_REDIRECTS + 1):
            http_method = self.match_http_method_from_type(self._opened_session, method)
            proxy_options = await env_proxy_options(
                url, {**headers, **self._next_conditional_headers()}
            )
            direct = proxy_options["proxy"] is None
            if self._resolver is not None:
                self._resolver.checking = direct
            if direct:
                await self._check_ip_address(url)
            # an aiohttp session's request methods return a ClientResponse
            response = cast(
                "ClientResponse",
                await http_method(
                    url,
                    data=data,
                    allow_redirects=False,
                    **proxy_options,
                    **self._ssl_context_kwargs,
                ),
            )
            self._hear()
            location = response.headers.get("Location")
            if response.status not in _REDIRECT_STATUSES or location is None:
                return response
            response.release()
            # as aiohttp: 303 (but for HEAD), and 301/302 after a POST, go on as GET
            if (response.status == HTTPStatus.SEE_OTHER and method != HttpMethods.HEAD) or (
                response.status in (301, 302) and method == HttpMethods.POST
            ):
                method, data = HttpMethods.GET, None
            url = url.join(URL(location))
            refusal = refused_host(str(url))
            if refusal is None and self._entry_guard is not None:
                refusal = self._entry_guard.refused_url(str(url))
            if refusal is not None:
                msg = f"redirect to {redact_url(str(url))} not followed: {refusal}"
                raise FetchTargetRefusedError(msg)
            self._redirected_to = str(url)
            if url.origin() != origin:
                headers = {}
        raise TooManyRedirects(
            response.request_info,
            response.history,
            message=f"more than {_MAX_REDIRECTS} redirects",
        )

    @staticmethod
    def match_http_method_from_type(
        session: ClientSession | httpx.AsyncClient, method_type: HttpMethods
    ) -> Callable[..., Any]:
        """The session's request method for ``method_type``, e.g. ``session.get``."""
        return getattr(session, method_type.value)

    @staticmethod
    def _decode_body(res: ClientResponse | httpx.Response, body: bytes, *, is_json: bool) -> object:
        """Decodes a body read by read_limited_body as the client's own json() and text() would."""
        if isinstance(res, httpx.Response):
            if is_json:
                return json.loads(body)
            return body.decode(res.charset_encoding or "utf-8", errors="replace")
        if is_json:
            return decode_aiohttp_json(res, body)
        return body.decode(aiohttp_body_encoding(res))

    async def _read_body(self, res: ClientResponse | httpx.Response) -> bytes:
        limit = opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES
        self._reading = res
        try:
            return await read_limited_body(res, self._url, limit, on_chunk=self._hear)
        finally:
            self._reading = None

    async def _response_to_data(
        self, res: ClientResponse | httpx.Response, *, is_json: bool
    ) -> object:
        read, self._body = self._body, None
        try:
            if isinstance(read, BaseException):
                raise read
            body = await self._read_body(res) if read is None else read
        except FetchedResponseTooLargeError as e:
            logger.warning("%s", e)
            raise
        warn_at = opal_common_config.HTTP_FETCHER_WARN_RESPONSE_BYTES
        if warn_at > 0 and len(body) > warn_at:
            logger.warning(
                "The response from %s is %d bytes, more than "
                "OPAL_HTTP_FETCHER_WARN_RESPONSE_BYTES (%d bytes): a policy store "
                "can run out of memory storing that much data",
                redact_url(self._url),
                len(body),
                warn_at,
            )
        return self._decode_body(res, body, is_json=is_json)

    @override
    async def _process_(self, data: ClientResponse | httpx.Response | _Processed) -> object:
        if isinstance(data, _Processed):
            return data.data

        # do not process data when the http response is an error
        if is_http_error_response(data):
            return data

        if self._is_conditional:
            return await self._process_conditional(data)

        # if we are asked to process the data before we return it
        if self._http_config.process_data:
            return await self._response_to_data(data, is_json=self._http_config.is_json)
        # return raw result
        return data

    async def _process_conditional(
        self, response: ClientResponse | httpx.Response
    ) -> ValidatedData | NotModified:
        """The data of a conditional fetch with its validators, or NotModified for a 304."""
        received = _received_validators(response.headers, self._redirected_to)
        sent = self._sent_validators
        if sent is None or not _is_not_modified(response):
            data = await self._response_to_data(response, is_json=self._http_config.is_json)
            return ValidatedData(data=data, validators=received)
        if isinstance(response, ClientResponse):
            response.release()
        # a 304 may leave out a validator that did not change
        return NotModified(
            validators=CacheValidators(
                etag=received.etag or sent.etag,
                last_modified=received.last_modified or sent.last_modified,
                url=sent.url,
            )
        )
