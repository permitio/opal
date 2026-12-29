"""When a failed policy or data update gets no other attempt.

A fetch that the client refused, or that the source answered with a 4xx, would end the same
way again, except for the statuses that ask for patience (408, 425 and 429). A write is tried
again only when the policy store was not reached, or was busy: one it refused would be
refused again. When only the answer was lost, the store may have taken the write.
"""

from collections.abc import Callable
from unittest.mock import Mock

import aiohttp
import httpx
import pytest
from opal_client.data.fetcher import DataFetcher
from opal_client.policy_store.opa_client import OAuthTokenError
from opal_client.update_retry import (
    is_patch_before_its_data,
    retry_may_help,
    store_may_have_it,
    store_may_recover,
)
from opal_common.fetcher.fetch_targets import FetchTargetRefusedError
from opal_common.fetcher.fetcher_register import NoMatchingFetchProviderError
from opal_common.http_utils import (
    FetchCertificateError,
    FetchedResponseTooLargeError,
    UnexpectedStatusError,
)
from opal_common.tests.redaction_fixtures import response_error
from tenacity import RetryError, retry, stop_after_attempt


def _aiohttp_status(status: int) -> aiohttp.ClientResponseError:
    return response_error({}, status=status)


def _httpx_status(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://data.example/users")
    return httpx.HTTPStatusError(
        "failed", request=request, response=httpx.Response(status, request=request)
    )


def _unexpected_status(status: int) -> UnexpectedStatusError:
    return UnexpectedStatusError("unexpected status", status)


def _raised_from(cause: Exception) -> Exception:
    error = Exception("Failed to fetch data for entry")
    error.__cause__ = cause
    return error


def _after_the_stores_attempts(cause: Exception) -> RetryError:
    """``cause`` as the policy store clients' methods raise it, after their own attempts."""

    @retry(stop=stop_after_attempt(1))
    def write() -> None:
        raise cause

    with pytest.raises(RetryError) as raised:
        write()
    return raised.value


@pytest.mark.parametrize("make_error", [_aiohttp_status, _httpx_status, _unexpected_status])
@pytest.mark.parametrize(
    ("status", "helps"),
    [
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (408, True),
        (410, False),
        (425, True),
        (429, True),
        (500, True),
        (502, True),
        (503, True),
    ],
)
def test_a_status_decides_whether_a_fetch_is_made_again(
    make_error: Callable[[int], Exception], status: int, *, helps: bool
) -> None:
    error = make_error(status)

    assert retry_may_help(error) is helps
    assert retry_may_help(_raised_from(error)) is helps


@pytest.mark.parametrize(
    "error",
    [
        FetchTargetRefusedError("host resolves to 127.0.0.1"),
        FetchCertificateError("self-signed certificate"),
        FetchedResponseTooLargeError("over the limit"),
        NoMatchingFetchProviderError("no such provider"),
        aiohttp.InvalidURL("not a url"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_a_refused_fetch_is_not_made_again(error: Exception) -> None:
    assert not retry_may_help(error)
    assert not retry_may_help(_raised_from(error))


@pytest.mark.asyncio
async def test_a_fetch_whose_config_is_not_valid_is_not_made_again() -> None:
    async with DataFetcher(one_attempt=True) as fetcher:
        with pytest.raises(Exception, match="headers") as raised:
            await fetcher.handle_url(
                "https://data.example/users", config={"headers": "Bearer abc"}, data=None
            )

    assert not retry_may_help(raised.value)
    assert "Bearer abc" not in str(raised.value)


@pytest.mark.parametrize(
    "error",
    [TimeoutError(), aiohttp.ClientConnectionError(), OSError("no route"), LookupError("no table")],
    ids=lambda error: type(error).__name__,
)
def test_any_other_failed_fetch_is_made_again(error: Exception) -> None:
    assert retry_may_help(error)
    assert retry_may_help(_raised_from(error))


@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientConnectionError(),
        TimeoutError(),
        _unexpected_status(429),
        _unexpected_status(500),
        _unexpected_status(503),
    ],
    ids=["not-reached", "timeout", "429", "500", "503"],
)
def test_a_write_the_store_did_not_take_is_tried_again(error: Exception) -> None:
    assert store_may_recover(error)
    assert store_may_recover(_after_the_stores_attempts(error))


@pytest.mark.parametrize(
    "error",
    [
        *(_unexpected_status(status) for status in (400, 401, 403, 404, 409, 413, 422)),
        ValueError("not a list"),
        RuntimeError(),
    ],
    ids=["400", "401", "403", "404", "409", "413", "422", "ValueError", "RuntimeError"],
)
def test_a_write_the_store_refused_is_not_tried_again(error: Exception) -> None:
    assert not store_may_recover(error)
    assert not store_may_recover(_after_the_stores_attempts(error))


@pytest.mark.parametrize(
    ("error", "may_have_it"),
    [
        (aiohttp.ServerDisconnectedError(), True),
        (aiohttp.SocketTimeoutError(), True),
        (TimeoutError(), True),
        (ConnectionResetError(), True),
        # no request was sent
        (aiohttp.ClientConnectorError(Mock(), ConnectionRefusedError()), False),
        (aiohttp.ConnectionTimeoutError(), False),
        # the store answered
        (_unexpected_status(503), False),
        (_unexpected_status(400), False),
        (_aiohttp_status(500), False),
        # the request was never made
        (ValueError("not a list"), False),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_the_store_may_have_a_write_whose_answer_was_lost(
    error: Exception, *, may_have_it: bool
) -> None:
    assert store_may_have_it(error) is may_have_it
    assert store_may_have_it(_after_the_stores_attempts(error)) is may_have_it


def _refused_oauth_token(status: int) -> OAuthTokenError:
    """The OAuth server's answer, which is none of the policy store's."""
    error = OAuthTokenError("gave no access token")
    error.__cause__ = _unexpected_status(status)
    return error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_unexpected_status(404), True),
        (_unexpected_status(400), False),
        (_unexpected_status(503), False),
        (_refused_oauth_token(404), False),
        (aiohttp.ClientConnectionError(), False),
    ],
    ids=["404", "400", "503", "404-of-the-oauth-server", "not-reached"],
)
def test_only_the_stores_404_says_that_it_lacks_what_a_patch_changes(
    error: Exception, *, expected: bool
) -> None:
    assert is_patch_before_its_data(error) is expected
    assert is_patch_before_its_data(_after_the_stores_attempts(error)) is expected
