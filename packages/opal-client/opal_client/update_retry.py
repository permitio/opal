"""When a failed policy or data update is tried again, and whether it is.

The updaters try again what is still failing after the attempts of
OPAL_POLICY_UPDATER_CONN_RETRY or OPAL_DATA_UPDATER_CONN_RETRY: nothing else would bring
an update that was sent once.
"""

import asyncio
import random
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp
import httpx
from fastapi import HTTPException
from opal_common.fetcher.fetch_targets import FetchTargetRefusedError
from opal_common.fetcher.fetcher_register import NoMatchingFetchProviderError
from opal_common.http_utils import (
    FetchCertificateError,
    FetchedResponseTooLargeError,
    UnexpectedStatusError,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterator

#: The longest wait before the first retry. Each next one may be twice as long.
FIRST_RETRY_WAIT_SECONDS = 15
#: The longest wait before any retry.
MAX_RETRY_WAIT_SECONDS = 120

# more doublings than it takes to reach the longest wait, and few enough for a float
_MAX_DOUBLINGS = 10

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
    aiohttp.InvalidURL,
)


def retry_wait(retries: int) -> float:
    """How many seconds to wait before the next attempt, after ``retries`` retries that failed.

    It is random, so that the clients a server or a data source failed together do not all
    ask again together.
    """
    longest = min(
        MAX_RETRY_WAIT_SECONDS, FIRST_RETRY_WAIT_SECONDS * 2 ** min(retries, _MAX_DOUBLINGS)
    )
    return random.uniform(longest / 2, longest)  # noqa: S311  # jitter, not cryptography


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


async def run_to_end(writes: Coroutine[Any, Any, None], longest_wait: float | None = None) -> None:
    """Awaits ``writes``, and when the caller is cancelled, still lets them end first.

    Args:
        writes: What to await.
        longest_wait: How many seconds they get to end in then, before they are cancelled too.
            None for as long as they take.
    """
    task = asyncio.create_task(writes)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task}, timeout=longest_wait)
        task.cancel()
        await asyncio.wait({task})
        raise
