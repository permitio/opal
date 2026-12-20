"""ConnRetryOptions.max_wait caps each wait between two attempts, not their total.

Its description and the configuration reference say so.
"""

from pathlib import Path

import pytest
from opal_client.policy.options import ConnRetryOptions, WaitStrategy
from tenacity import RetryCallState, Retrying
from tenacity.wait import wait_base

_MDX = (
    Path(__file__).resolve().parents[4]
    / "documentation"
    / "docs"
    / "getting-started"
    / "configuration.mdx"
)


def _waits(options: ConnRetryOptions) -> list[float]:
    wait = options.toTenacityConfig()["wait"]
    assert isinstance(wait, wait_base)
    waits: list[float] = []
    for attempt_number in range(1, options.attempts + 1):
        state = RetryCallState(Retrying(), fn=None, args=(), kwargs={})
        state.attempt_number = attempt_number
        waits.append(wait(state))
    return waits


@pytest.mark.parametrize("strategy", [WaitStrategy.exponential, WaitStrategy.random_exponential])
def test_max_wait_caps_each_wait(strategy: WaitStrategy) -> None:
    options = ConnRetryOptions(wait_strategy=strategy, wait_time=1, attempts=8, max_wait=3)

    assert max(_waits(options)) <= 3


def test_max_wait_does_not_cap_the_total() -> None:
    options = ConnRetryOptions(
        wait_strategy=WaitStrategy.exponential, wait_time=1, attempts=8, max_wait=3
    )

    assert sum(_waits(options)) > 3


def test_the_reference_describes_max_wait_as_the_field_does() -> None:
    description = ConnRetryOptions.model_fields["max_wait"].description
    heading = "#### OPAL_POLICY_STORE_CONN_RETRY\n"
    mdx = _MDX.read_text()
    start = mdx.index(heading)
    section = mdx[start : mdx.index("\n#### ", start + 1)]

    assert f"`max_wait`, {description}." in section
