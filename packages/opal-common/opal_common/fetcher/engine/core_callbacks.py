from collections.abc import Awaitable, Callable
from typing import Any

from opal_common.fetcher.events import FetchEvent

#: A callback the engine calls with a fetch's result (queue_url, queue_fetch_event).
FetchResultCallback = Callable[[Any], Awaitable[object]]
#: A callback register_failure_handler takes, as OnFetchFailureCallback describes.
FetchFailureCallback = Callable[[Exception, FetchEvent], Awaitable[object]]


# Callback signatures
async def OnFetchFailureCallback(exception: Exception, event: FetchEvent) -> None:  # noqa: N802  # a public name
    """The signature of a fetch failure callback.

    Args:
        exception (Exception): The exception thrown causing the failure
        event (FetchEvent): the queued event which failed.
    """
