import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as module_version
from random import uniform
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

import opal_server
import pydantic
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi_websocket_pubsub.event_notifier import Subscription, TopicList
from opal_common.async_utils import TasksPool
from opal_common.authentication.authz import require_unscoped_datasource
from opal_common.authentication.types import JWTClaims
from opal_common.authentication.verifier import Unauthorized
from opal_common.config import opal_common_config
from opal_common.logger import get_logger
from opal_server.backbone import topic_for_log, topics_for_log
from opal_server.config import opal_server_config
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from fastapi_websocket_pubsub.pub_sub_server import PubSubEndpoint
    from opal_common.authentication.deps import JWTAuthenticator


class ChannelStats(BaseModel):
    """The statistics record of one client channel."""

    rpc_id: str
    client_id: str
    topics: TopicList
    reporter: str = Field(
        "",
        description="the token that reported the record: the first 16 hex digits "
        "of the SHA-256 of the sub claim of the token its connection verified "
        "with. Empty with authentication off, and in a record from a worker of an "
        "earlier release.",
    )
    worker_id: str = Field(
        "",
        description="the statistics id of the server worker the channel is connected to: "
        "every worker drops the record when that worker's keepalives stop. Empty in a "
        "record from a worker of an earlier release, which goes only with its channel.",
    )


class ServerStats(BaseModel):
    """The statistics of this server worker and the clients of the fleet."""

    uptime: datetime = Field(..., description="uptime for this opal server worker")
    version: str = Field(..., description="opal server version")
    clients: dict[str, list[ChannelStats]] = Field(
        ...,
        description="connected opal clients, each client can have multiple subscriptions",
    )
    servers: set[str] = Field(
        ...,
        description="list of all connected opal server replicas",
    )


class ServerStatsBrief(BaseModel):
    """The counts of the statistics: clients and server replicas."""

    uptime: datetime = Field(..., description="uptime for this opal server worker")
    version: str = Field(..., description="opal server version")
    client_count: int = Field(..., description="number of connected opal clients")
    server_count: int = Field(..., description="number of opal server replicas")


class SyncRequest(BaseModel):
    """A waking-up worker's request for the records of the other workers' clients."""

    requesting_worker_id: str


class SyncResponse(BaseModel):
    """The whole table of a worker of an earlier release, its answer to a waking-up worker."""

    requesting_worker_id: str
    clients: dict[str, list[ChannelStats]]
    rpc_id_to_client_id: dict[str, str]


class ServerKeepalive(BaseModel):
    """A worker's periodic notice that it is alive."""

    worker_id: str
    heard_again: list[str] = Field(
        default_factory=list,
        description="the workers this one dropped for silence, with their clients' records, "
        "and has heard again since: each of them sends those records again. Its keepalives "
        "name each such worker once. Empty from a worker of an earlier release, and a worker "
        "of an earlier release ignores it.",
    )


logger = get_logger("opal.statistics")


def _parsed[MessageT: BaseModel](
    model: type[MessageT], message: object, refusal: str
) -> MessageT | None:
    """``message`` as a ``model``, or None after a WARNING that starts with ``refusal``.

    A pub/sub message is whatever its publisher sent, not always a JSON
    object, and any token may publish on the add-client channel. The
    WARNING says where the message is wrong and how, not the values it
    holds, and names the handler that called this as its source. Its length
    does not grow with the message (see ``_without_input``).
    """
    try:
        return model.model_validate(message)
    except pydantic.ValidationError as error:
        logger.opt(depth=1).warning(
            "{refusal}, error: {error}", refusal=refusal, error=_without_input(error)
        )
        return None


# A refusal lists its problems only when it has at most this many. pydantic
# turns each into a dict, and a message under the publish limit can have
# hundreds of thousands of them.
PROBLEMS_LISTED = 5
# How many characters of a problem's place a refusal shows. The place names
# the message's own dict keys, which can be as long as the message.
WHERE_CHARS_SHOWN = 100


def _without_input(error: pydantic.ValidationError) -> str:
    """``error`` as pydantic words it, without the values it refused.

    Each problem's place is cut to ``WHERE_CHARS_SHOWN`` characters. With
    more than ``PROBLEMS_LISTED`` problems, only their count is given.
    """
    count = error.error_count()
    if count > PROBLEMS_LISTED:
        return (
            f"{count} validation errors for {error.title} "
            f"(more than {PROBLEMS_LISTED}, so not listed)"
        )
    problems = []
    for problem in error.errors(include_url=False, include_context=False, include_input=False):
        where = _shortened(".".join(str(part) for part in problem["loc"]))
        problems.append(f"{where}: {problem['msg']}" if where else problem["msg"])
    plural = "" if count == 1 else "s"
    return f"{count} validation error{plural} for {error.title}: {'; '.join(problems)}"


def _shortened(where: str) -> str:
    """``where``, shortened to its first ``WHERE_CHARS_SHOWN`` characters and its length.

    ``where`` is kept whole when it is at most ``WHERE_CHARS_SHOWN``
    characters long.
    """
    if len(where) <= WHERE_CHARS_SHOWN:
        return where
    return f"{where[:WHERE_CHARS_SHOWN]}...({len(where)} chars)"


# What a kept record holds besides its strings and its topic list: the model,
# its field dict and field set, and its entries in the table's maps. Measured
# with tracemalloc on CPython 3.12: 620 to 660 bytes, whatever the topics.
RECORD_OVERHEAD_BYTES = 640


