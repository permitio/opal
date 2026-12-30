"""Which scope repositories this process cannot fetch now, since when and why.

A clone's failure backoff (GitPolicyFetcher.source_backoff) says how long passes leave it alone,
and counts only the failures of passes and of what was asked for. This says that a clone's last
clone or fetch failed, whatever ran it: a try again of a failed refresh too, and a host name that
could not be looked up. An op that was not tried (the source in backoff, no git slot free, a clone
in use) says nothing about its repository, and is not noted here. The remote check notes a failure
too when this server cannot run its git, as on a full disk, which is so for a fetch then as
well. And it ends a trouble, when the repository answers it.

Used on the event loop only, but for the levels of log lines, which a thread that works on a
clone asks for too: one at a time for each clone, whose lock its sync holds.
"""

import datetime as dt
import enum
import math
import time
from dataclasses import dataclass

# A repository counts as failing from this failure in a row on: a single one may be a hiccup.
FAILURES_THAT_COUNT = 2

# Seconds until a source that keeps failing has the same thing logged above DEBUG again.
LOGGED_AGAIN_AFTER = 3600.0


class TroubleKind(enum.Enum):
    """What it takes for a clone to be fetched again."""

    # A later try may work: a timeout, a host that does not answer or cannot be looked up, or
    # any failure whose cause git's message does not tell.
    UNREACHABLE = "unreachable"
    # Somebody has to repair it first: a refused key, a repository that is gone, a host key that
    # changed, a source the settings refuse, or a clone past its size limit.
    NO_ACCESS = "no_access"


@dataclass(slots=True)
class SourceTrouble:
    """A clone whose last clone or fetch failed."""

    kind: TroubleKind
    # The first of the failures in a row, and how many there were.
    since: dt.datetime
    failures: int = 1
    # Whether readiness waits for its repository (SCOPES_READY_REQUIRED_REPOS).
    required: bool = False


# Source id -> its trouble, until a clone or fetch of it works, or the remote check ends it.
troubles: dict[str, SourceTrouble] = {}

# Source id -> what level_once_an_hour had logged above DEBUG of it, each with when
# (time.monotonic()). Dropped with its trouble.
logged: dict[str, dict[str, float]] = {}


def note_failure(source_id: str, kind: TroubleKind, *, required: bool = False) -> None:
    """Note one more failed clone or fetch of a source."""
    trouble = troubles.get(source_id)
    if trouble is None:
        troubles[source_id] = SourceTrouble(kind, dt.datetime.now(dt.UTC), required=required)
    else:
        trouble.kind = kind
        trouble.failures += 1


def kind_of(source_id: str) -> TroubleKind | None:
    """What keeps a source from being fetched; None when its last clone or fetch worked."""
    trouble = troubles.get(source_id)
    return None if trouble is None else trouble.kind


def level_of_a_try(source_id: str, level: str) -> str:
    """The level of a line that every clone or fetch of a source logs, whatever its outcome.

    Returns:
        ``level``, or DEBUG when the source's last clone or fetch failed: one that keeps
        failing would log the line at each of its tries.
    """
    return level if kind_of(source_id) is None else "DEBUG"


def level_once_an_hour(source_id: str, what: str, level: str) -> str:
    """The level of a line about a try of a source that says what none of its others says.

    Args:
        source_id: The source's.
        what: What the line says, in a word.
        level: The level it is worth.

    Returns:
        ``level``; DEBUG when the source's last clone or fetch failed, and the same was logged
        at ``level`` less than an hour ago.
    """
    lines, now = logged.setdefault(source_id, {}), time.monotonic()
    lately = now - lines.get(what, -math.inf) < LOGGED_AGAIN_AFTER
    if lately and kind_of(source_id) is not None:
        return "DEBUG"
    lines[what] = now
    return level


def required_failing() -> dict[str, dt.datetime]:
    """The clones of required repositories whose clones or fetches failed twice in a row or more.

    Returns:
        Their source ids, each with when the first of these failures was.
    """
    return {
        source_id: trouble.since
        for source_id, trouble in troubles.items()
        if trouble.required and trouble.failures >= FAILURES_THAT_COUNT
    }


def clear(source_id: str) -> None:
    """Forget a source's trouble: its repository works again, or no scope uses it any more."""
    troubles.pop(source_id, None)
    logged.pop(source_id, None)
