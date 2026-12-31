"""The server's health routes, and the scopes leader's heartbeat they read.

- ``GET /healthz/live``, for a liveness probe: 503 when this worker's
  broadcaster reader gave up or died, or, in scopes mode, when the pod's
  scopes leader stopped writing its heartbeat.
- ``GET /healthz/started``, for a startup probe: 200 once this worker has
  started, the leader has written a heartbeat since, and one clone of each
  repository in SCOPES_READY_REQUIRED_REPOS has landed; 200 from then on.
- ``GET /healthcheck``, for a readiness probe: the broadcaster reader, the
  WebSocket pub/sub route, in scopes mode the worker's own backbone
  subscription, and the required clones. It stays 200 while the leader cannot
  bring a required clone up to date, and says so: what the clones have is
  served as before.

Each route is a sync handler that reads attributes and local files only:
no git remote, no Redis, no backbone, no lock. Each answers anyone, so a
body holds fixed words and counts only: never a source id, clone directory,
URL, branch or scope id (a source id of a source with credentials is a hash
of them); the log names the missing clones.
"""

import asyncio
import datetime as dt
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi.responses import JSONResponse
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_server.config import opal_server_config
from opal_server.git_fetcher import SOURCE_ID_RE, GitPolicyFetcher, cli_ops_past_bound
from opal_server.scopes.readiness import required_clones
from starlette.routing import Match

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping

    from fastapi import FastAPI
    from opal_server.server import OpalServer

# In BASE_DIR, outside git_sources, so nothing that manages the clones
# touches it.
HEARTBEAT_FILE_NAME = "scopes-leader.heartbeat"
_HEARTBEAT_INTERVAL_SECONDS = 10.0
# The fetch metrics go with every third beat: every 30 seconds.
_FETCH_METRICS_EVERY_BEATS = 3
# Older than this, the heartbeat fails /healthz/live. It covers a leader
# re-election (the leadership lock is retried every 5 seconds) and a worker
# restart.
_LEADER_HEARTBEAT_MAX_AGE = 300.0
# What the heartbeat and /healthcheck say of the policy updates while a required
# repository cannot be fetched.
_DEGRADED = "degraded"
# The most clones one log line names.
_MOST_NAMED = 10
# A WebSocket connection to the pub/sub route (pubsub.py), as the app's
# routes match one.
_PUBSUB_SCOPE = {
    "type": "websocket",
    "path": "/ws",
    "root_path": "",
    "headers": [],
    "query_string": b"",
}


@dataclass
class WorkerHealth:
    """What this worker's health routes read besides the heartbeat file.

    Attributes:
        expects_scopes_leader: Scopes mode with the watcher and the
            publisher on: some worker of the pod leads and writes the
            heartbeat.
        expects_backbone_subscription: Scopes mode with a broadcaster and the
            publisher on: this worker holds a backbone subscription of its own.
        started_at: When this worker's start finished (epoch seconds).
        backbone_subscribed: True once the subscription started.
        startup_passed: /healthz/started has answered 200.
    """

    expects_scopes_leader: bool = False
    expects_backbone_subscription: bool = False
    started_at: float | None = None
    backbone_subscribed: bool = False
    startup_passed: bool = False


def heartbeat_path(base_dir: Path) -> Path:
    """The scopes leader's heartbeat file in ``base_dir``.

    Args:
        base_dir: BASE_DIR.

    Returns:
        The file's path.
    """
    return base_dir / HEARTBEAT_FILE_NAME


def read_heartbeat_at(base_dir: Path) -> float | None:
    """When the scopes leader's last beat was (epoch seconds).

    That is when it wrote its heartbeat, or, when it could not (a full disk), when it set the
    time of the file.

    Args:
        base_dir: BASE_DIR.

    Returns:
        The time, or None when there is none, or none that can be read.
    """
    beat = _read_heartbeat(base_dir)
    return None if beat is None else max(beat.at, beat.time_set_at)


@dataclass(frozen=True)
class _Heartbeat:
    """What the health routes read from the heartbeat file."""

    at: float  # when it was written (epoch seconds)
    time_set_at: float  # the file's time: later than ``at`` while it cannot be written
    degraded: bool  # whether the leader says that policy updates are degraded


