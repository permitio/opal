"""The app's lifespan runs the server's long running tasks while the app serves.

Startup logs ``*** OPAL Server Startup ***``, starts the event-loop watchdog
and then the background tasks. Shutdown logs ``triggered shutdown event``,
stops the background tasks and then the watchdog: also when the app stops on
an error, and also when stopping the tasks fails. A startup that fails exits
with status 1 and runs no shutdown step.

One background task starts the worker's statistics. Nothing awaits it, so the
server logs its failure.
"""

import asyncio
from pathlib import Path
from typing import Any, Never

import pytest
from opal_common.config import opal_common_config
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server.config import opal_server_config
from opal_server.server import OpalServer
from redis.exceptions import ConnectionError as RedisConnectionError

pytestmark = pytest.mark.usefixtures("keep_log_sinks")

_STARTUP = "*** OPAL Server Startup ***"
_SHUTDOWN = "triggered shutdown event"


class _Steps:
    """Records the server's startup and shutdown steps, in order."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, server: OpalServer, *, failing: str = ""
    ) -> None:
        self.taken: list[str] = []
        self._failing = failing
        monkeypatch.setattr(server._loop_watchdog, "start", self._start_watchdog)
        monkeypatch.setattr(server._loop_watchdog, "stop", self._stop_watchdog)
        monkeypatch.setattr(server, "start_server_background_tasks", self._start_tasks)
        monkeypatch.setattr(server, "stop_server_background_tasks", self._stop_tasks)

    def _take(self, step: str) -> None:
        self.taken.append(step)
        if step == self._failing:
            msg = f"{step} failed"
            raise RuntimeError(msg)

    def _start_watchdog(self) -> None:
        self._take("start watchdog")

    async def _stop_watchdog(self) -> None:
        self._take("stop watchdog")

    async def _start_tasks(self) -> None:
        self._take("start tasks")

    async def _stop_tasks(self) -> None:
        self._take("stop tasks")


def _server(monkeypatch: pytest.MonkeyPatch, *, init_publisher: bool = False) -> OpalServer:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", True)
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=init_publisher,
        broadcaster_uri=None,
        enable_jwks_endpoint=False,
        master_token="master",
    )


async def _serve(server: OpalServer, *, error: Exception | None = None) -> None:
    """Run the app's lifespan, as uvicorn does, until the app stops (on ``error``, if given)."""
    async with server.app.router.lifespan_context(server.app):
        # The background tasks run as a task of their own: let it start.
        await asyncio.sleep(0)
        if error is not None:
            raise error


def _lifecycle_lines(messages: list[str]) -> list[str]:
    return [m for m in messages if m in {_STARTUP, _SHUTDOWN}]


@pytest.mark.asyncio
async def test_the_app_starts_the_tasks_then_stops_them_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch)
    steps = _Steps(monkeypatch, server)
    with capture_records() as logs:
        await _serve(server)
    assert steps.taken == ["start watchdog", "start tasks", "stop tasks", "stop watchdog"]
    assert _lifecycle_lines([r["message"] for r in logs.emitted]) == [_STARTUP, _SHUTDOWN]


@pytest.mark.asyncio
async def test_an_app_that_stops_on_an_error_still_stops_the_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch)
    steps = _Steps(monkeypatch, server)
    with pytest.raises(RuntimeError, match="the app broke"):
        await _serve(server, error=RuntimeError("the app broke"))
    assert steps.taken == ["start watchdog", "start tasks", "stop tasks", "stop watchdog"]


@pytest.mark.asyncio
async def test_the_watchdog_stops_even_when_stopping_the_tasks_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch)
    steps = _Steps(monkeypatch, server, failing="stop tasks")
    with pytest.raises(RuntimeError, match="stop tasks failed"):
        await _serve(server)
    assert steps.taken == ["start watchdog", "start tasks", "stop tasks", "stop watchdog"]


@pytest.mark.asyncio
async def test_a_startup_that_fails_exits_with_status_1_and_stops_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch)
    steps = _Steps(monkeypatch, server, failing="start watchdog")
    with capture_records() as logs, pytest.raises(SystemExit) as exited:
        await _serve(server)
    assert exited.value.code == 1
    assert steps.taken == ["start watchdog"]
    assert "Exception while starting OPAL" in [r["message"] for r in logs.emitted]


def _statistics_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> OpalServer:
    """A server with statistics on, whose start takes a leadership lock of its own."""
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", True)
    monkeypatch.setattr(opal_server_config, "LEADER_LOCK_FILE_PATH", str(tmp_path / "leader.lock"))
    return _server(monkeypatch, init_publisher=True)


@pytest.mark.asyncio
async def test_statistics_that_fail_to_start_log_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _statistics_server(monkeypatch, tmp_path)
    subscribing = asyncio.Event()
    failure = RedisConnectionError("Error 111 connecting to redis:6379.")

    async def refuse(*_args: object, **_kwargs: object) -> Never:
        subscribing.set()
        raise failure

    monkeypatch.setattr(server.pubsub.endpoint, "subscribe", refuse)
    with capture_records() as logs:
        async with server.app.router.lifespan_context(server.app):
            await asyncio.wait_for(subscribing.wait(), timeout=30)
    [record] = starting_with(logs.emitted, "The statistics of this worker could not start")
    assert record["level"].name == "ERROR"
    assert record["message"].endswith("ConnectionError: Error 111 connecting to redis:6379.")
    assert record["exception"].value is failure


@pytest.mark.asyncio
async def test_statistics_cancelled_while_they_start_log_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A worker that stops soon after its start cancels the task: the event loop's teardown does."""
    server = _statistics_server(monkeypatch, tmp_path)
    subscribing = asyncio.Event()
    loop_errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, error: loop_errors.append(error))

    async def hang(*_args: object, **_kwargs: object) -> None:
        subscribing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(server.pubsub.endpoint, "subscribe", hang)
    with capture_records() as logs:
        async with server.app.router.lifespan_context(server.app):
            await asyncio.wait_for(subscribing.wait(), timeout=30)
            starting = server._statistics_task
            assert starting is not None
            starting.cancel()
            await asyncio.wait([starting], timeout=30)
    assert starting.cancelled()
    assert loop_errors == []
    assert [r["message"] for r in logs.emitted if r["exception"] is not None] == []
