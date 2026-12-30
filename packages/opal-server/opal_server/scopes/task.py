import asyncio
import datetime as dt
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, override

from opal_common.async_utils import run_sync
from opal_common.authentication.startup_check import (
    SERVER_KEY_SETTINGS,
    refuse_to_start_on_auth_settings,
    refuse_to_start_on_public_key,
)
from opal_common.logger import configure_logs, logger, logs_configured
from opal_common.logging_utils.errors import describe_error
from opal_server import health
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    clone_timeout,
    close_leftover_lock_fds,
    kill_grace_seconds,
    known_hosts_file,
    wait_for_background_ops,
)
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    drain_git_ops,
    git_busy_count,
    reclone_hung_enabled,
    reclone_hung_scope_clones,
    remove_reflogs_left_set_aside,
    shutdown_git_executor,
    sweep_scope_clone_leftovers,
)
from opal_server.metrics_setup import configure_server_metrics
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.redis_utils import RedisDB
from opal_server.scopes.last_policy import (
    ClonesOnDisk,
    look_at_clones,
    note_start_from_disk,
    starts_from_disk,
)
from opal_server.scopes.orphans import OrphanCloneSweeper, orphan_sweep_interval
from opal_server.scopes.policy_copies import PolicyCopies
from opal_server.scopes.purge import LeaderScopePurger
from opal_server.scopes.readiness import required_clones, required_source_ids
from opal_server.scopes.refused import read_note, this_server
from opal_server.scopes.remote_check import RemoteCheckTask, remote_check_interval
from opal_server.scopes.scope_repository import (
    ScopeNotFoundError,
    ScopeRepository,
    reseal_at_start,
)
from opal_server.scopes.service import ScopesService
from opal_server.scopes.source_changes import SourceChanges
from opal_server.startup_checks import (
    check_scopes_settings,
    refuse_to_start_on_signer,
    refuse_to_start_on_webhook_secret,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from fastapi_websocket_pubsub import Topic
    from opal_server.scopes.remote_check import OnList

# Upper bound on the shutdown drain of in-flight leader purges. Each takes its
# source's lock_source, reads the store and publishes the confirmation; none
# touches a clone dir. No later purge names a deleted scope's source, so one
# abandoned before it publishes leaves the other workers' cache entries for the
# source until they restart; the orphan sweep (SCOPES_ORPHAN_SWEEP_INTERVAL)
# reclaims the clone dirs either way. Blocking shutdown longer would be
# strictly worse — stop() runs while the leadership lock is still held, so no
# other worker can take over, and k8s's terminationGracePeriodSeconds (30s by
# default) would SIGKILL us anyway.
_PURGE_DRAIN_TIMEOUT = 5.0


def _limit(seconds: float) -> str:
    """A timeout as the settings line shows it: 0 or less, or not finite, is none."""
    return f"{seconds:g}s" if math.isfinite(seconds) and seconds > 0 else "none"


def _log_scope_git_settings() -> None:
    """One INFO line, at the pre-fork preload, with the settings for fetching scope clones.

    The settings that decide how scope clones are fetched (a line for the
    0.10 rollout, see the monitoring docs).
    """
    if known_hosts_file() is None:
        host_keys = "trusted on first use"
    else:
        host_keys = f"checked against {known_hosts_file()}"
    fetch_timeout = _limit(float(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT))
    most = opal_server_config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES
    narrow = f"up to {most} branches by name" if most > 0 else "every branch (narrow off)"
    logger.info(
        "Scope git settings: git command-line fetches, fetch timeout "
        "{fetch_timeout}, clone timeout {clone_timeout}, first try {first_try:g} of "
        "either, kill grace {grace:g}s, a fetch asks for {narrow}, one clone per repository, SSH "
        "host keys {host_keys}",
        fetch_timeout=fetch_timeout,
        clone_timeout=_limit(clone_timeout()),
        first_try=opal_server_config.SCOPES_GIT_FIRST_TRY_SHARE,
        grace=kill_grace_seconds(),
        narrow=narrow,
        host_keys=host_keys,
    )


@dataclass
class _QueuedPass:
    """The pass that starts once the running one of its kind ends, and its requests."""

    honor_backoff: bool
    done: asyncio.Future[None]
    requests: int = 0


class _RunPass(Protocol):
    """Runs one scope sync pass."""

    def __call__(self, *, only_poll_updates: bool, honor_backoff: bool) -> Awaitable[None]:
        """Run the pass.

        Args:
            only_poll_updates: Fetch only the sources due for a poll.
            honor_backoff: Skip the sources in backoff.
        """
        ...


class _SyncPassQueue:
    """Runs the leader's scope sync passes: polls in one line, passes of every scope in another.

    A pass of every scope can take long: it ends once the clients of every
    scope were told. A poll that waited for it would leave the polled
    repositories without a fetch until then, so the two run side by side.

    Of each kind at most one pass runs and one is queued. A request made
    while a pass of its kind is queued joins it, so every request is served
    by a pass that started after it was made, and a burst of requests during
    a pass costs one more pass. The queued pass honours the source backoff
    only when every request it serves does. A pass ends with its repacks, so
    the next one of its kind starts only once they are done.
    """

    def __init__(self, run_pass: _RunPass) -> None:
        self._run_pass = run_pass
        # Both by kind: whether the pass only polls.
        self._queued: dict[bool, _QueuedPass] = {}
        self._drain_tasks: dict[bool, asyncio.Task[None]] = {}
        self._stopped = False

    async def request(self, *, only_poll_updates: bool, honor_backoff: bool) -> None:
        """Wait for a sync pass that starts after this call.

        Returns once that pass ended, whether it succeeded or failed (a
        failure is logged where the pass runs). Returns at once after stop().
        Cancelling the caller leaves the pass to the other requests it
        serves.

        Raises:
            asyncio.CancelledError: stop() cancelled the pass this waits for.
        """
        done = self.enqueue(only_poll_updates=only_poll_updates, honor_backoff=honor_backoff)
        if done is not None:
            await asyncio.shield(done)

    def enqueue(
        self, *, only_poll_updates: bool, honor_backoff: bool
    ) -> asyncio.Future[None] | None:
        """Ask for a sync pass as request() does, without waiting for it.

        Returns:
            The future the pass resolves once it ended, or None after stop().
        """
        if self._stopped:
            return None
        queued = self._queued.get(only_poll_updates)
        if queued is None:
            queued = _QueuedPass(
                honor_backoff=honor_backoff,
                done=asyncio.get_running_loop().create_future(),
            )
            self._queued[only_poll_updates] = queued
        else:
            queued.honor_backoff = queued.honor_backoff and honor_backoff
        queued.requests += 1
        draining = self._drain_tasks.get(only_poll_updates)
        if draining is None or draining.done():
            self._drain_tasks[only_poll_updates] = asyncio.create_task(
                self._drain(only_poll_updates=only_poll_updates)
            )
        return queued.done

    async def stop(self) -> None:
        """Cancel the running passes and the queued ones; idempotent.

        Their waiters get CancelledError, and later requests return at
        once.
        """
        self._stopped = True
        tasks = list(self._drain_tasks.values())
        self._drain_tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for only_poll_updates in list(self._queued):
            self._cancel_queued(only_poll_updates=only_poll_updates)

    def _cancel_queued(self, *, only_poll_updates: bool) -> None:
        queued = self._queued.pop(only_poll_updates, None)
        if queued is not None:
            queued.done.cancel()

    async def _drain(self, *, only_poll_updates: bool) -> None:
        # No await between the loop's last check and the return: a request
        # made meanwhile would find this task still running and wait forever.
        while (current := self._queued.pop(only_poll_updates, None)) is not None:
            started = time.monotonic()
            try:
                await self._run_pass(
                    only_poll_updates=only_poll_updates,
                    honor_backoff=current.honor_backoff,
                )
            except asyncio.CancelledError:
                current.done.cancel()
                self._cancel_queued(only_poll_updates=only_poll_updates)
                raise
            except Exception:
                logger.exception("Scope sync pass failed")
            finally:
                if not current.done.done():
                    current.done.set_result(None)
            logger.info(
                "Scope sync pass for {requests} request(s) ended after {seconds:.1f}s ({kind})",
                requests=current.requests,
                seconds=time.monotonic() - started,
                kind="polled scopes" if only_poll_updates else "every scope",
            )


class ScopesPolicyWatcherTask(BasePolicyWatcherTask):
    """The scopes leader's policy watcher: syncs every stored scope's policy source.

    Runs the sync passes, the single-scope refreshes, the purge authorization,
    the orphan sweep, the remote check and the copies of lost branches' policies,
    on the leader alone.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Set in start(); None means "nothing to unsubscribe" (stop() without a
        # successful start, or a second stop()).
        self._leader_sub_id: str | None = None

        redis_db = RedisDB(opal_server_config.REDIS_URL)
        source_changes = SourceChanges(redis_db)
        self._scopes = ScopeRepository(redis_db)
        self._service = ScopesService(
            base_dir=Path(opal_server_config.BASE_DIR),
            scopes=self._scopes,
            pubsub_endpoint=self._pubsub_endpoint,
            source_changes=source_changes,
        )
        self._purger = LeaderScopePurger(
            base_dir=Path(opal_server_config.BASE_DIR),
            scopes=self._scopes,
            pubsub_endpoint=self._pubsub_endpoint,
            forget_scope=self._service.forget_scope,
        )
        self._passes = _SyncPassQueue(self._run_pass)
        self._orphans = OrphanCloneSweeper(
            base_dir=Path(opal_server_config.BASE_DIR),
            scopes=self._scopes,
            source_changes=source_changes,
        )

    @override
    async def start(self) -> None:
        """Start the leader's sync passes, subscriptions, orphan sweep and remote check."""
        await super().start()
        # Leader-only purge authorization: this task starts only on the leader, so
        # registering here (not at worker boot) preserves the invariant that
        # the leader is the only mutator on sync paths (see the note in
        # scopes/purge.py — a delete also removes on the serving worker).
        #
        # Registered under a DEDICATED subscriber id rather than through
        # PubSubEndpoint.subscribe, which files every server-side subscription
        # under one shared endpoint id: EventNotifier.unsubscribe deletes that
        # id's WHOLE callback list for the topic, so unsubscribing by topic in
        # stop() would also drop the every-worker handle_purge_message
        # subscription (registered once at boot in server.py, never re-added) —
        # leaving this process deaf to fleet purges for the rest of its life.
        # Our own id makes the leader's subscriptions independently removable.
        self._leader_sub_id = self._pubsub_endpoint.notifier.gen_subscriber_id()
        await self._pubsub_endpoint.notifier.subscribe(
            self._leader_sub_id,
            [opal_server_config.SCOPES_PURGE_CHANNEL],
            self._purger.handle,
        )
        await self._pubsub_endpoint.notifier.subscribe(
            self._leader_sub_id,
            [opal_server_config.SCOPES_REFUSED_TOPIC],
            self._on_refused,
        )
        # With POLICY_REFRESH_INTERVAL <= 0 this boot sync is the ONLY
        # pass-originated sync this process ever runs, so a source that failed
        # transiently during the pre-fork preload (whose entry survives
        # reset_caches on purpose) must not be inherited — it would never be
        # attempted again. Clearing the inherited entries (rather than not
        # honouring the backoff) keeps the within-pass property: phase-2
        # duplicates of a source that fails in THIS pass are still collapsed
        # to one attempt.
        # Clearing the whole dict is safe here: this runs once, right after
        # this process won leadership, and a freshly forked worker cannot have
        # recorded anything of its own before that (only leaders sync).
        if opal_server_config.POLICY_REFRESH_INTERVAL <= 0:
            GitPolicyFetcher.source_backoff.clear()
        # Honours the backoff: this process may have been forked from a
        # master whose preload already found which repos are unreachable,
        # and attempting all of them again at boot is the storm the backoff
        # exists to prevent.
        self._tasks.append(
            asyncio.create_task(self._passes.request(only_poll_updates=False, honor_backoff=True))
        )
        self._tasks.append(asyncio.create_task(self._service.tell_owed_scopes()))
        self._tasks.append(asyncio.create_task(self._service.fetch_owed_clones()))
        self._tasks.append(asyncio.create_task(self._service.tell_refused_scopes()))

        if opal_server_config.POLICY_REFRESH_INTERVAL > 0:
            self._tasks.append(asyncio.create_task(self._periodic_polling()))
        # Reflogs a repack set aside before its process died: a quiet clone has
        # no next repack to remove them, and the pre-fork preload leaves them.
        self._tasks.append(
            asyncio.create_task(
                run_sync(remove_reflogs_left_set_aside, Path(opal_server_config.BASE_DIR))
            )
        )
        if orphan_sweep_interval():
            self._tasks.append(asyncio.create_task(self._orphans.run()))
        if remote_check_interval():
            self._start_remote_check()
        if opal_server_config.SCOPES_READY_REQUIRED_REPOS:
            health.leader_heartbeat.follow_updates(self._service.required_failing)

    def _start_remote_check(self) -> None:
        """Start the remote check, and the copies of lost branches' policies if they are on.

        The check finds the clones once the first pass has read the scopes.
        """
        copies = PolicyCopies.if_on(self._scopes, self._service)
        readers: list[OnList] = [] if copies is None else [copies.on_list]
        check = RemoteCheckTask(self._service, readers)
        if copies is not None:
            self._tasks.append(asyncio.create_task(copies.run(check)))
        self._service.copies = copies
        self._service.remote_check = check
        self._tasks.append(asyncio.create_task(check.run()))

    @override
    async def stop(self) -> None:
        """Stop the passes, the purge authorization and every task; idempotent."""
        # stop() runs TWICE on the normal path — once from
        # BasePolicyWatcherTask.__aexit__ (server.py's `async with self.watcher`)
        # and again from stop_server_background_tasks — so every step here is
        # idempotent: the subscriber id is consumed on first use, signal_stop and
        # the drain are no-ops once done.
        #
        # Stop accepting new messages first (cheap, non-blocking).
        if self._leader_sub_id is not None:
            sub_id, self._leader_sub_id = self._leader_sub_id, None
            try:
                await self._pubsub_endpoint.notifier.unsubscribe(
                    sub_id,
                    [
                        opal_server_config.SCOPES_PURGE_CHANNEL,
                        opal_server_config.SCOPES_REFUSED_TOPIC,
                    ],
                )
            except Exception:
                logger.exception("Failed to unsubscribe the leader's handlers on stop")
        self._purger.signal_stop()

        # Cancel the passes and our tasks BEFORE draining the purges, not
        # after: a queued purge first waits on GitPolicyFetcher.lock_source,
        # which a sync holds across a clone/fetch (up to
        # its cli_op_bound, and unbounded when its timeout is 0). Draining
        # first would wait on a lock whose release requires the very
        # cancellation the drain is blocking — an unrecoverable shutdown hang,
        # taken while the leadership lock is still held. The passes first:
        # they run in the queue's own task, which super().stop() does not
        # cancel, only the requests waiting for them.
        await self._passes.stop()
        result = await super().stop()

        # Best-effort, bounded (see _PURGE_DRAIN_TIMEOUT).
        #
        # ONLY the purger is drained here. The DELETE floor's tasks live on the
        # ScopesService that init_scope_router received (built in server.py), NOT
        # on self._service — the watcher constructs its own, and only ever syncs
        # with it. Draining self._service gathered an empty set. This is also the
        # wrong place structurally: the watcher exists only on the leader, while
        # a DELETE usually lands on a non-leader. That drain is per-worker, on
        # OpalServer.stop_server_background_tasks.
        try:
            await asyncio.wait_for(self._purger.stop(), timeout=_PURGE_DRAIN_TIMEOUT)
        except TimeoutError:
            logger.warning(
                "Abandoned in-flight scope purges at shutdown after {timeout}s; "
                "the other workers may keep their cache entries for those "
                "sources until they restart",
                timeout=_PURGE_DRAIN_TIMEOUT,
            )
        return result

    async def _on_refused(self, _subscription: object, data: object) -> None:
        """Take a worker's note of the scopes it refused their policy (scopes/refused.py).

        And of those it answered early. They only go on the lists: publish() waits for its
        subscribers, a policy request's worker among them.

        Of another server's note only the order is taken over in which scopes are told.
        """
        note = read_note(data)
        if note is None:
            return
        if note.refused_by == this_server():
            self._service.refused.note(note)
            self._service.note_answered_early(note.source_id, note.answered_early)
        else:
            self._service.owed.first(note.answered_early)

    @override
    async def _catch_up_after_gap(self) -> None:
        """Tell the clients the gap kept from being told, and run one sync pass of every scope.

        The scopes whose notices the gap froze are due at once, whatever
        BROADCAST_RESYNC_ON_RECONNECT is.

        The pass, which honours the source backoff: a refresh published while
        this leader's backbone subscription was down never reaches it, and a
        gap resync only reconnects clients, which then fetch from clones
        nothing advanced. A lost repoint's notification of every directory is
        the pass's too (see ScopesService.sync_scope). Only with
        BROADCAST_RESYNC_ON_RECONNECT on.

        Not the base's pull: that is trigger(topic, None), POST
        /scopes/refresh's pass, which skips the backoff.
        """
        self._service.owed.all_due_now()
        if not opal_server_config.BROADCAST_RESYNC_ON_RECONNECT:
            return
        # The pass is not waited for: the broadcaster's recovery waits for
        # its hooks, and must not wait for a whole pass. Gaps during a
        # pass of every scope join the one queued after it.
        logger.info("Broadcaster backbone gap ended; requesting a scope sync pass")
        self._passes.enqueue(only_poll_updates=False, honor_backoff=True)

    async def _run_pass(self, *, only_poll_updates: bool, honor_backoff: bool) -> None:
        # Only through self._passes, which logs what this raises.
        try:
            await self._service.sync_scopes(
                only_poll_updates=only_poll_updates, honor_backoff=honor_backoff
            )
        except Exception:
            health.leader_heartbeat.note_attempt(ok=False)
            raise
        health.leader_heartbeat.note_attempt(ok=True)

    async def _periodic_polling(self) -> None:
        try:
            while True:
                await asyncio.sleep(opal_server_config.POLICY_REFRESH_INTERVAL)
                logger.info("Periodic sync")
                await self._passes.request(only_poll_updates=True, honor_backoff=True)

        except asyncio.CancelledError:
            logger.info("Periodic sync cancelled")
            raise

    @override
    async def trigger(self, topic: Topic, data: object) -> None:
        """Sync the scope ``data`` names, or, without one, run a pass of every scope.

        Args:
            topic: The topic the request came on.
            data: A dict with the scope's ``scope_id`` and the sync's options,
                or another server's announcement of a commit (``announced``,
                see ScopesService.catch_up); anything else asks for a pass of
                every scope.
        """
        if data is not None and isinstance(data, dict):
            # Refresh single scope
            try:
                source_id = await self._sync_for(data)
            except KeyError as e:
                # Keys only: clients may publish on this topic too, and their
                # values are not ours to log.
                logger.warning(
                    "Got invalid keyword args for single scope refresh: "
                    "missing {missing!r}, got keys {keys}",
                    missing=e.args[0] if e.args else None,
                    keys=list(data),
                )
                return
            except ScopeNotFoundError:
                # A refresh published before its scope was deleted. Not a
                # leader failure: it is not noted as the heartbeat's last
                # attempt.
                logger.info(
                    "Scope {scope_id} is not stored (deleted?), skipping its refresh",
                    scope_id=data["scope_id"],
                )
                return
            except Exception:
                health.leader_heartbeat.note_attempt(ok=False)
                raise
            if source_id is None and data.get("announced"):
                # Nothing to do, as for most announcements, this server's own among them: no
                # attempt, which would hide in the heartbeat that the last one failed.
                return
            health.leader_heartbeat.note_attempt(ok=True)
            if source_id is not None:
                # Outside a pass nothing else repacks the clone this sync may
                # have left at SCOPES_GIT_REPACK_PACK_LIMIT, and with
                # POLICY_REFRESH_INTERVAL=0 (the default) no pass runs after
                # the boot one. The refresh's notification is out by now, and
                # every trigger is a task of its own, so the repack delays
                # only the next syncs of this clone. It waits for the clone's
                # lock, unlike a pass's, and leaves the clone to the pass
                # when one is running: see run_due_repack.
                await GitPolicyFetcher.run_due_repack(source_id, wait_for_lock=True)
        else:
            # Refresh all scopes. This branch is reached only from something
            # asking for a sync NOW — POST /scopes/refresh (the git-provider
            # webhook publishes on this topic too, but only when
            # POLICY_REPO_URL is set, which scopes mode does not use) — so it
            # does not honour the per-source backoff: the
            # sources an operator hits this endpoint for are precisely the ones
            # they have just repaired, and answering them with a silent skip
            # makes the endpoint useless in the only situation it is used.
            # Made while a pass of every scope runs, it waits for the next one.
            await self._passes.request(only_poll_updates=False, honor_backoff=False)

    async def _sync_for(self, data: dict[str, Any]) -> str | None:
        """Do the sync a message asks for; the source id of the clone, None without a sync.

        Raises:
            KeyError: the message lacks what it must have.
            ScopeNotFoundError: the scope it names is not stored.
        """
        if data.get("announced"):
            return await self._service.catch_up(data)
        return await self._service.sync_scope(
            scope_id=data["scope_id"],
            force_fetch=data.get("force_fetch", False),
            hinted_hash=data.get("hinted_hash"),
            req_time=dt.datetime.now(),  # noqa: DTZ005  # local, as the "Sync scope" DEBUG line prints it
            # PUT /scopes sets it when the scope's source changed.
            notify_all=bool(data.get("repointed", False)),
            # A sync a bundle request asked for (its branch was missing).
            honor_backoff=bool(data.get("honor_backoff", False)),
            # The sync a policy request waits for: its wait.
            fresh_within=data.get("fresh_within"),
        )

    @staticmethod
    def preload_scopes() -> None:
        """Clone all scopes repositories as part as server startup.

        This speeds up the first sync of scopes after workers are
        started. scripts/gunicorn_conf.py::when_ready configures logging
        before calling this; a caller that didn't (e.g. a custom
        GUNICORN_CONF) gets configure_logs() here, so the preload never
        logs through loguru's unscrubbed default handler.
        """
        if opal_server_config.SCOPES:
            if not logs_configured():
                configure_logs()
            # Before any clone, and before a worker exists to refuse to start;
            # in the order a worker checks them, so both refuse with the same
            # error first.
            refuse_to_start_on_auth_settings(SERVER_KEY_SETTINGS)
            refuse_to_start_on_public_key()
            check_scopes_settings()
            refuse_to_start_on_signer()
            refuse_to_start_on_webhook_secret()
            # This runs in the gunicorn MASTER (scripts/gunicorn_conf.py::when_ready)
            # before any worker configured monitoring. Without
            # configure_server_metrics() the git metrics emitted during preload
            # (git_ops_in_flight, scopes.count, sources_in_backoff,
            # git_op_failures...) go out un-namespaced and never reach the
            # dashboards/monitors built on permit.opal.*.
            configure_server_metrics()
            logger.info("Preloading repo clones for scopes")
            _log_scope_git_settings()
            preload_started = time.monotonic()

            redis_db = RedisDB(opal_server_config.REDIS_URL)
            scopes = ScopeRepository(redis_db)
            service = ScopesService(
                base_dir=Path(opal_server_config.BASE_DIR),
                scopes=scopes,
                pubsub_endpoint=None,
            )

            try:
                sync_seconds = asyncio.run(_preload_and_close(redis_db, scopes, service))
            finally:
                # A clone's lock left open here would be held in every forked
                # worker for as long as it lives.
                close_leftover_lock_fds()

            # Bounded window for a just-finished clone/fetch to clear its in-flight
            # marker before teardown+fork. Ops still lingering (hung remote) are
            # left running; reset_caches's guard then skips freeing their handles.
            # A False return means the drain timed out with git ops STILL running:
            # those threads persist in the master across the fork, so a forked
            # worker can race them on the shared clone dir. Log it — this is the
            # one condition that carries that risk, and it must not be silent.
            # Only a call on a thread (a repack) can be left in flight here: a git
            # op the end of the loop cut short got SIGKILL, and left flight.
            drained = drain_git_ops(opal_server_config.SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT)
            if not drained:
                logger.warning(
                    "Preload drain timed out ({timeout}s) with git ops "
                    "still in flight ({in_flight}); their threads persist in the "
                    "master across fork. Consider raising "
                    "SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT or lowering "
                    "SCOPES_GIT_FETCH_TIMEOUT.",
                    timeout=opal_server_config.SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT,
                    in_flight=git_busy_count(),
                )

            # Clear git-op bookkeeping built during preload (in-flight markers
            # and the loop-bound live-op semaphore) so the gunicorn master does
            # not carry stale state into forked workers. Git ops run on per-op
            # daemon threads; there is no shared pool to tear down.
            shutdown_git_executor()

            # Drop every cached repo handle/lock/timestamp built during preload
            # so none of it is inherited by forked workers. Sync (the only path
            # that populates these caches) is leader-only, so a non-leader worker
            # that inherited a handle would only ever release it through the
            # fleet-wide purge broadcast. Every worker keeps a backbone reader
            # when SCOPES is on, so that broadcast does reach client-less workers;
            # clearing here also keeps a worker safe until its reader subscribed.
            # The on-disk clones remain; workers re-open handles lazily.
            GitPolicyFetcher.reset_caches()

            # Each worker forked from here starts with what this saw landed.
            missing = required_clones.missing(Path(opal_server_config.BASE_DIR))
            if missing:
                logger.warning(
                    "Preload finished without the required scope clones "
                    "{missing}: readiness waits for them",
                    missing=missing,
                )
            logger.warning("Finished preloading repo clones for scopes.")
            logger.info(
                "Preload took {seconds:.1f}s from its start to the fork, "
                "{sync:.1f}s of it in the scopes' sync",
                seconds=time.monotonic() - preload_started,
                sync=sync_seconds,
            )


async def _clones_to_start_from(scopes: ScopeRepository) -> ClonesOnDisk | None:
    """What this server has on its disk to start from; None when it starts as a new one.

    A new server, or one with no clone it can serve, has nothing to start from: it clones
    everything before its workers start, whatever SCOPES_KEEP_LAST_POLICY says.
    """
    note_start_from_disk()
    base_dir = Path(opal_server_config.BASE_DIR)
    if not starts_from_disk() or not GitPolicyFetcher.base_dir(base_dir).is_dir():
        return None
    stored = [(scope, GitPolicyFetcher.source_id(scope.policy)) for scope in await scopes.all()]
    on_disk = await run_sync(look_at_clones, base_dir, stored)
    if not on_disk.usable:
        return None
    on_disk.log()
    return on_disk


async def _preload(scopes: ScopeRepository, service: ScopesService) -> float:
    """The pre-fork preload's work in its event loop: reseal, clean up, then sync every scope.

    A restart that serves the clones on its disk (SCOPES_KEEP_LAST_POLICY) syncs no scope, and
    makes only the clones it lacks: the leader's first pass, after the fork, syncs them all.

    Returns:
        How long the scopes' sync took, in seconds.
    """
    # First, before anything reads or clones a scope: a record
    # sealed with a key the settings do not give stops the start
    # here, and the workers forked from here find every record in
    # the form the key settings ask for (their leader does not
    # rewrite them again).
    await reseal_at_start(scopes, refuse=True)
    on_disk = await _clones_to_start_from(scopes)
    if on_disk is not None and reclone_hung_enabled():
        logger.warning(
            "Starting from the scope clones on the disk, as "
            "OPAL_SCOPES_KEEP_LAST_POLICY={value} asks for: OPAL_SCOPES_GIT_RECLONE_HUNG_ON_START "
            "is ignored, and a clone on which a git op hung is kept",
            value=opal_server_config.SCOPES_KEEP_LAST_POLICY,
        )
    else:
        # Before the sync, while nothing else in this container uses
        # the clones: delete the ones whose git op was still hung when
        # its process ended, so the sync clones them fresh, as on a new
        # pod (see SCOPES_GIT_RECLONE_HUNG_ON_START). With the setting
        # off it only removes leftover hung-op markers, and needs no
        # scope list. In the same event loop as the sync, which reads
        # the scopes again: the Redis client binds its connections to
        # the loop that first uses them, so it cannot be reused across
        # asyncio.run calls.
        stored = (
            [(scope, GitPolicyFetcher.source_id(scope.policy)) for scope in await scopes.all()]
            if reclone_hung_enabled()
            else None
        )
        live_source_ids = None if stored is None else {source_id for _, source_id in stored}
        # The clones readiness waits for are kept when they landed.
        required = {
            source_id for ids in required_source_ids(stored or ()).values() for source_id in ids
        }
        reclone_hung_scope_clones(Path(opal_server_config.BASE_DIR), live_source_ids, required)
    # No git runs yet in this container: what git ops of earlier
    # processes left in the clones (locks, partial packs, clones
    # half made, SSH key files) goes, whichever fetcher made them.
    # Never in the way of the start: whatever the sweep cannot do
    # is logged and left.
    try:
        sweep_scope_clone_leftovers(Path(opal_server_config.BASE_DIR))
    except Exception as e:
        logger.exception("Preload: sweeping the scope clones failed: {err!r}", err=e)
    # No repack here, where it would delay the start of every
    # worker: the preload's fetches only mark their clones due, the
    # marks are inherited across fork, and the leader's first pass
    # repacks.
    sync_started = time.monotonic()
    if on_disk is None:
        copies = PolicyCopies.if_on(scopes, service)
        await service.sync_scopes(
            notify_on_changes=False,
            run_due_repacks=False,
            on_fetched=None if copies is None else copies.ask_for_unfetched,
        )
    else:
        await service.clone_for_start(on_disk.to_clone_before_ready(), on_disk.stored)
    sync_seconds = time.monotonic() - sync_started
    # git command-line ops still being stopped finish on tasks of
    # this loop; the ones that do not by the end of the loop get
    # SIGKILL then, and their clones are cleaned up by the next op.
    if not await wait_for_background_ops(opal_server_config.SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT):
        logger.warning(
            "Preload: git command-line ops still being stopped "
            "after {timeout}s; their process groups get SIGKILL now",
            timeout=opal_server_config.SCOPES_GIT_PRELOAD_DRAIN_TIMEOUT,
        )
    return sync_seconds


async def _preload_and_close(
    redis_db: RedisDB, scopes: ScopeRepository, service: ScopesService
) -> float:
    """_preload, then close its Redis client whatever the preload did.

    Returns:
        How long the scopes' sync took, in seconds.
    """
    # The client's pool keeps every connection it opened, one per
    # scope read in flight at once, and binds them to this loop: it
    # can close them only here, before asyncio.run closes the loop,
    # whatever the sync did. Left open, their sockets stay in the
    # master for as long as it lives, and reach every worker it
    # forks. A close that fails is logged and left: it is never in
    # the way of the start, nor in place of the preload's own error.
    try:
        return await _preload(scopes, service)
    finally:
        try:
            await redis_db.close()
        except Exception as e:  # noqa: BLE001  # whatever the close raised is logged and left
            logger.warning(
                "Preload: closing its Redis client failed: {err}",
                err=describe_error(e),
            )
        else:
            logger.info("Preload: closed its Redis client, before the workers are forked")
