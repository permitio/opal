"""The server's health routes, as a Kubernetes probe reads them.

/healthz/live (liveness) fails only on this worker's broadcaster reader
having given up and on a scopes leader that stopped writing its
heartbeat; /healthz/started (startup) turns 200 once and stays there;
/healthcheck (readiness) also covers the WebSocket pub/sub route and, in
scopes mode, the worker's own backbone subscription. None of them reads
a git remote, Redis or the backbone. A worker whose broadcaster gives up
reconnecting also restarts itself.
"""

import asyncio
import dataclasses
import errno
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Never, Self, cast

import httpx2
import pytest
from fastapi_websocket_pubsub import EventBroadcaster
from opal_common.config import opal_common_config
from opal_common.logger import logger
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import health
from opal_server import server as server_module
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_fetcher import (
    SOURCE_ID_RE,
    GitPolicyFetcher,
    cli_op_bound,
    cli_ops_past_bound,
)
from opal_server.health import (
    HEARTBEAT_FILE_NAME,
    LeaderHeartbeat,
    read_heartbeat_at,
)
from opal_server.scopes import loader as loader_module
from opal_server.scopes.readiness import required_clones
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.server import OpalServer
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import TimeWith
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.shared_backbone import CHANNEL, SharedBackbone
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.routing import Match
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

_REQUIRED = "https://git.example.com/org/policy.git"
_STORE_FAILURE = "the default scope cannot be stored"


@pytest.fixture(scope="module")
def scopes_server(tmp_path_factory: pytest.TempPathFactory) -> OpalServer:
    """A scopes server with the watcher, the publisher and a reconnecting broadcaster.

    One whose leader writes a heartbeat and whose workers each hold a
    backbone subscription. Built once; nothing here connects.
    """
    saved = {
        key: getattr(opal_server_config, key)
        for key in ("SCOPES", "REDIS_URL", "LEADER_LOCK_FILE_PATH", "BASE_DIR")
    }
    base = tmp_path_factory.mktemp("scopes-server")
    opal_server_config.SCOPES = True
    opal_server_config.REDIS_URL = "redis://localhost:1"
    opal_server_config.LEADER_LOCK_FILE_PATH = str(base / "leader.lock")
    opal_server_config.BASE_DIR = str(base)
    try:
        return OpalServer(
            init_policy_watcher=True,
            broadcaster_uri="postgres://localhost:1/backbone",
            enable_jwks_endpoint=False,
        )
    finally:
        for key, value in saved.items():
            setattr(opal_server_config, key, value)


@pytest.fixture(scope="module")
def plain_server() -> OpalServer:
    """A server with no scopes and no broadcaster.

    Its leader watches a single policy repository (the watcher on, as by
    default).
    """
    scopes = opal_server_config.SCOPES
    opal_server_config.SCOPES = False
    try:
        return OpalServer(
            init_policy_watcher=True, broadcaster_uri=None, enable_jwks_endpoint=False
        )
    finally:
        opal_server_config.SCOPES = scopes


def _fresh_health(server: OpalServer) -> None:
    server.health = dataclasses.replace(
        server.health, started_at=None, backbone_subscribed=None, startup_passed=False
    )


@pytest.fixture
def scopes(
    scopes_server: OpalServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> OpalServer:
    """The scopes server as a worker that has just started.

    Its background task has not run yet; it has a BASE_DIR of the test's
    own, an idle healthy broadcaster and a latch that has seen nothing.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [])
    monkeypatch.setattr(opal_server_config, "BROADCAST_HEALTHCHECK_ENABLED", True)
    monkeypatch.setattr(required_clones, "_landed", set())
    monkeypatch.setattr(required_clones, "_stored", {})
    monkeypatch.setattr(required_clones, "_logged_missing", set())
    monkeypatch.setattr(required_clones, "_on_disk", {})
    monkeypatch.setattr(required_clones, "_scanned", {})
    monkeypatch.setattr(scopes_server, "health", scopes_server.health)
    monkeypatch.setattr(scopes_server.pubsub, "broadcaster", _Broadcaster(is_healthy=True))
    _fresh_health(scopes_server)
    return scopes_server


@pytest.fixture
def plain(plain_server: OpalServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> OpalServer:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(plain_server, "health", plain_server.health)
    _fresh_health(plain_server)
    return plain_server


@dataclasses.dataclass
class _Broadcaster:
    """Stands in for the broadcaster, of which the health routes read ``is_healthy``.

    A reader that reconnects is healthy; one that gave up is not.
    """

    is_healthy: bool


def _gave_up(server: OpalServer) -> None:
    server.pubsub.broadcaster = cast("Any", _Broadcaster(is_healthy=False))


def _reconnecting(server: OpalServer) -> None:
    server.pubsub.broadcaster = cast("Any", _Broadcaster(is_healthy=True))


def _heartbeat(base: Path, at: float, **says: str) -> Path:
    path = base / HEARTBEAT_FILE_NAME
    beat = {"pid": 1, "at": at, "last_attempt_at": None, "last_attempt": None, **says}
    path.write_text(json.dumps(beat))
    os.utime(path, (at, at))
    return path


def _started(server: OpalServer, at: float | None = None) -> None:
    server.health.started_at = time.time() if at is None else at


def _started_at(server: OpalServer) -> float:
    started_at = server.health.started_at
    assert started_at is not None, "the worker has not started"
    return started_at


def _get(server: OpalServer, path: str) -> httpx2.Response:
    return TestClient(server.app).get(path)


def _landed(base: Path, url: str) -> None:
    git_dir = GitPolicyFetcher.base_dir(base) / f"{GitPolicyFetcher.repo_hash(url)}-0"
    (git_dir / ".git").mkdir(parents=True)
    (git_dir / ".git" / "packed-refs").write_text("# pack-refs with: peeled\n")


# --- /healthz/live ------------------------------------------------------------


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any connection or child process raises: a route that needs one fails."""

    def _refuse(*_args: Any, **_kwargs: Any) -> Never:
        msg = "a health route tried to reach the network or run git"
        raise AssertionError(msg)

    monkeypatch.setattr(socket.socket, "connect", _refuse)
    monkeypatch.setattr(socket, "create_connection", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _refuse)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _refuse)