def _read_heartbeat(base_dir: Path) -> _Heartbeat | None:
    path = heartbeat_path(base_dir)
    try:
        beat = json.loads(path.read_text())
        time_set_at = path.stat().st_mtime
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning(
            "Could not read the scopes leader heartbeat {path}: {err!r}",
            path=str(path),
            err=e,
        )
        return None
    at = beat.get("at") if isinstance(beat, dict) else None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        logger.warning("The scopes leader heartbeat {path} holds no time", path=str(path))
        return None
    return _Heartbeat(float(at), time_set_at, degraded=beat.get("policy_updates") == _DEGRADED)


class LeaderHeartbeat:
    """The scopes leader's heartbeat.

    It is a file in BASE_DIR that every worker of the pod reads for
    /healthz/live and /healthz/started, and for what /healthcheck says of the
    policy updates.

    The leader runs ``run()`` while it holds the leadership lock
    (running_leader_heartbeat). Each beat sends
    ``opal_server.scopes.leader`` and writes the file, unless a git
    command-line op is still awaited past its bound (cli_ops_past_bound):
    then the leader cannot sync, and the heartbeat ages until the op ends
    or liveness restarts the pod. Every third beat sends the fetch metrics, and
    whether the policy updates are degraded (follow_updates).
    """

    def __init__(self) -> None:
        self._last_attempt_at: float | None = None
        self._last_attempt: str | None = None
        self._held = False
        # What /healthz/live does as the last write failed, as logged; None when it worked.
        self._unwritten: str | None = None
        self._failing: Callable[[], Mapping[str, dt.datetime]] | None = None
        # Since when a required repository cannot be fetched; None while each can.
        self._degraded_since: dt.datetime | None = None

    def follow_updates(self, failing: Callable[[], Mapping[str, dt.datetime]]) -> None:
        """Have each beat say whether the policy updates are degraded.

        They are while a clone of a repository in SCOPES_READY_REQUIRED_REPOS cannot be brought
        up to date.

        Args:
            failing: Says which clones these are now: their source ids, each with when the first
                of its failures in a row was.
        """
        self._failing = failing

    def note_attempt(self, ok: bool) -> None:  # noqa: FBT001  # callers pass it positionally
        """Record a sync pass or scope refresh that ended, for the next beat.

        Args:
            ok: Whether it ended without raising.
        """
        self._last_attempt_at = time.time()
        self._last_attempt = "ok" if ok else "failed"

    async def run(self) -> None:
        """Beat now, then every 10 seconds, until cancelled."""
        logger.info(
            "Scopes leader heartbeat: writing {path} every {interval:.0f}s",
            path=str(heartbeat_path(Path(opal_server_config.BASE_DIR))),
            interval=_HEARTBEAT_INTERVAL_SECONDS,
        )
        number = 0
        while True:
            try:
                self.beat(number)
            except Exception:
                # The next beat tries again; a heartbeat task that died would
                # restart the pod through /healthz/live.
                logger.exception("Scopes leader heartbeat: the beat failed")
            number += 1
            await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)

    def beat(self, number: int) -> None:
        """One beat; the fetch metrics go with every third.

        Args:
            number: How many beats came before this one.
        """
        base_dir = Path(opal_server_config.BASE_DIR)
        metrics.gauge("opal_server.scopes.leader", 1)
        if self._failing is not None:
            self._look_at_updates(self._failing)
        stuck = cli_ops_past_bound()
        if stuck:
            if not self._held:
                self._held = True
                logger.warning(
                    "Not writing the scopes leader heartbeat: {count} git "
                    "command-line op(s) still awaited past their timeout, "
                    "SCOPES_GIT_CLI_KILL_GRACE and 40 seconds more (a first try, see "
                    "SCOPES_GIT_FIRST_TRY_SHARE, and as much after it included); "
                    "/healthz/live answers 503 once the heartbeat is {age:.0f}s old",
                    count=stuck,
                    age=_LEADER_HEARTBEAT_MAX_AGE,
                )
        else:
            if self._held:
                self._held = False
                logger.info(
                    "Writing the scopes leader heartbeat again: no git op is past its bound"
                )
            self._write(base_dir)
        if number % _FETCH_METRICS_EVERY_BEATS == 0:
            if self._failing is not None:
                degraded = self._degraded_since is not None
                metrics.gauge("opal_server.scopes.policy_updates_degraded", int(degraded))
            try:
                emit_repo_fetch_metrics(base_dir)
            except Exception:
                logger.exception("Could not send the scope repository fetch metrics")

    def _look_at_updates(self, failing: Callable[[], Mapping[str, dt.datetime]]) -> None:
        """Find out whether the policy updates are degraded, and log when that changes."""
        try:
            clones = failing()
        except Exception:
            # What the last beat found stands. Raised, it would keep the heartbeat from being
            # written, which restarts the pod.
            logger.exception("Could not find out whether the policy updates are degraded")
            return
        before, self._degraded_since = self._degraded_since, min(clones.values(), default=None)
        if before is None and self._degraded_since is not None:
            logger.warning(
                "Policy updates are degraded since {since:%Y-%m-%d %H:%M:%S} UTC: {count} "
                "clone(s) of the repositories in OPAL_SCOPES_READY_REQUIRED_REPOS cannot be "
                "brought up to date: {clones}. What they have is served as before, and "
                "/healthcheck stays 200 and says so",
                since=self._degraded_since,
                count=len(clones),
                clones=sorted(clones)[:_MOST_NAMED],
            )
        elif before is not None and self._degraded_since is None:
            logger.info(
                "Policy updates are no longer degraded, after {seconds:.0f}s: each clone of the "
                "repositories in OPAL_SCOPES_READY_REQUIRED_REPOS can be brought up to date again",
                seconds=(dt.datetime.now(dt.UTC) - before).total_seconds(),
            )

    def _write(self, base_dir: Path) -> None:
        path = heartbeat_path(base_dir)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        now = time.time()
        beat = {
            "pid": os.getpid(),
            "at": now,
            "last_attempt_at": self._last_attempt_at,
            "last_attempt": self._last_attempt,
        }
        if self._degraded_since is not None:
            beat["policy_updates"] = _DEGRADED
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(beat))
            # By this clock, not the file system's: the file's time counts as a beat.
            os.utime(temporary, (now, now))
            temporary.replace(path)
        except OSError as e:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup:
                logger.debug("Could not remove {path}: {err!r}", path=str(temporary), err=cleanup)
            unwritten = (
                "goes by the time of the file, which is set instead"
                if _set_time(path, now)
                else f"answers 503 once the heartbeat is {_LEADER_HEARTBEAT_MAX_AGE:.0f}s old"
            )
            log = logger.debug if unwritten == self._unwritten else logger.warning
            self._unwritten = unwritten
            log(
                "Could not write the scopes leader heartbeat {path}: {err!r}; "
                "/healthz/live {unwritten}",
                path=str(path),
                err=e,
                unwritten=unwritten,
            )
            return
        if self._unwritten is not None:
            self._unwritten = None
            logger.info("Wrote the scopes leader heartbeat {path} again", path=str(path))


