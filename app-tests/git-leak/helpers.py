# ruff: noqa: INP001  # pytest imports these modules from their directory, not a package.
"""HTTP + infra helpers for the git-leak test bed."""

import re
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import requests

if TYPE_CHECKING:
    import os
    from collections.abc import Callable

OPAL_URL = "http://localhost:7002"
# reachable from inside the opal_server container (compose network)
GITEA_INTERNAL_URL = "http://gitea:3000"
# reachable from the host-side test harness (published port, see docker-compose.yml)
GITEA_HOST_URL = "http://localhost:13000"
GITEA_USER = "opaladmin"
GITEA_PASSWORD = "opaladmin"

# the `blackhole` compose service (alpine/socat) accepts the TCP handshake then
# never answers, so a clone connects and blocks reading the response — a
# deterministic hang. Reachable from the opal_server container on the compose
# network. (A TEST-NET-1 address was rejected too fast on many networks, so the
# clone failed fast instead of hanging and the offline scenario wasn't exercised.)
UNREACHABLE_HOST = "blackhole"

# the compose project lives next to this file; compose() runs from here
_COMPOSE_DIR = str(Path(__file__).resolve().parent)


class OpalServerClient:
    def __init__(self, base_url: str = OPAL_URL) -> None:
        self.base_url = base_url.rstrip("/")
        # scope_ids created via put_scope, so a per-test fixture can delete them
        # on teardown. Clone paths are keyed by repo URL (not scope_id), so a
        # scope left behind by one test shares a GitPolicyFetcher cache entry
        # with any other test pointing at the same seeded repo — without cleanup
        # that leftover keeps the entry alive and pollutes a drain assertion.
        self._created_scopes: set[str] = set()

    def wait_healthy(self, timeout: int = 180) -> None:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                if requests.get(f"{self.base_url}/healthcheck", timeout=5).status_code == 200:
                    return
            except requests.RequestException as exc:
                last = exc
            time.sleep(2)
        msg = f"opal-server not healthy in {timeout}s (last: {last})"
        raise RuntimeError(msg)

    def stats(self, samples: int = 3, interval: float = 0.1) -> dict[str, Any]:
        """Read the git-fetcher cache stats, merged across a few reads.

        The stack runs a single uvicorn worker (see docker-compose.yml), so the
        per-process ``GitPolicyFetcher`` caches are read deterministically — a
        read can't miss the worker that fetched. Sampling a few times and taking
        the ``max`` per key only smooths over a read that races an in-flight
        mutation; it is not relied on to paper over multi-worker nondeterminism
        (which the single-worker setup removes outright).

        Merge semantics: numeric counts take the max across samples (peak
        smoothing); ``pid`` and the ``*_keys`` lists are last-wins. The
        count fields and their paired ``*_keys`` lists are therefore only
        guaranteed mutually consistent at ``samples=1`` — which is what
        every consistency-sensitive consumer (the invariant checker,
        per-pid sampling) uses. Do not assert
        ``len(stats["repos_keys"]) == stats["repos"]`` on a multi-sample
        merge.
        """
        merged: dict[str, Any] = {}
        for i in range(max(1, samples)):
            resp = requests.get(f"{self.base_url}/internal/git-fetcher-cache-stats", timeout=10)
            resp.raise_for_status()
            for key, value in resp.json().items():
                if key != "pid" and isinstance(value, (int, float)):
                    merged[key] = max(merged.get(key, 0), value)
                else:
                    # pid and the *_keys lists: last-wins (single-worker stack
                    # makes every read hit the same worker anyway)
                    merged[key] = value
            if i < samples - 1:
                time.sleep(interval)
        return merged

    def put_scope(self, scope_id: str, repo_url: str, branch: str = "main") -> None:
        body = {
            "scope_id": scope_id,
            "policy": {
                "source_type": "git",
                "url": repo_url,
                "auth": {"auth_type": "none"},
                "branch": branch,
                "directories": ["."],
                "extensions": [".rego", ".json"],
                "manifest": ".manifest",
                "poll_updates": False,
            },
            "data": {"entries": []},
        }
        # the scope router mounts at prefix="/scopes" with @router.put("")
        resp = requests.put(f"{self.base_url}/scopes", json=body, timeout=30)
        resp.raise_for_status()
        self._created_scopes.add(scope_id)

    def delete_scope(self, scope_id: str) -> None:
        resp = requests.delete(f"{self.base_url}/scopes/{scope_id}", timeout=30)
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()
        self._created_scopes.discard(scope_id)

    def list_scope_ids(self) -> list[str]:
        """All scope ids the server currently knows (GET /scopes)."""
        resp = requests.get(f"{self.base_url}/scopes", timeout=30)
        resp.raise_for_status()
        return [s["scope_id"] for s in resp.json()]

    def hard_reset(self, timeout: int = 600) -> None:
        """Recover the server from a saturated fetch executor by wiping state.

        When a test leaves many clones hung (the offline-repo test saturates the
        executor on purpose), per-scope DELETEs would queue *behind* those hung
        threads, and a plain restart would have ``preload_scopes`` re-clone the
        offline scopes and saturate again. Instead: stop the server (killing the
        hung threads), flush the Redis scope store so nothing is re-cloned, then
        start clean. Used in that test's teardown so the session-scoped stack is
        usable by every later test.
        """
        compose("stop", "opal_server")
        try:
            compose("exec", "-T", "redis", "redis-cli", "FLUSHALL")
        finally:
            # Always bring the server back up, even if the flush failed: leaving
            # it stopped would fail every later session-scoped test, and since
            # this runs in a test's `finally` it would also mask the real result.
            compose("start", "opal_server")
            self._created_scopes.clear()
            self.wait_healthy(timeout=timeout)
            # wait_healthy returns once HTTP is up, but boot sync is still
            # settling (each source it touches mints and pops a repo_locks
            # entry). Wait for repo_locks==0 so the fixture-teardown invariant
            # check can't catch a transient minted-not-yet-popped lock (a flaky
            # I4 on the offline-repo test).
            #
            # NOTE: this does NOT wait for clone dirs to be reclaimed. The
            # flushed scopes' dirs stay on disk: the orphan sweep is off in
            # this bed (and refuses a store with no scope), which is why the
            # tests that call hard_reset carry an I1 exemption.
            deadline = time.time() + 30
            settled = False
            last_err = None
            while time.time() < deadline:
                try:
                    if self.stats(samples=1)["repo_locks"] == 0:
                        settled = True
                        break
                except Exception as exc:  # noqa: BLE001  # a stats read racing the restart
                    last_err = exc
                time.sleep(0.5)
            if not settled:
                # Previously this loop swallowed every exception and had no
                # post-loop check, so a server that never came back just made it
                # a silent 30s sleep and the caller carried on into assertions
                # that could not hold.
                msg = (
                    f"hard_reset: repo_locks never settled to 0 within 30s "
                    f"(last stats error: {last_err!r})"
                )
                raise RuntimeError(msg)

    def delete_all_scopes(self, drain_timeout: int = 60) -> None:
        """Delete every scope the *server* knows (not just this client's), and wait for the caches.

        Every worker's caches must drain: a clean slate independent of what any
        prior, possibly-failed, test left behind.

        A DELETE is answered before its purge is done: the scope store is
        clean by then, the caches and the clone dirs may not be. A purge drops
        its source's ``repo_locks`` entry last, so this waits for those to go.
        ``drain_timeout`` only ends the wait when they never do, and leaves it
        to the caller's checks to say so. This runs in fixture setup/teardown,
        so a failure here must not mask the test, hence the broad excepts and
        bounded wait.
        """
        try:
            for scope_id in self.list_scope_ids():
                try:
                    self.delete_scope(scope_id)
                except Exception:  # noqa: BLE001  # must not mask the test (see above)
                    self._created_scopes.discard(scope_id)
        except Exception:  # noqa: BLE001, S110  # must not mask the test (see above)
            pass
        self._created_scopes.clear()

        def _every_worker_drained() -> bool:
            pids = worker_pids()
            snaps = stats_by_pid(self, min_pids=len(pids))
            return pids <= set(snaps) and all(s["repo_locks"] == 0 for s in snaps.values())

        wait_until(_every_worker_drained, timeout=drain_timeout, interval=0.5)

    def get_scope_policy(self, scope_id: str) -> requests.Response:
        """Fetch a scope's policy bundle (GET /scopes/{id}/policy).

        A 200 here proves the scope's repo was cloned and is being
        served — the signal that a healthy scope still works while
        another scope's clone is hanging.
        """
        return requests.get(f"{self.base_url}/scopes/{scope_id}/policy", timeout=30)

    def refresh_all(self) -> None:
        # POST /scopes/refresh publishes on the webhook topic so the leader
        # re-syncs all scopes. The second sync takes the discover/fetch path
        # (not the first-sync clone path), which is what populates the `repos`
        # and `repos_last_fetched` caches. A missing route is a real error and
        # is surfaced via raise_for_status.
        resp = requests.post(f"{self.base_url}/scopes/refresh", timeout=30)
        resp.raise_for_status()

    def refresh_all_and_wait(self, passes: int = 2) -> None:
        """Refresh every scope ``passes`` times, each time waiting for a sync pass to end.

        It waits until the server has logged the end of a sync pass. The
        server runs its passes one at a time. The first to end may have been
        running already when this was called; each later one started after
        the one before it ended. So with two, the last one ran whole after
        this call.
        """
        for _ in range(passes):
            ended = server_log_count(SYNC_PASS_ENDED)
            self.refresh_all()
            if not wait_until(
                lambda ended=ended: server_log_count(SYNC_PASS_ENDED) > ended,
                timeout=600,
                interval=0.5,
            ):
                msg = "no scope sync pass ended in 600s after a refresh"
                raise RuntimeError(msg)

    def refresh_scope(self, scope_id: str) -> None:
        # POST /scopes/{id}/refresh: the leader syncs that one scope (a forced
        # fetch, since no hinted hash is passed) outside any sync pass.
        resp = requests.post(f"{self.base_url}/scopes/{scope_id}/refresh", timeout=30)
        resp.raise_for_status()


