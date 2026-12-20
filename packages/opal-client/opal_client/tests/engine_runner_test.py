import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from opal_client.config import opal_client_config
from opal_client.engine.options import (
    AuthenticationScheme,
    AuthorizationScheme,
    LogLevel,
    OpaServerOptions,
)
from opal_client.engine.runner import OpaRunner, PolicyEngineRunner
from opal_common.tests.log_capture import capture_records, starting_with
from tenacity import stop_after_attempt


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


def _engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str = "") -> OpaRunner:
    """A runner whose engine is a shell script that runs ``command``."""
    script = tmp_path / "engine.sh"
    script.write_text(f"#!/bin/sh\n{command}\n")
    script.chmod(0o700)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_EXEC_PATH", str(script))
    return OpaRunner(options=OpaServerOptions())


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
        await run_once(runner)
        await asyncio.wait_for(asyncio.gather(*runner._background_tasks), timeout=10)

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
    runner.register_process_initial_start_callbacks([dependent_tasks])

    with capture_records() as records:
        async with asyncio.timeout(10), runner:
            await started.wait()

    [late] = [record for record in records.deployed if record["level"].name == "ERROR"]
    assert late["message"].startswith("The policy engine is not healthy after 30 checks")


def _never_healthy(runner: PolicyEngineRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unhealthy() -> bool:
        return False

    monkeypatch.setattr(runner, "health_check", unhealthy)


def _starts(tmp_path: Path) -> int:
    """How often an engine was started whose script appends a line to the file ``starts``."""
    starts = tmp_path / "starts"
    return len(starts.read_text().splitlines()) if starts.exists() else 0


async def _wait_for(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(20):
        while not condition():  # noqa: ASYNC110  # a process that starts or ends sets no event
            await asyncio.sleep(0.01)


def _signals(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The process groups that are signalled from now on; each signal finds its group gone."""
    groups: list[int] = []
    send = os.killpg

    def signal_a_group_that_is_gone(group: int, number: int) -> None:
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
    tasks = asyncio.all_tasks()
    runner.start()
    await _wait_for(lambda: runner._process is not None and runner._process.returncode is not None)
    signalled = _signals(monkeypatch)

    await runner.stop()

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
    signalled = _signals(monkeypatch)

    await runner.stop()
    await _wait_for(lambda: asyncio.all_tasks() == tasks)

    assert runner._process is not None
    assert signalled == [runner._process.pid]
    assert runner._process.returncode == 3
    assert _starts(tmp_path) == 1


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
        await asyncio.wait_for(use, timeout=10)

    assert starting_with(records.deployed, "Engine failed health check") == []
