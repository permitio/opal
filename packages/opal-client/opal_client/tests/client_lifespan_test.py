"""Code that embeds the client runs its own code as the client's app starts and stops.

The app has a lifespan, and FastAPI runs no startup or shutdown handler beside one: the lifespan
runs the client's start and stop hooks, and the handlers that code added to the app as before.
The server is not reachable, and the client's start waits for good before it would connect.
"""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient

NO_SERVER = "ws://127.0.0.1:1/ws"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> OpalClient:
    monkeypatch.setattr(opal_client_config, "SERVER_PUBSUB_URL", NO_SERVER)
    monkeypatch.setattr(opal_client_config, "INLINE_OPA_ENABLED", False)
    client = OpalClient(policy_store=MockPolicyStoreClient())
    monkeypatch.setattr(client, "_startup_wait", asyncio.Event().wait)
    return client


@pytest.fixture
def steps(client: OpalClient, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What ran, in order: the hooks and handlers that a test adds, and the client's stop."""
    steps: list[str] = []
    stop = client.stop_client_background_tasks

    async def recorded_stop() -> None:
        steps.append("client stops")
        await stop()

    monkeypatch.setattr(client, "stop_client_background_tasks", recorded_stop)
    return steps


def _step(steps: list[str], name: str) -> Callable[[], Awaitable[None]]:
    async def step() -> None:
        steps.append(name)

    return step


def _failing(steps: list[str], name: str) -> Callable[[], Awaitable[None]]:
    async def step() -> None:
        steps.append(name)
        raise RuntimeError(name)

    return step


async def _start_and_stop(client: OpalClient) -> None:
    async with client.app.router.lifespan_context(client.app):
        pass


@pytest.mark.asyncio
async def test_start_hooks_run_as_the_app_starts_and_stop_hooks_before_the_client_stops(
    client: OpalClient, steps: list[str]
) -> None:
    client.add_start_hook(_step(steps, "start 1"))
    client.add_start_hook(_step(steps, "start 2"))
    client.add_stop_hook(_step(steps, "stop 1"))
    client.add_stop_hook(_step(steps, "stop 2"))

    async with client.app.router.lifespan_context(client.app):
        assert steps == ["start 1", "start 2"]
        assert client._background_tasks  # the client's start runs on: the hooks did not wait

    assert steps == ["start 1", "start 2", "stop 1", "stop 2", "client stops"]
    assert not client._background_tasks


@pytest.mark.asyncio
async def test_the_hooks_run_each_time_the_app_starts(client: OpalClient, steps: list[str]) -> None:
    client.add_start_hook(_step(steps, "start"))
    client.add_stop_hook(_step(steps, "stop"))

    await _start_and_stop(client)
    await _start_and_stop(client)

    assert steps == ["start", "stop", "client stops"] * 2


@pytest.mark.asyncio
async def test_handlers_added_to_the_app_still_run(client: OpalClient, steps: list[str]) -> None:
    """The PDP adds its own with ``app.on_event``, which FastAPI skips beside a lifespan."""
    client.add_start_hook(_step(steps, "start hook"))
    client.add_stop_hook(_step(steps, "stop hook"))
    with pytest.warns(DeprecationWarning, match="on_event is deprecated"):
        on_startup = client.app.on_event("startup")  # ty: ignore[deprecated]  # the PDP's call
    on_startup(_step(steps, "startup handler"))
    with pytest.warns(DeprecationWarning, match="on_event is deprecated"):
        on_shutdown = client.app.on_event("shutdown")  # ty: ignore[deprecated]  # the PDP's call
    on_shutdown(_step(steps, "shutdown handler"))
    client.app.router.add_event_handler("startup", lambda: steps.append("plain startup handler"))
    client.app.router.add_event_handler("shutdown", lambda: steps.append("plain shutdown handler"))

    async with client.app.router.lifespan_context(client.app):
        assert steps == ["start hook", "startup handler", "plain startup handler"]

    assert steps[3:] == ["stop hook", "client stops", "shutdown handler", "plain shutdown handler"]


@pytest.mark.asyncio
async def test_a_start_hook_that_fails_fails_the_start_and_stops_the_client(
    client: OpalClient, steps: list[str]
) -> None:
    client.add_start_hook(_failing(steps, "failing start hook"))
    client.add_start_hook(_step(steps, "next start hook"))
    client.add_stop_hook(_step(steps, "stop hook"))
    client.app.router.add_event_handler("startup", _step(steps, "startup handler"))
    client.app.router.add_event_handler("shutdown", _step(steps, "shutdown handler"))

    with pytest.raises(RuntimeError, match="failing start hook"):
        await _start_and_stop(client)

    assert steps == ["failing start hook", "client stops"]
    assert not client._background_tasks


@pytest.mark.asyncio
async def test_a_startup_handler_that_fails_stops_the_client(
    client: OpalClient, steps: list[str]
) -> None:
    client.app.router.add_event_handler("startup", _failing(steps, "failing startup handler"))
    client.app.router.add_event_handler("shutdown", _step(steps, "shutdown handler"))

    with pytest.raises(RuntimeError, match="failing startup handler"):
        await _start_and_stop(client)

    assert steps == ["failing startup handler", "client stops"]
    assert not client._background_tasks


@pytest.mark.asyncio
async def test_a_stop_hook_that_fails_does_not_cut_the_stop_short(
    client: OpalClient, steps: list[str]
) -> None:
    client.add_stop_hook(_failing(steps, "failing stop hook"))
    client.add_stop_hook(_failing(steps, "second failing stop hook"))
    client.add_stop_hook(_step(steps, "next stop hook"))
    client.app.router.add_event_handler("shutdown", _step(steps, "shutdown handler"))

    with pytest.RaisesGroup(
        pytest.RaisesExc(RuntimeError, match="^failing stop hook$"),
        pytest.RaisesExc(RuntimeError, match="^second failing stop hook$"),
        match="stop hooks failed",
    ):
        await _start_and_stop(client)

    assert steps == [
        "failing stop hook",
        "second failing stop hook",
        "next stop hook",
        "client stops",
        "shutdown handler",
    ]
    assert not client._background_tasks
