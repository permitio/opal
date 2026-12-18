"""Simple HTTP get data fetcher using requests supports."""

import json
from enum import Enum
from typing import Any, ClassVar, Optional, Set, Union

import httpx
from aiohttp import ClientResponse, ClientSession, ClientTimeout, TooManyRedirects
from aiohttp.helpers import get_env_proxy_for_url
from opal_common.config import opal_common_config
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.fetch_targets import refused_host
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    aiohttp_body_encoding,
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
            self._session = ClientSession(
                raise_for_status=True,
                timeout=ClientTimeout(total=timeout),
            )
        self._session = await self._session.__aenter__()
        return self

    async def __aexit__(self, exc_type=None, exc_val=None, tb=None):
        await self._session.__aexit__(exc_type, exc_val, tb)

    async def _fetch_(self):
        logger.debug(f"{self.__class__.__name__} fetching from {redact_url(self._url)}")
        if isinstance(self._session, httpx.AsyncClient):
            # streamed, so that _process_ can stop reading at the size limit
            request = self._session.build_request(
                self._event.config.method.value.upper(),
                self._url,
                data=self._event.config.data,
            )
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
        list is not followed.

        aiohttp would drop only Authorization and Cookie there.
        """
        method = self._event.config.method
        data = self._event.config.data
        headers = self._event.config.headers or {}
        url = URL(self._url)
        origin = url.origin()
        for _ in range(_MAX_REDIRECTS + 1):
            http_method = self.match_http_method_from_type(self._session, method)
            response = await http_method(
                url,
                headers=headers,
                data=data,
                allow_redirects=False,
                **_env_proxy(url),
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
            if refusal is not None:
                logger.warning(
                    "Not following a redirect from %s to %s: %s",
                    redact_url(self._url),
                    redact_url(str(url)),
                    refusal,
                )
                raise ValueError(f"redirect not followed: {refusal}")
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
