"""The policy requests a worker refuses: which of them it logs, and a file that is not UTF-8."""

import time
from typing import TYPE_CHECKING

from fastapi import HTTPException, status
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error

if TYPE_CHECKING:
    from collections.abc import Hashable

    from opal_common.git_utils.bundle_maker import PolicyFileNotUtf8Error

# How often, at most, a worker logs one scope's refused policy requests at
# ERROR (its source refused, its branch missing, a policy file not UTF-8):
# clients poll the route, and a line per request would flood the log. Each
# line counts the requests it stands for.
REFUSAL_LOG_INTERVAL_SECONDS = 600.0


class RefusalLog:
    """Which refused policy requests to log, per key.

    Which refused policy requests to log: per key, the first, then at most
    one per REFUSAL_LOG_INTERVAL_SECONDS, each with the count of refusals
    since the line before, itself included.

    Event-loop only. A key names a stored scope, or is one key for a kind of
    refusal of any requested id, never a requested id: any caller can send
    endless ids. One whose last line is older than the interval, with no
    refusal since, is dropped when another line is due.
    """

    def __init__(self) -> None:
        """Make a log that has seen no refusal."""
        # key -> (when its last line was logged, refusals since that line)
        self._keys: dict[Hashable, tuple[float, int]] = {}

    def due(self, key: Hashable) -> int | None:
        """Count a refusal of ``key``, and say whether a line is due now.

        Count a refusal of ``key``: the refusals since its last line, this
        one included, when a line is due now; None when it is not.
        """
        now = time.monotonic()
        logged_at, since = self._keys.get(key, (None, 0))
        if logged_at is not None and now - logged_at < REFUSAL_LOG_INTERVAL_SECONDS:
            self._keys[key] = (logged_at, since + 1)
            return None
        self._keys = {
            other: entry
            for other, entry in self._keys.items()
            if entry[1] or now - entry[0] < REFUSAL_LOG_INTERVAL_SECONDS
        }
        self._keys[key] = (now, 0)
        return since + 1

    def counted(self, refused: int) -> str:
        """The note a line carries of the requests it stands for."""
        return (
            f"refused requests since the last such line: {refused}; logged at "
            f"most every {REFUSAL_LOG_INTERVAL_SECONDS:.0f}s"
        )


def file_not_utf8_refusal(
    error: PolicyFileNotUtf8Error, refusals: RefusalLog, key: Hashable, policy: str
) -> HTTPException:
    """Log the policy file that no bundle can hold, and return the answer to raise.

    A 409: the same commit gets the same answer, so a client waits for the notice of the next one.
    It names the commit. Only the log names the file.

    Args:
        error: What the bundle's build raised.
        refusals: Says whether a line is due.
        key: The line's key in ``refusals``.
        policy: Whose policy it is, for the log.

    Returns:
        The 409.
    """
    refused = refusals.due(key)
    if refused is not None:
        logger.error(
            "{policy} is not served (409) until this file is fixed or left out of it: {err} "
            "({counted})",
            policy=policy,
            err=describe_error(error),
            counted=refusals.counted(refused),
        )
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail=(
            f"Commit {error.commit} has a policy file whose path or contents are not UTF-8, so "
            "its policy cannot be served; the server's log names the file. Not retryable"
        ),
    )