class GiteaAdmin:
    """Host-side admin client for the test bed's Gitea.

    The ``seed`` sidecar does the bulk repo creation from inside the compose
    network; this class lets a test inspect or mutate Gitea repos directly
    from the host (e.g. assert seeding happened, or add/remove a single repo
    for a specific scenario). It authenticates with the admin user that the
    ``gitea-admin`` sidecar created, over the published host port.
    """

    def __init__(
        self,
        base_url: str = GITEA_HOST_URL,
        user: str = GITEA_USER,
        password: str = GITEA_PASSWORD,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._user = user
        self._auth = (user, password)

    def repo_exists(self, name: str) -> bool:
        resp = requests.get(
            f"{self.base_url}/api/v1/repos/{self._user}/{name}",
            auth=self._auth,
            timeout=10,
        )
        return resp.status_code == 200

    def list_repos(self) -> list[str]:
        names: list[str] = []
        page = 1
        while True:
            resp = requests.get(
                f"{self.base_url}/api/v1/users/{self._user}/repos",
                params={"page": page, "limit": 50},
                auth=self._auth,
                timeout=10,
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            names.extend(r["name"] for r in batch)
            page += 1
        return names

    def create_repo(self, name: str) -> None:
        if self.repo_exists(name):
            return
        resp = requests.post(
            f"{self.base_url}/api/v1/user/repos",
            json={
                "name": name,
                "private": False,
                "auto_init": True,
                "default_branch": "main",
            },
            auth=self._auth,
            timeout=10,
        )
        resp.raise_for_status()

    def delete_repo(self, name: str) -> None:
        resp = requests.delete(
            f"{self.base_url}/api/v1/repos/{self._user}/{name}",
            auth=self._auth,
            timeout=10,
        )
        if resp.status_code not in (204, 404):
            resp.raise_for_status()


class RepoMutator:
    """Host-side git mutations against a bed Gitea repo (force-push, branch ops).

    They are the remote-transition tests' hands.

    Uses GitPython over the published host port with admin basic-auth.
    """

    def __init__(self, name: str, workdir: Path) -> None:
        # GitPython runs git when it is imported: only the tests that mutate a repo need it.
        import git as gitpython  # noqa: PLC0415  # see above

        self._url = f"http://{GITEA_USER}:{GITEA_PASSWORD}@localhost:13000/{GITEA_USER}/{name}.git"
        self._clone = gitpython.Repo.clone_from(self._url, str(workdir / name))
        with self._clone.config_writer() as cw:
            cw.set_value("user", "name", "bed-mutator")
            cw.set_value("user", "email", "bed@test.local")

    def force_push_rewrite(self, branch: str = "main") -> None:
        self._clone.git.checkout(branch)
        self._clone.git.commit("--amend", "--allow-empty", "-m", "rewritten history")
        self._clone.git.push("--force", "origin", branch)

    def push_new_branch(self, branch: str) -> None:
        self._clone.git.checkout("-b", branch)
        self._clone.git.commit("--allow-empty", "-m", f"seed {branch}")
        self._clone.git.push("origin", branch)

    def delete_remote_branch(self, branch: str) -> None:
        self._clone.git.push("origin", f":{branch}")

    def push_file(self, filename: str, content: str, branch: str = "main") -> str:
        """Commit ``content`` as ``filename`` on ``branch`` and push it.

        Returns the new commit's sha.
        """
        self._clone.git.checkout(branch)
        # clone_from made a working tree, so the clone has its directory.
        working_tree = cast("str | os.PathLike[str]", self._clone.working_tree_dir)
        (Path(working_tree) / filename).write_text(content)
        self._clone.git.add(filename)
        self._clone.git.commit("-m", f"update {filename}")
        self._clone.git.push("origin", branch)
        # A commit's hexsha is its sha as a str.
        return cast("str", self._clone.head.commit.hexsha)


def gitea_repo_url(name: str) -> str:
    # url reachable from inside the opal_server container
    return f"{GITEA_INTERNAL_URL}/{GITEA_USER}/{name}.git"


def make_repo_unreachable(name: str) -> str:
    """Return a git URL for ``name`` pointing at the ``blackhole`` sidecar.

    Simulates an offline/unreachable policy repo: ``blackhole`` (alpine/socat)
    accepts the TCP handshake then never answers, so the clone connects and
    blocks reading the git smart-HTTP response — a deterministic hang that
    exercises the missing fetch timeout on the scopes path (the bug PR3 fixes).
    The URL keeps the same ``/{user}/{name}.git`` shape as a real Gitea repo so
    the scope looks ordinary apart from the unreachable host.
    """
    return f"http://{UNREACHABLE_HOST}/{GITEA_USER}/{name}.git"


def compose(*args: str, timeout: int = 1200) -> subprocess.CompletedProcess[str]:
    """Run `docker compose <args>`; on failure, surface the captured output.

    `capture_output=True` keeps compose noise out of passing tests, but
    a raw CalledProcessError shows only the exit code — so on failure we
    re-raise with the captured stdout/stderr embedded, otherwise a
    broken build/seed/ restart is opaque to debug.

    ``timeout`` (default 1200s) bounds each call: ``@pytest.mark.timeout`` does
    not cover session-scoped *fixture setup*, so a wedged ``up``/``wait``/build
    would otherwise hang to the CI job limit. On expiry we raise a clear error
    (subprocess.run kills the process group) instead of blocking indefinitely.
    """
    try:
        proc = subprocess.run(  # noqa: S603  # docker compose with the bed's own arguments
            ["docker", "compose", *args],  # noqa: S607  # docker from PATH
            cwd=_COMPOSE_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        msg = (
            f"`docker compose {' '.join(args)}` timed out after {timeout}s\n"
            f"--- stdout ---\n{exc.stdout or ''}\n--- stderr ---\n{exc.stderr or ''}"
        )
        raise RuntimeError(msg) from exc
    if proc.returncode != 0:
        msg = (
            f"`docker compose {' '.join(args)}` failed (exit {proc.returncode})\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
        raise RuntimeError(msg)
    return proc


def worker_pids(service: str = "opal_server") -> set[int]:
    """Return the set of gunicorn *worker* PIDs running inside ``service``.

    The server runs ``gunicorn`` (master) + ``UvicornWorker`` children (see
    ``scripts/start.sh``). When a worker's broadcaster reader gives up on a
    backbone disconnect it triggers a graceful shutdown and gunicorn respawns
    the worker with a *new* PID; the reconnecting broadcaster (#915) instead
    recovers the reader in place and the worker keeps its PID. Comparing
    this set across a transient bounce is how the broadcaster test tells an
    in-place reconnect apart from a worker respawn.

    Implemented over ``/proc``, which needs no ``ps`` in the image: every gunicorn
    process' ``cmdline`` contains "gunicorn", and the master is the lowest PID
    (it exists before it forks any worker), so the workers are the rest. The
    match is done **host-side in Python**, not with ``grep gunicorn`` in the
    container: the scanning command's own ``sh -c`` wrapper has "gunicorn" in
    its command line, so an in-container grep would count that wrapper as a
    third "worker". The dump command below contains neither "gunicorn" nor
    "grep", so it cannot match itself.
    """
    out = compose(
        "exec",
        "-T",
        service,
        "sh",
        "-c",
        # emit "<pid> <cmdline>" per process; tr -d strips the NUL arg
        # separators so the args concatenate into one searchable token.
        # `|| true`: a momentary read failure must not raise from compose().
        "for d in /proc/[0-9]*/; do p=${d#/proc/}; p=${p%/}; "
        'echo "$p $(cat "$d/cmdline" 2>/dev/null | tr -d "\\000")"; '
        "done || true",
    ).stdout
    pids = []
    for line in out.splitlines():
        pid_str, _, cmd = line.partition(" ")
        if pid_str.isdigit() and "gunicorn" in cmd:
            pids.append(int(pid_str))
    pids.sort()
    if len(pids) <= 1:
        return set()  # only the master (or nothing) observed: no workers
    return set(pids[1:])  # drop the master (lowest PID); the rest are workers


# Logged by the leader at the end of each sync pass of every scope, its repacks
# included (scopes/task.py `_SyncPassQueue`).
SYNC_PASS_ENDED = "Scope sync pass for "

# Logged by a worker's broadcast reader each time it has connected to the
# backbone channel (at boot, and after each drop), and each time it has lost it
# or failed to connect to it (pubsub_resilience.py `_read_and_reconnect`).
BROADCASTER_CONNECTED = "Broadcaster listener connected to channel"
BROADCASTER_DROPPED = ("Broadcast subscriber ended", "Broadcaster listener error")

# A log line with OPAL_LOG_FORMAT_INCLUDE_PID on: "<time> | <pid> | <logger> | ...",
# where the time may carry color codes.
_LOG_PID = re.compile(r"^\S+ \| (\d+) \|")


def _server_logs() -> str:
    # --no-log-prefix strips the "service | " column, so a line starts as logged.
    return compose("logs", "--no-log-prefix", "opal_server").stdout


def server_log_count(text: str) -> int:
    """How often ``text`` is in the logs of opal_server's container."""
    return _server_logs().count(text)


def worker_log_counts(*texts: str) -> Counter[int]:
    """How many lines with any of ``texts`` each process of opal_server logged, by pid."""
    counts: Counter[int] = Counter()
    for line in _server_logs().splitlines():
        match = _LOG_PID.match(line)
        if match and any(text in line for text in texts):
            counts[int(match.group(1))] += 1
    return counts


def bounce_postgres(during: Callable[[], object] | None = None) -> None:
    """Stop Postgres, optionally run ``during()`` while it is down, restart it.

    ``during`` lets a test act inside the outage window (e.g. publish a scope
    while the backbone is down). It runs once every worker has logged that it
    lost the backbone, and the outage lasts until it returns: the server answers
    a request only after it has tried to send what the request publishes.
    Postgres is brought back even if the callback raises, otherwise one failed
    callback would leave the session-scoped stack without its broadcaster for
    every later test, and the callback's exception then propagates.
    """
    workers = worker_pids()
    before = worker_log_counts(*BROADCASTER_DROPPED)

    def _every_worker_lost_it() -> bool:
        now = worker_log_counts(*BROADCASTER_DROPPED)
        return all(now[pid] > before[pid] for pid in workers)

    compose("stop", "postgres")
    try:
        if not wait_until(_every_worker_lost_it, timeout=60, interval=0.5):
            msg = (
                f"not every worker of {sorted(workers)} logged that it lost the "
                "broadcast backbone in 60s after Postgres stopped"
            )
            raise RuntimeError(msg)
        if during is not None:
            during()
    finally:
        # `up -d --wait` blocks until Postgres passes its healthcheck again (plain
        # `compose start` has no --wait), so a recovery poll that follows isn't
        # racing an unready broadcaster. --no-recreate keeps the same container.
        compose("up", "-d", "--wait", "--no-recreate", "postgres")


def wait_until(predicate: Callable[[], object], timeout: float, interval: float = 2.0) -> bool:
    """Poll ``predicate()`` until truthy or ``timeout`` elapses.

    Swallows transient exceptions from the predicate (a stats read
    racing a restart is not a verdict) — only the final state decides.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001, S110  # a transient error is no verdict (see above)
            pass
        time.sleep(interval)
    try:
        return bool(predicate())
    except Exception:  # noqa: BLE001  # a transient error is no verdict (see above)
        return False


def stats_by_pid(
    opal: OpalServerClient, min_pids: int = 2, attempts: int = 200, interval: float = 0.05
) -> dict[int, dict[str, Any]]:
    """Sample the stats endpoint repeatedly; keep the LATEST snapshot per pid.

    Requests land on arbitrary workers, so repeated single-sample reads
    eventually observe each worker. Returns {pid: latest_stats} once min_pids
    distinct pids are seen (plus one grace sample for freshness), or after
    `attempts` samples; the caller decides whether the count is sufficient.
    """
    seen: dict[int, dict[str, Any]] = {}
    grace_sweep_done = False
    for _ in range(attempts):
        snap = opal.stats(samples=1)
        seen[snap["pid"]] = snap
        if len(seen) >= min_pids:
            if grace_sweep_done:
                break
            grace_sweep_done = True
        time.sleep(interval)
    return seen


def list_seeded_repos(count: int) -> list[str]:
    return [f"policy-repo-{i:04d}" for i in range(count)]


# A reserved repo seeded *outside* the numeric ``policy-repo-NNNN`` range that
# ``list_seeded_repos`` enumerates, so no boot/leak test ever clones it. The
# resilience offline-hang test uses it as its "healthy" probe so the scope must
# perform a genuine *clone* through the starved executor, rather than reusing an
# on-disk clone left by another test (clones live at ``base_dir/<source_id>``
# keyed by URL-hash and survive ``compose restart/stop/start`` — opal_server
# mounts no volume at ``/opal``; only ``down -v`` wipes them). Note serving the
# bundle (``make_bundle`` via ``run_sync``) shares that same fetch executor, so a
# pre-cloned shared repo would be starved on serve too — the never-cloned probe
# is belt-and-suspenders that additionally exercises the clone path. Keep this
# name in sync with ``RESERVED_REPOS`` in ``seed/seed_gitea.py``.
HEALTHY_PROBE_REPO = "policy-repo-healthy-probe"
