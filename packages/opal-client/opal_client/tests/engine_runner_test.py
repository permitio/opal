import asyncio
import contextlib
import json
import os
import select
import signal
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_client.config import EngineLogFormat, opal_client_config
from opal_client.engine.logger import log_engine_output_opa
from opal_client.engine.options import (
    AuthenticationScheme,
    AuthorizationScheme,
    LogLevel,
    OpaServerOptions,
)
from opal_client.engine.runner import CedarRunner, OpaRunner, PolicyEngineRunner
from opal_client.policy.options import ConnRetryOptions
from opal_common.tests.keyless_start import free_port
from opal_common.tests.log_capture import (
    CapturedRecords,
    capture_records,
    starting_with,
)
from opal_common.tests.loop_clock import LoopClock
from tenacity import RetryError, stop_after_attempt

_AN_HOUR = 3600


@pytest.mark.parametrize(
    "options",
    [
        # the default production path - INLINE_OPA_CONFIG resolves to
        # OpaServerOptions.model_validate({}), so every option is a default
        OpaServerOptions.model_validate({}),
        OpaServerOptions(),
        OpaServerOptions(log_level="debug"),
        OpaServerOptions(log_level=LogLevel.debug),
        OpaServerOptions(authentication=AuthenticationScheme.token),
        OpaServerOptions(authorization=AuthorizationScheme.basic),
    ],
)
def test_opa_cli_options_are_all_exactly_str(options: OpaServerOptions) -> None:
    """Every value handed to the OPA cli must be exactly ``str``.

    ``runner.py`` builds argv with ``f"{k}={v}"``, so an enum member surviving
    the dump renders as ``LogLevel.info`` and OPA rejects the flag at parse
    time.

    Note this asserts ``type(value) is str`` rather than ``isinstance``: these
    enums are ``str`` mixins, so ``isinstance(LogLevel.info, str)`` is True and
    an ``isinstance`` check would pass on exactly the broken value. Guards the
    whole class of regression, not just the fields set above.
    """
    for key, value in options.get_cli_options_dict().items():
        assert type(value) is str, f"{key} is {type(value).__name__}, not str"


def test_opa_cli_argv_for_all_defaults() -> None:
    """The default production path: ``OpaServerOptions.model_validate({})``."""
    options = OpaServerOptions.model_validate({})

    argv = [f"{k}={v}" for k, v in options.get_cli_options_dict().items()]

    assert argv == [
        "--addr=127.0.0.1:8181",
        "--authentication=off",
        "--authorization=off",
        "--log-level=info",
    ]


def test_opa_cli_explicit_value_does_not_leak_other_defaults() -> None:
    """Setting one option must not leave the untouched ones as enum members."""
    options = OpaServerOptions(log_level=LogLevel.debug)

    argv = [f"{k}={v}" for k, v in options.get_cli_options_dict().items()]

    assert argv == [
        "--addr=127.0.0.1:8181",
        "--authentication=off",
        "--authorization=off",
        "--log-level=debug",
    ]


def _engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str = "",
    logs_format: EngineLogFormat = EngineLogFormat.NONE,
) -> OpaRunner:
    """A runner whose engine is a shell script that runs ``command``."""
    script = tmp_path / "engine.sh"
    script.write_text(f"#!/bin/sh\n{command}\n")
    script.chmod(0o700)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_EXEC_PATH", str(script))
    # However slow the machine: every run that ends by itself is short, and a stop waits for
    # the engine's output and end until the test moves the loop's clock on.
    monkeypatch.setattr("opal_client.engine.runner._LONGEST_RESTART_WAIT_SECONDS", _AN_HOUR)
    monkeypatch.setattr("opal_client.engine.runner._LONGEST_STOP_SECONDS", _AN_HOUR)
    return OpaRunner(options=OpaServerOptions(), piped_logs_format=logs_format)


