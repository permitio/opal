"""A worker whose event loop stalls says where it stopped, and for how long.

gunicorn kills a worker whose event loop stops for longer than its worker
timeout (30 s) without a word on where it was. The loop watchdog writes every
thread's stack to stderr once the loop has stalled for
OPAL_EVENT_LOOP_STALL_DUMP_SECONDS, from faulthandler's own thread, and once
the loop is back logs a WARNING for a stall of 1 s or more and reports how late
each of its beats ran as ``opal_server.event_loop.lag_seconds``.

Each case runs in a child interpreter: faulthandler keeps one timer per
process, and a dump goes to the process's stderr. The metric is read from a
UDP socket standing in for the DogStatsD agent.
"""

import json
import math
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

import pytest

LAG_METRIC = "permit.opal.opal_server.event_loop.lag_seconds"
WARNING_TEXT = "Event loop stalled for at least"
ARM_FAILED_TEXT = "The event loop watchdog could not arm faulthandler's timer"
ARMED_AGAIN_TEXT = "The event loop watchdog armed faulthandler's timer again"

# Runs a LoopWatchdog on an asyncio loop, stalls the loop in block_the_loop,
# and prints how many times the watchdog armed faulthandler's timer or tried
# to. The arms numbered in failing_arms (from 1) raise as faulthandler's does
# when the OS refuses its thread, and leave the timer armed before them as it
# was, as faulthandler does when it fails before it replaces that timer.
_WATCHDOG_CHILD = r"""
import asyncio
import faulthandler
import json
import sys
import time

from opal_common.monitoring import metrics
from opal_server.loop_watchdog import LoopWatchdog

args = json.loads(sys.argv[1])
failing_arms = range(*args["failing_arms"])
arms = []
_arm = faulthandler.dump_traceback_later


def counting_arm(*a, **k):
    arms.append(a)
    if len(arms) in failing_arms:
        raise RuntimeError("can't start new thread")
    return _arm(*a, **k)


faulthandler.dump_traceback_later = counting_arm
metrics.configure_metrics(True, "127.0.0.1", args["metrics_port"], "opal")


async def block_the_loop(seconds):
    time.sleep(seconds)


async def main():
    watchdog = LoopWatchdog(args["dump_after"])
    watchdog.start()
    await asyncio.sleep(args["run_before"])
    if args["stop_first"]:
        await watchdog.stop()
    if args["stall"]:
        await block_the_loop(args["stall"])
    await asyncio.sleep(args["run_after"])
    await watchdog.stop()
    if args["block_after_stop"]:
        time.sleep(args["block_after_stop"])


asyncio.run(main())
print(json.dumps({"arms": len(arms)}))
"""

# A server built the way a worker builds it, run through its startup and
# shutdown by TestClient. Its loop is stalled from a coroutine run on it, and
# again by a shutdown handler that runs after the server's own, while the loop
# still runs: the loop's teardown cancels every task left, the watchdog's too.
_SERVER_CHILD = r"""
import time

from fastapi.testclient import TestClient
from opal_server.server import OpalServer


async def stall_the_servers_loop():
    time.sleep(1.0)


async def stall_after_the_servers_shutdown():
    time.sleep(1.0)


server = OpalServer(
    init_policy_watcher=False,
    init_publisher=False,
    broadcaster_uri=None,
    enable_jwks_endpoint=False,
)
server.app.router.add_event_handler("shutdown", stall_after_the_servers_shutdown)
with TestClient(server.app) as client:
    time.sleep(0.3)
    client.portal.call(stall_the_servers_loop)
    time.sleep(0.3)
print("shut down")
"""


@dataclass
class Run:
    stderr: str
    stdout: str
    lags: list[float]

    @property
    def dumps(self) -> int:
        return len(
            re.findall(r"^Timeout \(\d+:\d\d:\d\d(?:\.\d+)?\)!$", self.stderr, re.M)
        )

    @property
    def warnings(self) -> list[str]:
        return self.lines_with(WARNING_TEXT)

    def lines_with(self, text: str) -> list[str]:
        return [line for line in self.stderr.splitlines() if text in line]

    @property
    def arms(self) -> int:
        return json.loads(self.stdout.strip().splitlines()[-1])["arms"]


def _child_env(**settings: str) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OPAL_")
    }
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


def _run(
    dump_after: float,
    stall: float = 0.0,
    *,
    run_before: float = 0.3,
    run_after: float = 0.3,
    stop_first: bool = False,
    block_after_stop: float = 0.0,
    failing_arms: range = range(0),
    script: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
) -> Run:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as statsd:
        statsd.bind(("127.0.0.1", 0))
        statsd.setblocking(False)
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
            [sys.executable, "-c", script or _WATCHDOG_CHILD, json.dumps(args)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env or _child_env(),
        )
        assert done.returncode == 0, done.stderr
        return Run(stderr=done.stderr, stdout=done.stdout, lags=_received_lags(statsd))


def test_a_stall_past_the_threshold_writes_the_stalled_stack():
    run = _run(dump_after=0.3, stall=1.0)

    assert run.dumps == 1, run.stderr
    assert "Timeout (0:00:00.300000)!" in run.stderr
    assert "(most recent call first):" in run.stderr
    assert re.search(r'^\s+File ".*", line \d+ in block_the_loop$', run.stderr, re.M), (
        run.stderr
    )


