"""Simple HTTP get data fetcher using requests supports."""

import asyncio
import ipaddress
import json
import socket
import ssl
from collections.abc import Mapping
from enum import Enum
from typing import Any, Awaitable, Callable, ClassVar, Dict, List, Optional, Set, Union

import httpx
from aiohttp import (
    ClientConnectorCertificateError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    TCPConnector,
    TooManyRedirects,
)
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.helpers import get_env_proxy_for_url
from aiohttp.resolver import DefaultResolver
from opal_common.config import opal_common_config
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.fetch_targets import (
    EntryFetchGuard,
    FetchTargetRefusedError,
    refused_host,
)
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    aiohttp_body_encoding,
    certificate_failure,
    decode_aiohttp_json,
    is_http_error_response,
    read_limited_body,
    redact_url,
)
from opal_common.security.sslcontext import get_custom_ssl_context
from pydantic import ConfigDict, field_validator
from yarl import URL

logger = get_logger("http_fetch_provider")


def _env_proxy(url: URL) -> dict:
    """The proxy the environment (HTTP_PROXY, HTTPS_PROXY, NO_PROXY) gives a
    URL, as aiohttp's trust_env would, without trust_env's ~/.netrc lookup for
    the URL's own host."""
    try:
        proxy, proxy_auth = get_env_proxy_for_url(url)
    except LookupError:
        return {}
    return {"proxy": proxy, "proxy_auth": proxy_auth}


_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# aiohttp's default
_MAX_REDIRECTS = 10


class _CheckedResolver(AbstractResolver):
    """aiohttp's default resolver, refusing a host name that resolves to an
    address the entry guard refuses, before aiohttp connects to any of them.

    aiohttp resolves no IP address (HttpFetchProvider checks those before
    each request), and, for a request through a proxy, only the proxy's name:
    ``checking`` is off for such a request, as the proxy resolves the entry's
    host.
    """

    def __init__(self, guard: EntryFetchGuard) -> None:
        self._resolver = DefaultResolver()
        self._guard = guard
        self.checking = True

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> List[ResolveResult]:
        found = await self._resolver.resolve(host, port, family)
        if self.checking:
            refusal = await self._guard.refused_addresses(
                host, port, [entry["host"] for entry in found]
            )
            if refusal is not None:
                raise FetchTargetRefusedError(refusal)
        return found

    async def close(self) -> None:
        await self._resolver.close()


async def _check_resolved(guard: EntryFetchGuard, host: str, port: int) -> None:
    """Refuse ``host`` when what it resolves to now is refused by ``guard``.

    A name that does not resolve is left to the connection, which fails.
    """
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except OSError, UnicodeError:
        return
    refusal = await guard.refused_addresses(
        host, port, [str(info[4][0]) for info in infos]
    )
    if refusal is not None:
        raise FetchTargetRefusedError(refusal)


def _connect_check(
    guard: EntryFetchGuard, request: httpx.Request
) -> Callable[[str, Dict[str, Any]], Awaitable[None]]:
    """An httpcore trace hook for ``request`` that refuses a connection to an
    address ``guard`` refuses, before the request is sent.

    The host name is resolved and checked before connecting, and the address
    connected to is checked once connected, as the connection resolves the
    name again. A connection to a proxy is not checked: the proxy resolves
    the entry's host.
    """
    target = request.url.raw_host.decode("ascii")
    direct = False

    async def trace(event: str, info: Dict[str, Any]) -> None:
        nonlocal direct
        if event == "connection.connect_tcp.started":
            direct = info["host"] == target
            if direct:
                await _check_resolved(guard, info["host"], info["port"])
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


class HttpMethods(Enum):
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
    _redacted_repr_fields: ClassVar[Set[str]] = {"headers", "data"}

    model_config = ConfigDict(use_enum_values=True)

    headers: Optional[dict] = None
    is_json: bool = True
    process_data: bool = True
    method: HttpMethods = HttpMethods.GET
    data: Any = None

    @field_validator("method")
    @classmethod
    def force_enum(cls, v):
        if isinstance(v, str):
            return HttpMethods(v)
        if isinstance(v, HttpMethods):
            return v
        raise ValueError(f"invalid value: {v}")


class HttpFetchEvent(FetchEvent):
    fetcher: str = "HttpFetchProvider"
    config: Optional[HttpFetcherConfig] = None