@pytest.mark.asyncio
async def test_an_engine_that_ends_before_it_is_healthy_logs_one_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An engine that keeps failing is started again and again: no start logs a traceback."""
    runner = _engine(tmp_path, monkeypatch)

    async def unhealthy() -> bool:
        return False

    monkeypatch.setattr(runner, "health_check", unhealthy)
    run_once = runner._run_process_until_terminated.retry_with(stop=stop_after_attempt(1))

    with capture_records() as records:
        with pytest.raises(RetryError):
            await run_once(runner)
        await asyncio.wait_for(asyncio.gather(*runner._background_tasks), timeout=30)

    [failure] = starting_with(records.deployed, "Engine failed health check")
    assert failure["message"] == "Engine failed health check: it ended before it was healthy"
    assert (failure["level"].name, failure["exception"]) == ("ERROR", None)


@pytest.mark.asyncio
async def test_an_engine_that_is_slow_to_start_is_checked_until_it_is_healthy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(tmp_path, monkeypatch, "exec sleep 60")
    started = asyncio.Event()
    checks = 0
    sleep = asyncio.sleep

    async def healthy_after_a_hundred_checks() -> bool:
        nonlocal checks
        checks += 1
        return checks > 100

    async def no_wait(_seconds: float) -> None:
        await sleep(0)

    async def dependent_tasks() -> None:
        started.set()

    monkeypatch.setattr(runner, "health_check", healthy_after_a_hundred_checks)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    monkeypatch.setattr("opal_client.engine.runner._LATE_ENGINE_SECONDS", 0)
    runner.register_process_initial_start_callbacks([dependent_tasks])

    with capture_records() as records:
        async with asyncio.timeout(30), runner:
            await started.wait()

    [late] = [record for record in records.deployed if record["level"].name == "ERROR"]
    assert late["message"].startswith("The policy engine is not healthy after 0 seconds")


@pytest.mark.asyncio
async def test_the_checks_of_an_engine_that_starts_are_never_far_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(tmp_path, monkeypatch, "exec sleep 60")
    waits: list[float] = []
    sleep = asyncio.sleep

    async def healthy_after_five_waits() -> bool:
        return len(waits) >= 5

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)
        await sleep(0)

    monkeypatch.setattr(runner, "health_check", healthy_after_five_waits)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    async with asyncio.timeout(30), runner:
        pass

    assert waits == [0.05, 0.1, 0.2, 0.25, 0.25]


@pytest.mark.parametrize("runner_class", [OpaRunner, CedarRunner])
@pytest.mark.parametrize(
    ("status", "reason"),
    [(503, "answered 503"), (None, "ClientConnectorError: Cannot connect to host 127.0.0.1")],
)
@pytest.mark.asyncio
async def test_the_error_for_an_engine_that_is_not_healthy_says_why(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    runner_class: type[OpaRunner | CedarRunner],
    status: int | None,
    reason: str,
) -> None:
    _engine(tmp_path, monkeypatch, "exec sleep 60")
    monkeypatch.setattr(
        opal_client_config, "INLINE_CEDAR_EXEC_PATH", opal_client_config.INLINE_OPA_EXEC_PATH
    )
    monkeypatch.setattr("opal_client.engine.runner._LATE_ENGINE_SECONDS", 0)
    # the check's answer, not its time limit, says why
    monkeypatch.setattr(
        opal_client_config, "POLICY_STORE_CONN_RETRY", ConnRetryOptions(wait_time=_AN_HOUR)
    )

    async def answer(_request: web.Request) -> web.Response:
        return web.Response(status=200 if status is None else status)

    app = web.Application()
    app.router.add_get("/{path:.*}", answer)
    async with TestServer(app) as server:
        port = free_port() if status is None else server.port
        monkeypatch.setattr(
            opal_client_config, "POLICY_STORE_URL", f"http://user:a-password@127.0.0.1:{port}"
        )
        with capture_records() as records:
            [(level, message), *_] = await _run_until(
                runner_class(), records, "The policy engine is not healthy", count=1
            )

    assert level == "ERROR"
    assert reason in message
    assert f"127.0.0.1:{port}/" in message
    assert "a-password" not in message


def _never_healthy(runner: PolicyEngineRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unhealthy() -> bool:
        return False

    monkeypatch.setattr(runner, "health_check", unhealthy)


def _starts(tmp_path: Path) -> int:
    """How often an engine was started whose script appends a line to the file ``starts``."""
    starts = tmp_path / "starts"
    return len(starts.read_text().splitlines()) if starts.exists() else 0


async def _wait_for(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(30):
        while not condition():  # noqa: ASYNC110  # a process that starts or ends sets no event
            await asyncio.sleep(0.01)


def _stopped_groups(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The process groups that get a SIGTERM from now on; each signal finds its group gone."""
    groups: list[int] = []
    send = os.killpg

    def signal_a_group_that_is_gone(group: int, number: int) -> None:
        if number == signal.SIGTERM:
            groups.append(group)
        send(group, number)
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", signal_a_group_that_is_gone)
    return groups


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["exit 3", "exit 0", "kill -9 $$"])
async def test_the_stop_just_after_the_engine_ended_leaves_no_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    runner = _engine(tmp_path, monkeypatch, command)
    _never_healthy(runner, monkeypatch)
    # However slow the machine: the output of this engine, which no other process holds, is
    # read to its end, and no engine starts again before the stop, so none gets a SIGTERM.
    monkeypatch.setattr("opal_client.engine.runner._LAST_OUTPUT_SECONDS", _AN_HOUR)
    _RestartWaits(monkeypatch)
    tasks = asyncio.all_tasks()
    runner.start()
    await _wait_for(lambda: runner._process is not None and runner._process.returncode is not None)
    signalled = _stopped_groups(monkeypatch)

    await asyncio.wait_for(runner.stop(), timeout=30)

    assert signalled == []
    assert asyncio.all_tasks() == tasks


