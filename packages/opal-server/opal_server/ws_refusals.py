"""The log lines of the ``/ws`` peers the server refuses, limited so that none fills the log."""

import time
from contextvars import ContextVar
from dataclasses import dataclass

from opal_common.logger import logger

# How long a refused peer is remembered: within it, its further refusals for the
# same reason log at DEBUG, as a client may connect again and retry at once.
_MEMORY_SECONDS = 60.0
# How many refusals are remembered. Past it, the new peers share one line for each
# reason, so that many addresses fill neither the memory nor the log.
_MAX_REMEMBERED = 1000
_FURTHER_REFUSALS = (
    ". Further such refusals of this token or address for "
    f"{_MEMORY_SECONDS:.0f} seconds log at DEBUG."
)


def is_new_to[Key](memory: dict[Key, float], key: Key, now: float, seconds: float) -> bool:
    """Whether ``key`` is new to ``memory``, which forgets a key after ``seconds``.

    It is in the memory after, with ``now`` as its time if it was new.
    """
    # Keys are added in time order and never refreshed, so the forgotten ones
    # are at the front.
    while memory:
        oldest = next(iter(memory))
        if memory[oldest] > now - seconds:
            break
        del memory[oldest]
    if key in memory:
        return False
    memory[key] = now
    return True


@dataclass
class PeerRefusals:
    """The refusals of one ``/ws`` peer that were not logged at DEBUG."""

    #: What tells the peer from others: its token, or its address without a valid one.
    peer: str
    #: The peers refused on any of the worker's connections, each with the
    #: reason, and when that was logged, oldest first.
    of_peers: dict[tuple[str, str], float]

    def is_new(self, reason: str) -> bool:
        """Whether a refusal for ``reason`` is the first for the peer.

        It is remembered, so the next one is not.
        """
        refusal = (self.peer, reason)
        if refusal not in self.of_peers and len(self.of_peers) >= _MAX_REMEMBERED:
            refusal = ("", reason)
        return is_new_to(self.of_peers, refusal, time.monotonic(), _MEMORY_SECONDS)


# Set from a peer's handshake to the end of its connection, so in its calls too.
current_refusals: ContextVar[PeerRefusals] = ContextVar("current_refusals")


def log_refusal(reason: str, message: str, *, level: str = "WARNING", **fields: object) -> None:
    """Log a refused handshake or call: at ``level`` once, then at DEBUG for a while.

    A ``/ws`` peer's refusals for one ``reason`` log at ``level`` once a
    minute for its token, or for its address without a valid one: each ends
    the peer's connection, and the peer may connect again at once. Outside a
    ``/ws`` connection, as on an HTTP route, every refusal logs at ``level``.

    Args:
        reason: Which refusal this is. It is kept in memory, so it must be one
            of a fixed few: nothing in it may come from the peer, such as the
            number of topics it named.
        message: The line, with the names of ``fields`` in braces.
        level: The level of a refusal that is not a repeat.
        **fields: The values that ``message`` names.
    """
    # The line keeps the module of the check that refused the call, by which
    # OPAL_LOG_MODULE_EXCLUDE_LIST chooses.
    log = logger.opt(depth=1).log
    refusals = current_refusals.get(None)
    if refusals is None:
        log(level, message, **fields)
        return
    log(level if refusals.is_new(reason) else "DEBUG", f"{message}{_FURTHER_REFUSALS}", **fields)
