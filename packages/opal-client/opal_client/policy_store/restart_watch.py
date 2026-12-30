"""Notices that an OPA the client does not run restarted, and has it refilled.

OPA makes up a new random instance id each time it starts (``labels.id`` of ``GET /v1/config``),
and its configuration cannot set another. A new id is a new OPA process, which starts with an
empty store. The watch reads the id at an interval and, when it changed, runs the refill the
client gives it: the same as for the inline OPA after a restart.

What does not answer, or does not tell the id, has not restarted: a read that fails is logged
once, until one succeeds, and refills nothing.

An OPA that is replaced while the client loads it is empty, though the client saved everything,
until the next read notices it. So /ready asks the watch too (``confirms_refill``).
"""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import aiohttp
from opal_client.logger import logger
from opal_common.http_utils import UnexpectedStatusError
from opal_common.logging_utils.errors import describe_error
from opal_common.retry_waits import MAX_RETRY_WAIT_SECONDS, retry_wait

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

#: At how many reads in a row with a new id each the watch warns that the id keeps changing.
_CHANGES_IN_A_ROW_TO_WARN = 3

#: What a proxy in front of OPA answers when OPA does not.
_NO_ANSWER_STATUSES = frozenset(
    {HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT}
)

_AUTHORIZATION_ADVICE = (
    ". OPA refused the request: its authorization policy (system.authz) must allow GET /v1/config, "
    'that is input.method == "GET" and input.path == ["v1", "config"], with the credentials that '
    "OPAL_POLICY_STORE_AUTH_TYPE sets"
)


def _read_failure(error: Exception) -> tuple[str, str]:
    """The log level and the advice for a read of the id that failed with ``error``.

    INFO when OPA did not answer, which the liveness probe reports already, WARNING otherwise.
    An error of the OAuth server (an OAuthTokenError, or a RetryError when the server may recover)
    gets no advice about OPA's.
    """
    if isinstance(error, UnexpectedStatusError) and error.status in {
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
    }:
        return "WARNING", _AUTHORIZATION_ADVICE
    if isinstance(error, (aiohttp.ClientConnectionError, TimeoutError)):
        return "INFO", ""
    return "WARNING", ""


def _is_no_answer(error: Exception) -> bool:
    """Whether a read of the id failed with ``error`` because OPA did not answer.

    Otherwise OPA answered without telling the id, as when its authorization policy refuses the
    read, or was not asked, as when the OAuth server gave no token.
    """
    if isinstance(error, UnexpectedStatusError):
        return error.status in _NO_ANSWER_STATUSES
    return isinstance(
        error, (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError)
    )