@pytest.mark.asyncio
async def test_an_engine_that_fails_when_it_is_stopped_is_not_started_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(
        tmp_path,
        monkeypatch,
        f"trap 'exit 3' TERM\necho >> {tmp_path}/starts\nwhile :; do sleep 0.1; done",
    )
    _never_healthy(runner, monkeypatch)
    tasks = asyncio.all_tasks()
    runner.start()
    await _wait_for(lambda: _starts(tmp_path) == 1)
    signalled = _stopped_groups(monkeypatch)

    await runner.stop()
    await _wait_for(lambda: asyncio.all_tasks() == tasks)

    assert runner._process is not None
    assert signalled == [runner._process.pid]
    assert runner._process.returncode == 3
    assert _starts(tmp_path) == 1


@contextlib.contextmanager
def _engine_processes(tmp_path: Path) -> Generator[Callable[..., bool]]:
    """Whether a process runs of an engine whose script opens the pipe ``alive`` first.

    Each process that the script starts holds the pipe open too.
    """
    os.mkfifo(tmp_path / "alive")
    reader = os.open(tmp_path / "alive", os.O_RDONLY | os.O_NONBLOCK)

    def run(wait: float = 0) -> bool:
        """Whether one runs, after waiting up to ``wait`` seconds for none to."""
        select.select([reader], [], [], wait)
        try:
            return os.read(reader, 1) != b""
        except BlockingIOError:
            return True

    try:
        yield run
    finally:
        os.close(reader)


_IGNORE_SIGTERM = "trap '' TERM; echo >> {dir}/ready; while :; do sleep 0.1; done"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("trap 'sleep 1.5; exit 3' TERM; echo >> {dir}/ready; while :; do sleep 0.1; done", 3),
        (_IGNORE_SIGTERM, -9),
        # a start script that ends at once, and what it runs does not
        (f"({_IGNORE_SIGTERM}) & wait", -15),
        (f"({_IGNORE_SIGTERM}) >/dev/null 2>&1 & wait", -15),
    ],
    ids=["slow", "ignores", "child-ignores", "silent-child-ignores"],
)
async def test_no_process_of_the_engine_runs_once_the_runner_is_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, code: int
) -> None:
    script = f"exec 3> {tmp_path}/alive\n{command.format(dir=tmp_path)}"
    runner = _engine(tmp_path, monkeypatch, script)
    _never_healthy(runner, monkeypatch)
    clock = LoopClock()

    with _engine_processes(tmp_path) as engine_runs, capture_records() as records:
        runner.start()
        await _wait_for((tmp_path / "ready").exists)
        assert engine_runs()
        stopping = asyncio.create_task(runner.stop())
        await _wait_for(lambda: ("INFO", "Stopping policy engine") in _lines(records, "Stopping"))
        if code == -15:  # the start script ends by its SIGTERM, before the stop's limit is over
            process = runner._process
            await _wait_for(lambda: process is not None and process.returncode is not None)
        if code != 3:  # what ignores its SIGTERM ends once the stop's limit is over
            clock.advance(_AN_HOUR)
        async with asyncio.timeout(30):
            await stopping
        assert _lines(records, "Policy engine exited") == [
            ("INFO", f"Policy engine exited with return code: {code}")
        ]
        await _wait_for(lambda: not engine_runs())