@pytest.mark.usefixtures("no_network")
def test_live_is_200_with_no_remote_no_redis_and_the_backbone_reconnecting(
    scopes: OpalServer, tmp_path: Path
) -> None:
    _reconnecting(scopes)
    _heartbeat(tmp_path, time.time())
    response = _get(scopes, "/healthz/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_live_is_503_when_the_leader_heartbeat_is_older_than_300s(
    scopes: OpalServer, tmp_path: Path
) -> None:
    _heartbeat(tmp_path, time.time() - 301)
    response = _get(scopes, "/healthz/live")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "failed": ["leader"]}


def test_live_is_200_with_a_heartbeat_just_under_300s(
    scopes: OpalServer, tmp_path: Path, clock: _Clock
) -> None:
    _heartbeat(tmp_path, clock.time() - 290)
    assert _get(scopes, "/healthz/live").status_code == 200


def test_live_is_503_without_a_heartbeat_file(scopes: OpalServer) -> None:
    response = _get(scopes, "/healthz/live")
    assert response.status_code == 503
    assert response.json()["failed"] == ["leader"]


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{not json",
        "[]",
        '{"pid": 1}',
        '{"at": "soon"}',
        '{"at": null}',
        '{"at": true}',
    ],
)
def test_live_reads_a_heartbeat_it_cannot_parse_as_none(
    scopes: OpalServer, tmp_path: Path, content: str
) -> None:
    (tmp_path / HEARTBEAT_FILE_NAME).write_text(content)
    assert _get(scopes, "/healthz/live").json()["failed"] == ["leader"]


def test_live_reads_the_heartbeat_in_base_dir_not_in_git_sources(
    scopes: OpalServer, tmp_path: Path
) -> None:
    clones = GitPolicyFetcher.base_dir(tmp_path)
    clones.mkdir()
    _heartbeat(clones, time.time())
    assert _get(scopes, "/healthz/live").json()["failed"] == ["leader"]


def _fill_the_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """No file can be written any more, as on a disk that is full."""

    def _no_space(path: Path, *_args: Any, **_kwargs: Any) -> Never:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))

    monkeypatch.setattr(Path, "write_text", _no_space)


