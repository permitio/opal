"""P5 (PR3 fixes): every worker must READ the backbone when scopes are on.

The fleet purge (scopes/purge.py) is delivered over the broadcast channel, but a
worker's EventBroadcaster reader is only started while that worker has a
WebSocket client (or by the statistics path, which is off in every Permit env).
So the confirmed purge never reached client-less workers and they kept stale
GitPolicyFetcher caches for the life of the process (staging, 2026-08-18: 5 of
8 workers per pod never purged once). These tests pin the wiring:

  * SCOPES on, STATISTICS off, broadcaster configured -> the worker enters the
    global listening context exactly once (before it blocks on leadership);
  * SCOPES on AND STATISTICS on -> still exactly once (no double-enter);
  * no broadcaster (single process) -> no context at all.

The same start-up also warns when OPAL_REPO_WATCHER_ENABLED is off in scopes
mode: the flag reads as "single-repo watcher", but there it decides whether
setup_watcher_task() -> ScopesPolicyWatcherTask ever runs, i.e. whether scopes
are synced and purged at all. The server says so at startup; it does not refuse
to boot.
"""

import asyncio
import contextlib
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Any, Never, Protocol, Self, cast

import pytest
from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import EventBroadcasterContextManager
from opal_common.config import opal_common_config
from opal_common.topics.publisher import TopicPublisher
from opal_server import server as server_module
from opal_server.config import opal_server_config
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.server import OpalServer
from opal_server.statistics import OpalStatistics
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone


class _SetStatistics(Protocol):
    def __call__(self, *, enabled: bool) -> None: ...