@pytest.mark.asyncio
async def test_a_stop_while_the_engine_is_started_leaves_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Whatever the runner had done of the start, one step of the event loop after the other."""
    engines: list[asyncio.subprocess.Process] = []
    create = asyncio.create_subprocess_exec

    async def create_and_note(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        engine = await create(*args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_and_note)
    runner = _engine(tmp_path, monkeypatch, "exec sleep 60")
    tasks = asyncio.all_tasks()

    for steps in range(20):
        runner = OpaRunner(options=OpaServerOptions())
        _never_healthy(runner, monkeypatch)
        runner.start()
        for _ in range(steps):
            await asyncio.sleep(0)
        await runner.stop()

        assert [engine for engine in engines if engine.returncode is None] == []
        assert asyncio.all_tasks() == tasks
    assert engines


@pytest.mark.asyncio
async def test_the_engine_is_started_again_though_a_process_of_the_last_one_holds_its_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = f"exec 3> {tmp_path}/alive\necho >> {tmp_path}/starts\nsleep 60 &\nexit 3"
    runner = _engine(tmp_path, monkeypatch, script)
    _never_healthy(runner, monkeypatch)

    with _engine_processes(tmp_path) as engine_runs, capture_records() as records:
        exits = await _run_until(runner, records, "Policy engine exited", count=2)
        await _wait_for(lambda: not engine_runs())

    assert exits[:2] == [("WARNING", "Policy engine exited with return code: 3")] * 2


@pytest.mark.asyncio
async def test_an_engine_whose_output_cannot_be_read_is_stopped_before_the_next_one_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(tmp_path, monkeypatch, "exec sleep 60")
    _never_healthy(runner, monkeypatch)
    codes_at_start: list[int | None] = []

    async def cannot_read() -> None:
        msg = "no more output"
        raise OSError(msg)

    def note_the_last_engine() -> str:
        if runner._process is not None:
            codes_at_start.append(runner._process.returncode)
        return opal_client_config.INLINE_OPA_EXEC_PATH or ""

    monkeypatch.setattr(runner, "pipe_logs", cannot_read)
    monkeypatch.setattr(runner, "get_executable_path", note_the_last_engine)
    waits = _RestartWaits(monkeypatch)

    with capture_records() as records:
        runner.start()
        (await waits.next_one()).set_result(None)
        await waits.next_one()  # after the second engine, which is not started again
        await asyncio.wait_for(runner.stop(), timeout=30)

    failures = _lines(records, "Could not run the policy engine")
    assert failures[0][1].startswith("Could not run the policy engine: OSError: no more output")
    assert codes_at_start == [-9]


@pytest.mark.asyncio
async def test_the_engine_ends_with_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Which cancels each task, as ``asyncio.run`` does, whether the runner was stopped or not."""
    runner = _engine(tmp_path, monkeypatch, f"echo >> {tmp_path}/starts\nexec sleep 60")
    _never_healthy(runner, monkeypatch)
    others = asyncio.all_tasks()
    runner.start()
    await _wait_for(lambda: _starts(tmp_path) == 1)

    tasks = asyncio.all_tasks() - others
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks, timeout=30)

    assert asyncio.all_tasks() == others
    assert runner._process is not None
    assert runner._process.returncode == -9


@pytest.mark.asyncio
async def test_a_cancelled_wait_for_the_runner_leaves_it_to_the_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(tmp_path, monkeypatch, f"echo >> {tmp_path}/starts\nexec sleep 60")
    _never_healthy(runner, monkeypatch)
    runner.start()
    await _wait_for(lambda: _starts(tmp_path) == 1)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(runner.wait_until_done(), timeout=0.01)
    await runner.stop()

    assert runner._process is not None
    assert runner._process.returncode == -15


@pytest.mark.asyncio
async def test_the_stop_of_an_engine_that_is_not_healthy_yet_ends_the_wait_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(tmp_path, monkeypatch, f"echo >> {tmp_path}/starts\nexec sleep 60")
    _never_healthy(runner, monkeypatch)

    async def use_the_engine() -> None:
        async with runner:
            await runner.wait_until_done()

    with capture_records() as records:
        use = asyncio.create_task(use_the_engine())
        await _wait_for(lambda: _starts(tmp_path) == 1)
        await runner.stop()
        await asyncio.wait_for(use, timeout=30)

    assert starting_with(records.deployed, "Engine failed health check") == []


def _lines(records: CapturedRecords, prefix: str) -> list[tuple[str, str]]:
    """The level and message of each line the runner logs that starts with ``prefix``."""
    return [
        (record["level"].name, record["message"])
        for record in starting_with(records.deployed, prefix)
        if record["name"].startswith("opal_client.engine.")
    ]


async def _run_until(
    runner: PolicyEngineRunner, records: CapturedRecords, prefix: str, count: int = 1
) -> list[tuple[str, str]]:
    """Runs the engine until ``count`` lines start with ``prefix``, then stops it."""
    runner.start()
    await _wait_for(lambda: len(_lines(records, prefix)) >= count)
    await runner.stop()
    return _lines(records, prefix)


