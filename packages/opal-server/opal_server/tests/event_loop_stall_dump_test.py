"""A worker whose event loop stalls says where it stopped, and for how long.

gunicorn kills a worker whose event loop stops for longer than its worker
timeout (30 s) without a word on where it was. The loop watchdog writes every
thread's stack to stderr once the loop has stalled for
OPAL_EVENT_LOOP_STALL_DUMP_SECONDS, from faulthandler's own thread, and once
the loop is back logs a WARNING for a stall of 1 s or more and reports how late
each of its beats ran as ``opal_server.event_loop.lag_seconds``.

Each case runs in a child interpreter: faulthandler keeps one timer per
process, and a dump goes to the process's stderr. The stacks are written by
faulthandler's own timer, for a loop that stays stalled until they are. What
the watchdog measures, and when it arms that timer, is read on a clock that
moves only when the loop is idle or the test stalls it, so a machine that
stops the child for a second adds no lag and no dump. The metric is read
from a UDP socket standing in for the DogStatsD agent.
"""

import json
import math
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import pytest

LAG_METRIC = "permit.opal.opal_server.event_loop.lag_seconds"
WARNING_TEXT = "Event loop stalled for at least"
ARM_FAILED_TEXT = "The event loop watchdog could not arm faulthandler's timer"
ARMED_AGAIN_TEXT = "The event loop watchdog armed faulthandler's timer again"

# Runs a LoopWatchdog on an asyncio loop whose clock, the watchdog's too, moves
# only when the loop is idle, by the time to its next timer, and when
# block_the_loop stalls it. A stand-in keeps faulthandler's timer on that
# clock, and prints the timeout of each arm and what the loop was doing at each
# dump. The arms numbered in failing_arms (from 1) raise as faulthandler's does
# when the OS refuses its thread, and leave the timer armed before them as it
# was, as faulthandler does when it fails before it replaces that timer.
_WATCHDOG_CHILD = r"""
import asyncio
import json
import selectors
import sys
from types import SimpleNamespace

from opal_common.monitoring import metrics
from opal_server import loop_watchdog

args = json.loads(sys.argv[1])
failing_arms = range(*args["failing_arms"])


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.dump_at = None
        self.arms = []
        self.dumps = []

    def monotonic(self):
        return self.now

    def advance(self, seconds, doing):
        self.now += seconds
        if self.dump_at is not None and self.now >= self.dump_at:
            self.dump_at = None
            self.dumps.append(doing)

    def arm(self, timeout, file):
        self.arms.append(timeout)
        if len(self.arms) in failing_arms:
            raise RuntimeError("can't start new thread")
        self.dump_at = self.now + timeout

    def disarm(self):
        self.dump_at = None


clock = Clock()


class IdleSelector(selectors.DefaultSelector):
    def select(self, timeout=None):
        ready = super().select(None if timeout is None else 0)
        if not ready and timeout:
            clock.advance(timeout, "idle")
        return ready


def new_loop():
    loop = asyncio.SelectorEventLoop(IdleSelector())
    loop.time = clock.monotonic
    return loop


loop_watchdog.time = clock
loop_watchdog.faulthandler = SimpleNamespace(
    dump_traceback_later=clock.arm, cancel_dump_traceback_later=clock.disarm
)
metrics.configure_metrics(True, "127.0.0.1", args["metrics_port"], "opal")


async def block_the_loop(seconds):
    clock.advance(seconds, "block_the_loop")


async def main():
    watchdog = loop_watchdog.LoopWatchdog(args["dump_after"])
    watchdog.start()
    await asyncio.sleep(args["run_before"])
    if args["stop_first"]:
        await watchdog.stop()
    if args["stall"]:
        await block_the_loop(args["stall"])
    await asyncio.sleep(args["run_after"])
    await watchdog.stop()
    if args["block_after_stop"]:
        await block_the_loop(args["block_after_stop"])


asyncio.run(main(), loop_factory=new_loop)
print(json.dumps({"arms": clock.arms, "dumps": clock.dumps}))
"""