class HttpFetchProvider(BaseFetchProvider):
    def __init__(self, event: HttpFetchEvent) -> None:
        self._event: HttpFetchEvent
        if event.config is None:
            event.config = HttpFetcherConfig()
        super().__init__(event)
        self._session = None
        self._resolver: Optional[_CheckedResolver] = None
        self._custom_ssl_context = get_custom_ssl_context()
        self._ssl_context_kwargs = (
            {"ssl": self._custom_ssl_context}
            if self._custom_ssl_context is not None
            else {}
        )

    def parse_event(self, event: FetchEvent) -> HttpFetchEvent:
        return HttpFetchEvent(
            **event.model_dump(exclude={"config"}), config=event.config
        )

    async def __aenter__(self):
        headers = {}
        timeout = opal_common_config.HTTP_FETCHER_TIMEOUT
        if self._event.config.headers is not None:
            headers = self._event.config.headers
        if opal_common_config.HTTP_FETCHER_PROVIDER_CLIENT == "httpx":
            # httpx takes the ssl context per client, not per request
            verify = (
                {"verify": self._custom_ssl_context} if self._custom_ssl_context else {}
            )
            self._session = httpx.AsyncClient(
                headers=headers, timeout=timeout, trust_env=True, **verify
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

    async def __aexit__(self, exc_type=None, exc_val=None, tb=None):
        await self._session.__aexit__(exc_type, exc_val, tb)
        if self._resolver is not None:
            await self._resolver.close()

    async def _fetch_(self):
        logger.debug(f"{self.__class__.__name__} fetching from {redact_url(self._url)}")
        try:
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
        """With an entry guard, refuse ``url`` when it names an IP address the
        guard refuses to connect to on its port: aiohttp connects to an IP
        address without asking the resolver. aiohttp takes any host with a
        colon for an IPv6 address, so the guard checks each such host, and
        refuses one that ipaddress cannot read."""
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
        """With an entry guard, refuse ``url`` when the guard refuses it as
        written."""
        if self._entry_guard is None:
            return
        refusal = self._entry_guard.refused_url(url)
        if refusal is not None:
            raise FetchTargetRefusedError(refusal)

    async def _send(self):
        self._check_entry_target(self._url)
        if isinstance(self._session, httpx.AsyncClient):
            data = self._event.config.data
            # httpx takes form fields as data= and a raw body (a callback's
            # report) as content=
            body = {"data": data} if isinstance(data, Mapping) else {"content": data}
            # streamed, so that _process_ can stop reading at the size limit
            request = self._session.build_request(
                self._event.config.method.value.upper(), self._url, **body
            )
            if self._entry_guard is not None:
                request.extensions["trace"] = _connect_check(self._entry_guard, request)
            result = await self._session.send(
                request, stream=self._event.config.process_data
            )
            if result.is_error:
                await result.aclose()
            result.raise_for_status()
            return result
        result = await self._aiohttp_fetch()
        result.raise_for_status()
        return result

    async def _aiohttp_fetch(self) -> ClientResponse:
        """Sends the request with aiohttp, following redirects as aiohttp
        does, except that the entry's headers go only to the entry URL's
        origin: from the first hop to another origin on, none is sent. With
        OPAL_DATA_UPDATE_ALLOWED_HOSTS set, a redirect to a host it does not
        list is not followed. With an entry guard, neither is one the guard
        refuses, and, but through a proxy, the address each request connects
        to is checked: an IP address as written, a host name as it resolves.

        aiohttp would drop only Authorization and Cookie there.
        """
        method = self._event.config.method
        data = self._event.config.data
        headers = self._event.config.headers or {}
        url = URL(self._url)
        origin = url.origin()
        for _ in range(_MAX_REDIRECTS + 1):
            http_method = self.match_http_method_from_type(self._session, method)
            proxy = _env_proxy(url)
            if self._resolver is not None:
                self._resolver.checking = not proxy
            if not proxy:
                await self._check_ip_address(url)
            response = await http_method(
                url,
                headers=headers,
                data=data,
                allow_redirects=False,
                **proxy,
                **self._ssl_context_kwargs,
            )
            location = response.headers.get("Location")
            if response.status not in _REDIRECT_STATUSES or location is None:
                return response
            response.release()
            # as aiohttp: 303 (but for HEAD), and 301/302 after a POST, go on as GET
            if (response.status == 303 and method != HttpMethods.HEAD) or (
                response.status in (301, 302) and method == HttpMethods.POST
            ):
                method, data = HttpMethods.GET, None
            url = url.join(URL(location))
            refusal = refused_host(str(url))
            if refusal is None and self._entry_guard is not None:
                refusal = self._entry_guard.refused_url(str(url))
            if refusal is not None:
                raise FetchTargetRefusedError(
                    f"redirect to {redact_url(str(url))} not followed: {refusal}"
                )
            if url.origin() != origin:
                headers = {}
        raise TooManyRedirects(
            response.request_info,
            response.history,
            message=f"more than {_MAX_REDIRECTS} redirects",
        )

    @staticmethod
    def match_http_method_from_type(
        session: Union[ClientSession, httpx.AsyncClient], method_type: HttpMethods
    ):
        return getattr(session, method_type.value)

    @staticmethod
    def _decode_body(
        res: Union[ClientResponse, httpx.Response], body: bytes, *, is_json: bool
    ) -> Any:
        """Decodes a body read by read_limited_body as the client's own json()
        and text() would."""
        if isinstance(res, httpx.Response):
            if is_json:
                return json.loads(body)
            return body.decode(res.charset_encoding or "utf-8", errors="replace")
        if is_json:
            return decode_aiohttp_json(res, body)
        return body.decode(aiohttp_body_encoding(res))

    async def _response_to_data(
        self, res: Union[ClientResponse, httpx.Response], *, is_json: bool
    ) -> Any:
        limit = opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES
        try:
            body = await read_limited_body(res, self._url, limit)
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

    async def _process_(self, res: Union[ClientResponse, httpx.Response]):
        # do not process data when the http response is an error
        if is_http_error_response(res):
            return res

        # if we are asked to process the data before we return it
        if self._event.config.process_data:
            data = await self._response_to_data(res, is_json=self._event.config.is_json)
            return data
        # return raw result
        else:
            return res
