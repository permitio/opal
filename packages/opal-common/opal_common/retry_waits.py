"""How long what failed waits before it is tried again, for as long as it keeps failing."""

import random

#: The longest wait before the first retry. Each next one may be twice as long.
FIRST_RETRY_WAIT_SECONDS = 15
#: The longest wait before any retry.
MAX_RETRY_WAIT_SECONDS = 120

# more doublings than it takes to reach the longest wait, and few enough for a float
_MAX_DOUBLINGS = 10


def retry_wait(retries: int) -> float:
    """How many seconds to wait before the next attempt, after ``retries`` retries that failed.

    It is random, so that the clients or servers that one source failed together do not all
    ask it again together.
    """
    longest = min(
        MAX_RETRY_WAIT_SECONDS, FIRST_RETRY_WAIT_SECONDS * 2 ** min(retries, _MAX_DOUBLINGS)
    )
    return random.uniform(longest / 2, longest)  # noqa: S311  # jitter, not cryptography