# For the children whose stacks faulthandler writes: stderr is the file named
# by the first argument. Put in the place of faulthandler.dump_traceback_later,
# block_the_loop stalls the watchdog's next beat, once: it arms the timer, then
# blocks until a dump names it, or for 30 s when none does. The timer fires once
# an arm, so it is armed with the stall already on the stack: a machine that
# stops the child between a beat and the stall cannot use it up before. Another
# thread looks for the dump: faulthandler reads the stalled thread's frames
# without stopping it, and can find them invalid while that thread runs Python.
_BLOCK_THE_LOOP = r"""
import faulthandler
import sys
import threading
import time

arm = faulthandler.dump_traceback_later
dump_written = threading.Event()


def wait_until(condition):
    give_up = time.monotonic() + 30
    while not condition():
        if time.monotonic() > give_up:
            return False
        time.sleep(0.01)
    return True


def dumped():
    with open(sys.argv[1]) as stderr:
        return " in block_the_loop\n" in stderr.read()


def look_for_the_dump():
    if wait_until(dumped):
        dump_written.set()


def block_the_loop(timeout, file):
    faulthandler.dump_traceback_later = arm
    threading.Thread(target=look_for_the_dump, daemon=True).start()
    arm(timeout, file=file)
    dump_written.wait(30)
"""

_STALL_CHILD = (
    _BLOCK_THE_LOOP
    + r"""
import asyncio

from opal_server.loop_watchdog import LoopWatchdog


async def main():
    faulthandler.dump_traceback_later = block_the_loop
    watchdog = LoopWatchdog(0.3)
    watchdog.start()
    await asyncio.sleep(0.3)
    await watchdog.stop()


asyncio.run(main())
"""
)

# A server built the way a worker builds it, run through its startup and
# shutdown by TestClient. Its loop is stalled once its watchdog runs, and again
# once the server's own lifespan has ended, while the loop still runs: the
# loop's teardown cancels every task left, the watchdog's too. The second stall
# wraps the lifespan, because FastAPI runs no shutdown handler of an app that has
# one. The sleep on the loop after the first stall is longer than the watchdog's
# beat, so its timer is armed again before the shutdown.
_SERVER_CHILD = (
    _BLOCK_THE_LOOP
    + r"""
import asyncio
from contextlib import asynccontextmanager

from fastapi.testclient import TestClient
from opal_server.server import OpalServer


def stall_after_the_servers_shutdown():
    # Real time: a timer left armed fires on faulthandler's own thread, which no fake clock holds.
    time.sleep(1.0)
    print("stalled after the shutdown")


server = OpalServer(
    init_policy_watcher=False,
    init_publisher=False,
    broadcaster_uri=None,
    enable_jwks_endpoint=False,
)
server_lifespan = server.app.router.lifespan_context


@asynccontextmanager
async def lifespan_then_stall(app):
    async with server_lifespan(app):
        yield
    stall_after_the_servers_shutdown()


server.app.router.lifespan_context = lifespan_then_stall
with TestClient(server.app) as client:
    if not wait_until(lambda: server._loop_watchdog._task):
        sys.exit("the server did not start its event loop watchdog")
    faulthandler.dump_traceback_later = block_the_loop
    if not dump_written.wait(30):
        sys.exit("no dump names the stall")
    client.portal.call(asyncio.sleep, 0.3)
"""
)


@dataclass
class Run:
    """What a child on the stepped clock reported."""

    stderr: str
    arms: list[float]
    dumps: list[str]
    lags: list[float]

    @property
    def warnings(self) -> list[str]:
        return self.lines_with(WARNING_TEXT)

    def lines_with(self, text: str) -> list[str]:
        return [line for line in self.stderr.splitlines() if text in line]


def _dumps_naming(function: str, stderr: str) -> list[str]:
    """The stack dumps in ``stderr`` with a frame of ``function``.

    Each from the line of its timeout on.
    """
    starts = [
        dump.start()
        for dump in re.finditer(r"^Timeout \(\d+:\d\d:\d\d(?:\.\d+)?\)!$", stderr, re.MULTILINE)
    ]
    dumps = [stderr[start:end] for start, end in pairwise([*starts, len(stderr)])]
    frame = re.compile(rf'^\s+File ".*", line \d+ in {function}$', re.MULTILINE)
    return [dump for dump in dumps if frame.search(dump)]


def _child_env(**settings: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("OPAL_")}
    env["OPAL_AUTH_DISABLED"] = "true"
    env.update(settings)
    return env