def test_live_is_200_for_as_long_as_the_leader_beats_on_a_full_disk(
    scopes: OpalServer, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart frees no space, and a server that is up goes on serving.

    Mutation: with the file's time left as it is, the probe fails 300 seconds after the last
    beat that was written.
    """
    leader = LeaderHeartbeat()
    leader.beat(1)
    _fill_the_disk(monkeypatch)
    for _ in range(4):
        clock.advance(200)
        leader.beat(1)
        assert _get(scopes, "/healthz/live").status_code == 200

    clock.advance(301)
    assert _get(scopes, "/healthz/live").json()["failed"] == ["leader"], "the leader stopped"


def test_live_is_503_when_the_disk_was_full_before_the_first_heartbeat(
    scopes: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill_the_disk(monkeypatch)
    LeaderHeartbeat().beat(1)
    assert _get(scopes, "/healthz/live").json()["failed"] == ["leader"]


def test_live_is_503_when_the_reader_gave_up(scopes: OpalServer, tmp_path: Path) -> None:
    _heartbeat(tmp_path, time.time())
    _gave_up(scopes)
    response = _get(scopes, "/healthz/live")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "failed": ["broadcaster"]}


def test_live_leaves_the_reader_to_the_kill_switch(
    scopes: OpalServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _heartbeat(tmp_path, time.time())
    _gave_up(scopes)
    monkeypatch.setattr(opal_server_config, "BROADCAST_HEALTHCHECK_ENABLED", False)
    assert _get(scopes, "/healthz/live").status_code == 200


def _swap_broadcaster(
    server: OpalServer, broadcaster: EventBroadcaster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give the module's shared ``server`` ``broadcaster`` for this test only.

    Wiring the give-up hook also moves the time the server began reading the backbone, so that
    is put back after the test as well.
    """
    monkeypatch.setattr(server.pubsub, "broadcaster", broadcaster)
    monkeypatch.setattr(server, "_backbone_reading_since", server._backbone_reading_since)


def _restarting_broadcaster(
    server: OpalServer,
    backbone: SharedBackbone,
    monkeypatch: pytest.MonkeyPatch,
    max_retries: int,
) -> EventBroadcaster:
    """A broadcaster on ``backbone`` that gives up after ``max_retries`` failures in a row.

    It is wired to restart ``server`` then.
    """
    broadcaster = EventBroadcaster(
        "memory://",
        server.pubsub.notifier,
        channel=CHANNEL,
        broadcast_type=backbone.factory,
        max_retries=max_retries,
        backoff_min=0.01,
        backoff_max=0.02,
        # Only ends an operation that hangs: with one retry, a slow first connect would count.
        operation_timeout=30.0,
    )
    _swap_broadcaster(server, broadcaster, monkeypatch)
    server._wire_broadcaster_give_up()
    return broadcaster


def _giving_up_broadcaster(server: OpalServer, monkeypatch: pytest.MonkeyPatch) -> EventBroadcaster:
    """A broadcaster that gives up on its second attempt, wired to restart ``server`` at once."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", 0.0)
    monkeypatch.setattr(server_module, "_GIVE_UP_RESTART_INTERVAL_SECONDS", 0.0)
    backbone = SharedBackbone()
    backbone.fault()
    return _restarting_broadcaster(server, backbone, monkeypatch, max_retries=2)


def _reader_ended(broadcaster: EventBroadcaster) -> bool:
    reader = broadcaster.get_reader_task()
    return reader is not None and reader.done()


@pytest.mark.asyncio
async def test_a_worker_restarts_only_after_the_reader_that_gave_up_ended(
    scopes_server: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker restarts itself, without waiting for the probe, once the reader ended.

    The reader's end closes the clients with 1013. A SIGTERM from inside the give-up hook, while
    the reader still ran, had uvicorn close them with 1012 whenever it looked at the signal
    before the reader ended. The shutdown is patched so the test process is not sent SIGTERM.
    """
    reader_ended_at_shutdown: list[bool] = []
    monkeypatch.setattr(
        scopes_server,
        "_graceful_shutdown",
        lambda: reader_ended_at_shutdown.append(_reader_ended(broadcaster)),
    )
    broadcaster = _giving_up_broadcaster(scopes_server, monkeypatch)
    async with broadcaster.get_listening_context():
        await until(lambda: reader_ended_at_shutdown)
    assert reader_ended_at_shutdown == [True]


class _Clients(list[WebSocket]):
    """The server's clients, which count how often the restart looked whether any are left."""

    looks = 0

    def __bool__(self) -> bool:
        self.looks += 1
        return len(self) > 0


@pytest.mark.asyncio
async def test_a_worker_restarts_only_once_its_clients_were_closed(
    scopes_server: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutdowns: list[int] = []
    monkeypatch.setattr(scopes_server, "_graceful_shutdown", lambda: shutdowns.append(1))
    monkeypatch.setattr(server_module, "_GIVE_UP_CLOSE_WAIT_SECONDS", 3600)
    clients = _Clients([cast("WebSocket", object())])
    monkeypatch.setattr(scopes_server.pubsub.connection_manager, "active_connections", clients)
    broadcaster = _giving_up_broadcaster(scopes_server, monkeypatch)
    async with broadcaster.get_listening_context():
        await until(lambda: _reader_ended(broadcaster))
        looks = clients.looks
        await until(lambda: clients.looks >= looks + 2)
        assert shutdowns == []
        clients.clear()
        await until(lambda: shutdowns)
    assert shutdowns == [1]


@pytest.mark.asyncio
async def test_a_client_that_is_never_closed_holds_the_restart_only_so_long(
    scopes_server: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    wait = 3600.0
    clock = LoopClock()
    monkeypatch.setattr(server_module, "time", TimeWith(clock.time))
    shutdowns: list[float] = []
    monkeypatch.setattr(scopes_server, "_graceful_shutdown", lambda: shutdowns.append(clock.time()))
    monkeypatch.setattr(server_module, "_GIVE_UP_CLOSE_WAIT_SECONDS", wait)
    stuck = _Clients([cast("WebSocket", object())])
    monkeypatch.setattr(scopes_server.pubsub.connection_manager, "active_connections", stuck)
    broadcaster = _giving_up_broadcaster(scopes_server, monkeypatch)
    started = clock.time()
    async with broadcaster.get_listening_context():
        await until(lambda: _reader_ended(broadcaster))
        looks = stuck.looks
        await until(lambda: stuck.looks >= looks + 2)
        assert shutdowns == []
        clock.advance(wait)
        await until(lambda: shutdowns)
    assert len(shutdowns) == 1
    assert shutdowns[0] - started >= wait


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shortest", "backoff_max"),
    [(3600.0, 5.0), (30.0, 3600.0)],
    ids=["the shortest time between two restarts", "a longer maximum backoff"],
)
async def test_a_worker_that_gives_up_soon_after_it_started_waits_out_the_longer_of_the_two(
    scopes_server: OpalServer,
    monkeypatch: pytest.MonkeyPatch,
    *,
    shortest: float,
    backoff_max: float,
) -> None:
    """A worker that gives up at once restarts only an hour after it began reading.

    With the backbone down and one retry, a new worker gives up at once. It restarts once the
    shortest time between two restarts has passed since it began reading the backbone, or
    BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS when that is longer, and stays alive meanwhile, so
    gunicorn does not restart it several times a second.
    """
    interval = 3600.0
    clock = LoopClock()
    monkeypatch.setattr(server_module, "time", TimeWith(clock.time))
    shutdowns: list[float] = []
    monkeypatch.setattr(scopes_server, "_graceful_shutdown", lambda: shutdowns.append(clock.time()))
    monkeypatch.setattr(server_module, "_GIVE_UP_RESTART_INTERVAL_SECONDS", shortest)
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", backoff_max)
    backbone = SharedBackbone()
    backbone.fault()
    started = clock.time()
    broadcaster = _restarting_broadcaster(scopes_server, backbone, monkeypatch, max_retries=1)
    with capture_records() as logs:
        async with broadcaster.get_listening_context():
            await until(lambda: starting_with(logs.emitted, "Restarting the worker in"))
            # A restart that did not wait for the clock would come within these turns.
            await loop_turns()
            assert shutdowns == []
            assert broadcaster.is_healthy
            clock.advance(interval / 2)
            # So would one that waited the shorter of the two.
            await loop_turns()
            assert shutdowns == []
            clock.advance(interval / 2)
            await until(lambda: shutdowns)
    assert len(shutdowns) == 1
    assert shutdowns[0] - started >= interval
    [waiting] = starting_with(logs.emitted, "Restarting the worker in")
    assert "at most once every 3600s" in waiting["message"]
    [gave_up] = starting_with(logs.emitted, "Broadcaster gave up reconnecting to the backbone")
    assert gave_up["message"].endswith("restarting this worker")


@pytest.mark.asyncio
async def test_with_the_default_settings_a_worker_that_gives_up_at_once_restarts_after_30_seconds(
    scopes_server: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not after 5, the default maximum backoff: a restart costs more than an attempt."""
    clock = LoopClock()
    monkeypatch.setattr(server_module, "time", TimeWith(clock.time))
    shutdowns: list[int] = []
    monkeypatch.setattr(scopes_server, "_graceful_shutdown", lambda: shutdowns.append(1))
    monkeypatch.delenv("OPAL_BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", raising=False)
    monkeypatch.setattr(
        opal_server_config,
        "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS",
        OpalServerConfig(prefix="OPAL_").BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS,
    )
    backbone = SharedBackbone()
    backbone.fault()
    broadcaster = _restarting_broadcaster(scopes_server, backbone, monkeypatch, max_retries=1)
    with capture_records() as logs:
        async with broadcaster.get_listening_context():
            await until(lambda: starting_with(logs.emitted, "Restarting the worker in"))
            [waiting] = starting_with(logs.emitted, "Restarting the worker in")
            assert "at most once every 30s" in waiting["message"]
            clock.advance(30.0)
            await until(lambda: shutdowns)
    assert shutdowns == [1]


@pytest.mark.asyncio
async def test_a_worker_up_longer_than_the_backoff_restarts_as_soon_as_it_gives_up(
    scopes_server: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time it has read the backbone counts: it has waited out that time already."""
    interval = 3600.0
    clock = LoopClock()
    monkeypatch.setattr(server_module, "time", TimeWith(clock.time))
    shutdowns: list[int] = []
    monkeypatch.setattr(scopes_server, "_graceful_shutdown", lambda: shutdowns.append(1))
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", interval)
    backbone = SharedBackbone()
    broadcaster = _restarting_broadcaster(scopes_server, backbone, monkeypatch, max_retries=1)
    with capture_records() as logs:
        async with broadcaster.get_listening_context():
            await until(lambda: broadcaster.is_connected)
            clock.advance(interval)
            backbone.fault()
            await until(
                lambda: shutdowns or starting_with(logs.emitted, "Restarting the worker in")
            )
    assert starting_with(logs.emitted, "Restarting the worker in") == []
    assert shutdowns == [1]


def test_live_names_every_failure(scopes: OpalServer) -> None:
    _gave_up(scopes)
    assert _get(scopes, "/healthz/live").json()["failed"] == ["broadcaster", "leader"]


def test_live_ignores_the_leader_without_scopes(plain: OpalServer) -> None:
    response = _get(plain, "/healthz/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    ("watcher", "publisher"),
    [(False, True), (True, False)],
    ids=["no-watcher", "no-publisher"],
)
def test_live_ignores_the_leader_when_no_worker_runs_the_watcher(
    *, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, watcher: bool, publisher: bool
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "REDIS_URL", "redis://localhost:1")
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    server = OpalServer(
        init_policy_watcher=watcher,
        init_publisher=publisher,
        broadcaster_uri="postgres://localhost:1/backbone",
        enable_jwks_endpoint=False,
    )
    assert server.health.expects_scopes_leader is False
    assert server.health.expects_backbone_subscription is publisher
    assert _get(server, "/healthz/live").status_code == 200
    assert _get(server, "/healthz/started").status_code == 503
    _started(server)
    assert _get(server, "/healthz/started").status_code == 200


# --- /healthz/started ---------------------------------------------------------


def test_started_waits_for_the_worker_then_for_a_heartbeat_after_it(
    scopes: OpalServer, tmp_path: Path
) -> None:
    response = _get(scopes, "/healthz/started")
    assert response.status_code == 503
    assert response.json() == {
        "status": "starting",
        "waiting_for": ["worker", "leader"],
    }

    _started(scopes)
    _heartbeat(tmp_path, _started_at(scopes) - 5)
    assert _get(scopes, "/healthz/started").json()["waiting_for"] == ["leader"]

    _heartbeat(tmp_path, _started_at(scopes) + 0.5)
    response = _get(scopes, "/healthz/started")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_started_is_200_after_a_restart_on_a_full_disk(
    scopes: OpalServer, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heartbeat of the process before is there, and the new leader sets its time."""
    LeaderHeartbeat().beat(1)
    clock.advance(60)
    _started(scopes, clock.time())
    _fill_the_disk(monkeypatch)
    assert _get(scopes, "/healthz/started").json()["waiting_for"] == ["leader"]

    clock.advance(1)
    LeaderHeartbeat().beat(1)
    assert _get(scopes, "/healthz/started").status_code == 200


def test_started_waits_for_required_clones_then_stays_200(
    scopes: OpalServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED])
    _started(scopes)
    _heartbeat(tmp_path, time.time() + 1)
    response = _get(scopes, "/healthz/started")
    assert response.status_code == 503
    assert response.json()["waiting_for"] == ["clones"]

    _landed(tmp_path, _REQUIRED)
    assert _get(scopes, "/healthz/started").status_code == 200

    # Started once, started for good: the clone gone, the heartbeat stale.
    for path in sorted(GitPolicyFetcher.base_dir(tmp_path).rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    _heartbeat(tmp_path, time.time() - 3600)
    _gave_up(scopes)
    assert _get(scopes, "/healthz/started").status_code == 200


def test_started_names_the_clones_with_the_rest(
    scopes: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED])
    assert _get(scopes, "/healthz/started").json()["waiting_for"] == [
        "worker",
        "leader",
        "clones",
    ]


def test_started_without_scopes_waits_only_for_the_worker(plain: OpalServer) -> None:
    assert _get(plain, "/healthz/started").json()["waiting_for"] == ["worker"]
    _started(plain)
    assert _get(plain, "/healthz/started").status_code == 200


def test_no_health_route_names_a_clone_a_url_or_a_scope(
    scopes: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The three routes answer anyone.

    The id of a clone of a source with credentials is a hash of the URL and of them (a password's
    stretched), an offline guessing aid for a caller who knows the URL: the bodies hold fixed words
    and counts only, and the log names the missing clones.

    Mutation: naming the missing clones in /healthcheck's or
    /healthz/started's body fails here.
    """
    url = "https://user:hunter2@git.example.com/org/policy.git"
    scope = Scope(
        scope_id="tenant-secret-scope",
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch="release-branch",
            auth=GitHubTokenAuthData(auth_type="github_token", token="t" * 40),
        ),
    )
    sid = GitPolicyFetcher.source_id(scope.policy)
    assert sid.split("-")[0] != GitPolicyFetcher.repo_hash(url)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [url])
    required_clones.note_stored_sources([(scope, sid)])
    scopes.health.backbone_subscribed = True
    _started(scopes)
    warned: list[str] = []
    sink = logger.add(lambda m: warned.append(m.record["message"]), level="WARNING")
    try:
        responses = {
            path: _get(scopes, path)
            for path in ("/healthcheck", "/healthz/started", "/healthz/live")
        }
    finally:
        logger.remove(sink)

    assert responses["/healthcheck"].json() == {
        "status": "error",
        "scopes": "clones missing",
        "missing": 1,
    }
    assert responses["/healthz/started"].json() == {
        "status": "starting",
        "waiting_for": ["leader", "clones"],
    }
    named = (
        sid,
        sid.split("-")[0][:12],
        GitPolicyFetcher.repo_hash(url)[:12],
        "hunter2",
        "git.example.com",
        "tenant-secret-scope",
        "release-branch",
    )
    for path, response in responses.items():
        for value in named:
            assert value not in response.text, (path, value)
    logged = [m for m in warned if "Readiness waits for the required" in m]
    assert len(logged) == 1, warned
    assert sid in logged[0], warned


# --- /healthcheck -------------------------------------------------------------


def test_readiness_is_503_until_the_backbone_subscription_started(scopes: OpalServer) -> None:
    response = _get(scopes, "/healthcheck")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "pubsub": "no backbone subscription"}
    scopes.health.backbone_subscribed = True
    assert _get(scopes, "/healthcheck").json() == {"status": "ok"}


def test_readiness_leaves_the_subscription_to_the_kill_switch(
    scopes: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    scopes.health.backbone_subscribed = False
    _gave_up(scopes)
    monkeypatch.setattr(opal_server_config, "BROADCAST_HEALTHCHECK_ENABLED", False)
    assert _get(scopes, "/healthcheck").status_code == 200


def test_readiness_stays_200_through_a_backbone_reconnect(scopes: OpalServer) -> None:
    scopes.health.backbone_subscribed = True
    _reconnecting(scopes)
    assert _get(scopes, "/healthcheck").status_code == 200


def test_readiness_wants_no_subscription_without_scopes(plain: OpalServer) -> None:
    assert _get(plain, "/healthcheck").status_code == 200


def test_the_broadcaster_503_still_comes_first(scopes: OpalServer) -> None:
    _gave_up(scopes)
    assert _get(scopes, "/healthcheck").json() == {
        "status": "error",
        "broadcaster": "unhealthy",
    }


def test_the_subscription_503_comes_before_the_clones(
    scopes: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED])
    assert _get(scopes, "/healthcheck").json()["pubsub"] == "no backbone subscription"
    scopes.health.backbone_subscribed = True
    assert _get(scopes, "/healthcheck").json()["scopes"] == "clones missing"


@pytest.mark.usefixtures("no_network")
def test_readiness_stays_200_and_says_that_policy_updates_are_degraded(
    scopes: OpalServer, tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For as long as the leader says so: a heartbeat it stopped writing is not believed."""
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED])
    scopes.health.backbone_subscribed = True
    _landed(tmp_path, _REQUIRED)

    def _answer() -> object:
        response = _get(scopes, "/healthcheck")
        assert response.status_code == 200
        return response.json()

    assert _answer() == {"status": "ok"}, "no heartbeat was written yet"
    _heartbeat(tmp_path, clock.time(), policy_updates="degraded")
    assert _answer() == {"status": "ok", "policy_updates": "degraded"}
    clock.advance(290)
    assert _answer() == {"status": "ok", "policy_updates": "degraded"}
    clock.advance(11)
    assert _answer() == {"status": "ok"}
    _heartbeat(tmp_path, clock.time())
    assert _answer() == {"status": "ok"}


def test_readiness_does_not_go_by_what_the_heartbeat_said_before_the_disk_was_full(
    scopes: OpalServer, tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time of the file says that the leader is there, not that its word still holds."""
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED])
    scopes.health.backbone_subscribed = True
    _landed(tmp_path, _REQUIRED)
    _heartbeat(tmp_path, clock.time(), policy_updates="degraded")
    _fill_the_disk(monkeypatch)
    assert _get(scopes, "/healthcheck").json()["policy_updates"] == "degraded"

    clock.advance(301)
    LeaderHeartbeat().beat(1)
    assert _get(scopes, "/healthz/live").status_code == 200
    assert _get(scopes, "/healthcheck").json() == {"status": "ok"}


