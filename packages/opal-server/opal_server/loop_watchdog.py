"""Say where a worker's event loop stalled, and for how long.

gunicorn kills a worker whose event loop stops for longer than its worker
timeout (30 s by default), and nothing says where the loop was. The watchdog's
heartbeat, a coroutine on the loop, re-arms faulthandler's timer
(``faulthandler.dump_traceback_later``) at each beat, so the timer fires only
when the loop has run no beat for OPAL_EVENT_LOOP_STALL_DUMP_SECONDS. It fires
in the interpreter's own watchdog thread, which needs neither the loop nor the
GIL, and writes every thread's stack to stderr.

The heartbeat also measures how late each beat runs: it reports that as
``opal_server.event_loop.lag_seconds`` and, once the loop is back, logs one
WARNING for a beat 1 s or more late.

faulthandler keeps one such timer per process. CPython does not reset it in a
forked child: a child forked while it is armed hangs if it re-arms it, cancels
it or exits normally. The server's workers fork only to exec a program (git),
which runs no Python, and the timer stays armed across those forks so that a
fork that stalls the loop is dumped too.
"""

import asyncio
import faulthandler
import math
import sys
import time
from typing import Optional

from opal_common.logger import logger
from opal_common.monitoring import metrics

LAG_METRIC = "opal_server.event_loop.lag_seconds"
# A beat at least this late logs a WARNING.
WARN_LAG_SECONDS = 1.0
# The longest time between two beats. A beat measures the stall that delays it,
# less up to one interval, so the interval is kept well under WARN_LAG_SECONDS.
MAX_BEAT_SECONDS = 0.5


class LoopWatchdog:
    """Dumps the stacks of a stalled event loop and reports its lag.

    Args:
        dump_after: Seconds the loop may run no beat before every thread's
            stack is written to stderr. 0 or less, or not finite, writes none;
            the lag is reported either way.
    """

    def __init__(self, dump_after: float):
        self._dump_after = (
            dump_after if math.isfinite(dump_after) and dump_after > 0 else 0.0
        )
        self._beat_seconds = (
            min(self._dump_after / 4, MAX_BEAT_SECONDS)
            if self._dump_after
            else MAX_BEAT_SECONDS
        )
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        """Start the heartbeat on the running loop."""
        if self._task is not None:
            raise RuntimeError("The event loop watchdog is already running")
        if self._dump_after:
            logger.info(
                "Event loop watchdog: a stall of {seconds:g}s writes every thread's stack "
                "to stderr (OPAL_EVENT_LOOP_STALL_DUMP_SECONDS)",
                seconds=self._dump_after,
            )
        else:
            logger.info(
                "Event loop watchdog: OPAL_EVENT_LOOP_STALL_DUMP_SECONDS is off, so a "
                "stall writes no stacks; the loop's lag is still reported"
            )
        self._task = asyncio.get_running_loop().create_task(
            self._run(), name="event loop watchdog"
        )

    async def stop(self) -> None:
        """Stop the heartbeat and cancel faulthandler's timer."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.wait([task])

    async def _run(self) -> None:
        try:
            while True:
                if self._dump_after:
                    faulthandler.dump_traceback_later(self._dump_after, file=sys.stderr)
                slept_from = time.monotonic()
                await asyncio.sleep(self._beat_seconds)
                lag = max(0.0, time.monotonic() - slept_from - self._beat_seconds)
                metrics.distribution(LAG_METRIC, lag)
                if lag >= WARN_LAG_SECONDS:
                    self._warn(lag)
        except Exception:
            logger.exception(
                "The event loop watchdog stopped: this worker no longer reports "
                "its event loop's stalls"
            )
        finally:
            if self._dump_after:
                faulthandler.cancel_dump_traceback_later()

    def _warn(self, lag: float) -> None:
        if self._dump_after:
            logger.warning(
                "Event loop stalled for at least {seconds:.1f}s: this worker's requests "
                "and tasks waited as long. A stall of {dump_after:g}s or more writes "
                "every thread's stack to stderr first, under a 'Timeout' line "
                "(OPAL_EVENT_LOOP_STALL_DUMP_SECONDS)",
                seconds=lag,
                dump_after=self._dump_after,
            )
        else:
            logger.warning(
                "Event loop stalled for at least {seconds:.1f}s: this worker's requests "
                "and tasks waited as long. Set OPAL_EVENT_LOOP_STALL_DUMP_SECONDS to "
                "have a long stall write every thread's stack to stderr",
                seconds=lag,
            )
