"""What the HTTP fetch provider's test modules share."""

from typing import TYPE_CHECKING, cast

import pytest
from opal_common.config import opal_common_config
from opal_common.fetcher.providers.http_fetch_provider import (
    HttpFetcherConfig,
    HttpFetchEvent,
    HttpFetchProvider,
)
from tenacity import RetryCallState, stop_after_attempt, wait_none

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture(params=["aiohttp", "httpx"])
def http_client(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Runs the test with each HTTP client the provider can use."""
    monkeypatch.setattr(opal_common_config, "HTTP_FETCHER_PROVIDER_CLIENT", request.param)
    # the fixture's params are the client names
    return cast("str", request.param)


async def fetch_once(
    url: str,
    config: HttpFetcherConfig | None = None,
    attempts: int = 1,
    on_attempt: Callable[[RetryCallState], object] | None = None,
) -> object:
    """One fetch of ``url`` by an HttpFetchProvider, and what it makes of the response.

    A request that fails is sent again at once, up to ``attempts`` times in
    all; ``on_attempt`` is called before each of them. The last error is
    raised as it is.
    """
    provider = HttpFetchProvider(HttpFetchEvent(url=url, config=config))
    retry: dict[str, object] = {
        "stop": stop_after_attempt(attempts),
        "wait": wait_none(),
        "reraise": True,
    }
    if on_attempt is not None:
        retry["before"] = on_attempt
    provider.set_retry_config(retry)
    async with provider:
        response = await provider.fetch()
        return await provider.process(response)
