"""The token cutoffs of scopes: a token issued before the cutoff of a scope it names is refused.

``PUT /scopes/{scope_id}/token-cutoff`` stores a scope's cutoff, in whole seconds since the
epoch. From then on the server refuses every token whose ``allowed_scopes`` claim names the
scope and whose ``iat`` claim is earlier, without a change of its keys.

The cutoffs of every scope are the fields of one Redis hash of their own, never part of a scope's
record: storing the scope again or deleting it leaves its cutoff, whichever release of the server
does it. Each worker keeps all of them in memory, so checking a token reads nothing from Redis,
and looks every few seconds whether they changed.
"""

import asyncio
import time
from threading import Lock
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_server.ws_refusals import is_new_to
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Callable

    from opal_common.authentication.types import JWTClaims
    from opal_server.redis_utils import RedisDB

#: A failed read of the stored cutoffs.
READ_ERRORS_METRIC = "opal_server.scopes.token_cutoff_read_errors"

# The hash of the cutoffs. A scope's record is stored under "permit.io/Scope:<scope id>", which
# no scan of the scopes takes this key for.
_KEY = "permit.io/ScopeTokenCutoffs"
# A scope's field: the prefix, then its id. Its value is the cutoff in decimal digits.
_SCOPE_FIELD = "scope:"
# A random id, new at each write: a worker reads the fields again only when it changed. Not a
# count, which would repeat its values after Redis lost its data.
_VERSION_FIELD = "version"
# A stored value with more digits than this is no time in seconds. (int() raises on a number of
# some thousands of digits.)
_MAX_DIGITS = 18

# How far ahead of this server's clock a cutoff may be, as the clocks of two servers may differ.
# A later one would refuse the scope's new tokens too.
_CLOCK_DIFFERENCE_SECONDS = 60
# How often a worker looks whether the stored cutoffs changed.
_LOOK_SECONDS = 10.0
# How often it tries until its first look succeeds.
_FIRST_LOOK_SECONDS = 1.0
# How long a worker that starts waits for its first look before it serves without one. Far below
# gunicorn's timeout, 30 seconds by default, after which it kills a worker that does not serve.
_START_LOOK_SECONDS = 5.0
# How long a scope's further refusals log at DEBUG after one at INFO.
_REFUSAL_LOG_SECONDS = 60.0
# How many scopes a line about unusable stored cutoffs names; it counts the rest.
_LISTED_SCOPES = 5

# Stores ARGV[2] as the cutoff in field ARGV[1], unless the one stored is later, and answers the
# one then stored. A stored value the workers do not use, not a number or later than ARGV[3], is
# replaced. ARGV[4] is the new version. Sent twice, it stores the same.
_PUT_SCRIPT = f"""
local cutoff = tonumber(ARGV[2])
local stored = redis.call('HGET', KEYS[1], ARGV[1])
if stored and #stored <= {_MAX_DIGITS} and string.match(stored, '^%d+$') then
  stored = tonumber(stored)
  if stored > cutoff and stored <= tonumber(ARGV[3]) then
    cutoff = stored
  end
end
redis.call('HSET', KEYS[1], ARGV[1], string.format('%.0f', cutoff), '{_VERSION_FIELD}', ARGV[4])
return cutoff
"""

# Removes field ARGV[1]. The version, ARGV[2], changes also when there was none, so that workers
# which kept the cutoffs of a Redis that lost its data drop this one too.
_DELETE_SCRIPT = f"""
redis.call('HDEL', KEYS[1], ARGV[1])
redis.call('HSET', KEYS[1], '{_VERSION_FIELD}', ARGV[2])
return 1
"""


class TokenCutoff(BaseModel):
    """The cutoff of a scope's tokens."""

    issued_before: int = Field(
        ...,
        strict=True,
        ge=1,
        description="Tokens that name the scope and were issued before this time (their iat "
        "claim is lower) are refused; one issued at it is not. In whole seconds since the "
        "epoch, at most 60 seconds ahead of the server's clock",
    )


def _latest_cutoff() -> int:
    """The latest cutoff this server uses now."""
    return int(time.time()) + _CLOCK_DIFFERENCE_SECONDS


def token_cutoff_refusal(issued_before: int) -> str | None:
    """Why ``issued_before`` cannot be a scope's cutoff now; None when it can."""
    if issued_before <= _latest_cutoff():
        return None
    return (
        f"issued_before is more than {_CLOCK_DIFFERENCE_SECONDS} seconds ahead of the server's "
        "clock, so it would refuse the scope's new tokens too. Give the iat claim of the scope's "
        "new token, in seconds since the epoch (not milliseconds)"
    )


def _issued_at(claims: JWTClaims) -> int:
    """The token's ``iat`` as the verifier reads it, ``int(iat)``; 0 without one it can read."""
    try:
        return int(claims["iat"])
    except KeyError, TypeError, ValueError, OverflowError:
        return 0


def _listed(scope_ids: list[str]) -> str:
    """The first few of ``scope_ids``, and how many more there are."""
    shown = ", ".join(repr(scope_id) for scope_id in sorted(scope_ids)[:_LISTED_SCOPES])
    more = len(scope_ids) - _LISTED_SCOPES
    return shown + (f" and {more} more" if more > 0 else "")