def _set_time(path: Path, now: float) -> bool:
    """Set the time of the heartbeat that is there, which needs no space on the disk.

    A restart does not empty a full disk: it would only stop a server that goes on serving.

    Returns:
        Whether it worked: not when no heartbeat was ever written.
    """
    try:
        os.utime(path, (now, now))
    except OSError as e:
        logger.debug("Could not set the time of {path}: {err!r}", path=str(path), err=e)
        return False
    return True


# This process's heartbeat; only the scopes leader runs it.
leader_heartbeat = LeaderHeartbeat()


@asynccontextmanager
async def running_leader_heartbeat(*, enabled: bool) -> AsyncGenerator[None]:
    """Run this process's heartbeat while the block runs, when ``enabled``.

    The leader enters it as soon as it holds the leadership lock, before it
    reads Redis or runs git, and leaves it with the lock.

    Args:
        enabled: Whether this server's leader writes a heartbeat
            (WorkerHealth.expects_scopes_leader).
    """
    if not enabled:
        yield
        return
    beating = asyncio.create_task(leader_heartbeat.run())
    try:
        yield
    finally:
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)


def emit_repo_fetch_metrics(base_dir: Path) -> None:
    """Send each scope clone's fetch age and consecutive fetch failures.

    For each clone in BASE_DIR's git_sources, ``repo_fetch_age_seconds``
    is now minus its FETCH_HEAD's mtime (with the git command line, the
    last fetch or clone of it that succeeded); none for a clone with no
    FETCH_HEAD. ``repo_fetch_failures`` is its clones and fetches that
    failed in a row, sent also for a source whose clone never landed. Tags:
    ``repo``, the first 12 hex of the source id (for a source without
    credentials the sha256 of the URL), and ``shard``; never a URL nor a
    credential.

    Args:
        base_dir: BASE_DIR.
    """
    clones = GitPolicyFetcher.base_dir(base_dir)
    now = time.time()
    on_disk = set()
    try:
        with os.scandir(clones) as entries:
            for entry in entries:
                if SOURCE_ID_RE.match(entry.name) and entry.is_dir(follow_symlinks=False):
                    on_disk.add(entry.name)
    except FileNotFoundError:
        logger.debug("No scope clones yet in {path}", path=str(clones))
    failures: dict[str, int] = dict(GitPolicyFetcher.fetch_failures)
    for source_id in sorted(on_disk | set(failures)):
        repo, _, shard = source_id.rpartition("-")
        tags = {"repo": repo[:12], "shard": shard}
        if source_id in on_disk:
            age = _fetch_head_age(clones / source_id / ".git" / "FETCH_HEAD", now)
            if age is not None:
                metrics.gauge("opal_server.scopes.repo_fetch_age_seconds", age, tags)
        metrics.gauge("opal_server.scopes.repo_fetch_failures", failures.get(source_id, 0), tags)


