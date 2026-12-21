"""The wait doubles with each retry up to MAX_RETRY_WAIT_SECONDS.

It is drawn from the upper half of that, so that what failed together is not all tried again
together.
"""

from opal_common import retry_waits
from opal_common.retry_waits import retry_wait


def test_the_wait_grows_to_the_maximum_and_stays_there() -> None:
    first = retry_waits.FIRST_RETRY_WAIT_SECONDS
    longest = retry_waits.MAX_RETRY_WAIT_SECONDS
    limits = [first, first * 2, first * 4, longest, longest]

    for retries, limit in enumerate(limits):
        waits = [retry_wait(retries) for _ in range(200)]
        assert limit / 2 <= min(waits)
        assert max(waits) <= limit

    assert longest / 2 <= retry_wait(1_000_000) <= longest


def test_the_wait_is_not_the_same_for_every_client() -> None:
    assert len({retry_wait(0) for _ in range(50)}) > 1


def test_the_longest_wait_is_a_few_minutes_at_most() -> None:
    assert retry_waits.MAX_RETRY_WAIT_SECONDS <= 5 * 60