class TokenCutoffs:
    """The cutoffs of every scope: this worker's copy of them, and the store it reads them from.

    A worker reads them before it serves (``first_look``), and from then on again and again
    (``run``). One that cannot read the store keeps the cutoffs it has. One that could not when it
    started refuses no token for a cutoff until it can: refusing every token until then would let
    a Redis that is down keep out every client, also where nobody set a cutoff.
    """

    def __init__(self, redis_db: RedisDB, on_change: Callable[[], None] = lambda: None) -> None:
        """Hold no cutoffs until the first ``refresh``.

        Args:
            redis_db: The Redis the cutoffs are stored in.
            on_change: Called on the event loop each time this worker's cutoffs changed, once
                ``refuses`` goes by the new ones.
        """
        self._redis_db = redis_db
        self._on_change = on_change
        # The cutoffs in force, by scope id. Replaced as a whole and never changed in place: the
        # threads that check the tokens of HTTP requests read it while the event loop replaces it.
        self._cutoffs: dict[str, int] = {}
        # Stored cutoffs too far ahead of this server's clock, which come into force with it: a
        # server whose clock is ahead may have stored one.
        self._too_late: dict[str, int] = {}
        # The version of the stored cutoffs these are; None while there was nothing stored.
        self._version: bytes | None = None
        self._was_read = False
        self._lost = False
        self._failing = False
        # One read at a time, so that an older one never replaces what a newer one read.
        self._reading = asyncio.Lock()
        # Scope id -> when a refusal for it was logged at INFO.
        self._logged_refusals: dict[str, float] = {}
        self._log_lock = Lock()

    def refuses(self, claims: JWTClaims) -> bool:
        """Whether a token with ``claims`` was issued before the cutoff of a scope it names.

        Any of the scopes in its ``allowed_scopes`` claim counts, and a token without an ``iat``
        claim was issued before every cutoff. One without that list of scopes is never refused
        here. Any thread may call this.

        Args:
            claims: The claims of a token whose signature was checked.

        Returns:
            Whether to refuse it. A refusal is logged, at INFO once a minute for each scope.
        """
        cutoffs = self._cutoffs
        if not cutoffs:
            return False
        scope_ids = claims.get("allowed_scopes")
        if not isinstance(scope_ids, list):
            return False
        issued_at = _issued_at(claims)
        for scope_id in scope_ids:
            cutoff = cutoffs.get(scope_id) if isinstance(scope_id, str) else None
            if cutoff is not None and issued_at < cutoff:
                self._log_refusal(scope_id, cutoff)
                return True
        return False

    async def put(self, scope_id: str, issued_before: int) -> int:
        """Store the cutoff of ``scope_id``, unless a later one is stored.

        It is in force on this worker when this returns, and on every other one at its next look.

        Args:
            scope_id: The scope, stored or not.
            issued_before: The cutoff, one ``token_cutoff_refusal`` does not refuse.

        Returns:
            The cutoff now stored: ``issued_before``, or the later one that was.
        """
        stored = cast(
            "int",
            await self._redis_db.run_script(
                _PUT_SCRIPT,
                _KEY,
                f"{_SCOPE_FIELD}{scope_id}",
                issued_before,
                _latest_cutoff(),
                uuid4().hex,
            ),
        )
        logger.info(
            "The token cutoff of scope {scope_id} is {stored} (asked for: {issued_before}): "
            "tokens issued before it are refused",
            scope_id=scope_id,
            stored=stored,
            issued_before=issued_before,
        )
        await self.refresh()
        return stored

    async def delete(self, scope_id: str) -> None:
        """Remove the cutoff of ``scope_id``, if it has one, for this worker and the others.

        Args:
            scope_id: The scope, stored or not.
        """
        await self._redis_db.run_script(
            _DELETE_SCRIPT, _KEY, f"{_SCOPE_FIELD}{scope_id}", uuid4().hex
        )
        logger.info("Scope {scope_id} has no token cutoff any more", scope_id=scope_id)
        await self.refresh()

    async def refresh(self) -> None:
        """Take over the stored cutoffs, if they changed since the last time.

        It raises what the Redis client raises when they cannot be read; the ones held then stay
        in force.
        """
        async with self._reading:
            held = self._cutoffs
            # Before the fields: a write while they are read leaves another version stored, so
            # the next look reads them again.
            version = await self._redis_db.hash_field(_KEY, _VERSION_FIELD)
            if version is None:
                self._note_nothing_stored()
            else:
                self._lost = False
                if version != self._version:
                    self._cutoffs, self._too_late = await self._read()
                    self._version = version
            self._take_in_the_due()
            self._was_read = True
            if self._cutoffs is not held:
                self._on_change()

    async def first_look(self) -> None:
        """Take over the stored cutoffs before this worker serves, so its first request meets them.

        It returns after ``_START_LOOK_SECONDS`` at the latest, and raises nothing when they could
        not be read by then: ``run`` tries again.
        """
        await self._look(within=_START_LOOK_SECONDS)

    async def run(self) -> None:
        """From ``first_look`` on, keep the cutoffs as the stored ones are, until cancelled."""
        while True:
            await asyncio.sleep(_LOOK_SECONDS if self._was_read else _FIRST_LOOK_SECONDS)
            await self._look()

    async def _look(self, within: float | None = None) -> None:
        """Refresh the cutoffs; a failure is counted, and logged once until a look succeeds.

        Args:
            within: How many seconds it may take, longer being a failure; None for no limit.
        """
        try:
            async with asyncio.timeout(within):
                await self.refresh()
        except Exception as error:  # noqa: BLE001  # whatever fails, the next look tries again (logged)
            metrics.increment(READ_ERRORS_METRIC)
            if not self._failing:
                self._failing = True
                logger.warning(
                    "Could not read the token cutoffs of the scopes from Redis: {error}. Until "
                    "this worker can, {effect}. It keeps trying, and logs when it succeeds",
                    error=describe_error(error),
                    effect=(
                        "those it read before stay in force, and a change of them does not reach it"
                        if self._was_read
                        else "it refuses no token for a cutoff"
                    ),
                )
            return
        if self._failing:
            self._failing = False
            logger.info("Read the token cutoffs of the scopes from Redis again")

    async def _read(self) -> tuple[dict[str, int], dict[str, int]]:
        """The stored cutoffs, by scope id: those to use, and those too late for this clock.

        A scope whose stored one cannot be used, unreadable or too late, keeps the one this
        worker holds, if any. An ERROR names these scopes.
        """
        cutoffs: dict[str, int] = {}
        too_late: dict[str, int] = {}
        unreadable: list[str] = []
        latest = _latest_cutoff()
        prefix = _SCOPE_FIELD.encode()
        async for page in self._redis_db.hash_pages(_KEY):
            for field, value in page.items():
                if not field.startswith(prefix):
                    continue
                scope_id = field.removeprefix(prefix).decode(errors="replace")
                if not value.isdigit() or len(value) > _MAX_DIGITS:
                    unreadable.append(scope_id)
                elif (cutoff := int(value)) > latest:
                    too_late[scope_id] = cutoff
                else:
                    cutoffs[scope_id] = cutoff
        if unreadable:
            logger.error(
                "The stored token cutoffs of {count} scope(s) are not whole seconds since the "
                "epoch, and are not in force: {scopes}. For each of them this worker keeps "
                "the one it had, if any. Set them again with PUT "
                "/scopes/<scope_id>/token-cutoff",
                count=len(unreadable),
                scopes=_listed(unreadable),
            )
        if too_late:
            logger.error(
                "The stored token cutoffs of {count} scope(s) are more than {seconds} seconds "
                "ahead of this server's clock, and are not in force until it reaches them: "
                "{scopes}. For each of them this worker keeps the one it had, if any. Check "
                "the clock, or set them again with PUT "
                "/scopes/<scope_id>/token-cutoff",
                count=len(too_late),
                seconds=_CLOCK_DIFFERENCE_SECONDS,
                scopes=_listed(list(too_late)),
            )
        for scope_id in (*unreadable, *too_late):
            if scope_id in self._cutoffs:
                # Not over a usable one: a field written meanwhile may come twice.
                cutoffs.setdefault(scope_id, self._cutoffs[scope_id])
        return cutoffs, too_late

    def _note_nothing_stored(self) -> None:
        """Keep the cutoffs held when the store has none, not even a version.

        Removing a cutoff leaves a version, so the store lost its data.
        """
        if not self._cutoffs and not self._too_late:
            self._version = None
        elif not self._lost:
            self._lost = True
            logger.error(
                "Redis lost the token cutoffs of the scopes. This worker keeps the {count} it "
                "read before until one is set or removed, and a worker that starts now has none. "
                "Set each of them again with PUT /scopes/<scope_id>/token-cutoff",
                count=len(self._cutoffs.keys() | self._too_late.keys()),
            )

    def _take_in_the_due(self) -> None:
        """Bring into force the cutoffs that were too late, and no longer are."""
        latest = _latest_cutoff()
        due = {scope_id: at for scope_id, at in self._too_late.items() if at <= latest}
        if due:
            self._too_late = {
                scope_id: at for scope_id, at in self._too_late.items() if scope_id not in due
            }
            self._cutoffs = self._cutoffs | due

    def _log_refusal(self, scope_id: str, cutoff: int) -> None:
        """Log a refused token: at INFO, then at DEBUG for a while for the same scope."""
        with self._log_lock:
            is_new = is_new_to(
                self._logged_refusals, scope_id, time.monotonic(), _REFUSAL_LOG_SECONDS
            )
        logger.log(
            "INFO" if is_new else "DEBUG",
            "Refused a token of scope {scope_id}: it was issued before the scope's token cutoff "
            "({cutoff}). Further refusals for this scope for {seconds:.0f} seconds log at DEBUG",
            scope_id=scope_id,
            cutoff=cutoff,
            seconds=_REFUSAL_LOG_SECONDS,
        )