class _RestartWaits:
    """Stands in for the runner's waits before it starts the engine again.

    Each wait ends once the test sets the result of its future.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[float] = []
        self._started: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
        monkeypatch.setattr(
            PolicyEngineRunner._run_process_until_terminated.retry, "sleep", self._wait
        )

    async def _wait(self, seconds: float) -> None:
        self.asked.append(seconds)
        end = cast("asyncio.Future[None]", asyncio.get_running_loop().create_future())
        self._started.put_nowait(end)
        await end

    async def next_one(self) -> asyncio.Future[None]:
        """The next wait, once it has started: setting its result ends it."""
        async with asyncio.timeout(30):
            return await self._started.get()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "code", "expected"),
    [
        ("exit 3", 3, [0.5, 1, 2, 4, 8, 10, 10]),
        ("exit 0", 0, [0, 0.5, 0.5, 0.5, 0.5]),
        ("kill -9 $$", -9, [0, 0.5, 0.5, 0.5, 0.5]),
    ],
    ids=str,
)
async def test_an_engine_that_ends_before_it_is_healthy_is_one_warning_and_starts_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str,
    code: int,
    expected: list[float],
) -> None:
    """An error code is followed by longer and longer waits, a signal or code 0 is not."""
    runner = _engine(tmp_path, monkeypatch, f"echo >> {tmp_path}/starts\n{command}")
    _never_healthy(runner, monkeypatch)
    waits = _RestartWaits(monkeypatch)

    with capture_records() as records:
        runner.start()
        for _ in expected[1:]:
            (await waits.next_one()).set_result(None)
        await waits.next_one()  # after the last engine, which is not started again
        await asyncio.wait_for(runner.stop(), timeout=30)

    exits = _lines(records, "Policy engine exited")
    warning = f"Policy engine exited with return code: {code}"
    assert exits == [("WARNING", warning)] * len(expected)
    assert _starts(tmp_path) == len(expected)
    assert _lines(records, "Could not run the policy engine") == []
    assert waits.asked == expected


async def _healthy() -> bool:
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [signal.SIGKILL, signal.SIGTERM])
async def test_a_healthy_engine_that_is_killed_again_and_again_starts_again_without_a_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ending: signal.Signals
) -> None:
    """However short its runs are: a kill for want of memory comes while it loads."""
    runner = _engine(tmp_path, monkeypatch, "exec sleep 60")
    monkeypatch.setattr(runner, "health_check", _healthy)
    waits = _RestartWaits(monkeypatch)
    loads: asyncio.Queue[int] = asyncio.Queue()

    async def load() -> None:
        assert runner._process is not None
        loads.put_nowait(runner._process.pid)

    runner.register_process_initial_start_callbacks([load])
    runner.register_process_restart_callbacks([load])

    engines: list[int] = []
    async with asyncio.timeout(30), runner:
        for _ in range(5):
            engines.append(await loads.get())
            os.killpg(engines[-1], ending)
        engines.append(await loads.get())

    assert len(set(engines)) == 6
    assert waits.asked == []


@pytest.mark.asyncio
async def test_a_healthy_engine_that_ends_with_an_error_code_starts_again_after_a_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Such as an OPA that panics on each policy it gets."""
    runner = _engine(tmp_path, monkeypatch, f"while [ ! -e {tmp_path}/end ]; do :; done; exit 2")
    monkeypatch.setattr(runner, "health_check", _healthy)
    waits = _RestartWaits(monkeypatch)

    async with asyncio.timeout(30), runner:
        (tmp_path / "end").touch()
        await waits.next_one()

    assert waits.asked == [0.5]


@pytest.mark.asyncio
async def test_a_healthy_engine_is_loaded_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(tmp_path, monkeypatch, "exec sleep 60")
    monkeypatch.setattr(runner, "health_check", _healthy)
    waits: list[float] = []
    sleep = asyncio.sleep

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)
        await sleep(0)

    loaded = asyncio.Event()

    async def load() -> None:
        loaded.set()

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    runner.register_process_initial_start_callbacks([load])
    async with asyncio.timeout(30), runner:
        await loaded.wait()

    assert waits == []