def test_degraded_policy_updates_change_neither_liveness_nor_startup(
    scopes: OpalServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [_REQUIRED])
    _landed(tmp_path, _REQUIRED)
    _started(scopes)
    _heartbeat(tmp_path, _started_at(scopes) + 1, policy_updates="degraded")
    for path in ("/healthz/live", "/healthz/started"):
        response = _get(scopes, path)
        assert (response.status_code, response.json()) == (200, {"status": "ok"}), path


def test_readiness_is_503_without_the_ws_route(
    plain: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = {"type": "websocket", "path": "/ws", "root_path": "", "headers": []}
    routes = [route for route in plain.app.router.routes if route.matches(ws)[0] != Match.FULL]
    assert len(routes) == len(plain.app.router.routes) - 1, "no /ws route to remove"
    monkeypatch.setattr(plain.app.router, "routes", routes)
    response = _get(plain, "/healthcheck")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "pubsub": "not mounted"}


# --- what the worker's start records ------------------------------------------


class _Publisher:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Context:
    """The worker's global listening context, which counts its listeners."""

    def __init__(self) -> None:
        self.listen_count = 0

    async def __aenter__(self) -> Self:
        self.listen_count += 1
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.listen_count -= 1


class _NeverGranted:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        await asyncio.Event().wait()

    async def __aexit__(self, *exc: object) -> bool:
        return False