def _fetch_head_age(fetch_head: Path, now: float) -> float | None:
    try:
        mtime = fetch_head.stat().st_mtime
    except FileNotFoundError, NotADirectoryError:
        return None
    except OSError as e:
        logger.warning(
            "Could not read {path} for the fetch age metric: {err!r}",
            path=str(fetch_head),
            err=e,
        )
        return None
    return max(0.0, now - mtime)


def _reader_healthy(server: OpalServer) -> bool:
    """False when this worker's broadcaster reader is unhealthy.

    That is when it gave up while something listens (the library's ``is_healthy``). A reader
    that reconnects is healthy.
    """
    broadcaster = server.pubsub.broadcaster
    if not opal_server_config.BROADCAST_HEALTHCHECK_ENABLED or broadcaster is None:
        return True
    return broadcaster.is_healthy


def _pubsub_route_mounted(app: FastAPI) -> bool:
    """Whether a WebSocket connection to /ws reaches a route of ``app``."""
    return any(route.matches(_PUBSUB_SCOPE)[0] == Match.FULL for route in app.router.routes)


def _liveness_answer(server: OpalServer) -> JSONResponse | dict[str, str]:
    """The answer of /healthz/live: 503 naming what failed, else ok."""
    failed: list[str] = []
    if not _reader_healthy(server):
        failed.append("broadcaster")
    if server.health.expects_scopes_leader:
        at = read_heartbeat_at(Path(opal_server_config.BASE_DIR))
        if at is None or time.time() - at > _LEADER_HEARTBEAT_MAX_AGE:
            failed.append("leader")
    if failed:
        return JSONResponse(status_code=503, content={"status": "error", "failed": failed})
    return {"status": "ok"}


def _startup_answer(server: OpalServer) -> JSONResponse | dict[str, str]:
    """The answer of /healthz/started: 503 naming what it waits for, else ok."""
    health = server.health
    if health.startup_passed:
        return {"status": "ok"}
    base_dir = Path(opal_server_config.BASE_DIR)
    waiting: list[str] = []
    if health.started_at is None:
        waiting.append("worker")
    if health.expects_scopes_leader:
        at = read_heartbeat_at(base_dir)
        if health.started_at is None or at is None or at < health.started_at:
            waiting.append("leader")
    missing = required_clones.missing(base_dir)
    if missing:
        # Which ones only in the log, as /healthcheck: this route answers
        # anyone.
        required_clones.log_missing(missing)
        waiting.append("clones")
    if waiting:
        return JSONResponse(status_code=503, content={"status": "starting", "waiting_for": waiting})
    health.startup_passed = True
    return {"status": "ok"}