class OpaRestartWatch:
    """Refills an OPA that the client does not run each time OPA's instance id changes.

    It reads the id at the interval, one read at a time, and waits for a refill before it reads
    again: ids that change while a refill runs bring one more refill, not one each. It takes a
    new id as filled once its refill ran.

    The client's refill hands the reload to the policy and data updaters, which retry a load that
    fails on their own, so it does not raise. Should a refill raise all the same, it runs again at
    a later read, and the reads wait longer and longer while refills keep failing, so that a bug
    does not turn /ready to 503 and reload everything at each interval. They also wait longer
    while the id is new at each read, as when several OPAs answer at one URL.
    """

    def __init__(
        self,
        read_instance_id: Callable[[], Awaitable[str]],
        refill: Callable[[], Awaitable[None]],
        *,
        interval_seconds: float,
    ) -> None:
        """Sets the watch up. ``start`` starts it.

        Args:
            read_instance_id: Reads OPA's instance id once, or raises.
            refill: Loads the whole policy and all data into OPA, which restarted empty.
            interval_seconds: How long to wait between two reads, when all goes well.
        """
        self._read_instance_id = read_instance_id
        self._refill = refill
        self._interval_seconds = interval_seconds
        # The id of the OPA that was refilled last, or was there before the client's first load.
        # None while it is not known: then the first id read is refilled, as OPA may have
        # restarted since that load.
        self._known_id: str | None = None
        # The id the last read that succeeded returned
        self._last_id: str | None = None
        # How many reads in a row returned another id than the read before
        self._changes_in_a_row = 0
        # How many refills in a row failed
        self._failed_refills = 0
        # How many loads of everything began: the client's first, and each refill
        self._loads = 0
        # The last of them after which OPA was asked whether it is still the one that was loaded,
        # and answered (see confirms_refill)
        self._confirmed_load = 0
        # Whether a read failed, and was logged, since one last succeeded
        self._read_failed = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Reads the id of the OPA that there is now, then reads it at the interval in a task.

        The client calls it before its first load, so that a restart during that load is noticed.
        """
        if self._task is not None:
            return
        self._known_id = self._last_id = await self._read()
        self._loads += 1
        if self._known_id is None:
            logger.info("OPA is refilled once its instance id can be read")
        self._task = asyncio.create_task(self._watch())

    async def stop(self) -> None:
        """Stops the reads, and a refill that runs."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def check(self) -> None:
        """Reads OPA's instance id once, and refills OPA when it is not the one refilled last."""
        instance_id = await self._read()
        if instance_id is None:
            return
        if self._last_id is not None and instance_id != self._last_id:
            self._changes_in_a_row += 1
        else:
            self._changes_in_a_row = 0
        self._last_id = instance_id
        if self._changes_in_a_row == _CHANGES_IN_A_ROW_TO_WARN:
            logger.warning(
                "OPA's instance id was new at each of the last {reads} reads: several OPAs answer "
                "at OPAL_POLICY_STORE_URL, each of which needs an OPAL client of its own, or OPA "
                "keeps restarting. The reads wait longer and longer, up to {longest} seconds",
                reads=self._changes_in_a_row,
                longest=max(self._interval_seconds, MAX_RETRY_WAIT_SECONDS),
            )
        if instance_id == self._known_id:
            return
        if self._known_id is None:
            logger.warning("Loading the policy and the data into OPA, which may have restarted")
        else:
            logger.warning(
                "OPA restarted (its instance id changed from {old} to {new}) and lost the policy "
                "and the data: loading them again",
                old=self._known_id,
                new=instance_id,
            )
        self._loads += 1
        try:
            await self._refill()
        except Exception as error:  # noqa: BLE001  # logged: the next read refills again
            self._failed_refills += 1
            logger.error(  # noqa: TRY400  # no traceback: it can hold what describe_error redacts
                "Could not refill OPA after it restarted: {err}. Trying again in a while",
                err=describe_error(error),
            )
            return
        self._failed_refills = 0
        self._known_id = instance_id

    async def confirms_refill(self) -> bool:
        """Whether OPA is still the one that the client's last load went into, for /ready.

        To be asked once the policy and the data are saved: an OPA that was replaced since the
        load began lacks a part of them, or all. It reads the id until OPA answers, and then not
        again before the next refill, so that a busy OPA does not turn /ready to 503. It refills
        nothing: the next ``check`` finds the other id.

        Returns:
            False when OPA has another id or did not answer, or when a refill began meanwhile.
            True when OPA has the id it had, when no id could be read since the client started,
            and when OPA answers without telling the id, as when its authorization policy, which
            can come with the policy that was loaded, refuses the read.
        """
        load = self._loads
        if self._last_id is None or self._confirmed_load == load:
            return True
        try:
            is_same = await self._read_or_raise() == self._last_id
        except Exception as error:  # noqa: BLE001  # logged where it was raised
            is_same = not _is_no_answer(error)
        if not is_same or self._loads != load:
            return False
        self._confirmed_load = load
        return True

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self._wait_seconds())
            try:
                await self.check()
            except Exception as error:  # noqa: BLE001  # a bug of the watch: logged, it watches on
                logger.error(  # noqa: TRY400  # no traceback, as above
                    "The check whether OPA restarted failed: {err}", err=describe_error(error)
                )

    def _wait_seconds(self) -> float:
        """How long to wait before the next read."""
        if self._failed_refills:
            return max(self._interval_seconds, retry_wait(self._failed_refills - 1))
        if self._changes_in_a_row > 1:
            return max(self._interval_seconds, retry_wait(self._changes_in_a_row - 2))
        return self._interval_seconds

    async def _read(self) -> str | None:
        """OPA's instance id, or None when it could not be read."""
        try:
            return await self._read_or_raise()
        except Exception:  # noqa: BLE001  # no answer is no restart: logged where it was raised
            return None

    async def _read_or_raise(self) -> str:
        """OPA's instance id. An error is logged, once until a read succeeds, and raised."""
        try:
            instance_id = await self._read_instance_id()
        except Exception as error:
            if not self._read_failed:
                self._read_failed = True
                level, advice = _read_failure(error)
                logger.log(
                    level,
                    "Could not read OPA's instance id (GET /v1/config), so a restart of OPA is "
                    "not noticed until it can be read: {err}{advice}",
                    err=describe_error(error),
                    advice=advice,
                )
            raise
        if self._read_failed:
            self._read_failed = False
            logger.info("OPA's instance id can be read again")
        return instance_id