async def _start_worker(
    server: OpalServer, monkeypatch: pytest.MonkeyPatch, context: _Context
) -> None:
    """Run the worker's background task up to the leadership lock, which never comes.

    As a non-leader worker.
    """
    monkeypatch.setattr(server_module, "NamedLock", _NeverGranted)

    async def _subscribe(_endpoint: object) -> None:
        return None

    monkeypatch.setattr(server_module, "subscribe_worker_purge_handler", _subscribe)
    monkeypatch.setattr(server, "publisher", _Publisher())
    monkeypatch.setattr(server, "opal_statistics", None)
    monkeypatch.setattr(server, "broadcast_listening_context", context)
    task = asyncio.create_task(server.start_server_background_tasks())
    for _ in range(1000):
        if server.health.started_at is not None:
            break
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_worker_that_entered_its_listening_context_is_ready(
    scopes: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = time.time()
    await _start_worker(scopes, monkeypatch, _Context())
    assert scopes.health.backbone_subscribed is True
    assert before <= _started_at(scopes) <= time.time()
    assert _get(scopes, "/healthcheck").status_code == 200


@pytest.mark.asyncio
async def test_a_worker_with_no_publisher_has_started_at_once(
    plain: OpalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plain, "publisher", None)
    await plain.start_server_background_tasks()
    assert plain.health.started_at is not None
    assert _get(plain, "/healthz/started").status_code == 200


def test_root_still_answers_200_whatever_the_probes_say(scopes: OpalServer) -> None:
    _gave_up(scopes)
    assert _get(scopes, "/").status_code == 200


def test_statistics_alone_do_not_ask_for_a_backbone_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_common_config, "STATISTICS_ENABLED", True)
    server = OpalServer(
        init_policy_watcher=False,
        broadcaster_uri="postgres://localhost:1/backbone",
        enable_jwks_endpoint=False,
    )
    assert server.broadcast_listening_context is not None
    assert server.health.expects_backbone_subscription is False
    assert _get(server, "/healthcheck").status_code == 200