def held_bytes(stats: ChannelStats) -> int:
    """About how many bytes of memory ``stats`` holds once the table keeps it.

    That is its strings and topic list as Python holds them, and the record's
    own overhead. Several times its size as JSON: each string is a Python
    object of its own.

    Args:
        stats: A channel's record.

    Returns:
        The bytes.
    """
    strings = (stats.rpc_id, stats.client_id, stats.reporter, stats.worker_id, *stats.topics)
    return (
        RECORD_OVERHEAD_BYTES
        + sys.getsizeof(stats.topics)
        + sum(sys.getsizeof(string) for string in strings)
    )


# time to wait before sending statistics
MIN_TIME_TO_WAIT = 0.001
MAX_TIME_TO_WAIT = 5
SLEEP_TIME_FOR_BROADCASTER_READER_TO_START = 2
# The longest pause between two records of its clients, or two removals, that a worker sends
# again (OpalStatistics._send_records_again): about 100 messages a second from each worker.
_RESEND_INTERVAL_SECONDS = 0.02
# The least time from when a worker starts to send its clients' records again to when
# it next does: a worker that crashes in a loop asks for them at each start.
_RESEND_REST_SECONDS = 15
# It is also at least this many times as long as the sending took. The backbone carries the
# policy and data updates too, so a worker with many clients sends a quarter of the time at most.
_RESEND_REST_FACTOR = 4
# How many of its own client channels that left a worker remembers, the latest ones, to send
# their removals again (OpalStatistics._send_own_records): about 10 seconds of sending.
_LEFT_KEPT = 1000
# For how many keepalive timeouts it remembers each. A worker that asks after a gap heard
# nothing since the gap began. After a gap of 1.75 timeouts it dropped the others, with their
# records, and lists only the clients whose records it is sent again.
_LEFT_KEPT_TIMEOUTS = 2
# How many of the workers it dropped for silence a worker remembers, the latest
# ones, to tell when it hears one of them again; and how many of those it heard
# again it keeps for its keepalives to name (ServerKeepalive.heard_again).
_DROPPED_SERVERS_KEPT = 1000
# The most bytes the workers a keepalive names as heard again take as JSON: with
# the rest of the keepalive, well under what Postgres's NOTIFY takes
# (POSTGRES_NOTIFY_MAX_BYTES), about 110 worker ids. The others wait for the
# keepalives after.
_HEARD_AGAIN_MAX_BYTES = 4000
# The part of the keepalive timeout a worker leaves for keepalives that reach it
# late, or wait while its own event loop is held up (OpalStatistics._keepalive_round).
_KEEPALIVE_MARGIN = 0.25

_STRING_JSON = pydantic.TypeAdapter(str)


def _json_bytes(text: str) -> int | None:
    """How many bytes ``text`` takes as JSON, as the broadcaster sends it.

    None when it has no JSON form, as with a lone surrogate.
    """
    try:
        return len(_STRING_JSON.dump_json(text))
    except ValueError:  # pydantic's PydanticSerializationError
        return None


