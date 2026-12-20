"""The log lines of the ``/ws`` calls the server refuses, limited so that no peer fills the log."""

import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from opal_common.logger import logger

# How long a refused token is remembered: within it, its further refusals for the
# same reason log at DEBUG, as a client may connect again and retry at once.
_TOKEN_MEMORY_SECONDS = 60.0
_FURTHER_REFUSALS = (
    ". Further such refusals on this connection, and of this token for "
    f"{_TOKEN_MEMORY_SECONDS:.0f} seconds, log at DEBUG."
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
    """The refusals of one ``/ws`` connection that were not logged at DEBUG."""

    #: What tells the peer's token from others.
    token: str
    #: The tokens refused on any of the worker's connections, each with the
    #: reason, and when that was logged, oldest first.
    of_tokens: dict[tuple[str, str], float]
    #: The reasons logged on this connection.
    logged: set[str] = field(default_factory=set)

    def is_new(self, reason: str) -> bool:
        """Whether a refusal for ``reason`` is the first for the connection and its token.

        It is remembered, so the next one is not.
        """
        if reason in self.logged:
            return False
        is_new = is_new_to(
            self.of_tokens, (self.token, reason), time.monotonic(), _TOKEN_MEMORY_SECONDS
        )
        if is_new:
            self.logged.add(reason)
        return is_new


# Set while a peer's connection is served, so in its calls too.
current_refusals: ContextVar[PeerRefusals] = ContextVar("current_refusals")


def log_refusal(reason: str, message: str, *, level: str = "WARNING", **fields: object) -> None:
    """Log a refused call: at ``level`` once, then at DEBUG for a while.

    A ``/ws`` peer's refusals for one ``reason`` log at ``level`` at most once
    for its connection, and once a minute for its token. Outside a ``/ws``
    connection, as on an HTTP route, every refusal logs at ``level``.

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