def _broadcaster_unready(server: OpalServer) -> JSONResponse | None:
    """The 503 of /healthcheck for the broadcaster reader or subscription; None when ready."""
    # Readiness: a reader that gave up while something listens fails this probe, so
    # Kubernetes routes traffic away from this worker; /healthz/live fails on the same state
    # and restarts it. Stays ok through a reconnect (see _reader_healthy).
    if not opal_server_config.BROADCAST_HEALTHCHECK_ENABLED or server.pubsub.broadcaster is None:
        return None
    healthy = _reader_healthy(server)
    # Publish what the probe already decided. A wedged reader is
    # otherwise invisible outside this handler: where no liveness
    # probe runs, nothing acts on the 503 below.
    metrics.gauge(
        "opal_server.broadcaster_reader_healthy",
        1 if healthy else 0,
        tags={"pid": str(os.getpid())},
    )
    if not healthy:
        return JSONResponse(
            status_code=503,
            content={"status": "error", "broadcaster": "unhealthy"},
        )
    # Fleet purges reach this worker only through its own
    # subscription; it is entered as the worker starts.
    if server.health.expects_backbone_subscription and not server.health.backbone_subscribed:
        return JSONResponse(
            status_code=503,
            content={"status": "error", "pubsub": "no backbone subscription"},
        )
    return None


def _readiness_answer(app: FastAPI, server: OpalServer) -> JSONResponse | dict[str, str]:
    """The answer of /healthcheck: 503 naming what is not ready, else ok."""
    unready = _broadcaster_unready(server)
    if unready is not None:
        return unready
    if not _pubsub_route_mounted(app):
        return JSONResponse(status_code=503, content={"status": "error", "pubsub": "not mounted"})
    if opal_server_config.SCOPES and opal_server_config.SCOPES_READY_REQUIRED_REPOS:
        missing = required_clones.missing(Path(opal_server_config.BASE_DIR))
        metrics.gauge(
            "opal_server.scopes.ready_clones_missing",
            len(missing),
            tags={"pid": str(os.getpid())},
        )
        if missing:
            # How many, never which: this route answers anyone, and the
            # source id of a source with credentials is a hash of them
            # (a password's stretched), an offline guessing aid for a
            # caller who knows the URL. A URL can carry a credential
            # too. The log names them, once per clone per process.
            required_clones.log_missing(missing)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "error",
                    "scopes": "clones missing",
                    "missing": len(missing),
                },
            )
        if _updates_degraded(Path(opal_server_config.BASE_DIR)):
            # Not a 503: another server may be no better off, and this one serves what it has.
            return {"status": "ok", "policy_updates": _DEGRADED}
    return {"status": "ok"}


def _updates_degraded(base_dir: Path) -> bool:
    """Whether the scopes leader says so, in a heartbeat that is not too old to be believed."""
    beat = _read_heartbeat(base_dir)
    return beat is not None and beat.degraded and time.time() - beat.at <= _LEADER_HEARTBEAT_MAX_AGE


def register_health_routes(app: FastAPI, server: OpalServer) -> None:
    """Mount /healthz/live, /healthz/started and /healthcheck on ``app``.

    Args:
        app: The server's app.
        server: The server; the routes read ``server.health`` and its
            broadcaster at each request.
    """

    @app.get("/healthz/live", include_in_schema=False, response_model=None)
    def healthz_live() -> JSONResponse | dict[str, str]:
        return _liveness_answer(server)

    @app.get("/healthz/started", include_in_schema=False, response_model=None)
    def healthz_started() -> JSONResponse | dict[str, str]:
        return _startup_answer(server)

    @app.get("/healthcheck", include_in_schema=False, response_model=None)
    def healthcheck() -> JSONResponse | dict[str, str]:
        return _readiness_answer(app, server)