@pytest.mark.asyncio
async def test_the_end_of_an_engine_that_was_up_is_told_before_the_wait_to_start_it_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The client says from then on that it is not ready, and not only once the wait is over."""
    runner = _engine(tmp_path, monkeypatch, "exit 3")
    _never_healthy(runner, monkeypatch)
    runner._process_was_never_up_before = False
    told: list[datetime] = []
    runner.register_before_process_restart_callbacks([lambda: told.append(datetime.now(UTC))])
    waits = _RestartWaits(monkeypatch)

    with capture_records() as records:
        runner.start()
        await waits.next_one()  # which does not end
        await asyncio.wait_for(runner.stop(), timeout=30)

    assert told[-1] >= starting_with(records.deployed, "Policy engine exited")[0]["time"]


@pytest.mark.asyncio
async def test_an_engine_that_ran_for_long_is_started_again_without_a_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Its run ends with no error, which is what starts the wait."""
    runner = _engine(tmp_path, monkeypatch, "exit 3")
    monkeypatch.setattr("opal_client.engine.runner._LONGEST_RESTART_WAIT_SECONDS", 0)
    _never_healthy(runner, monkeypatch)

    with capture_records() as records:
        await asyncio.wait_for(runner._run_process_until_terminated(), timeout=30)

    assert _lines(records, "Policy engine exited") == [
        ("WARNING", "Policy engine exited with return code: 3")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("ends_at_once", [False, True])
async def test_the_exit_of_an_engine_that_the_client_stops_is_not_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, ends_at_once: bool
) -> None:
    script = f"exec 3> {tmp_path}/alive\necho 'error: told to stop'; exec sleep 60"
    runner = _engine(tmp_path, monkeypatch, script)

    async def healthy() -> bool:
        return True

    monkeypatch.setattr(runner, "health_check", healthy)
    with _engine_processes(tmp_path) as engine_runs, capture_records() as records:
        if ends_at_once:
            send = os.killpg

            def signal_and_let_it_end(group: int, number: int) -> None:
                send(group, number)
                # the engine has ended before the runner sees that it is stopped
                assert not engine_runs(30)

            monkeypatch.setattr(os, "killpg", signal_and_let_it_end)
        async with asyncio.timeout(30), runner:
            await _wait_for(engine_runs)  # once the script holds the pipe
        await _wait_for(lambda: len(_lines(records, "Policy engine exited")) > 0)

    assert _lines(records, "Policy engine exited") == [
        ("INFO", "Policy engine exited with return code: -15")
    ]


def _no_such_file(tmp_path: Path) -> str:
    return str(tmp_path / "no-such-opa")


def _not_executable(tmp_path: Path) -> str:
    binary = tmp_path / "opa"
    binary.write_text("")
    binary.chmod(0o600)
    return str(binary)