def test_the_heartbeat_file_name_is_not_a_source_id() -> None:
    assert not SOURCE_ID_RE.match(HEARTBEAT_FILE_NAME)
    assert os.sep not in HEARTBEAT_FILE_NAME


# --- no git op ages the heartbeat; a wedged leader loop does ------------------


@pytest.fixture
def quick_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat every 0.05 s."""
    monkeypatch.setattr(health, "_HEARTBEAT_INTERVAL_SECONDS", 0.05)


class _Clock:
    """The time the health module reads.

    It stands still until ``advance``, so a machine that pauses the test run ages no heartbeat and
    no git op.
    """

    def __init__(self) -> None:
        self._wall = time.time()
        self._monotonic = time.monotonic()

    def time(self) -> float:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._wall += seconds
        self._monotonic += seconds

    def cli_ops_past_bound(self) -> int:
        return cli_ops_past_bound(now=self._monotonic)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(health, "time", clock)
    monkeypatch.setattr(health, "cli_ops_past_bound", clock.cli_ops_past_bound)
    return clock


@pytest.fixture
def stalled_clone(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> Iterator[GitPolicyFetcher]:
    """A scope fetcher whose first sync is a git command-line clone.

    The server stalls the clone mid-pack until released.
    """
    caches = (
        GitPolicyFetcher.repos,
        GitPolicyFetcher.repos_last_fetched,
        GitPolicyFetcher.repo_locks,
        GitPolicyFetcher.source_backoff,
        GitPolicyFetcher.pending_branches,
        GitPolicyFetcher.branch_attempts,
        GitPolicyFetcher.fetch_failures,
    )
    for cache in caches:
        cache.clear()
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(2 * 1024 * 1024)})
    git_http.stall_after = 1024
    source = GitPolicyScopeSource(
        source_type="git",
        url=git_http.url("repo.git"),
        branch="master",
        auth=NoAuthData(auth_type="none"),
    )
    yield GitPolicyFetcher(tmp_path, "scope", source)
    git_http.release.set()
    for cache in caches:
        cache.clear()


async def _until(predicate: Callable[[], bool], seconds: float = 30.0) -> None:
    """Bounded poll for a condition another task or thread sets, with no event to wait on."""
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.01)


def _wait_for_beat(base: Path, clock: _Clock) -> None:
    """Return once the leader wrote a heartbeat at the clock's time."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if read_heartbeat_at(base) == pytest.approx(clock.time(), rel=0, abs=0.001):
            return
        time.sleep(0.01)
    msg = "the leader wrote no heartbeat at the clock's time"
    raise AssertionError(msg)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clone_timeout", "running_for"),
    [
        pytest.param(600.0, 599.0, id="up to its timeout"),
        pytest.param(0.0, 10.0**9, id="no timeout"),
    ],
)
@pytest.mark.usefixtures("quick_heartbeat")
async def test_a_clone_within_its_timeout_keeps_live_200(
    *,
    scopes: OpalServer,
    tmp_path: Path,
    clock: _Clock,
    stalled_clone: GitPolicyFetcher,
    git_http: GitHttpServer,
    monkeypatch: pytest.MonkeyPatch,
    clone_timeout: float,
    running_for: float,
) -> None:
    """The clone runs for longer than the heartbeat's limit and than a fetch's bound.

    So a bound from the fetch timeout would fail /healthz/live.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 120.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", clone_timeout)
    assert running_for > cli_op_bound(120.0)
    assert running_for > health._LEADER_HEARTBEAT_MAX_AGE
    beating = asyncio.create_task(LeaderHeartbeat().run())
    clone = asyncio.create_task(stalled_clone.fetch_and_notify_on_changes())
    try:
        assert await asyncio.to_thread(git_http.stalled.wait, 30)
        clock.advance(running_for)
        await asyncio.to_thread(_wait_for_beat, tmp_path, clock)
        live = await asyncio.to_thread(_get, scopes, "/healthz/live")
        assert not clone.done(), "the clone ended before the probe"
    finally:
        git_http.release.set()
        await clone
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)
    assert live.status_code == 200, live.json()


@pytest.mark.usefixtures("quick_heartbeat")
def test_a_wedged_leader_loop_fails_live_once_its_heartbeat_is_too_old(
    scopes: OpalServer, tmp_path: Path, clock: _Clock
) -> None:
    """The leader's event loop, on a thread of its own, blocks until it is resumed.

    This worker answers from its own.
    """
    wedge, wedged, resume, done = (threading.Event() for _ in range(4))

    async def _leader() -> None:
        beating = asyncio.create_task(LeaderHeartbeat().run())
        while not done.is_set():
            if wedge.is_set():
                wedge.clear()
                wedged.set()
                resume.wait()
            await asyncio.sleep(0.01)
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)

    leader = threading.Thread(target=asyncio.run, args=(_leader(),))
    leader.start()
    try:
        _wait_for_beat(tmp_path, clock)
        wedge.set()
        assert wedged.wait(30)
        clock.advance(health._LEADER_HEARTBEAT_MAX_AGE - 1)
        assert _get(scopes, "/healthz/live").status_code == 200
        clock.advance(2)
        response = _get(scopes, "/healthz/live")
        assert response.status_code == 503
        assert response.json()["failed"] == ["leader"]
        resume.set()
        _wait_for_beat(tmp_path, clock)
        assert _get(scopes, "/healthz/live").status_code == 200
    finally:
        done.set()
        resume.set()
        leader.join()


# --- the heartbeat starts with the leadership lock, before Redis --------------


class _GrantedLock:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Watcher:
    """The scopes watcher: entered once the scopes are loaded."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def __aenter__(self) -> Self:
        self.entered.set()
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def wait_until_should_stop(self) -> None:
        await asyncio.Event().wait()


