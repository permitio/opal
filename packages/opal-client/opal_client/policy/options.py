from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field
from tenacity import (
    _utils,
    stop_after_attempt,
    wait_exponential,
    wait_fixed,
    wait_random_exponential,
)


class WaitStrategy(StrEnum):
    """How long to wait between connection attempts."""

    # Fixed-time waiting between each retry (see https://tenacity.readthedocs.io/en/latest/api.html#tenacity.wait.wait_fixed)
    fixed = "fixed"
    # Exponential backoff (see https://tenacity.readthedocs.io/en/latest/api.html#tenacity.wait.wait_exponential)
    exponential = "exponential"
    # Exponential backoff randomized (see https://tenacity.readthedocs.io/en/latest/api.html#tenacity.wait.wait_random_exponential)
    random_exponential = "random_exponential"


class ConnRetryOptions(BaseModel):
    """How a connection is retried: the waiting strategy, its timing and the attempts."""

    wait_strategy: WaitStrategy = Field(
        WaitStrategy.fixed,
        description="waiting strategy (e.g. fixed for fixed-time waiting, exponential for "
        "exponential back-off) (default fixed)",
    )
    wait_time: float = Field(
        2,
        description="waiting time in seconds (semantic depends on the waiting strategy) "
        "(default 2)",
    )
    attempts: int = Field(2, description="number of attempts (default 2)")
    max_wait: float = Field(
        _utils.MAX_WAIT,
        description="the most to wait between attempts with an exponential "
        "strategy (no limit by default)",
    )

    def toTenacityConfig(self) -> dict[str, Any]:  # noqa: N802  # public name, used as is
        """Returns the ``wait`` and ``stop`` arguments of ``tenacity.retry`` for these options.

        Callers add their own ``retry`` arguments to the dict before passing it on.
        """
        if self.wait_strategy == WaitStrategy.exponential:
            wait = wait_exponential(multiplier=self.wait_time, max=self.max_wait)
        elif self.wait_strategy == WaitStrategy.random_exponential:
            wait = wait_random_exponential(multiplier=self.wait_time, max=self.max_wait)
        else:
            wait = wait_fixed(self.wait_time)
        return {"wait": wait, "stop": stop_after_attempt(self.attempts)}