def _not_in_path(_tmp_path: Path) -> str:
    return ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("executable", "error"),
    [
        (_no_such_file, "FileNotFoundError: [Errno 2] No such file or directory: '{path}'"),
        (_not_executable, "PermissionError: [Errno 13] Permission denied: '{path}'"),
        (_not_in_path, "FileNotFoundError: OPA executable not found in PATH"),
    ],
)
async def test_an_engine_that_cannot_be_started_is_an_error_at_each_attempt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    executable: Callable[[Path], str],
    error: str,
) -> None:
    path = executable(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_EXEC_PATH", path)
    runner = OpaRunner(options=OpaServerOptions())

    with capture_records() as records:
        failures = await _run_until(runner, records, "Could not run the policy engine", count=2)

    expected = f"Could not run the policy engine: {error.format(path=path)}. Trying again in"
    assert [(level, message.startswith(expected)) for level, message in failures] == [
        ("ERROR", True)
    ] * len(failures)


def _opa_log_line(level: str, message: str) -> str:
    return json.dumps({"level": level, "msg": message, "time": "2026-12-20T03:47:49Z"})


def _decision_log_line(value: str) -> str:
    """OPA's log of a query whose input holds ``value``, which is JSON."""
    return f'{{"input":{{"value":{value}}},"level":"info","msg":"Decision Log"}}'


# An integer that int() refuses, and a nesting that overflows the stack of json.loads.
_LONG_INTEGER = _decision_log_line("1" * 5000)
_DEEP_LIST = _decision_log_line("[" * 200_000 + "]" * 200_000)

# What OPA 1.x and cedar-agent 0.2 print when they end with an error code.
_OPA_POLICY_ERROR = (
    "error: load error: 1 error occurred during loading: /in/authz.rego:5: rego_parse_error: "
    "unexpected } token"
)
_OPA_FLAG_ERROR = "Error: unknown flag: --no-such-flag"
_OPA_LISTEN_ERROR = _opa_log_line("error", "Listener failed.")
_CEDAR_LISTEN_ERROR = (
    "2026-12-20T03:47:58.301960884+00:00 ERROR cedar_agent - Cedar-Agent shut down with error: "
    "binding failed: Address already in use (os error 98)"
)
_CEDAR_INFO = "2026-12-20T03:47:58.301840675+00:00 INFO rocket::launch::_ - Init Policies (ignite)"
# Lines in the form of cedar-agent 0.3's log, and the line it ends with when it does not start.
_CEDAR_03_INFO = "2026-12-24T10:15:02.118264Z  INFO rocket::launch: Rocket has launched"
_CEDAR_03_WARN = (
    "2026-12-24T10:15:02.104733Z  WARN cedar_agent: Ignored an environment variable. "
    "Invalid value for LOG_LEVEL: expected off, error, warn, info, debug or trace"
)
_CEDAR_03_ERROR = (
    "2026-12-24T10:15:09.551027Z ERROR cedar_agent::routes::policies: "
    "The agent ran out of stack for policy deep.cedar"
)
_CEDAR_03_START_ERROR = "Error: Invalid value for CEDAR_AGENT_PORT: invalid digit found in string"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("redirect", "output", "shown"),
    [
        # the source line that a Rego error quotes may hold a token
        (
            "",
            [_OPA_POLICY_ERROR, '\tallow if { input.identity == "a-token" }', "\t      ^"],
            [_OPA_POLICY_ERROR],
        ),
        (
            ">&2",
            [_OPA_FLAG_ERROR, "Usage:", "  opa run [flags]", "", "Flags:", *["  --addr"] * 50],
            [_OPA_FLAG_ERROR, "Usage:", "Flags:"],
        ),
        (
            ">&2",
            [
                _opa_log_line("info", "Initializing server."),
                _OPA_LISTEN_ERROR,
                _opa_log_line("info", "Server shutdown."),
            ],
            [_OPA_LISTEN_ERROR],
        ),
        # the same error in OPA's log, where the source line follows it in the message
        (
            ">&2",
            [_opa_log_line("error", f'{_OPA_POLICY_ERROR}\n\tinput.identity == "a-token"\n\t ^')],
            [_opa_log_line("error", _OPA_POLICY_ERROR)],
        ),
        # a backslash and an n that are no new line
        (
            ">&2",
            [_opa_log_line("error", "no such file: C:\\new\nnext")],
            [_opa_log_line("error", "no such file: C:\\new")],
        ),
        (">&2", [_LONG_INTEGER, _OPA_LISTEN_ERROR], [_OPA_LISTEN_ERROR]),
        (">&2", [_DEEP_LIST, _OPA_LISTEN_ERROR], [_OPA_LISTEN_ERROR]),
        (">&2", [_CEDAR_INFO, _CEDAR_LISTEN_ERROR], [_CEDAR_LISTEN_ERROR]),
        (">&2", [_CEDAR_03_WARN, _CEDAR_03_INFO, _CEDAR_03_ERROR], [_CEDAR_03_ERROR]),
        (">&2", [_CEDAR_03_START_ERROR], [_CEDAR_03_START_ERROR]),
        # a crash after many errors that did not end the engine
        (
            ">&2",
            [*[_opa_log_line("error", "Bundle load failed")] * 10, "panic: out of memory"],
            ["panic: out of memory"],
        ),
        # a stack trace longer than what is shown
        (
            ">&2",
            ["fatal error: concurrent map writes", *["main.handle(0x1)", "\tmain.go:7"] * 30],
            ["fatal error: concurrent map writes", *["main.handle(0x1)"] * 9],
        ),
        # no end of line, and longer than the stream's buffer
        ("", ["error: " + "x" * 200_000], ["error: " + "x" * 993]),
        ("", ["{not json"], ["{not json"]),
    ],
    ids=[
        "policy",
        "flag",
        "listen",
        "bundle",
        "backslash",
        "long-integer",
        "deep-list",
        "cedar",
        "cedar-0.3",
        "cedar-0.3-start",
        "crash",
        "trace",
        "long",
        "braces",
    ],
)
async def test_the_warning_of_an_exit_with_an_error_code_shows_the_engines_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    redirect: str,
    output: list[str],
    shown: list[str],
) -> None:
    """With the default log format, which logs nothing else of the engine's output."""
    (tmp_path / "output").write_text("\n".join(output))
    runner = _engine(tmp_path, monkeypatch, f"cat {tmp_path}/output {redirect}\nexit 1")
    _never_healthy(runner, monkeypatch)

    with capture_records() as records:
        [exited, *_] = await _run_until(runner, records, "Policy engine exited")

    assert exited == (
        "WARNING",
        f"Policy engine exited with return code: 1. Its errors: {' | '.join(shown)}",
    )
    levels = [level for level, message in _lines(records, "") if shown[0] in message]
    assert set(levels) == {"WARNING"}
    assert [line for line in _lines(records, "") if "a-token" in line[1]] == []