class _Redis:
    """The scope store, with no scope in it: refuses or hangs until ``back`` is set."""

    def __init__(self, how: str) -> None:
        self._how = how
        self.back = asyncio.Event()
        self.attempts = 0
        self.stored: list[Scope] = []

    async def get(self, scope_id: str) -> Never:
        await self._answer()
        raise ScopeNotFoundError(scope_id)

    async def put(self, scope: Scope) -> None:
        await self._answer()
        self.stored.append(scope)

    async def _answer(self) -> None:
        self.attempts += 1
        if not self.back.is_set():
            if self._how == "refuses":
                msg = "Error 111 connecting to localhost:6379."
                raise RedisConnectionError(msg)
            await self.back.wait()


@dataclasses.dataclass(frozen=True)
class _Leader:
    """The scopes server as the leader, and the watcher its election enters."""

    server: OpalServer
    watcher: _Watcher


@pytest.fixture
def leader(scopes: OpalServer, monkeypatch: pytest.MonkeyPatch, quick_heartbeat: None) -> _Leader:
    """The scopes server as the worker that wins the leadership lock.

    It has OPAL_POLICY_REPO_URL set (its election stores the default scope in
    Redis) and quick retries of that store.
    """
    del quick_heartbeat  # set up for its effect alone
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", _REQUIRED)
    monkeypatch.setattr(loader_module, "_STORE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(loader_module, "_RETRY_MIN_SECONDS", 0.01)
    monkeypatch.setattr(loader_module, "_RETRY_MAX_SECONDS", 0.02)
    monkeypatch.setattr(server_module, "NamedLock", _GrantedLock)

    async def _subscribe(_endpoint: object) -> None:
        return None

    monkeypatch.setattr(server_module, "subscribe_worker_purge_handler", _subscribe)
    watcher = _Watcher()
    monkeypatch.setattr(server_module, "setup_watcher_task", lambda *_a: watcher)
    monkeypatch.setattr(scopes, "publisher", _Publisher())
    monkeypatch.setattr(scopes, "opal_statistics", None)
    monkeypatch.setattr(scopes, "broadcast_keepalive", None)
    monkeypatch.setattr(scopes, "broadcast_listening_context", _Context())
    monkeypatch.setattr(scopes, "_graceful_shutdown", lambda: None)
    return _Leader(scopes, watcher)


async def _assert_no_beat_follows(base: Path, clock: _Clock) -> None:
    """The heartbeat was written and is not written again.

    The next beat of one still running falls due here, and would write the
    clock's new time.
    """
    path = base / HEARTBEAT_FILE_NAME
    stopped = path.read_text()
    clock.advance(1)
    LoopClock().advance(3600)
    await loop_turns()
    assert path.read_text() == stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["refuses", "hangs"])