def _received_lags(statsd: socket.socket) -> list[float]:
    lags = []
    while True:
        try:
            packet = statsd.recv(65535).decode()
        except BlockingIOError:
            return lags
        for line in packet.splitlines():
            sample = re.match(rf"{re.escape(LAG_METRIC)}:([^|]+)\|d", line)
            if sample:
                lags.append(float(sample.group(1)))


def _run_real(script: str, stderr_file: Path, env: dict[str, str]) -> tuple[str, str]:
    """Run a child whose stacks faulthandler writes; return its stdout and stderr."""
    with stderr_file.open("w") as stderr:
        done = subprocess.run(
            [sys.executable, "-c", script, str(stderr_file)],
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            check=False,
            timeout=50,  # within the test's own: a child that hangs is killed
            env=env,
        )
    assert done.returncode == 0, stderr_file.read_text()
    return done.stdout, stderr_file.read_text()


def _run(
    dump_after: float,
    stall: float = 0.0,
    *,
    run_before: float = 0.31,
    run_after: float = 0.3,
    stop_first: bool = False,
    block_after_stop: float = 0.0,
    failing_arms: range = range(0),
) -> Run:
    """Run a watchdog in a child, on the stepped clock."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as statsd:
        statsd.bind(("127.0.0.1", 0))
        statsd.settimeout(0.0)
        args = {
            "dump_after": dump_after,
            "stall": stall,
            "run_before": run_before,
            "run_after": run_after,
            "stop_first": stop_first,
            "block_after_stop": block_after_stop,
            "failing_arms": [failing_arms.start, failing_arms.stop],
            "metrics_port": statsd.getsockname()[1],
        }
        done = subprocess.run(
            [sys.executable, "-c", _WATCHDOG_CHILD, json.dumps(args)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=_child_env(),
        )
        assert done.returncode == 0, done.stderr
        report = json.loads(done.stdout.strip().splitlines()[-1])
        return Run(stderr=done.stderr, lags=_received_lags(statsd), **report)


def test_a_stall_past_the_threshold_writes_the_stalled_stack(tmp_path: Path) -> None:
    _, stderr = _run_real(_STALL_CHILD, tmp_path / "stderr", _child_env())

    [dump] = _dumps_naming("block_the_loop", stderr)
    assert dump.startswith("Timeout (0:00:00.300000)!")
    assert "(most recent call first):" in dump


@pytest.mark.parametrize("dump_after", [0.3, 10.0])
def test_a_loop_that_never_stalls_writes_nothing_and_reports_no_lag(dump_after: float) -> None:
    """A loop that never stalls writes nothing and reports no lag.

    A beat sleeps a quarter of the threshold, at most 0.5 s (at the default
    10 s), and its lag leaves that sleep out.
    """
    run = _run(dump_after=dump_after, run_before=2.0)

    assert run.dumps == []
    assert run.warnings == []
    assert run.lags, "no lag sample reached the metrics agent"
    assert max(run.lags) < 0.001, run.lags


def test_a_stall_logs_one_warning_and_one_late_beat() -> None:
    """A stall logs one WARNING and one late beat, which report the same lag.

    The late beat measures the stall less up to one beat (0.3 / 4 s here), and
    the WARNING reports the same lag.
    """
    run = _run(dump_after=0.3, stall=1.5)

    [warning] = run.warnings
    assert "WARNING" in warning
    [late] = [lag for lag in run.lags if lag >= 0.001]
    assert 1.5 - 0.3 / 4 <= late <= 1.5
    found = re.search(rf"{WARNING_TEXT} ([\d.]+)s", warning)
    assert found is not None, warning
    seconds = found.group(1)
    assert seconds == f"{late:.1f}", (warning, late)


def test_a_stall_under_a_second_is_measured_but_logs_no_warning() -> None:
    run = _run(dump_after=0.3, stall=0.6)

    assert run.warnings == []
    assert 0.5 <= max(run.lags) <= 0.6, run.lags


def test_zero_arms_nothing_and_still_reports_the_lag() -> None:
    run = _run(dump_after=0, stall=1.5)

    assert run.arms == []
    assert len(run.warnings) == 1, run.stderr
    assert [lag for lag in run.lags if lag >= 1.0], run.lags


@pytest.mark.parametrize("dump_after", [-1.0, math.nan, math.inf])
def test_a_negative_or_not_finite_threshold_arms_nothing(dump_after: float) -> None:
    run = _run(dump_after=dump_after)

    assert run.arms == []
    assert run.lags, "the lag is reported with the dump off"


def test_a_threshold_under_the_floor_is_raised_to_it() -> None:
    """A threshold under the floor of 0.2 s is raised to it, with a WARNING.

    Each beat re-arms faulthandler's timer, which starts a thread, and a beat
    runs every quarter of the threshold: 0.01 s would start 400 threads a
    second and dump at any 10 ms pause. The threshold is raised to 0.2 s, a
    beat every 0.05 s, with a WARNING naming the setting.
    """
    run = _run(dump_after=0.01, run_before=1.0, stall=0.5)

    assert run.dumps == ["block_the_loop"]
    assert set(run.arms) == {0.2}
    # 1.3 s of beats every 0.05 s is about 27 arms; at 0.01 s it is about 500.
    assert len(run.arms) <= 40
    [warning] = run.lines_with("OPAL_EVENT_LOOP_STALL_DUMP_SECONDS=0.01")
    assert "WARNING" in warning
    assert "a stall of 0.2s" in warning


def test_no_dump_comes_after_the_watchdog_stops() -> None:
    run = _run(dump_after=0.3, stop_first=True, stall=1.0, block_after_stop=1.0)

    assert run.arms, "the watchdog ran before it stopped"
    assert run.dumps == []


def test_the_server_dumps_a_stalled_worker_and_nothing_after_shutdown(tmp_path: Path) -> None:
    """The server dumps a stalled worker's stacks, and nothing after its shutdown.

    The watchdog is started with the worker's background tasks, read from the
    setting, and cancelled at shutdown: after the server's shutdown the loop
    stalls for a second, three times the threshold, and no dump names that
    stall.
    """
    stdout, stderr = _run_real(
        _SERVER_CHILD,
        tmp_path / "stderr",
        _child_env(OPAL_EVENT_LOOP_STALL_DUMP_SECONDS="0.3"),
    )

    assert "stalled after the shutdown" in stdout
    assert len(_dumps_naming("block_the_loop", stderr)) == 1, stderr
    assert _dumps_naming("stall_after_the_servers_shutdown", stderr) == []


def test_an_arm_that_fails_is_tried_again_at_the_next_beat() -> None:
    """Faulthandler starts a thread at each arm, which the OS can refuse, at a process limit say.

    The refusal costs that beat's arm, not the watchdog.
    """
    run = _run(dump_after=0.3, stall=1.5, failing_arms=range(1, 2))

    assert run.dumps == ["block_the_loop"]
    assert [lag for lag in run.lags if lag >= 1.5 - 0.3 / 4], run.lags
    assert len(run.warnings) == 1, run.stderr
    [error] = run.lines_with(ARM_FAILED_TEXT)
    assert "ERROR" in error
    assert "can't start new thread" in run.stderr
    [armed_again] = run.lines_with(ARMED_AGAIN_TEXT)
    assert re.search(r"again after \d+\.\ds without it", armed_again), armed_again


def test_a_watchdog_that_cannot_arm_still_reports_the_lag_and_dumps_nothing() -> None:
    """A watchdog that cannot arm still reports the lag, and dumps nothing.

    Every arm after the first fails, at each beat, and leaves the first timer
    armed: the watchdog cancels it, or it would write the stacks of a loop that
    never stalled 0.3 s later. One ERROR says so; the lag and the WARNING are
    reported as with the dump off.
    """
    run = _run(dump_after=0.3, run_before=1.0, stall=1.5, failing_arms=range(2, sys.maxsize))

    assert run.dumps == []
    [late] = [lag for lag in run.lags if lag >= 0.001]
    assert 1.5 - 0.3 / 4 <= late <= 1.5
    assert len(run.warnings) == 1, run.stderr
    assert len(run.arms) >= 10
    [error] = run.lines_with(ARM_FAILED_TEXT)
    assert "ERROR" in error
    assert run.lines_with(ARMED_AGAIN_TEXT) == []