class OpalStatistics:
    """Manage opal server statistics."""

    def __init__(self, endpoint: PubSubEndpoint, worker_id: str | None = None) -> None:
        """Keep the statistics of the clients of ``endpoint``.

        Args:
            endpoint: The pub/sub server endpoint that allows us to subscribe to
                the stats channel on the server side.
            worker_id: This worker's id in the statistics, which the records of
                its clients' channels name (``PubSub.worker_id``); a new one if
                not given.
        """
        self._endpoint: PubSubEndpoint = endpoint
        # Naive UTC, as the statistics have always reported it.
        self._uptime = datetime.now(UTC).replace(tzinfo=None)
        workers = os.environ.get("UVICORN_NUM_WORKERS", "1")
        self._workers_count = int(workers) if workers.isdigit() else 1

        # Names this worker in its request, its keepalives and its clients' records.
        self._worker_id = worker_id or uuid4().hex
        # Since when this worker hears the others' keepalives: run() sets it.
        self._listening_since = datetime.now(UTC)

        # The state maps each client to the records of its channels (ChannelStats).
        # The state is built in this way so it will be easy to understand how much
        # OPAL clients (vs. rpc clients) you have connected to your OPAL server and
        # to help merge client lists between servers. The state is keyed by unique
        # client id (A unique id that each opal client can set in env var
        # `OPAL_CLIENT_STAT_ID`)
        self._state: ServerStats = ServerStats(
            uptime=self._uptime,
            clients={},
            servers={self._worker_id},
            version=module_version(opal_server.__name__),
        )

        # rpc_id_to_client_id:
        # dict to help us get client id without another loop
        self._rpc_id_to_client_id: dict[str, str] = {}
        # The memory each channel's record holds (held_bytes), and their total,
        # which STATISTICS_MAX_BYTES bounds.
        self._record_bytes: dict[str, int] = {}
        self._state_bytes = 0
        # Set when a record is dropped for want of room, until a record goes.
        self._full = False
        self._lock = asyncio.Lock()
        self._synced_after_wakeup = asyncio.Event()
        # Whether a request of this worker went out: from the next gap on it takes no list
        # (SyncResponse). False while the broadcaster holds the request made at the start.
        self._request_went_out = False
        # The channels that left before this worker took a list of clients (SyncResponse),
        # and when: it skips them in that list. Each is kept for the keepalive timeout.
        self._left_before_list: dict[str, datetime] = {}
        # This worker's own channels that left, and when, oldest first (at most _LEFT_KEPT):
        # it sends their removals again with its clients' records (_send_own_records).
        self._left_recently: dict[str, datetime] = {}
        # This worker's own channels whose record its table had no place for, oldest first
        # (at most _LEFT_KEPT): another worker may have kept it, and is told when they leave.
        self._not_kept: dict[str, None] = {}
        self._publish_tasks = TasksPool()
        self._seen_servers: dict[str, datetime] = {}
        # The workers dropped for silence, oldest first (at most _DROPPED_SERVERS_KEPT).
        self._dropped_servers: dict[str, None] = {}
        # The workers dropped for silence and heard again that no keepalive of this worker
        # has named yet, oldest first (at most _DROPPED_SERVERS_KEPT).
        self._heard_again: dict[str, None] = {}
        self._periodic_keepalive_task: asyncio.Task[None] | None = None
        # When this worker last sent its keepalive (_keepalive_round).
        self._last_keepalive: datetime | None = None
        # Whether the records of this worker's clients are to be sent again, and the
        # task that sends them (_send_records_again).
        self._resend_due = False
        self._resend_task: asyncio.Task[None] | None = None
        # When it may next start to send them, on the event loop's clock.
        self._next_resend = 0.0
        # Set by stop(): this worker starts no keepalives and sends no records again.
        self._stopped = False

    @property
    def state(self) -> ServerStats:
        """The statistics: this worker's, and the clients of every worker."""
        return self._state

    @property
    def state_brief(self) -> ServerStatsBrief:
        """The counts of the statistics: clients and server replicas."""
        return ServerStatsBrief(
            uptime=self._state.uptime,
            version=self._state.version,
            client_count=len(self._state.clients),
            # floor division: ``server_count`` is an int, and pydantic v2 - unlike
            # v1, which truncated - rejects a float carrying a fractional part.
            # ``_state.servers`` is the fleet-wide worker set, so the ratio is
            # only integral once every worker has exchanged keepalives. Before
            # that, and without a broadcaster, where a server's workers never hear
            # of each other, this server still counts.
            server_count=max(1, len(self._state.servers) // self._workers_count),
        )

    async def _expire_old_servers(self, as_of: datetime | None = None) -> None:
        """Drop the workers not heard from within the keepalive timeout, and their records.

        The time since each worker was heard is counted up to ``as_of``, now if
        not given. Each worker dropped is remembered (``_send_again_if_dropped``),
        and the channels that left before the first list of clients are forgotten
        once they left that long ago.
        """
        async with self._lock:
            now = datetime.now(UTC) if as_of is None else as_of
            timeout = opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT
            silent = [
                server_id
                for server_id, last_seen in self._seen_servers.items()
                if (now - last_seen).total_seconds() >= timeout
            ]
            for server_id in silent:
                del self._seen_servers[server_id]
                self._remember_dropped(server_id)
            self._left_before_list = {
                rpc_id: left_at
                for rpc_id, left_at in self._left_before_list.items()
                if (now - left_at).total_seconds() < timeout
            }
            self._state.servers = {self._worker_id} | set(self._seen_servers.keys())
            gone = {
                record.rpc_id: record.worker_id
                for records in self._state.clients.values()
                for record in records
                if record.worker_id and record.worker_id not in self._state.servers
            }
            for rpc_id in gone:
                self._forget(rpc_id)
            if gone:
                logger.info(
                    "Statistics: dropped {count} client records of workers not heard from "
                    "within {timeout} seconds: {workers}",
                    count=len(gone),
                    timeout=timeout,
                    workers=sorted(set(gone.values())),
                )

    def _heard_of(self, worker_id: str, when: datetime) -> None:
        """Count ``worker_id``, which a record names, as heard from at ``when``.

        Only a worker not heard from yet: its keepalives keep it from then on, and
        its records go with it when they stop. Call with ``_lock`` held.
        """
        if worker_id and worker_id != self._worker_id:
            self._seen_servers.setdefault(worker_id, when)

    def _remember_dropped(self, worker_id: str) -> None:
        """Remember ``worker_id`` as dropped for silence, with the latest ``_DROPPED_SERVERS_KEPT``.

        Call with ``_lock`` held.
        """
        if worker_id == self._worker_id:
            return
        self._dropped_servers.pop(worker_id, None)
        self._dropped_servers[worker_id] = None
        if len(self._dropped_servers) > _DROPPED_SERVERS_KEPT:
            del self._dropped_servers[next(iter(self._dropped_servers))]

    def _send_again_if_dropped(self, worker_id: str) -> None:
        """Send the records of this worker's clients again if it dropped ``worker_id``.

        ``worker_id`` sent a message itself. Whatever kept its keepalives from this
        worker for the keepalive timeout, a backbone outage or an event loop held
        up, often kept this worker's from it too: then it dropped this worker's
        clients, and lists them again once it has their records. When it did not
        drop this worker, as when only ``worker_id``'s own broadcasts could not be
        sent, or in an outage that ended between the two workers' checks, it holds
        them already, and does not know that this worker dropped its own. So this
        worker's next keepalive names ``worker_id`` as heard again
        (``_take_heard_again``), and ``worker_id`` sends the records of its clients
        again when it gets it.

        Call with ``_lock`` held.
        """
        if worker_id not in self._dropped_servers:
            return
        del self._dropped_servers[worker_id]
        self._heard_again.pop(worker_id, None)
        self._heard_again[worker_id] = None
        if len(self._heard_again) > _DROPPED_SERVERS_KEPT:
            del self._heard_again[next(iter(self._heard_again))]
        logger.debug(
            "Statistics: heard worker {worker} again after dropping it for silence",
            worker=topic_for_log(worker_id),
        )
        self._send_records_again_soon()

    def _remember_leaver(self, rpc_id: str) -> None:
        """Remember that this worker's own channel left, among the latest ``_LEFT_KEPT``."""
        self._left_recently.pop(rpc_id, None)
        self._left_recently[rpc_id] = datetime.now(UTC)
        if len(self._left_recently) > _LEFT_KEPT:
            del self._left_recently[next(iter(self._left_recently))]

    def _forget_old_leavers(self) -> None:
        """Forget this worker's own channels that left ``_LEFT_KEPT_TIMEOUTS`` timeouts ago."""
        now = datetime.now(UTC)
        kept_for = _LEFT_KEPT_TIMEOUTS * opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT
        self._left_recently = {
            rpc_id: left_at
            for rpc_id, left_at in self._left_recently.items()
            if (now - left_at).total_seconds() < kept_for
        }

    def _take_heard_again(self) -> list[str]:
        """The workers heard again that this worker's next keepalive names, no longer kept.

        They are the oldest first, as many as take at most ``_HEARD_AGAIN_MAX_BYTES``
        as JSON; the others wait for the keepalives after. Any peer may publish a
        keepalive, so a worker id may be one that alone takes more, or that has no
        JSON form: such an id is never named, and is no longer kept.
        """
        named: list[str] = []
        size = len("[]")
        for worker_id in list(self._heard_again):
            id_bytes = _json_bytes(worker_id)
            if id_bytes is None or len("[]") + id_bytes > _HEARD_AGAIN_MAX_BYTES:
                del self._heard_again[worker_id]
                continue
            if size + id_bytes + len(",") > _HEARD_AGAIN_MAX_BYTES:
                break
            del self._heard_again[worker_id]
            named.append(worker_id)
            size += id_bytes + len(",")
        return named

    def _send_records_again_soon(self) -> None:
        """Have the records of this worker's clients sent again (``_send_records_again``).

        Asked again before the records go out, they go once; asked while they go
        out, they go once more after. A worker that stopped, or that has no
        clients and none that left lately, sends none.

        The clients that left too long ago to matter to the worker that asks are
        forgotten first, but not while a sending is due: the worker that asked
        for that one has not got their removals yet.
        """
        if self._stopped:
            return
        if not self._resend_due:
            self._forget_old_leavers()
        if not self._left_recently and not self._own_channels():
            return
        self._resend_due = True
        if self._resend_task is None or self._resend_task.done():
            self._resend_task = asyncio.create_task(self._send_records_again())

    def _own_channels(self) -> list[str]:
        """The ids of this worker's client channels that have a record in the table."""
        return [
            record.rpc_id
            for records in self._state.clients.values()
            for record in records
            if record.worker_id == self._worker_id
        ]

    async def _send_records_again(self) -> None:
        """Send the record of each of this worker's client channels again, spread out.

        It first waits a random time of up to ``MAX_TIME_TO_WAIT``, as the other
        workers asked by the same start, or kept apart by the same outage, send
        theirs too, and at least until the rest after its last sending is over
        (``_RESEND_REST_SECONDS``, ``_RESEND_REST_FACTOR``).

        It sends nothing while the broadcaster is in a gap, and ends when one
        begins: the broadcaster would hold the records, and drop the updates it
        holds to make room for them. The time it sent until then counts for the
        rest. They stay due, and ``sync_after_gap`` has all of them sent once the
        gap is over.
        """
        clock = asyncio.get_running_loop().time
        try:
            while self._resend_due:
                wait = uniform(MIN_TIME_TO_WAIT, MAX_TIME_TO_WAIT)  # noqa: S311  # a jitter, no secret
                await asyncio.sleep(max(wait, self._next_resend - clock()))
                if self._in_gap():
                    return
                self._resend_due = False
                started = clock()
                all_sent = await self._send_own_records()
                rest = max(_RESEND_REST_SECONDS, _RESEND_REST_FACTOR * (clock() - started))
                self._next_resend = started + rest
                if not all_sent:
                    self._resend_due = True
                    return
        except asyncio.CancelledError:
            logger.debug("Statistics: sending the records of this worker's clients cancelled")
        except Exception:
            logger.exception("Statistics: sending the records of this worker's clients failed")

    async def _send_own_records(self) -> bool:
        """Send the record of each of this worker's client channels, one at a time.

        Before them go the removals of its channels that left lately
        (``_left_recently``), for a worker that missed one in a gap of its own: it
        would list that client until this worker goes. Each connection has a
        channel id of its own, so a worker that got the removal before does not
        know the id, and ignores it.

        A random pause of up to ``_RESEND_INTERVAL_SECONDS`` comes between two.
        Each goes as this worker holds it then: the record of a channel that left
        meanwhile is skipped, and so is the removal of one that reported again,
        as when its client only unsubscribed from a topic: this worker has a
        record of it, or had no place for one, which the others may have had. A
        record is what the channel's connection published, so workers of every
        release take it as such.

        Returns:
            Whether all of them went out. False when a gap of the broadcaster began.
        """
        left = list(self._left_recently)
        rpc_ids = self._own_channels()
        logger.info(
            "Statistics: sending the records of this worker's {count} client "
            "channels again, after the removals of {left} that left lately, for "
            "workers that started or did not hear from it for a while",
            count=len(rpc_ids),
            left=len(left),
        )
        for index, rpc_id in enumerate([*left, *rpc_ids]):
            if index:
                await asyncio.sleep(uniform(0, _RESEND_INTERVAL_SECONDS))  # noqa: S311  # a jitter, no secret
            if self._in_gap():
                return False
            record = self._record(rpc_id)
            if index < len(left):
                if record is None and rpc_id not in self._not_kept:
                    self._publish(opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL, rpc_id)
            elif record is not None:
                self._publish(opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL, record.model_dump())
        return True

    def _in_gap(self) -> bool:
        """Whether the broadcaster lost the backbone, and holds what this worker publishes."""
        broadcaster = self._endpoint.broadcaster
        return broadcaster is not None and broadcaster.in_gap

    def _record(self, rpc_id: str) -> ChannelStats | None:
        """The record of channel ``rpc_id`` in the table, if it has one."""
        client_id = self._rpc_id_to_client_id.get(rpc_id)
        if client_id is None:
            return None
        records = self._state.clients.get(client_id, [])
        return next((record for record in records if record.rpc_id == rpc_id), None)

    async def _keepalive_round(self) -> None:
        """Drop the workers not heard from, and send this worker's keepalive.

        The time since each worker was heard is counted up to a quarter of the
        keepalive timeout after the keepalive before (``_KEEPALIVE_MARGIN``), not
        to when the round runs. A round runs late when this worker's event loop
        was held up, and the keepalives that reached the worker meanwhile are
        handled only after the round. Counted further, a worker whose keepalive
        came just after the round before, and waited, would be dropped, and its
        clients would not be listed again here: that worker heard this one all
        along, and has no reason to send their records again. Its keepalives
        come half the timeout apart, so the quarter left is the margin for one
        that comes late. A worker not heard from is dropped a quarter of the
        timeout later for it.

        A keepalive sent three quarters of the timeout or more after the one
        before (the event loop was held up, or the rounds between failed) sends
        the records of this worker's clients again: the other workers may have
        dropped them. A worker that counts as this one does drops a worker only
        after keepalives that far apart, and one of 0.10.0, which counts to when
        its round runs, after keepalives the timeout apart.

        The keepalive names the workers this one dropped for silence and heard
        again that no keepalive before named (``_take_heard_again``).
        """
        timeout = opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT
        margin = timeout * _KEEPALIVE_MARGIN
        last = self._last_keepalive
        started = datetime.now(UTC)
        as_of = (
            started
            if last is None
            else min(started, last + timedelta(seconds=timeout / 2 - margin))
        )
        await self._expire_old_servers(as_of=as_of)
        keepalive = ServerKeepalive(worker_id=self._worker_id, heard_again=self._take_heard_again())
        self._publish(
            opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL, keepalive.model_dump()
        )
        now = datetime.now(UTC)
        self._last_keepalive = now
        if last is not None and (now - last).total_seconds() >= timeout - margin:
            logger.info(
                "Statistics: this worker's keepalives were {seconds:.1f} seconds apart, "
                "enough for other workers to drop it "
                "(OPAL_STATISTICS_SERVER_KEEPALIVE_TIMEOUT={timeout})",
                seconds=(now - last).total_seconds(),
                timeout=timeout,
            )
            self._send_records_again_soon()

    async def _periodic_server_keepalive(self) -> None:
        """Run a keepalive round every half of STATISTICS_SERVER_KEEPALIVE_TIMEOUT.

        It runs until cancelled; a round that fails is logged, and the next one
        still waits the interval.
        """
        try:
            while True:
                interval = opal_server_config.STATISTICS_SERVER_KEEPALIVE_TIMEOUT / 2
                try:
                    await self._keepalive_round()
                except Exception:
                    logger.exception(
                        "Statistics: periodic server keepalive failed, trying "
                        "again in {interval} seconds",
                        interval=interval,
                    )
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            logger.debug("Statistics: periodic server keepalive cancelled")

    def _publish(self, channel: str, message: object) -> None:
        self._publish_tasks.add_task(self._endpoint.publish([channel], message))

    async def run(self) -> None:
        """Subscribe to two channels to be able to sync add and delete of clients."""
        await self._endpoint.subscribe(
            [opal_server_config.STATISTICS_WAKEUP_CHANNEL],
            self._receive_other_worker_wakeup_message,
        )
        await self._endpoint.subscribe(
            [opal_server_config.STATISTICS_STATE_SYNC_CHANNEL],
            self._receive_other_worker_synced_state,
        )
        await self._endpoint.subscribe(
            [opal_server_config.STATISTICS_SERVER_KEEPALIVE_CHANNEL],
            self._receive_other_worker_keepalive_message,
        )
        await self._endpoint.subscribe(
            [opal_common_config.STATISTICS_ADD_CLIENT_CHANNEL], self._add_client
        )
        await self._endpoint.subscribe(
            [opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL],
            self._sync_remove_client,
        )
        self._listening_since = datetime.now(UTC)

        # wait before publishing the wakeup message, due to the fact we are
        # counting on the broadcaster to listen and to replicate the message
        # to the other workers / server nodes in the networks.
        # However, since broadcaster is using asyncio.create_task(), there is a
        # race condition that is mitigated by this asyncio.sleep() call.
        await asyncio.sleep(SLEEP_TIME_FOR_BROADCASTER_READER_TO_START)
        if self._stopped:
            return
        broadcaster = self._endpoint.broadcaster
        if broadcaster is None or (broadcaster.is_connected and not broadcaster.gap_count):
            self._request_went_out = True
        # Let all the other opal servers know that new opal server started
        logger.info("sending stats wakeup message: {}", self._worker_id)
        self._publish(
            opal_server_config.STATISTICS_WAKEUP_CHANNEL,
            SyncRequest(requesting_worker_id=self._worker_id).model_dump(),
        )
        self._periodic_keepalive_task = asyncio.create_task(self._periodic_server_keepalive())

    async def sync_after_gap(self) -> None:
        """Ask the other workers for their clients, after a gap in this worker's subscription.

        The broadcaster calls it once the gap is over (``on_reconnect``). In a gap
        that only this worker had, it missed the clients that connected to the
        others, or left them. It asks as when it started, and each of the others
        sends the removals of its clients that left lately, and then the records
        of those it has (``_send_own_records``). It forgets no record itself:
        after an outage of the whole backbone, where every broadcaster sends what
        it held, it missed nothing, and its list would only get short until the
        records came. A worker of an earlier release sends no removal again: a
        client that left it in a gap of this worker alone stays listed here until
        that worker goes.

        A worker of an earlier release answers with its whole table, which can
        hold clients that left. This worker takes one only for its request at the
        start, so none from now on, unless that request only goes out now: the
        broadcaster held it, as this worker could not connect at first.

        It sends the records of its own clients again too, for a worker that
        asked for them during the gap, or whose sending the gap ended.

        The hooks before this one can take long, and another gap can begin
        meanwhile. Then it does nothing: the broadcaster calls it after that one.
        """
        if self._stopped or self._in_gap():
            return
        logger.info(
            "Statistics: asking the other workers for their clients again after a broadcaster gap"
        )
        if self._request_went_out:
            self._synced_after_wakeup.set()
            self._left_before_list.clear()
        self._request_went_out = True
        self._publish(
            opal_server_config.STATISTICS_WAKEUP_CHANNEL,
            SyncRequest(requesting_worker_id=self._worker_id).model_dump(),
        )
        self._send_records_again_soon()

    async def stop(self) -> None:
        """Stop sending this worker's keepalive, and the records of its clients again.

        It stays stopped: the subscriptions still deliver while the server shuts
        down, and a ``run`` still waiting to start sends nothing.
        """
        self._stopped = True
        for task in (self._periodic_keepalive_task, self._resend_task):
            if task is not None:
                task.cancel()
                # Not awaited itself: a task cancelled before it started raises.
                await asyncio.wait({task})
        self._periodic_keepalive_task = None
        self._resend_task = None

    async def _sync_remove_client(self, _subscription: Subscription, rpc_id: object) -> None:
        """Helper function to recall remove client in all servers.

        Args:
            _subscription (Subscription): not used, we get it from callbacks.
            rpc_id (str): channel id of rpc channel used as identifier to client id
        """
        if not isinstance(rpc_id, str):
            logger.warning(
                "Got invalid statistics remove-client message from another server, "
                "error: a channel id is a string, not {kind}",
                kind=type(rpc_id).__name__,
            )
            return
        await self.remove_client(rpc_id, [], publish=False)

    async def _receive_other_worker_wakeup_message(
        self, _subscription: Subscription, sync_request: object
    ) -> None:
        """Send the records of this worker's clients again, for a worker that asks for them.

        A worker asks when it starts, and after a gap in its subscription to the
        backbone (``sync_after_gap``). Every worker sends those of its own
        clients, one record a message (``_send_records_again``), so the worker
        that asks gets them all. One worker's whole table would lack the clients
        that worker lacks, as when it is starting itself, and is one message,
        which Postgres's NOTIFY refuses past a few dozen channels. A worker of
        an earlier release still answers with its table (``SyncResponse``).

        Args:
            _subscription (Subscription): not used, we get it from callbacks.
            sync_request (SyncRequest): the waking-up worker's request.
        """
        request = _parsed(
            SyncRequest,
            sync_request,
            "Got invalid statistics sync request from another server",
        )
        if request is None:
            return

        if self._worker_id == request.requesting_worker_id:
            # skip my own requests
            logger.debug("IGNORING my own stats wakeup message: {}", request.requesting_worker_id)
            return

        logger.debug("received stats wakeup message: {}", request.requesting_worker_id)

        self._send_records_again_soon()

    async def _receive_other_worker_synced_state(
        self, _subscription: Subscription, sync_response: object
    ) -> None:
        """Take the table that a worker of an earlier release answers a request with.

        The request is this worker's or another's: every worker gets the
        answer, and only the one that asked takes the data, once, also when
        clients connected to it first, and not after a later gap in its
        subscription (``sync_after_gap``). It takes only the records of
        channels it has not heard of itself: a channel whose record it holds
        came with that record, and one that left while the data was on its way
        is not brought back. Nor is one that ``rpc_id_to_client_id`` does not
        name, as it left before: a 0.9 worker keeps each record it gets again as
        one more, and when the channel leaves it takes only one of them out, and
        the channel's name. A worker that a record names and that it has not
        heard from counts as heard from when it started to listen: the record
        may be of a worker that is gone, whose keepalives this one never heard.

        Args:
            _subscription (Subscription): not used, we get it from callbacks.
            sync_response (SyncResponse): state from remote server
        """
        response = _parsed(
            SyncResponse,
            sync_response,
            "Got invalid statistics sync response from another server",
        )
        if response is None:
            return

        async with self._lock:
            if (
                response.requesting_worker_id == self._worker_id
                and not self._synced_after_wakeup.is_set()
            ):
                logger.info("[{}] applying server stats", response.requesting_worker_id)
                for records in response.clients.values():
                    for stats in records:
                        if (
                            stats.rpc_id not in response.rpc_id_to_client_id
                            or stats.rpc_id in self._rpc_id_to_client_id
                            or stats.rpc_id in self._left_before_list
                        ):
                            continue
                        self._heard_of(stats.worker_id, self._listening_since)
                        self._keep(stats)
                self._synced_after_wakeup.set()
                self._left_before_list.clear()

    async def _receive_other_worker_keepalive_message(
        self, _subscription: Subscription, keepalive_message: object
    ) -> None:
        """Count the worker that sent a keepalive as heard from now.

        This worker sends the records of its clients again when it dropped that
        worker for silence (``_send_again_if_dropped``), and when the keepalive
        names this worker among those its sender heard again: the sender dropped
        them while this worker kept hearing it. A keepalive of a worker of an
        earlier release names none.

        Args:
            _subscription (Subscription): not used, we get it from callbacks.
            keepalive_message (ServerKeepalive): the other worker's keepalive.
        """
        keepalive = _parsed(
            ServerKeepalive,
            keepalive_message,
            "Got invalid statistics keepalive from another server",
        )
        if keepalive is None:
            return
        async with self._lock:
            self._seen_servers[keepalive.worker_id] = datetime.now(UTC)
            self._state.servers.add(keepalive.worker_id)
            self._send_again_if_dropped(keepalive.worker_id)
            if self._worker_id in keepalive.heard_again:
                logger.debug(
                    "Statistics: worker {worker} heard this worker again after dropping it "
                    "for silence",
                    worker=topic_for_log(keepalive.worker_id),
                )
                self._send_records_again_soon()

    async def _add_client(self, _subscription: Subscription, stats_message: object) -> None:
        """Add client record to statistics state.

        A record the table holds already, as it is, changes nothing: a worker
        sends its records again when another starts and after an outage
        (``_send_records_again``), and each worker, the sender too, gets them.

        Args:
            _subscription (Subscription): not used, we get it from callbacks.
            stats_message (ChannelStats): statistics data for channel, rpc_id - channel
                identifier; client_id - client identifier
        """
        stats = _parsed(ChannelStats, stats_message, "Got invalid statistics message from client")
        if stats is None:
            return
        try:
            async with self._lock:
                self._heard_of(stats.worker_id, datetime.now(UTC))
                self._send_again_if_dropped(stats.worker_id)
                if self._record(stats.rpc_id) == stats:
                    logger.debug(
                        "Statistics: the record of channel {rpc_id} is kept already",
                        rpc_id=topic_for_log(stats.rpc_id),
                    )
                    return
                logger.info(
                    "Set client statistics {client_id} on channel {rpc_id} with topics {topics}",
                    client_id=topic_for_log(stats.client_id),
                    rpc_id=topic_for_log(stats.rpc_id),
                    topics=topics_for_log(stats.topics),
                )
                self._keep(stats)
        except Exception:
            logger.exception("Add client to server statistics failed")

    def _keep(self, stats: ChannelStats) -> None:
        """Put a channel's record in the table, in place of any record it has there.

        It is not kept when its client has ``MAX_CHANNELS_PER_CLIENT`` records
        from the same reporter or the table has no room for it
        (``STATISTICS_MAX_BYTES``).

        The limit is counted per reporter, so a token's connections that
        report another client's id leave that client's own connections
        recorded. Records without a reporter (authentication off, or from a
        worker of an earlier release) count as one reporter.

        Call with ``_lock`` held.
        """
        if stats.rpc_id in self._rpc_id_to_client_id:
            self._forget(stats.rpc_id)
        self._not_kept.pop(stats.rpc_id, None)
        records = self._state.clients.get(stats.client_id, [])
        limit = opal_server_config.MAX_CHANNELS_PER_CLIENT
        reported = sum(1 for record in records if record.reporter == stats.reporter)
        if reported >= limit:
            logger.warning(
                "Not keeping the statistics record of channel {rpc_id}: client "
                "{client_id} has {limit} records from the same token already "
                "(OPAL_MAX_CHANNELS_PER_CLIENT)",
                rpc_id=topic_for_log(stats.rpc_id),
                client_id=topic_for_log(stats.client_id),
                limit=limit,
            )
            self._remember_not_kept(stats)
            return
        size = held_bytes(stats)
        max_bytes = opal_server_config.STATISTICS_MAX_BYTES
        if max_bytes > 0 and self._state_bytes + size > max_bytes:
            self._drop_for_room(size, max_bytes)
            self._remember_not_kept(stats)
            return
        records.append(stats)
        self._state.clients[stats.client_id] = records
        self._rpc_id_to_client_id[stats.rpc_id] = stats.client_id
        self._record_bytes[stats.rpc_id] = size
        self._state_bytes += size

    def _remember_not_kept(self, stats: ChannelStats) -> None:
        """Remember a channel of this worker's own whose record is not kept here."""
        if stats.worker_id != self._worker_id:
            return
        self._not_kept[stats.rpc_id] = None
        if len(self._not_kept) > _LEFT_KEPT:
            del self._not_kept[next(iter(self._not_kept))]

    def _drop_for_room(self, size: int, max_bytes: int) -> None:
        """Log a record dropped because the table is full.

        A WARNING the first time, DEBUG until a record goes.
        """
        if self._full:
            logger.debug(
                "Statistics table full; dropped a client record of {size} bytes",
                size=size,
            )
            return
        self._full = True
        logger.warning(
            "The statistics table is full: its client records hold {held} of at "
            "most {max_bytes} bytes of memory (OPAL_STATISTICS_MAX_BYTES), so new "
            "clients' records are dropped until records go",
            held=self._state_bytes,
            max_bytes=max_bytes,
        )

    def _forget(self, rpc_id: str) -> None:
        """Take a channel's record out of the table.

        Call with ``_lock`` held.
        """
        client_id = self._rpc_id_to_client_id.pop(rpc_id)
        self._state_bytes -= self._record_bytes.pop(rpc_id, 0)
        self._full = False
        records = [r for r in self._state.clients.get(client_id, []) if r.rpc_id != rpc_id]
        if records:
            self._state.clients[client_id] = records
        else:
            self._state.clients.pop(client_id, None)

    async def remove_client(self, rpc_id: str, _topics: TopicList, *, publish: bool = True) -> None:
        """Remove client record from statistics state.

        While this worker may take a list of clients from a worker of an earlier
        release, it remembers the channel, which that list may still name. It
        remembers a channel of its own, whose removal it publishes, to publish it
        again for a worker that missed it (``_send_own_records``). It publishes the
        removal of a channel of its own that its table had no place for too: another
        worker's table may have had one.

        Args:
            rpc_id (str): channel id of rpc channel used as identifier to client id
            _topics (TopicList): not used, we get it from callbacks.
            publish (bool): used to stop republish cycle
        """
        if not self._synced_after_wakeup.is_set():
            self._left_before_list[rpc_id] = datetime.now(UTC)
        may_be_kept_elsewhere = publish and rpc_id in self._not_kept
        self._not_kept.pop(rpc_id, None)
        if rpc_id not in self._rpc_id_to_client_id and not may_be_kept_elsewhere:
            logger.debug(
                "Statistics.remove_client() got unknown rpc id: {} (probably broadcaster)", rpc_id
            )
            return

        try:
            logger.info("Trying to remove {rpc_id} from statistics", rpc_id=rpc_id)
            async with self._lock:
                if rpc_id in self._rpc_id_to_client_id:
                    self._forget(rpc_id)
        except Exception as err:  # noqa: BLE001  # the removal's publish below must still run
            logger.warning("Remove client from server statistics failed: {!r}", err)
        # publish removed client so each server worker and server instance would get it
        if publish:
            logger.info(
                "Publish rpc_id={rpc_id} to be removed from statistics",
                rpc_id=rpc_id,
            )
            self._remember_leaver(rpc_id)
            self._publish(
                opal_common_config.STATISTICS_REMOVE_CLIENT_CHANNEL,
                rpc_id,
            )


def init_statistics_router(
    stats: OpalStatistics | None, authenticator: JWTAuthenticator
) -> APIRouter:
    """Initializes the routes where a datasource peer can inquire about the connected clients.

    That is what opal clients are currently connected to the server and on
    what topics they are registered.

    With authentication on, only a ``datasource`` token without an
    ``allowed_scopes`` claim may read them, as only it may list every scope;
    any other token gets 401.

    If the OPAL server does not have statistics enabled, the routes return
    501 Not Implemented.

    Args:
        stats: The worker's statistics; None with statistics off.
        authenticator: Authenticates the callers.

    Returns:
        The router.
    """
    router = APIRouter()

    def require_datasource(claims: JWTClaims, route: str) -> None:
        try:
            require_unscoped_datasource(authenticator, claims)
        except Unauthorized as ex:
            logger.error("Unauthorized to get {}: {!r}", route, ex)  # noqa: TRY400  # any caller can cause it: no traceback per refused request
            raise

    def require_statistics_enabled() -> OpalStatistics:
        if stats is None:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail={
                    "error": "This OPAL server does not have statistics turned on."
                    " To turn on, set this config var: OPAL_STATISTICS_ENABLED=true"
                },
            )
        return stats

    @router.get("/statistics", response_model=ServerStats)
    async def get_statistics(claims: Annotated[JWTClaims, Depends(authenticator)]) -> ServerStats:
        """Route to serve server statistics."""
        require_datasource(claims, "server statistics")
        enabled = require_statistics_enabled()
        logger.info("Serving statistics")
        return enabled.state

    @router.get("/stats", response_model=ServerStatsBrief)
    async def get_stat_counts(
        claims: Annotated[JWTClaims, Depends(authenticator)],
    ) -> ServerStatsBrief:
        """Route to serve only server and client instance counts."""
        require_datasource(claims, "brief server statistics")
        enabled = require_statistics_enabled()
        logger.info("Serving brief statistics info")
        return enabled.state_brief

    return router