async def test_a_redis_down_at_election_never_fails_live_or_startup(
    leader: _Leader, tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    redis = _Redis(how)
    monkeypatch.setattr(leader.server, "_scopes", redis)
    errors: list[dict[str, object]] = []
    monkeypatch.setattr(loader_module.logger, "error", lambda _m, *_a, **k: errors.append(k))
    running = asyncio.create_task(leader.server.start_server_background_tasks())
    try:
        await _until(lambda: redis.attempts >= 3 and len(errors) >= 2)
        clock.advance(health._LEADER_HEARTBEAT_MAX_AGE + 1)
        await asyncio.to_thread(_wait_for_beat, tmp_path, clock)
        for route in ("/healthz/live", "/healthz/started"):
            answer = await asyncio.to_thread(_get, leader.server, route)
            assert answer.status_code == 200, answer.json()
        assert not running.done()
        assert not leader.watcher.entered.is_set()

        redis.back.set()
        await asyncio.wait_for(leader.watcher.entered.wait(), timeout=30)
        assert [scope.policy.url for scope in redis.stored] == [_REQUIRED]
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    await _assert_no_beat_follows(tmp_path, clock)


@pytest.mark.asyncio
async def test_the_heartbeat_ends_when_the_leader_leaves_the_lock(
    leader: _Leader, tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Broken:
        async def get(self, scope_id: str) -> Never:
            raise ScopeNotFoundError(scope_id)

        async def put(self, _scope: Scope) -> Never:
            # After the first beat. A try the store's time limit cuts short
            # is made again.
            await _until((tmp_path / HEARTBEAT_FILE_NAME).exists)
            raise ValueError(_STORE_FAILURE)

    monkeypatch.setattr(leader.server, "_scopes", _Broken())
    with pytest.raises(ValueError, match=_STORE_FAILURE):
        await asyncio.wait_for(leader.server.start_server_background_tasks(), timeout=30)
    await _assert_no_beat_follows(tmp_path, clock)


@pytest.mark.asyncio
async def test_a_leader_with_no_watcher_writes_no_heartbeat(
    plain: OpalServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Keepalive:
        """A leader with no watcher holds the lock on the keepalive."""

        def start(self) -> None:
            return None

        async def wait_until_done(self) -> None:
            # A heartbeat writes its first beat once the loop runs its task.
            await loop_turns()

    monkeypatch.setattr(server_module, "NamedLock", _GrantedLock)
    monkeypatch.setattr(plain, "publisher", _Publisher())
    monkeypatch.setattr(plain, "opal_statistics", None)
    monkeypatch.setattr(plain, "broadcast_keepalive", _Keepalive())
    monkeypatch.setattr(plain, "_init_policy_watcher", False)
    await asyncio.wait_for(plain.start_server_background_tasks(), timeout=30)
    assert not (tmp_path / HEARTBEAT_FILE_NAME).exists()