@pytest.mark.asyncio
async def test_a_logged_output_stays_at_info_beside_the_warning_of_the_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "output").write_text(f"reading /in\n{_OPA_POLICY_ERROR}\n")
    runner = _engine(tmp_path, monkeypatch, f"cat {tmp_path}/output\nexit 1", EngineLogFormat.HTTP)
    _never_healthy(runner, monkeypatch)

    with capture_records() as records:
        [exited, *_] = await _run_until(runner, records, "Policy engine exited")

    assert exited[0] == "WARNING"
    assert exited[1].endswith(f"Its errors: reading /in | {_OPA_POLICY_ERROR}")
    assert _lines(records, "reading /in")[0] == ("INFO", "reading /in")
    assert _lines(records, "error: ")[0] == ("INFO", _OPA_POLICY_ERROR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line",
    [_LONG_INTEGER, _DEEP_LIST, '{"level": 30, "msg": "from a wrapper"}'],
    ids=["long-integer", "deep-list", "numeric-level"],
)
async def test_an_engine_runs_on_whatever_line_it_prints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str
) -> None:
    (tmp_path / "output").write_text(f"{line}\nthe next line\n")
    runner = _engine(
        tmp_path,
        monkeypatch,
        f"echo >> {tmp_path}/starts\ncat {tmp_path}/output\nexec sleep 60",
        EngineLogFormat.FULL,
    )
    _never_healthy(runner, monkeypatch)

    with capture_records() as records:
        await _run_until(runner, records, "the next line")

    assert _starts(tmp_path) == 1
    assert [level for level, _ in _lines(records, "") if level == "ERROR"] == []


@pytest.mark.asyncio
async def test_a_line_that_cannot_be_handled_is_an_error_and_the_next_one_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _engine(
        tmp_path,
        monkeypatch,
        f"echo >> {tmp_path}/starts\necho odd\necho even\nexec sleep 60",
        EngineLogFormat.FULL,
    )
    _never_healthy(runner, monkeypatch)
    handle = runner.handle_log_line

    async def fail_on_odd(line: bytes) -> bool:
        if line == b"odd\n":
            msg = "cannot handle it"
            raise RuntimeError(msg)
        return await handle(line)

    monkeypatch.setattr(runner, "handle_log_line", fail_on_odd)

    with capture_records() as records:
        await _run_until(runner, records, "even")

    assert _lines(records, "Could not") == [
        (
            "ERROR",
            "Could not handle a line of the policy engine's output: RuntimeError: cannot handle it",
        )
    ]
    assert _starts(tmp_path) == 1


def test_opa_writes_only_its_errors_when_its_log_is_not_shown() -> None:
    """The client then reads no line per request, and OPA writes none."""

    def log_level(logs_format: EngineLogFormat) -> list[str]:
        options = OpaServerOptions(log_level=LogLevel.debug)
        arguments = OpaRunner(options=options, piped_logs_format=logs_format).get_arguments()
        return [argument for argument in arguments if argument.startswith("--log-level")]

    assert log_level(EngineLogFormat.NONE) == ["--log-level=error"]
    assert log_level(EngineLogFormat.HTTP) == ["--log-level=debug"]


@pytest.mark.asyncio
async def test_the_cedar_agents_output_is_not_logged_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _engine(tmp_path, monkeypatch, f"echo '{_CEDAR_INFO}'\nexit 1")
    monkeypatch.setattr(
        opal_client_config, "INLINE_CEDAR_EXEC_PATH", opal_client_config.INLINE_OPA_EXEC_PATH
    )
    runner = CedarRunner()
    _never_healthy(runner, monkeypatch)

    with capture_records() as records:
        await _run_until(runner, records, "Policy engine exited")

    assert [line for line in _lines(records, "") if "Init Policies" in line[1]] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "logged"),
    [
        (b"error: load error\n", "error: load error"),
        (b"3\n", "3"),
        (b"\xff\n", "\ufffd"),
    ],
)
async def test_a_line_of_opa_that_is_no_log_record_is_logged_as_text(
    line: bytes, logged: str
) -> None:
    with capture_records() as records:
        await log_engine_output_opa(line, EngineLogFormat.HTTP)

    assert _lines(records, "") == [("INFO", logged)]