class _FakeListeningContext:
    """Stands in for EventBroadcasterContextManager, its enters, exits and shared listen count.

    Stands in for EventBroadcasterContextManager: counts enters/exits AND
    mirrors the library's shared ``_listen_count``, incremented in __aenter__
    and decremented in __aexit__.
    """

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0
        self.listen_count = 0
        self.entered_event = asyncio.Event()

    async def __aenter__(self) -> Self:
        self.listen_count += 1
        self.entered += 1
        self.entered_event.set()
        return self

    async def __aexit__(  # STRICT arity, like the real one
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.listen_count -= 1
        self.exited += 1


class _FakePublisher:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _BlockingLock:
    """A leadership lock that never grants: the worker under test is a NON-leader.

    A leadership lock that never grants: the worker under test is a NON-leader
    (the case that matters — leaders always listen for their own reasons).
    """

    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        await asyncio.Event().wait()  # block until cancelled

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _GrantingLock:
    """A leadership lock that grants immediately: the worker under test becomes the leader.

    A leadership lock that grants immediately: the worker under test becomes
    the leader, runs the (stubbed) leader block and reaches the exit path.
    """

    acquired = 0

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        _GrantingLock.acquired += 1

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeStatistics:
    async def run(self) -> None:
        await asyncio.Event().wait()

    def remove_client(self, *a: Any, **k: Any) -> None:
        pass

    async def sync_after_gap(self) -> None:
        pass


@pytest.fixture
def scopes_config(tmp_path: Path) -> Iterator[None]:
    saved = {
        "SCOPES": opal_server_config.SCOPES,
        "REDIS_URL": opal_server_config.REDIS_URL,
        "LEADER_LOCK_FILE_PATH": opal_server_config.LEADER_LOCK_FILE_PATH,
    }
    opal_server_config.SCOPES = True
    opal_server_config.REDIS_URL = "redis://localhost:6379"  # never connected
    opal_server_config.LEADER_LOCK_FILE_PATH = str(tmp_path / "leader.lock")
    yield
    for key, value in saved.items():
        setattr(opal_server_config, key, value)


@pytest.fixture
def statistics(monkeypatch: pytest.MonkeyPatch) -> _SetStatistics:
    def _set(*, enabled: bool) -> None:
        monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", enabled)

    return _set


@pytest.fixture
def log_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """(level, message) of every call on the server module's logger.

    OpalServer.__init__ reconfigures loguru (removes every sink), so a sink
    added by the test does not survive construction; the logger's methods are
    replaced instead, as the tests below do for single levels.
    """
    calls: list[tuple[str, str]] = []
    levels = (
        "trace",
        "debug",
        "info",
        "success",
        "warning",
        "error",
        "critical",
        "exception",
    )
    for level in levels:

        def _record(msg: object, *_args: object, _level: str = level, **_kwargs: object) -> None:
            calls.append((_level, str(msg)))

        monkeypatch.setattr(server_module.logger, level, _record)
    return calls


def _build(broadcaster_uri: str | None, *, init_policy_watcher: bool = False) -> OpalServer:
    return OpalServer(
        init_policy_watcher=init_policy_watcher,
        init_publisher=False,  # replaced by a fake below; a real one would publish
        broadcaster_uri=broadcaster_uri,
        enable_jwks_endpoint=False,
    )


async def _run_until_entered(
    server: OpalServer,
    ctx: _FakeListeningContext,
    monkeypatch: pytest.MonkeyPatch,
    within: float = 30.0,
) -> list[PubSubEndpoint]:
    """Drive start_server_background_tasks on a non-leader worker until the context is entered.

    Drive start_server_background_tasks on a non-leader worker until the
    listening context is entered (or the timeout), then cancel it.
    """
    monkeypatch.setattr(server_module, "NamedLock", _BlockingLock)
    monkeypatch.setattr(server_module, "load_scopes", _never_called)
    subscribed: list[PubSubEndpoint] = []

    async def _fake_subscribe(endpoint: PubSubEndpoint) -> None:
        subscribed.append(endpoint)

    monkeypatch.setattr(server_module, "subscribe_worker_purge_handler", _fake_subscribe)
    server.publisher = cast(TopicPublisher, _FakePublisher())
    server.broadcast_keepalive = None
    task = asyncio.create_task(server.start_server_background_tasks())
    try:
        await asyncio.wait_for(ctx.entered_event.wait(), within)
    except TimeoutError:
        pass
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    return subscribed


async def _run_to_completion(
    server: OpalServer, monkeypatch: pytest.MonkeyPatch, within: float = 30.0
) -> list[PubSubEndpoint]:
    """Drive start_server_background_tasks on a worker that WINS leadership, to its end.

    Drive start_server_background_tasks on a worker that WINS leadership,
    with no keepalive and no watcher, so the whole background task returns and
    the exit path (listening-context __aexit__) actually executes.
    """
    _GrantingLock.acquired = 0
    monkeypatch.setattr(server_module, "NamedLock", _GrantingLock)

    async def _fake_load(scopes: ScopeRepository) -> None:
        pass

    monkeypatch.setattr(server_module, "load_scopes", _fake_load)
    subscribed: list[PubSubEndpoint] = []

    async def _fake_subscribe(endpoint: PubSubEndpoint) -> None:
        subscribed.append(endpoint)

    monkeypatch.setattr(server_module, "subscribe_worker_purge_handler", _fake_subscribe)
    server.publisher = cast(TopicPublisher, _FakePublisher())
    server.broadcast_keepalive = None
    server._init_policy_watcher = False
    await asyncio.wait_for(server.start_server_background_tasks(), within)
    return subscribed


async def _never_called(*_args: object, **_kwargs: object) -> Never:
    msg = "load_scopes is leader-only and this worker is not the leader"
    raise AssertionError(msg)


@pytest.mark.asyncio
@pytest.mark.usefixtures("scopes_config")
async def test_scopes_worker_enters_the_listening_context_without_statistics(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    statistics(enabled=False)
    server = _build("postgres://localhost/test")
    assert server.broadcast_listening_context is not None, (
        "with SCOPES on and a broadcaster, every worker must hold the global listening context"
    )
    ctx = _FakeListeningContext()
    server.broadcast_listening_context = cast(EventBroadcasterContextManager, ctx)

    subscribed = await _run_until_entered(server, ctx, monkeypatch)

    assert ctx.entered == 1, (
        "client-less worker never started reading the backbone: fleet purges would not reach it"
    )
    assert subscribed, "purge handler subscription must still be registered"


@pytest.mark.usefixtures("scopes_config")
def test_no_broadcaster_means_no_listening_context(statistics: _SetStatistics) -> None:
    statistics(enabled=False)
    server = _build(None)
    assert server.broadcast_listening_context is None, (
        "single-process deployment: nothing to read from"
    )


@pytest.mark.usefixtures("scopes_config")
def test_reconnect_off_still_gives_scopes_a_reader(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPAL_BROADCAST_RECONNECT_ENABLED=false has no effect since 0.10.1.

    The broadcaster always reconnects, and its reader never raises when the backbone is
    down, so every scopes worker gets one.
    """
    statistics(enabled=False)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    server = _build("postgres://localhost/test")
    assert server.broadcast_listening_context is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("scopes_config")
async def test_a_backbone_down_at_start_holds_up_nothing(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backbone that is down as the worker starts does not stop its background task.

    Entering the listening context returns once the reader's first attempt failed, and the
    reader keeps trying. The worker still subscribes the purge handler and takes the
    leadership lock.
    """
    statistics(enabled=False)
    server = _build("postgres://localhost/test")
    backbone = SharedBackbone()
    backbone.fault()
    broadcaster = EventBroadcaster(
        "memory://",
        server.pubsub.notifier,
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        backoff_min=0.01,
        backoff_max=0.02,
        operation_timeout=1.0,
    )
    server.broadcast_listening_context = broadcaster.get_listening_context()

    subscribed = await _run_to_completion(server, monkeypatch)

    assert subscribed, "purge subscription must still happen with the backbone down"
    assert _GrantingLock.acquired == 1, "leadership must still be attempted"
    assert server.health.backbone_subscribed is True


@pytest.mark.usefixtures("scopes_config")
def test_statistics_arm_the_context_without_scopes(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    statistics(enabled=True)
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    server = _build("postgres://localhost/test")
    assert server.broadcast_listening_context is not None


class _FakeWatcher:
    """A watcher whose run ends immediately.

    A watcher whose run ends immediately: the mainline leader shape
    (watcher stops -> _graceful_shutdown -> exit path).
    """

    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def wait_until_should_stop(self) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.usefixtures("scopes_config")
async def test_exit_path_through_the_mainline_watcher_shape(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exit path through the shape prod takes exits the listening context once.

    The exit path through the shape prod actually takes: leader runs the
    watcher, the watcher stops, the worker asks for a graceful shutdown and
    the listening context is exited once.

    The real EventBroadcasterContextManager.__aexit__(exc_type, exc, tb) has
    no defaults: a zero-arg call raises TypeError inside the un-awaited
    background task, leaving _listen_count at 1 and the reader never
    cancelled. The double is strict about arity so this cannot regress
    silently.
    """
    statistics(enabled=False)
    server = _build("postgres://localhost/test")
    ctx = _FakeListeningContext()
    server.broadcast_listening_context = cast(EventBroadcasterContextManager, ctx)
    shutdowns: list[int] = []
    monkeypatch.setattr(server, "_graceful_shutdown", lambda: shutdowns.append(1))
    monkeypatch.setattr(
        server_module, "setup_watcher_task", lambda *_args, **_kwargs: _FakeWatcher()
    )
    _GrantingLock.acquired = 0
    monkeypatch.setattr(server_module, "NamedLock", _GrantingLock)

    async def _fake_load(scopes: ScopeRepository) -> None:
        pass

    async def _fake_subscribe(endpoint: PubSubEndpoint) -> None:
        pass

    monkeypatch.setattr(server_module, "load_scopes", _fake_load)
    monkeypatch.setattr(server_module, "subscribe_worker_purge_handler", _fake_subscribe)
    server.publisher = cast(TopicPublisher, _FakePublisher())
    server.broadcast_keepalive = None
    server._init_policy_watcher = True

    await asyncio.wait_for(server.start_server_background_tasks(), 30.0)

    assert shutdowns == [1], "watcher stop must request a graceful shutdown"
    assert ctx.entered == 1
    assert ctx.exited == 1
    assert ctx.listen_count == 0


@pytest.mark.usefixtures("scopes_config")
def test_no_context_without_scopes_or_statistics(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without scopes, a broadcaster with statistics off arms no listening context.

    Pins the SCOPES half of the arming gate (P5's blast radius): an ordinary
    SCOPES=False server with a broadcaster and statistics off must NOT gain a
    permanent backbone reader.

    Dropping the
    ``SCOPES`` condition from ``wants_reader_for_scopes`` fails here.
    """
    statistics(enabled=False)
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    server = _build("postgres://localhost/test")
    assert server.broadcast_listening_context is None, (
        "SCOPES=False must not arm the listening context: widening P5 to every "
        "broadcaster deployment would give non-scopes servers a reader (and its "
        "backbone connection) they have no purge handler to feed"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("scopes_config")
async def test_clean_exit_with_statistics_does_not_restart_the_worker(
    statistics: _SetStatistics, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaving the listening context on the way out stops the reader and restarts nothing.

    A restart there would be a boot restart loop of the leader slot under statistics on,
    keepalive off and watcher off. Only the broadcaster giving up restarts the worker.
    """
    statistics(enabled=True)
    server = _build("postgres://localhost/test")
    ctx = _FakeListeningContext()
    server.broadcast_listening_context = cast(EventBroadcasterContextManager, ctx)
    server.opal_statistics = cast(OpalStatistics, _FakeStatistics())
    shutdowns: list[int] = []
    monkeypatch.setattr(server, "_graceful_shutdown", lambda: shutdowns.append(1))

    await _run_to_completion(server, monkeypatch)

    assert ctx.exited == 1, "the exit path must leave the context"
    assert shutdowns == [], "clean cancellation on the exit path must not trigger a worker restart"


@pytest.mark.usefixtures("scopes_config")
def test_scopes_without_the_watcher_warns_that_nothing_will_sync(
    log_calls: list[tuple[str, str]],
) -> None:
    _build(None, init_policy_watcher=False)
    hits = [
        m
        for lvl, m in log_calls
        if lvl == "warning" and "OPAL_REPO_WATCHER_ENABLED is off while OPAL_SCOPES is on" in m
    ]
    assert hits, log_calls
    assert "never SYNC or PURGE" in hits[0]
    assert "no orphan sweep" in hits[0]


@pytest.mark.usefixtures("scopes_config")
def test_scopes_with_the_watcher_is_quiet(log_calls: list[tuple[str, str]]) -> None:
    _build(None, init_policy_watcher=True)
    assert not [m for lvl, m in log_calls if "OPAL_REPO_WATCHER_ENABLED" in m]


def test_the_flag_description_mentions_scopes_mode() -> None:
    """The flag's description says what it controls in scopes mode.

    The config reference (and the generated docs) must tell an operator what
    the flag really controls in scopes mode.
    """
    description = opal_server_config.entries["REPO_WATCHER_ENABLED"].description
    assert description is not None
    assert "scopes" in description.lower(), description
    assert "purge" in description.lower(), description
