"""Simple HTTP get data fetcher using requests supports."""

import codecs
import json
import re
from enum import Enum
from typing import Any, AsyncIterator, ClassVar, Optional, Set, Union

import httpx
from aiohttp import ClientResponse, ClientSession, ClientTimeout, ContentTypeError
from opal_common.config import opal_common_config
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.logger import get_logger
from opal_common.http_utils import is_http_error_response, redact_url
from opal_common.security.sslcontext import get_custom_ssl_context
from pydantic import ConfigDict, field_validator

logger = get_logger("http_fetch_provider")

# aiohttp's test for a JSON content type (ClientResponse.json)
_JSON_CONTENT_TYPE = re.compile(r"^application/(?:[\w.+-]+?\+)?json")
_READ_CHUNK_BYTES = 64 * 1024


class FetchedResponseTooLargeError(Exception):
    """A fetched response is larger than
    OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES."""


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
            self._session = ClientSession(
                headers=headers,
                raise_for_status=True,
                timeout=ClientTimeout(total=timeout),
                trust_env=True,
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
        http_method = self.match_http_method_from_type(
            self._session, self._event.config.method
        )
        if self._event.config.data is not None:
            result: Union[ClientResponse, httpx.Response] = await http_method(
                self._url, data=self._event.config.data, **self._ssl_context_kwargs
            )
        else:
            result = await http_method(self._url, **self._ssl_context_kwargs)
        result.raise_for_status()
        return result

    @staticmethod
    def match_http_method_from_type(
        session: Union[ClientSession, httpx.AsyncClient], method_type: HttpMethods
    ):
        return getattr(session, method_type.value)

    def _refuse_response(self, size: str, limit: int):
        logger.warning(
            "Refused the response from %s: %s, more than "
            "OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES (%d bytes)",
            redact_url(self._url),
            size,
            limit,
        )
        raise FetchedResponseTooLargeError(
            f"the response from {redact_url(self._url)} is larger than "
            f"OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES ({limit} bytes)"
        )

    async def _read_body(self, res: Union[ClientResponse, httpx.Response]) -> bytes:
        """Reads the decompressed body, refusing it past the size limit."""
        limit = opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES
        declared = res.headers.get("Content-Length", "")
        if limit > 0 and declared.isdigit() and int(declared) > limit:
            self._refuse_response(f"Content-Length {declared}", limit)
        chunks: AsyncIterator[bytes] = (
            res.aiter_bytes()
            if isinstance(res, httpx.Response)
            else res.content.iter_chunked(_READ_CHUNK_BYTES)
        )
        body = bytearray()
        async for chunk in chunks:
            body += chunk
            if limit > 0 and len(body) > limit:
                self._refuse_response(f"over {limit} bytes", limit)
        return bytes(body)

    @staticmethod
    def _aiohttp_encoding(res: ClientResponse) -> str:
        # as ClientResponse.get_encoding: the charset if known, else utf-8
        if res.charset:
            try:
                return codecs.lookup(res.charset).name
            except LookupError:
                pass
        return "utf-8"

    @classmethod
    def _decode_body(
        cls, res: Union[ClientResponse, httpx.Response], body: bytes, *, is_json: bool
    ) -> Any:
        """Decodes a body read by _read_body as the client's own json() and
        text() would."""
        if isinstance(res, httpx.Response):
            if is_json:
                return json.loads(body)
            return body.decode(res.charset_encoding or "utf-8", errors="replace")
        if not is_json:
            return body.decode(cls._aiohttp_encoding(res))
        content_type = res.headers.get("Content-Type", "").lower()
        if not _JSON_CONTENT_TYPE.match(content_type):
            raise ContentTypeError(
                res.request_info,
                res.history,
                status=res.status,
                message=f"Attempt to decode JSON with unexpected mimetype: {content_type}",
                headers=res.headers,
            )
        stripped = body.strip()
        if not stripped:
            return None
        return json.loads(stripped.decode(cls._aiohttp_encoding(res)))

    async def _response_to_data(
        self, res: Union[ClientResponse, httpx.Response], *, is_json: bool
    ) -> Any:
        try:
            body = await self._read_body(res)
        finally:
            if isinstance(res, httpx.Response):
                await res.aclose()
            else:
                res.release()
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
