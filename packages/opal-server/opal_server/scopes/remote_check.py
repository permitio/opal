"""The remote check: what a repository's own list of its branches says about our clone.

No fetch notices a branch the remote deleted (SCOPES_GIT_FETCH_PRUNE is off by
default, and git names no branch it did not find), nor a commit nobody asked
for. A repository's list of its branches shows both.
"""

import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from opal_server.config import opal_server_config


def remote_check_interval() -> float:
    """SCOPES_REMOTE_CHECK_INTERVAL, or 0 (off) unless positive and finite."""
    try:
        value = float(opal_server_config.SCOPES_REMOTE_CHECK_INTERVAL)
    except TypeError, ValueError:
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


@dataclass(frozen=True)
class RemoteList:
    """What one good list of a remote's branches says about one clone.

    Only of the branches that stored scopes name. A branch whose commit in the
    list is not the clone's is in none of the three: the clone is behind, and
    the check has it fetched.

    Attributes:
        source_id: The clone's source id.
        lost: The branches the remote no longer lists, each with the commit
            the clone still has.
        present: The branches of which the list and the clone have the same
            commit, each with that commit.
        missing: The branches neither the list nor the clone has.
    """

    source_id: str
    lost: Mapping[str, str]
    present: Mapping[str, str]
    missing: frozenset[str]


# Called with each good list, and never for a check that failed: an outage says
# nothing about a branch. It returns quickly: it only notes what there is to do.
OnList = Callable[[RemoteList], Awaitable[None]]


class RemoteCheck(Protocol):
    """What the rest of the server may ask of the check."""

    def hurry(self, source_id: str, *, noted_elsewhere: bool = False) -> None:
        """Make the source's next check due now.

        Args:
            source_id: The clone's source id.
            noted_elsewhere: Another server found the branches of this source
                missing too, so a list that lacks many of them is believed at
                once.
        """

    async def check_now(self, source_id: str) -> RemoteList | None:
        """Check the source now, and return what its list says; None without a good list."""
