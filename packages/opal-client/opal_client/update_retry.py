"""Whether a failed policy or data update is tried again.

The updaters try again what is still failing after the attempts of
OPAL_POLICY_UPDATER_CONN_RETRY or OPAL_DATA_UPDATER_CONN_RETRY: nothing else would bring
an update that was sent once.
"""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp
import httpx
from fastapi import HTTPException
from opal_common.fetcher.fetch_targets import FetchTargetRefusedError
from opal_common.fetcher.fetcher_register import (
    InvalidFetcherConfigError,
    NoMatchingFetchProviderError,
)
from opal_common.http_utils import (
    FetchCertificateError,
    FetchedResponseTooLargeError,
    UnexpectedStatusError,
)
from tenacity import RetryError

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterator

#: The client errors that say "later", not "never".
_TRANSIENT_CLIENT_ERRORS = (
    HTTPStatus.REQUEST_TIMEOUT,
    HTTPStatus.TOO_EARLY,
    HTTPStatus.TOO_MANY_REQUESTS,
)

#: Fetches this client refuses to make, or to take the answer of.
_REFUSED_FETCHES = (
    FetchTargetRefusedError,
    FetchCertificateError,
    FetchedResponseTooLargeError,
    NoMatchingFetchProviderError,
    InvalidFetcherConfigError,
    aiohttp.InvalidURL,
)

#: No request was sent.
_NOT_CONNECTED = (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)


def retry_may_help(error: BaseException) -> bool:
    """Whether the fetch that failed with ``error`` may succeed later, as it is.

    Not one that this client refused, nor one the server answered with a 4xx status, unless
    the status asks to come back later (408, 425, 429).
    """
    for cause in _causes(error):
        if isinstance(cause, _REFUSED_FETCHES):
            return False
        status = _http_status(cause)
        if (
            status is not None
            and HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
        ):
            return status in _TRANSIENT_CLIENT_ERRORS
    return True


def store_may_recover(error: BaseException) -> bool:
    """Whether the write that failed with ``error`` may succeed later, as it is.

    It may when the policy store was not reached, or said it cannot serve the request now. A
    write the store refused would be refused again.
    """
    for cause in _causes(error):
        status = _http_status(cause)
        if status is not None:
            return status in _TRANSIENT_CLIENT_ERRORS or status >= HTTPStatus.INTERNAL_SERVER_ERROR
        if isinstance(cause, (aiohttp.ClientError, OSError)):
            return True
    return False


def store_may_have_it(error: BaseException) -> bool:
    """Whether the policy store may have taken the write that failed with ``error``.

    It may when the request was sent and no answer came.
    """
    causes = tuple(_causes(error))
    return any(isinstance(cause, (aiohttp.ClientError, OSError)) for cause in causes) and not any(
        _http_status(cause) is not None or isinstance(cause, _NOT_CONNECTED) for cause in causes
    )


def is_patch_before_its_data(error: BaseException) -> bool:
    """Whether the policy store answered a patch of data that it lacks what the patch changes.

    ``error`` is the one of that answer, or of several attempts whose last one got it.
    """
    answer = error.last_attempt.exception() if isinstance(error, RetryError) else error
    return isinstance(answer, UnexpectedStatusError) and answer.status == HTTPStatus.NOT_FOUND


def _causes(error: BaseException) -> Iterator[BaseException]:
    """``error``, the error it was raised from, and so on."""
    cause: BaseException | None = error
    while cause is not None:
        yield cause
        cause = cause.__cause__


def _http_status(error: BaseException) -> int | None:
    """The status of the answer ``error`` was raised for, if it was raised for one."""
    if isinstance(error, (aiohttp.ClientResponseError, UnexpectedStatusError)):
        return error.status
    if isinstance(error, HTTPException):
        return error.status_code
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    return None


async def run_to_end(writes: Coroutine[Any, Any, None]) -> None:
    """Awaits ``writes``, and when the caller is cancelled, still lets them end first.

    When the caller is cancelled once more, they are cancelled too.
    """
    task = asyncio.create_task(writes)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.wait({task})
        finally:
            task.cancel()
        raise