@pytest.mark.parametrize("dump_after", [0.3, 10.0])
def test_a_loop_that_never_stalls_writes_nothing_and_reports_no_lag(dump_after):
    """A beat sleeps a quarter of the threshold, at most 0.5 s (at the default 10 s),
    and its lag leaves that sleep out."""
    run = _run(dump_after=dump_after, run_before=2.0)

    assert run.dumps == 0, run.stderr
    assert run.warnings == []
    assert run.lags, "no lag sample reached the metrics agent"
    assert max(run.lags) < 0.25, run.lags


def test_a_stall_logs_one_warning_and_one_late_beat():
    """The late beat measures the stall less up to one beat (0.3 / 4 s here), and
    the WARNING reports the same lag."""
    run = _run(dump_after=0.3, stall=1.5)

    [warning] = run.warnings
    assert "WARNING" in warning
    late = [lag for lag in run.lags if lag >= 1.0]
    assert len(late) == 1, run.lags
    assert late[0] >= 1.5 - 0.3 / 4, run.lags
    seconds = re.search(rf"{WARNING_TEXT} ([\d.]+)s", warning).group(1)
    assert seconds == f"{late[0]:.1f}", (warning, late)


def test_a_stall_under_a_second_is_measured_but_logs_no_warning():
    run = _run(dump_after=0.3, stall=0.6)

    assert run.warnings == []
    assert 0.5 <= max(run.lags) < 1.0, run.lags


def test_zero_arms_nothing_and_still_reports_the_lag():
    run = _run(dump_after=0, stall=1.5)

    assert run.arms == 0
    assert run.dumps == 0, run.stderr
    assert len(run.warnings) == 1, run.stderr
    assert [lag for lag in run.lags if lag >= 1.0], run.lags


@pytest.mark.parametrize("dump_after", [-1.0, math.nan, math.inf])
def test_a_negative_or_not_finite_threshold_arms_nothing(dump_after):
    run = _run(dump_after=dump_after)

    assert run.arms == 0
    assert run.dumps == 0, run.stderr
    assert run.lags, "the lag is reported with the dump off"


def test_a_threshold_under_the_floor_is_raised_to_it():
    """Each beat re-arms faulthandler's timer, which starts a thread, and a beat
    runs every quarter of the threshold: 0.01 s would start 400 threads a
    second and dump at any 10 ms pause. The threshold is raised to 0.2 s, a
    beat every 0.05 s, with a WARNING naming the setting."""
    run = _run(dump_after=0.01, run_before=1.0, stall=0.5)

    assert run.dumps == 1, run.stderr
    assert "Timeout (0:00:00.200000)!" in run.stderr
    # 1.3 s of beats every 0.05 s is about 27 arms; at 0.01 s it is about 500.
    assert run.arms <= 40, run.arms
    [warning] = run.lines_with("OPAL_EVENT_LOOP_STALL_DUMP_SECONDS=0.01")
    assert "WARNING" in warning
    assert "a stall of 0.2s" in warning


def test_no_dump_comes_after_the_watchdog_stops():
    run = _run(dump_after=0.3, stop_first=True, stall=1.0, block_after_stop=1.0)

    assert run.dumps == 0, run.stderr


def test_the_server_dumps_a_stalled_worker_and_nothing_after_shutdown():
    """Started with the worker's background tasks, read from the setting, and
    cancelled at shutdown: after the server's shutdown the loop stalls for a
    second, three times the threshold, and no second dump comes."""
    run = _run(
        dump_after=0,
        script=_SERVER_CHILD,
        env=_child_env(OPAL_EVENT_LOOP_STALL_DUMP_SECONDS="0.3"),
    )

    assert "shut down" in run.stdout
    assert run.dumps == 1, run.stderr
    assert re.search(
        r'^\s+File ".*", line \d+ in stall_the_servers_loop$', run.stderr, re.M
    ), run.stderr


def test_an_arm_that_fails_is_tried_again_at_the_next_beat():
    """faulthandler starts a thread at each arm, which the OS can refuse, at a
    process limit say. The refusal costs that beat's arm, not the watchdog."""
    run = _run(dump_after=0.3, stall=1.5, failing_arms=range(1, 2))

    assert run.dumps == 1, run.stderr
    assert re.search(r'^\s+File ".*", line \d+ in block_the_loop$', run.stderr, re.M), (
        run.stderr
    )
    assert [lag for lag in run.lags if lag >= 1.5 - 0.3 / 4], run.lags
    assert len(run.warnings) == 1, run.stderr
    [error] = run.lines_with(ARM_FAILED_TEXT)
    assert "ERROR" in error
    assert "can't start new thread" in run.stderr
    [armed_again] = run.lines_with(ARMED_AGAIN_TEXT)
    assert re.search(r"again after \d+\.\ds without it", armed_again), armed_again


def test_a_watchdog_that_cannot_arm_still_reports_the_lag_and_dumps_nothing():
    """Every arm after the first fails, at each beat, and leaves the first timer
    armed: the watchdog cancels it, or it would write the stacks of a loop that
    never stalled 0.3 s later. One ERROR says so; the lag and the WARNING are
    reported as with the dump off."""
    run = _run(
        dump_after=0.3, run_before=1.0, stall=1.5, failing_arms=range(2, sys.maxsize)
    )

    assert run.dumps == 0, run.stderr
    late = [lag for lag in run.lags if lag >= 1.0]
    assert len(late) == 1, run.lags
    assert late[0] >= 1.5 - 0.3 / 4, run.lags
    assert max(lag for lag in run.lags if lag < 1.0) < 0.25, run.lags
    assert len(run.warnings) == 1, run.stderr
    assert run.arms >= 10, run.arms
    [error] = run.lines_with(ARM_FAILED_TEXT)
    assert "ERROR" in error
    assert run.lines_with(ARMED_AGAIN_TEXT) == []
