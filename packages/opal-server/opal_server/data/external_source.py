"""How GET /data/config answers a caller when the data config is at an external
source (``OPAL_DATA_CONFIG_SOURCES.external_source_url``).

By default (``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`` on) the server fetches
the config itself, with the caller's token in an ``Authorization: Bearer``
header, and serves it: the token never goes into a URL that proxies and
access logs on the way record. The request comes from the server, so the
external source must be reachable from it and read the header. With the
setting off, the caller is redirected there, its token in the URL's
``token`` query parameter, which the external source reads.

The server reads the source's answer under
``OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES``, as the client reads it with the
setting off. The limit bounds each answer on its own: each GET /data/config
makes one such read.
"""

import asyncio
from typing import NoReturn, Optional, Union

import aiohttp
from fastapi import HTTPException, status
from fastapi.responses import RedirectResponse
from opal_common.config import opal_common_config
from opal_common.http_utils import (
    FetchedResponseTooLargeError,
    read_limited_body,
    redact_sensitive_text,
    redact_url,
)
from opal_common.logger import logger
from opal_common.schemas.data import DataSourceConfig
from opal_common.urls import set_url_query_param
from opal_server.config import opal_server_config
from pydantic import ValidationError

# How long the server waits for the external source's answer.
EXTERNAL_SOURCE_TIMEOUT_SECONDS = 30


async def external_source_answer(
    url: str, token: Optional[str]
) -> Union[RedirectResponse, DataSourceConfig]:
    """The answer to a caller whose data config is at ``url``: the config
    the server fetched from it, or, with
    ``OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH`` off, a redirect there.

    Args:
        url: the external source's URL.
        token: the caller's bearer token; None when it sent none, which only
            authentication off allows.

    Raises:
        HTTPException: 502, when the server fetches the config itself and
            cannot get a data config from the external source.
    """
    if opal_server_config.DATA_CONFIG_EXTERNAL_SOURCE_FETCH:
        return await _fetch(url, token)
    logger.info(
        "Source configuration is available at '{url}', redirecting the client there",
        url=redact_url(url),
    )
    if token is None:
        return RedirectResponse(url=url)
    return RedirectResponse(url=set_url_query_param(url, "token", token))


async def _fetch(url: str, token: Optional[str]) -> DataSourceConfig:
    """GET the data config at ``url`` with ``token`` as a bearer token.

    No redirect is followed: one would take the token to wherever it
    points. The answer is read up to ``OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES``,
    counted after decompression: a ``Content-Length`` over it is refused
    before the body is read, and a body that grows past it is refused there,
    its connection closed.
    """
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    timeout = aiohttp.ClientTimeout(total=EXTERNAL_SOURCE_TIMEOUT_SECONDS)
    limit = opal_common_config.HTTP_FETCHER_MAX_RESPONSE_BYTES
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url, headers=headers, allow_redirects=False
            ) as response:
                if response.status != status.HTTP_200_OK:
                    _fail(url, f"the external source answered {response.status}")
                try:
                    body = await read_limited_body(response, url, limit)
                except FetchedResponseTooLargeError:
                    _fail(
                        str(response.url.origin()),
                        "the external source's answer is larger than "
                        f"OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES ({limit} bytes)",
                    )
    except asyncio.TimeoutError:
        _fail(
            url,
            "the external source could not be reached",
            f"no answer within {EXTERNAL_SOURCE_TIMEOUT_SECONDS:g} s",
        )
    except (aiohttp.ClientError, ValueError) as error:
        # A ValueError is aiohttp refusing the request itself, such as a URL
        # with credentials beside the Authorization header. Any other error
        # is not about the request, and is left to propagate.
        _fail(
            url,
            "the external source could not be reached",
            f"{type(error).__name__}: {_without(str(error), url, token)}",
        )
    try:
        return DataSourceConfig.model_validate_json(body)
    except ValidationError as error:
        _fail(
            url,
            f"the external source's answer is not a data source config "
            f"({error.error_count()} errors)",
        )


def _without(text: str, url: str, token: Optional[str]) -> str:
    """``text`` with ``url``'s credentials and the caller's ``token``
    masked."""
    text = redact_sensitive_text(text, url)
    return text if not token else text.replace(token, "***")


def _fail(url: str, reason: str, detail: Optional[str] = None) -> NoReturn:
    """Log the failure, with ``detail`` when there is one, and answer the
    caller 502 with ``reason`` alone.

    ``detail`` (an error's type and message) is for the server's log: the
    caller learns only that the source could not be reached.
    """
    logger.warning(
        "Fetching the external data config from {url} failed: {reason}{detail}",
        url=redact_url(url),
        reason=reason,
        detail=f" ({detail})" if detail else "",
    )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"Could not get the data config: {reason}",
    )
