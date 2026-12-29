"""The Redis broadcaster backend against a Redis stand-in on a real socket.

``FakeRedis`` speaks enough RESP2 for what the backend sends (AUTH, SELECT,
CLIENT, SUBSCRIBE, UNSUBSCRIBE, PUBLISH, PING), answers any other command
(HELLO among them) as unknown, counts the connections it accepts and
records every command, and can fail the ways a Redis does: refuse, accept then
close or reset, drop every session, reject a password, or leave a command
unanswered. It serves TLS when given a server context, and records what a
client that does not speak RESP sends.
"""

import asyncio
import datetime as dt
import ipaddress
import logging
import re
import socket
import ssl
import struct
import sys
import warnings
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, cast, override

import pytest
from broadcaster import Broadcast
from broadcaster._backends.postgres import PostgresBackend
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi_websocket_pubsub import EventBroadcaster
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
from opal_client.data.updater import DataUpdater
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_common.authentication.signer import JWTSigner
from opal_common.tests.keyless_start import free_port as _free_port
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_common.tests.redaction_fixtures import CapturedLogs, capture_logs
from opal_common.utils import get_authorization_header
from opal_server import broadcast_redis
from opal_server.broadcast_redis import (
    EndOnLossBroadcast,
    RedisBroadcastBackend,
    ResubscribingBroadcast,
    check_redis_url,
    connection_options,
)
from opal_server.config import opal_server_config
from opal_server.policy.watcher import task as watcher_task
from opal_server.policy.watcher.task import BasePolicyWatcherTask
from opal_server.pubsub import PubSub
from opal_server.pubsub_resilience import ReconnectingBroadcaster
from opal_server.tests.conftest import TlsCert
from opal_server.tests.scoped_topic_subscriptions_test import (
    _app,
    _peer,
    _pubsub,
    _serving,
    _token,
)
from redis.asyncio.connection import ConnectionPool
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from websockets.asyncio.client import connect

if TYPE_CHECKING:
    from fastapi_websocket_pubsub import Topic

# Longer than any wait a test expects to end: a step still waiting by then is
# stuck.
STUCK_AFTER = 30
# Waits and limits that run out only once a test moves the loop's clock past
# them.
BACKOFF = 3600.0
CONNECT_TIMEOUT = 50.0
PUBLISH_TIMEOUT = 40.0
PING_INTERVAL = 50.0
PING_TIMEOUT = 40.0
# Why the server closes the connection of a client it cannot read the broadcasts for.
BROADCASTER_DOWN = "the server cannot connect to its broadcaster; try again later"


def _bulk(value: str) -> bytes:
    data = value.encode()
    return b"$%d\r\n%s\r\n" % (len(data), data)


def _array(*items: bytes) -> bytes:
    return b"*%d\r\n" % len(items) + b"".join(items)


def _integer(value: int) -> bytes:
    return b":%d\r\n" % value


async def _read_command(reader: asyncio.StreamReader) -> list[str] | None:
    """Read one command, its leading ``*`` already read."""
    line = await reader.readline()
    if not line:
        return None
    count = int(line)
    args = []
    for _ in range(count):
        header = await reader.readline()
        data = await reader.readexactly(int(header[1:]) + 2)
        args.append(data[:-2].decode())
    return args


_KNOWN_COMMANDS = {
    "AUTH",
    "SUBSCRIBE",
    "UNSUBSCRIBE",
    "PUBLISH",
    "PING",
    "SELECT",
    "CLIENT",
}


class _Session:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.commands: list[list[str]] = []
        self.channels: set[str] = set()
        self.authed = False


class FakeRedis:
    """A Redis stand-in on 127.0.0.1.

    ``users`` maps a user name to its password (``"default"`` is the user a
    one-argument AUTH names); with no users every command is allowed.
    ``on_accept`` is ``"serve"``, ``"close"`` (close at once), ``"reset"``
    (close with an RST) or ``"silent"`` (read nothing, answer nothing).
    Commands named in ``mute`` are recorded and never answered. With ``tls``
    (a server SSL context) every connection is TLS.
    """

    def __init__(
        self,
        users: dict[str, str] | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self.users = users or {}
        self.tls = tls
        self.on_accept = "serve"
        self.mute: set[str] = set()
        self.raw: list[bytes] = []
        self.accepts = 0
        self.sessions: list[_Session] = []
        self.closed_sessions: list[_Session] = []
        self.published: list[tuple[str, str]] = []
        self._server: asyncio.AbstractServer | None = None
        self.port = 0

    @property
    def subscribes(self) -> int:
        return self.count("SUBSCRIBE")

    def count(self, name: str) -> int:
        """How many commands called ``name`` Redis received."""
        return sum(
            1
            for session in self.sessions + self.closed_sessions
            for command in session.commands
            if command[0].upper() == name
        )

    def url(self, userinfo: str = "") -> str:
        at = f"{userinfo}@" if userinfo else ""
        return f"redis://{at}127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port, ssl=self.tls)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.drop()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def drop(self) -> None:
        """Close every open session, as a Redis restart does."""
        for session in list(self.sessions):
            session.writer.close()

    def push(self, channel: str, message: str) -> int:
        """Deliver a message on ``channel``, as another server's PUBLISH does."""
        receivers = [s for s in self.sessions if channel in s.channels]
        for session in receivers:
            session.writer.write(_array(_bulk("message"), _bulk(channel), _bulk(message)))
        return len(receivers)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await broadcast_redis.close_shared_pools()
        await self.stop()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepts += 1
        if self.on_accept == "reset":
            sock = writer.get_extra_info("socket")
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            writer.close()
            return
        if self.on_accept == "close":
            writer.close()
            return
        session = _Session(writer)
        if self.on_accept == "silent":
            self.sessions.append(session)
            with suppress(ConnectionError):
                await reader.read()
            self.sessions.remove(session)
            writer.close()
            return
        self.sessions.append(session)
        try:
            while True:
                first = await reader.read(1)
                if first != b"*":
                    self.raw.append(first + await reader.read(65536))
                    break
                command = await _read_command(reader)
                if command is None:
                    break
                session.commands.append(command)
                if command[0].upper() in self.mute:
                    continue
                writer.write(self._answer(session, command))
                await writer.drain()
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            self.sessions.remove(session)
            self.closed_sessions.append(session)
            writer.close()

    def _answer(self, session: _Session, command: list[str]) -> bytes:
        name, args = command[0].upper(), command[1:]
        if name not in _KNOWN_COMMANDS:
            # As Redis does, before it checks authentication.
            return b"-ERR unknown command\r\n"
        if name == "AUTH":
            return self._auth(session, args)
        if self.users and not session.authed:
            return b"-NOAUTH Authentication required.\r\n"
        return self._run(session, name, args)

    def _auth(self, session: _Session, args: list[str]) -> bytes:
        user, password = ("default", args[0]) if len(args) == 1 else args
        if self.users.get(user) == password:
            session.authed = True
            return b"+OK\r\n"
        return b"-WRONGPASS invalid username-password pair or user is disabled.\r\n"

    def _run(self, session: _Session, name: str, args: list[str]) -> bytes:
        if name == "SUBSCRIBE":
            return _subscribe(session, args)
        if name == "UNSUBSCRIBE":
            return _unsubscribe(session, args)
        if name == "PUBLISH":
            self.published.append((args[0], args[1]))
            return _integer(self.push(args[0], args[1]))
        if name == "PING":
            if session.channels:
                return _array(_bulk("pong"), _bulk(args[0] if args else ""))
            return b"+PONG\r\n"
        return b"+OK\r\n"


def _subscribe(session: _Session, args: list[str]) -> bytes:
    replies = []
    for channel in args:
        session.channels.add(channel)
        replies.append(
            _array(
                _bulk("subscribe"),
                _bulk(channel),
                _integer(len(session.channels)),
            )
        )
    return b"".join(replies)


def _unsubscribe(session: _Session, args: list[str]) -> bytes:
    replies = []
    for channel in args or sorted(session.channels):
        session.channels.discard(channel)
        replies.append(
            _array(
                _bulk("unsubscribe"),
                _bulk(channel),
                _integer(len(session.channels)),
            )
        )
    return b"".join(replies)


def _self_signed(directory: Path) -> Path:
    """A self-signed certificate for 127.0.0.1 in ``directory``, its PEM path."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "another CA")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "cert.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


class _Notifier:
    def __init__(self) -> None:
        self.notified: list[tuple[list[str], object]] = []

    async def notify(
        self,
        topics: Iterable[str],
        data: object,
        notifier_id: str | None = None,
    ) -> None:
        del notifier_id  # the broadcaster passes it by keyword; only topics and data are recorded
        self.notified.append((list(topics), data))

    async def subscribe(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def unsubscribe(self, *args: Any, **kwargs: Any) -> None:
        pass


class _Subscription:
    """What the broadcaster's sharing callback is handed for a local publish."""

    def __init__(self, topic: str) -> None:
        self.topic = topic


def _local_publish(topic: str) -> Subscription:
    return cast(Subscription, _Subscription(topic))


def _signer() -> JWTSigner:
    return cast(JWTSigner, object())


def _notification(data: object, topic: str = "policy_data") -> str:
    return BroadcastNotification(
        notifier_id="another-server", topics=[topic], data=data
    ).model_dump_json()


def _reconnecting(
    url: str, notifier: _Notifier | None = None, **kwargs: Any
) -> ReconnectingBroadcaster:
    kwargs.setdefault("reconnect_backoff_min", 0)
    kwargs.setdefault("reconnect_backoff_max", 0)
    kwargs.setdefault("resync_settle_seconds", 0)
    return ReconnectingBroadcaster(
        url,
        notifier=notifier or _Notifier(),
        channel="EventNotifier",
        broadcast_type=EndOnLossBroadcast,
        **kwargs,
    )


async def _wait_for(predicate: Callable[[], object], within: float = STUCK_AFTER) -> None:
    deadline = asyncio.get_running_loop().time() + within
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            msg = "condition not met within timeout"
            raise AssertionError(msg)
        await asyncio.sleep(0.01)


async def _stop(task: asyncio.Task[object]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def _text(logs: CapturedLogs) -> str:
    return "".join(logs.text)


def _numbers(logs: CapturedLogs, pattern: str) -> list[int]:
    return [int(found[1]) for line in logs.text if (found := re.search(pattern, line))]


@pytest.mark.asyncio
async def test_next_published_returns_none_after_a_loss_and_keeps_returning_none() -> None:
    async with FakeRedis() as fake:
        backend = RedisBroadcastBackend(fake.url())
        await backend.connect()
        try:
            await backend.subscribe("EventNotifier")
            fake.drop()
            assert await asyncio.wait_for(backend.next_published(), STUCK_AFTER) is None
            assert await asyncio.wait_for(backend.next_published(), STUCK_AFTER) is None
            assert fake.subscribes == 1
        finally:
            await backend.disconnect()


@pytest.fixture
def short_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short connect timeout, for a Redis that resets a connection.

    On some hosts the client does not see a reset on loopback, and waits for its
    read timeout.
    """
    monkeypatch.setattr(broadcast_redis, "CONNECT_TIMEOUT_SECONDS", 0.3)


async def _run_out_a_backoff(clock: LoopClock, fake: FakeRedis) -> None:
    """Let a wait of ``BACKOFF`` with equal jitter run out.

    Check that nothing connects to Redis in the half of it that always passes.
    """
    await loop_turns()
    accepts = fake.accepts
    clock.advance(0.49 * BACKOFF)
    await loop_turns()
    assert fake.accepts == accepts
    clock.advance(0.51 * BACKOFF)


@pytest.mark.parametrize("on_accept", ["close", "reset"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("short_connect_timeout")
async def test_a_redis_that_accepts_then_drops_is_retried_with_backoff(on_accept: str) -> None:
    """A Redis that accepts then drops a connection is retried with a backoff.

    Each attempt opens at most two connections, and the next one waits at
    least half the backoff (equal jitter); the library's own reconnect loop
    made thousands of attempts a second.
    """
    clock = LoopClock()
    failed = r"Broadcaster listener error \(attempt (\d+)\)"
    async with FakeRedis() as fake:
        fake.on_accept = on_accept
        broadcaster = _reconnecting(
            fake.url(), reconnect_backoff_min=BACKOFF, reconnect_backoff_max=BACKOFF
        )
        with capture_logs() as logs:
            task = await broadcaster.start_reader_task()
            for attempt in (1, 2):
                await _wait_for(lambda attempt=attempt: attempt in _numbers(logs, failed))
                await _run_out_a_backoff(clock, fake)
            await _wait_for(lambda: 3 in _numbers(logs, failed))
            await _stop(task)
    assert _numbers(logs, failed) == [1, 2, 3]
    assert 3 <= fake.accepts <= 2 * 3


@pytest.mark.parametrize("on_accept", ["close", "reset"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("short_connect_timeout")
async def test_a_redis_that_accepts_then_drops_counts_toward_max_retries(on_accept: str) -> None:
    gave_up = []
    async with FakeRedis() as fake:
        fake.on_accept = on_accept
        broadcaster = _reconnecting(fake.url(), reconnect_max_retries=3)
        broadcaster.set_give_up_callback(lambda: _record(gave_up))
        task = await broadcaster.start_reader_task()
        await asyncio.wait_for(task, STUCK_AFTER)
    assert task.exception() is None
    assert gave_up == [True]
    assert 3 <= fake.accepts <= 2 * 3


async def _record(calls: list[bool]) -> None:
    calls.append(True)


@pytest.mark.asyncio
async def test_a_refused_redis_counts_toward_max_retries() -> None:
    gave_up = []
    broadcaster = _reconnecting(f"redis://127.0.0.1:{_free_port()}", reconnect_max_retries=3)
    broadcaster.set_give_up_callback(lambda: _record(gave_up))
    with capture_logs() as logs:
        task = await broadcaster.start_reader_task()
        await asyncio.wait_for(task, STUCK_AFTER)
    assert gave_up == [True]
    assert "Broadcaster listener error (attempt 3)" in _text(logs)


@pytest.mark.asyncio
async def test_a_dropped_session_is_one_gap_with_one_resync() -> None:
    notifier = _Notifier()
    resyncs = []
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(fake.url(), notifier=notifier)
        broadcaster.set_reconnect_callback(lambda: _record(resyncs))
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            await _wait_for(lambda: fake.push("EventNotifier", _notification(1)))
            await _wait_for(lambda: len(notifier.notified) == 1)

            fake.drop()
            await _wait_for(lambda: resyncs == [True])
            assert fake.subscribes == 2

            await _wait_for(lambda: fake.push("EventNotifier", _notification(2)))
            await _wait_for(lambda: len(notifier.notified) == 2)
            assert broadcaster.is_reader_healthy()
    assert [data for _, data in notifier.notified] == [1, 2]
    assert resyncs == [True]


@pytest.mark.asyncio
async def test_a_redis_restart_is_a_gap_with_a_resync() -> None:
    resyncs = []
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(
            fake.url(), reconnect_backoff_min=0.05, reconnect_backoff_max=0.05
        )
        broadcaster.set_reconnect_callback(lambda: _record(resyncs))
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            await _wait_for(lambda: fake.push("EventNotifier", _notification(1)))
            with capture_logs() as logs:
                await fake.stop()
                # Redis is away for at least one attempt.
                await _wait_for(lambda: "listener error (attempt 1)" in _text(logs))
            await fake.start()
            await _wait_for(lambda: resyncs == [True])
    assert fake.subscribes == 2


# A Redis password is sent as written, as before 0.10: not percent-decoded.
# The user name is percent-decoded.
@pytest.mark.parametrize(
    ("userinfo", "users", "auth"),
    [
        (":p%25ss%40word", {"default": "p%25ss%40word"}, ["AUTH", "p%25ss%40word"]),
        (":ab%41cd", {"default": "ab%41cd"}, ["AUTH", "ab%41cd"]),
        ("op%40al:p%25ss", {"op@al": "p%25ss"}, ["AUTH", "op@al", "p%25ss"]),
    ],
    ids=["password", "percent-hex", "acl-user"],
)
@pytest.mark.asyncio
async def test_every_reconnect_authenticates_before_it_subscribes(
    userinfo: str, users: dict[str, str], auth: list[str]
) -> None:
    async with FakeRedis(users=users) as fake:
        broadcaster = _reconnecting(fake.url(userinfo))
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            fake.drop()
            await _wait_for(lambda: fake.subscribes == 2 and fake.sessions)
        sessions = fake.closed_sessions + fake.sessions
    subscribed = [s for s in sessions if ["SUBSCRIBE", "EventNotifier"] in s.commands]
    assert len(subscribed) == 2
    for session in subscribed:
        assert session.commands[0] == auth
        assert session.commands.index(["SUBSCRIBE", "EventNotifier"]) > 0


@pytest.mark.asyncio
async def test_the_url_database_number_is_selected_on_every_connection() -> None:
    """The URL's database number is selected on every connection.

    ``redis://host:port/3`` uses database 3: the subscriber's connection,
    its reconnect's and a publish's each SELECT 3 before they SUBSCRIBE or
    PUBLISH.
    """
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(f"{fake.url()}/3")
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            fake.drop()
            await _wait_for(lambda: fake.subscribes == 2 and fake.sessions)
            await broadcaster.__broadcast_notifications__(_local_publish("policy_data"), {"x": 1})
            await _wait_for(lambda: fake.published)
        sessions = fake.closed_sessions + fake.sessions
    used = {"SUBSCRIBE": 0, "PUBLISH": 0}
    for session in sessions:
        names = [command[0] for command in session.commands]
        for name in used:
            if name in names:
                used[name] += 1
                assert ["SELECT", "3"] in session.commands, session.commands
                assert session.commands.index(["SELECT", "3"]) < names.index(name)
    assert used["SUBSCRIBE"] == 2
    assert used["PUBLISH"] >= 1


@pytest.mark.asyncio
async def test_a_refused_subscription_is_a_counted_attempt_with_its_reason() -> None:
    gave_up = []
    async with FakeRedis(users={"default": "secret"}) as fake:
        broadcaster = _reconnecting(fake.url(), reconnect_max_retries=2)
        broadcaster.set_give_up_callback(lambda: _record(gave_up))
        with capture_logs() as logs:
            task = await broadcaster.start_reader_task()
            await asyncio.wait_for(task, STUCK_AFTER)
    assert gave_up == [True]
    errors = [line for line in logs.text if "Broadcaster listener error" in line]
    assert len(errors) == 2
    assert all("Authentication required" in line for line in errors)
    assert all("OPAL_BROADCAST_URI" in line for line in errors)


@pytest.mark.asyncio
async def test_a_wrong_password_is_a_counted_attempt_and_is_not_logged() -> None:
    gave_up = []
    async with FakeRedis(users={"default": "right"}) as fake:
        broadcaster = _reconnecting(fake.url(":wrong-secret"), reconnect_max_retries=2)
        broadcaster.set_give_up_callback(lambda: _record(gave_up))
        with capture_logs() as logs:
            task = await broadcaster.start_reader_task()
            await asyncio.wait_for(task, STUCK_AFTER)
    text = _text(logs)
    assert gave_up == [True]
    assert "invalid username-password pair" in text
    assert "wrong-secret" not in text
    errors = [line for line in logs.text if "Broadcaster listener error" in line]
    assert len(errors) == 2
    for line in errors:
        assert "ERROR" in line
        assert "Redis refused the credentials in OPAL_BROADCAST_URI" in line
        assert "no other worker's updates" in line


@pytest.mark.asyncio
async def test_the_stock_broadcaster_resubscribes_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stock broadcaster's backend subscribes again, backing off while Redis is away.

    With OPAL_BROADCAST_RECONNECT_ENABLED off nothing above the backend
    reconnects, so the backend reopens its connection and subscribes again,
    backing off while Redis is away.
    """
    monkeypatch.setattr(broadcast_redis, "RESUBSCRIBE_BACKOFF_MIN_SECONDS", BACKOFF)
    monkeypatch.setattr(broadcast_redis, "RESUBSCRIBE_BACKOFF_MAX_SECONDS", BACKOFF)
    clock = LoopClock()
    failed = r"subscribing again failed \(attempt (\d+)\)"
    notifier = _Notifier()
    async with FakeRedis() as fake:
        broadcaster = EventBroadcaster(
            fake.url(),
            notifier=cast(EventNotifier, notifier),
            channel="EventNotifier",
            broadcast_type=ResubscribingBroadcast,
        )
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            with capture_logs() as logs:
                fake.on_accept = "close"
                fake.drop()
                await _wait_for(lambda: "subscriber connection" in _text(logs))
                for attempt in (1, 2):
                    await _run_out_a_backoff(clock, fake)
                    await _wait_for(lambda attempt=attempt: attempt in _numbers(logs, failed))
                fake.on_accept = "serve"
                await _run_out_a_backoff(clock, fake)
                await _wait_for(lambda: fake.subscribes == 2 and fake.sessions)
            assert _numbers(logs, failed) == [1, 2]
            await _wait_for(lambda: fake.push("EventNotifier", _notification(3)))
            await _wait_for(lambda: notifier.notified)
            assert not broadcaster.get_reader_task().done()
    assert notifier.notified == [(["policy_data"], 3)]


@pytest.mark.asyncio
async def test_a_client_after_a_failed_start_gets_the_other_workers_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the stock broadcaster, the reader a first client could not start is started later.

    The worker's first client comes while Redis is down, is refused and is
    not listed as connected. The next one, once Redis is back, starts the
    reader.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    async with FakeRedis() as fake:
        fake.on_accept = "close"
        pubsub = _pubsub(fake.url())
        async with _serving(_app(pubsub)) as host:
            headers = [get_authorization_header(_token())]
            async with connect(f"ws://{host}/ws", additional_headers=headers) as refused:
                await asyncio.wait_for(refused.wait_closed(), STUCK_AFTER)
            assert pubsub.client_tracker.clients() == {}

            fake.on_accept = "serve"
            async with _peer(host, _token(), ["policy_data"]) as peer:
                await _wait_for(lambda: fake.push("EventNotifier", _notification(3)), within=5)
                assert await peer.topics_up_to("policy_data") == ["policy_data"]


@pytest.mark.asyncio
async def test_a_client_that_comes_while_redis_is_down_is_asked_to_come_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the stock broadcaster: code 1013 and why, and one line a minute with the error."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    headers = [get_authorization_header(_token())]
    async with FakeRedis() as fake:
        fake.on_accept = "close"
        with capture_records() as logs:
            async with _serving(_app(_pubsub(fake.url()))) as host:
                for _ in range(3):
                    async with connect(f"ws://{host}/ws", additional_headers=headers) as peer:
                        await asyncio.wait_for(peer.wait_closed(), STUCK_AFTER)
                    assert (peer.close_code, peer.close_reason) == (1013, BROADCASTER_DOWN)

    lines = starting_with(logs.emitted, "Refused a /ws connection from 127.0.0.1")
    assert [line["level"].name for line in lines] == ["ERROR", "DEBUG", "DEBUG"]
    assert "ConnectionError: " in lines[0]["message"]
    # the server's own log, and the libraries'
    assert [line for line in logs.emitted if line["level"].name == "ERROR"] == lines[:1]
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []


@pytest.mark.asyncio
async def test_an_opal_client_that_comes_while_redis_is_down_connects_once_it_is_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the stock broadcaster. The client's log gives the server's reason, not its token."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    async with FakeRedis() as fake:
        fake.on_accept = "close"
        pubsub = _pubsub(fake.url())
        with capture_records() as logs:
            async with _serving(_app(pubsub)) as host:
                updater = DataUpdater(
                    token=_token(),
                    pubsub_url=f"ws://{host}/ws",
                    fetch_on_connect=False,
                    data_topics=["policy_data"],
                    policy_store=MockPolicyStoreClient(),
                )
                await updater.start()
                try:
                    closed = "The server closed the pub/sub connection"
                    await _wait_for(lambda: starting_with(logs.deployed, closed))
                    fake.on_accept = "serve"
                    await _wait_for(
                        lambda: any(
                            "policy_data" in client.subscribed_topics
                            for client in pubsub.client_tracker.clients().values()
                        )
                    )
                finally:
                    await updater.stop()

    warnings = [
        line["message"]
        for line in logs.deployed
        if line["name"] == "opal_client.pubsub_connection" and line["level"].name == "WARNING"
    ]
    assert warnings
    for warning in warnings:
        assert f": {BROADCASTER_DOWN}; retrying in " in warning
        assert "token" not in warning.lower()


@pytest.mark.asyncio
async def test_a_listener_after_a_cancelled_start_starts_the_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As after a failed one: the first listener left while Redis did not answer."""
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    async with FakeRedis() as fake:
        fake.on_accept = "silent"
        broadcaster = _pubsub(fake.url()).broadcaster
        assert broadcaster is not None
        first = asyncio.ensure_future(broadcaster.get_listening_context().__aenter__())
        await _wait_for(lambda: fake.sessions)
        await _stop(first)

        fake.on_accept = "serve"
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1, within=5)


class _Watcher(BasePolicyWatcherTask):
    """A leader's policy watcher that records the checks its webhooks start."""

    def __init__(self, pubsub: PubSub) -> None:
        super().__init__(pubsub.endpoint)
        self.checks: list[object] = []

    @override
    async def trigger(self, topic: Topic, data: object) -> None:
        self.checks.append(data)


WEBHOOK = opal_server_config.POLICY_REPO_WEBHOOK_TOPIC


@pytest.mark.asyncio
@pytest.mark.parametrize("down_at", ["connect", "subscribe"])
async def test_the_leader_hears_the_other_workers_webhooks_once_redis_is_back(
    monkeypatch: pytest.MonkeyPatch, down_at: str
) -> None:
    """With the stock broadcaster, and Redis down when the worker becomes the leader.

    Meanwhile it hears the webhooks that come to itself. For those it missed, it
    starts one check once it listens.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    clock = LoopClock()
    async with FakeRedis() as fake:
        if down_at == "connect":
            fake.on_accept = "close"
        else:
            fake.mute.add("SUBSCRIBE")
        pubsub, another = _pubsub(fake.url()), _pubsub(fake.url())
        with capture_records() as logs:
            async with _Watcher(pubsub) as watcher:
                for failed in (1, 2):
                    if down_at == "subscribe":
                        await _wait_for(lambda failed=failed: fake.subscribes == failed)
                        clock.advance(broadcast_redis.CONNECT_TIMEOUT_SECONDS)
                    await _wait_for(
                        lambda failed=failed: len(_deaf_lines(logs)) == failed, within=5
                    )
                    if failed == 1:
                        await pubsub.endpoint.publish(WEBHOOK, "its own")
                        await _wait_for(lambda: watcher.checks == ["its own"], within=5)
                        await another.endpoint.publish(WEBHOOK, "missed")
                        clock.advance(watcher_task._LISTEN_AGAIN_SECONDS)

                fake.on_accept = "serve"
                fake.mute.clear()
                subscribes = fake.subscribes
                clock.advance(watcher_task._LISTEN_AGAIN_SECONDS)
                await _wait_for(lambda: fake.subscribes == subscribes + 1, within=5)
                clock.advance(watcher_task._LISTEN_AGAIN_SECONDS)
                await _wait_for(lambda: len(watcher.checks) > 1, within=5)
                await another.endpoint.publish(WEBHOOK, "another's")
                await _wait_for(lambda: len(watcher.checks) > 2, within=5)
                assert watcher.checks == ["its own", None, "another's"]
                assert not watcher._init_should_stop().is_set()

    assert len(_deaf_lines(logs)) == 2


def _deaf_lines(logs: CapturedRecords) -> list[str]:
    """The server's lines at WARNING and above that say which webhooks the leader cannot hear."""
    return [
        line["message"]
        for line in logs.deployed
        if line["name"].startswith("opal_server.policy") and line["level"].no >= logging.WARNING
    ]


@pytest.mark.asyncio
async def test_the_leader_stops_when_the_stock_reader_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As it does on Postgres when the connection is lost; a new leader then starts.

    One that listens at its first try starts no check: its policy source does.
    """
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    clock = LoopClock()
    async with FakeRedis() as fake:
        pubsub = _pubsub(fake.url())
        broadcaster = pubsub.broadcaster
        assert broadcaster is not None
        broadcaster._broadcast_type = EndOnLossBroadcast
        async with _Watcher(pubsub) as watcher:
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions, within=5)
            clock.advance(watcher_task._LISTEN_AGAIN_SECONDS)
            await loop_turns()
            fake.drop()
            await asyncio.wait_for(watcher.wait_until_should_stop(), STUCK_AFTER)
            assert watcher.checks == []


@pytest.mark.parametrize("attempt", [1023, 1024, 100_000])
def test_the_resubscribe_backoff_stays_within_its_bounds(attempt: int) -> None:
    """However long Redis stays away, the wait is between half the cap and the cap."""
    delay = broadcast_redis._resubscribe_backoff_seconds(attempt)
    cap = broadcast_redis.RESUBSCRIBE_BACKOFF_MAX_SECONDS
    assert cap / 2 <= delay <= cap


@pytest.mark.parametrize("jitter", ["top", "bottom"])
def test_the_resubscribe_backoff_doubles_from_its_floor_to_its_cap(
    jitter: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resubscribe backoff doubles from its floor to its cap.

    At the top of its jitter, the wait is 0.5 s, then twice the one before,
    up to 30 s; at the bottom, half of that.
    """
    monkeypatch.setattr(
        broadcast_redis.random,
        "uniform",
        lambda low, high: high if jitter == "top" else low,
    )
    bases = [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]

    waits = [broadcast_redis._resubscribe_backoff_seconds(n) for n in range(8)]

    assert waits == (bases if jitter == "top" else [base / 2 for base in bases])


@pytest.mark.asyncio
async def test_the_resubscribe_attempts_are_counted_one_by_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each failed try to subscribe again is logged as the next attempt.

    The one that works is logged as the one after the last failure.
    """
    monkeypatch.setattr(broadcast_redis, "RESUBSCRIBE_BACKOFF_MIN_SECONDS", 0.05)
    monkeypatch.setattr(broadcast_redis, "RESUBSCRIBE_BACKOFF_MAX_SECONDS", 0.05)
    failed = r"subscribing again failed \(attempt (\d+)\)"
    done = r"subscribed again after (\d+) attempt"
    async with FakeRedis() as fake:
        broadcaster = EventBroadcaster(
            fake.url(),
            notifier=cast(EventNotifier, _Notifier()),
            channel="EventNotifier",
            broadcast_type=ResubscribingBroadcast,
        )
        with capture_logs() as logs:
            async with broadcaster.get_listening_context():
                await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
                fake.on_accept = "close"
                fake.drop()
                await _wait_for(lambda: len(_numbers(logs, failed)) >= 2)
                fake.on_accept = "serve"
                await _wait_for(lambda: _numbers(logs, done))

    failures = _numbers(logs, failed)
    assert failures == list(range(1, len(failures) + 1))
    assert _numbers(logs, done) == [len(failures) + 1]


@pytest.mark.asyncio
async def test_a_lost_connection_and_a_failed_resubscribe_log_their_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost connection and a failed resubscribe log the error's name and message.

    The warnings name the error and give its message: redis-py 7.2 and
    later leave the message out of an error's repr.
    """
    monkeypatch.setattr(broadcast_redis, "RESUBSCRIBE_BACKOFF_MIN_SECONDS", 0.05)
    monkeypatch.setattr(broadcast_redis, "RESUBSCRIBE_BACKOFF_MAX_SECONDS", 0.05)
    lost = r"subscriber connection: ConnectionError: \S"
    failed = r"subscribing again failed \(attempt 1\): ConnectionError: \S"
    async with FakeRedis() as fake:
        backend = RedisBroadcastBackend(fake.url(), resubscribe=True)
        await backend.connect()
        await backend.subscribe("EventNotifier")
        with capture_logs() as logs:
            reader = asyncio.create_task(backend.next_published())
            fake.on_accept = "close"
            fake.drop()
            await _wait_for(lambda: any(re.search(failed, line) for line in logs.text))
            await _stop(reader)
            await backend.disconnect()
    assert any(re.search(lost, line) for line in logs.text)


def test_other_schemes_keep_the_library_backends() -> None:
    broadcast = EndOnLossBroadcast("postgres://opal@localhost/opal")
    assert isinstance(broadcast._backend, PostgresBackend)


def test_the_url_cannot_turn_the_clients_own_retries_on() -> None:
    options = connection_options("redis://localhost:6379?retry_on_timeout=yes")
    connection = ConnectionPool(**options).make_connection()
    assert connection.retry_on_timeout is False
    assert connection.retry._retries == 0


@pytest.mark.parametrize("query", ["", "?protocol=3"], ids=["default", "url-says-3"])
@pytest.mark.asyncio
async def test_every_connection_speaks_resp2(query: str) -> None:
    """Every connection speaks RESP2, whatever the URL says.

    redis-py 8 opens a connection with HELLO 3 unless told otherwise, and
    with RESP3 it can move connections to another endpoint by itself. The
    backend speaks RESP2 whatever the URL says: no connection sends HELLO,
    and each one authenticates with AUTH first.
    """
    async with FakeRedis(users={"default": "secret"}) as fake:
        url = fake.url(":secret") + query
        async with (
            EndOnLossBroadcast(url) as reader,
            reader.subscribe("EventNotifier") as subscriber,
        ):
            async with EndOnLossBroadcast(url) as writer:
                await writer.publish("EventNotifier", "hello")
            event = await asyncio.wait_for(subscriber.get(), STUCK_AFTER)
        sessions = fake.closed_sessions + fake.sessions
    assert event.message == "hello"
    assert fake.count("HELLO") == 0
    assert [session.commands[0] for session in sessions] == [["AUTH", "secret"]] * 2


@pytest.mark.parametrize("scheme", ["redis", "rediss"])
def test_an_unknown_url_parameter_is_refused_at_startup(scheme: str) -> None:
    with pytest.raises(ValueError, match="no_such_option"):
        check_redis_url(f"{scheme}://localhost:6379/0?no_such_option=1")


def test_a_known_url_parameter_is_accepted() -> None:
    check_redis_url("redis://user:pass@localhost:6379/2?client_name=opal")


@pytest.mark.parametrize(
    ("reconnect", "expected"), [(True, EndOnLossBroadcast), (False, ResubscribingBroadcast)]
)
def test_the_server_picks_the_broadcast_type_for_its_reader(
    monkeypatch: pytest.MonkeyPatch, *, reconnect: bool, expected: type[Broadcast]
) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", reconnect)
    pubsub = PubSub(signer=_signer(), broadcaster_uri="redis://localhost:6379")
    broadcaster = pubsub.broadcaster
    assert broadcaster is not None
    assert broadcaster._broadcast_type is expected


def test_the_server_refuses_an_unknown_redis_url_parameter() -> None:
    with pytest.raises(ValueError, match="no_such_option"):
        PubSub(signer=_signer(), broadcaster_uri="redis://localhost?no_such_option=1")


def test_the_legacy_redis_reader_says_it_has_no_gap_resync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    with capture_logs() as logs:
        PubSub(signer=_signer(), broadcaster_uri="redis://localhost:6379")
    assert "no resync after a lost Redis connection" in _text(logs)


def test_a_postgres_server_logs_no_redis_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "BROADCAST_RECONNECT_ENABLED", False)
    with capture_logs() as logs:
        PubSub(signer=_signer(), broadcaster_uri="postgres://opal@localhost/opal")
    assert "Redis" not in _text(logs)


@pytest.fixture
def time_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Time limits for the backend that run out only when a test skips them."""
    monkeypatch.setattr(broadcast_redis, "CONNECT_TIMEOUT_SECONDS", CONNECT_TIMEOUT)
    monkeypatch.setattr(broadcast_redis, "PUBLISH_TIMEOUT_SECONDS", PUBLISH_TIMEOUT)
    monkeypatch.setattr(broadcast_redis, "PING_INTERVAL_SECONDS", PING_INTERVAL)
    monkeypatch.setattr(broadcast_redis, "PING_TIMEOUT_SECONDS", PING_TIMEOUT)


@pytest.mark.parametrize(
    ("command", "says"),
    [("AUTH", "did not connect"), ("SUBSCRIBE", "did not confirm SUBSCRIBE")],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_a_redis_silent_at_a_command_is_a_counted_attempt(command: str, says: str) -> None:
    clock = LoopClock()
    gave_up = []
    async with FakeRedis(users={"default": "secret"}) as fake:
        fake.mute.add(command)
        broadcaster = _reconnecting(fake.url(":secret"), reconnect_max_retries=2)
        broadcaster.set_give_up_callback(lambda: _record(gave_up))
        with capture_logs() as logs:
            task = await broadcaster.start_reader_task()
            for attempt in (1, 2):
                await _wait_for(lambda attempt=attempt: fake.count(command) == attempt)
                clock.advance(CONNECT_TIMEOUT)
            await asyncio.wait_for(task, STUCK_AFTER)
    assert gave_up == [True]
    errors = [line for line in logs.text if "Broadcaster listener error" in line]
    assert len(errors) == 2
    assert all(says in line for line in errors)


async def _hears(fake: FakeRedis, notifier: _Notifier, data: object) -> None:
    """Send the subscriber a message, and wait until it is delivered.

    Wait as well until the subscriber waits for the next one.
    """
    heard = len(notifier.notified)
    fake.push("EventNotifier", _notification(data))
    await _wait_for(lambda: len(notifier.notified) == heard + 1)
    await loop_turns()


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_a_quiet_healthy_subscription_is_kept_alive_by_ping() -> None:
    """A quiet healthy subscription is kept alive by PING.

    Redis answers each PING before it sends the message after it, so the
    subscriber has read the answer once it has that message.
    """
    clock = LoopClock()
    resyncs = []
    notifier = _Notifier()
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(fake.url(), notifier=notifier)
        broadcaster.set_reconnect_callback(lambda: _record(resyncs))
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            await _hears(fake, notifier, 0)
            for number in (1, 2, 3):
                clock.advance(PING_INTERVAL)
                await _wait_for(lambda number=number: fake.count("PING") == number)
                await _hears(fake, notifier, number)
    assert resyncs == []
    assert fake.accepts == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_a_redis_that_goes_silent_mid_session_is_a_gap() -> None:
    """A Redis that goes silent mid-session is a gap.

    No answer to PING within the timeout is a lost connection: the
    reader reconnects and resyncs, as after a dropped session.
    """
    clock = LoopClock()
    resyncs = []
    notifier = _Notifier()
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(fake.url(), notifier=notifier)
        broadcaster.set_reconnect_callback(lambda: _record(resyncs))
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            await _hears(fake, notifier, 1)
            fake.mute.add("PING")
            clock.advance(PING_INTERVAL)
            await _wait_for(lambda: fake.count("PING") == 1)
            await loop_turns()
            clock.advance(PING_TIMEOUT)
            await _wait_for(lambda: resyncs == [True])
    assert fake.subscribes == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_a_publish_that_never_completes_fails_into_the_replay_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The publish's own limit fails it, well before the connection's socket timeouts would."""
    monkeypatch.setattr(broadcast_redis, "CONNECT_TIMEOUT_SECONDS", 10 * PUBLISH_TIMEOUT)
    clock = LoopClock()
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(fake.url())
        fake.mute.add("PUBLISH")
        with capture_logs() as logs:
            publishing = asyncio.ensure_future(
                broadcaster.__broadcast_notifications__(_local_publish("policy_data"), {"x": 1})
            )
            await _wait_for(lambda: fake.count("PUBLISH") == 1)
            assert not publishing.done()
            clock.advance(PUBLISH_TIMEOUT)
            await asyncio.wait_for(publishing, STUCK_AFTER)
        assert list(broadcaster._outbound_buffer) == [("policy_data", {"x": 1})]
    assert "buffered for replay" in _text(logs)


@pytest.mark.asyncio
async def test_every_redis_connection_has_tcp_keepalive() -> None:
    async with (
        FakeRedis() as fake,
        EndOnLossBroadcast(fake.url()) as broadcast,
        broadcast.subscribe("EventNotifier"),
    ):
        backend = broadcast._backend
        assert isinstance(backend, RedisBroadcastBackend)
        pubsub = backend._pubsub
        assert pubsub is not None
        connection = pubsub.connection
        assert connection is not None
        sock = connection._writer.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
        idle = socket.TCP_KEEPALIVE if sys.platform == "darwin" else socket.TCP_KEEPIDLE
        assert sock.getsockopt(socket.IPPROTO_TCP, idle) == 30
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3


def test_the_url_cannot_change_the_timeouts_or_the_keepalive() -> None:
    options = connection_options(
        "redis://localhost:6379?socket_timeout=600&socket_keepalive=no&health_check_interval=1"
    )
    connection = ConnectionPool(**options).make_connection()
    assert connection.socket_timeout == broadcast_redis.CONNECT_TIMEOUT_SECONDS
    assert connection.socket_connect_timeout == broadcast_redis.CONNECT_TIMEOUT_SECONDS
    assert connection.socket_keepalive is True
    assert connection.health_check_interval == 0


def _rediss_url(fake: FakeRedis, query: str = "", host: str = "127.0.0.1") -> str:
    return f"rediss://{host}:{fake.port}" + (f"?{query}" if query else "")


@pytest.mark.asyncio
async def test_rediss_publishes_and_subscribes_over_tls(tls_cert: TlsCert) -> None:
    async with FakeRedis(tls=tls_cert.context) as fake:
        url = _rediss_url(fake, f"ssl_ca_certs={tls_cert.path}")
        async with (
            EndOnLossBroadcast(url) as reader,
            reader.subscribe("EventNotifier") as subscriber,
        ):
            async with EndOnLossBroadcast(url) as writer:
                await writer.publish("EventNotifier", "hello")
            event = await asyncio.wait_for(subscriber.get(), STUCK_AFTER)
    assert event.message == "hello"
    assert fake.accepts >= 2


@pytest.mark.asyncio
async def test_rediss_authenticates_inside_tls(tls_cert: TlsCert) -> None:
    async with FakeRedis(users={"default": "secret"}, tls=tls_cert.context) as fake:
        url = f"rediss://:secret@127.0.0.1:{fake.port}?ssl_ca_certs={tls_cert.path}"
        async with EndOnLossBroadcast(url) as broadcast:
            await broadcast.publish("EventNotifier", "hello")
    assert fake.published == [("EventNotifier", "hello")]


@pytest.mark.asyncio
async def test_rediss_with_a_ca_that_did_not_sign_the_certificate_fails_closed(
    tls_cert: TlsCert, tmp_path: Path
) -> None:
    other_ca = _self_signed(tmp_path / "other")
    gave_up = []
    async with FakeRedis(users={"default": "secret"}, tls=tls_cert.context) as fake:
        broadcaster = _reconnecting(
            f"rediss://:secret@127.0.0.1:{fake.port}?ssl_ca_certs={other_ca}",
            reconnect_max_retries=2,
        )
        broadcaster.set_give_up_callback(lambda: _record(gave_up))
        with capture_logs() as logs:
            task = await broadcaster.start_reader_task()
            await asyncio.wait_for(task, STUCK_AFTER)
    assert gave_up == [True]
    assert "CERTIFICATE_VERIFY_FAILED" in _text(logs)
    assert fake.count("AUTH") == 0


@pytest.mark.asyncio
async def test_rediss_checks_the_host_name(tls_cert: TlsCert) -> None:
    """A rediss connection checks the host name.

    The test certificate names 127.0.0.1 only, so connecting by the name
    localhost must fail even though the CA is trusted.
    """
    async with FakeRedis(tls=tls_cert.context) as fake:
        url = _rediss_url(fake, f"ssl_ca_certs={tls_cert.path}", host="localhost")
        with pytest.raises(RedisConnectionError, match=r"match|mismatch"):
            async with EndOnLossBroadcast(url):
                pass
    assert fake.count("PING") == 0


@pytest.mark.asyncio
async def test_rediss_without_a_ca_uses_the_system_trust_store(tls_cert: TlsCert) -> None:
    async with FakeRedis(tls=tls_cert.context) as fake:
        with pytest.raises(RedisConnectionError, match="CERTIFICATE_VERIFY_FAILED"):
            async with EndOnLossBroadcast(_rediss_url(fake)):
                pass


@pytest.mark.asyncio
async def test_rediss_to_a_redis_without_tls_sends_no_command() -> None:
    async with FakeRedis(users={"default": "secret"}) as fake:
        url = f"rediss://:secret@127.0.0.1:{fake.port}"
        with pytest.raises((RedisConnectionError, RedisTimeoutError)):
            async with EndOnLossBroadcast(url):
                pass
        await _wait_for(lambda: fake.raw)
    assert fake.count("AUTH") == 0
    assert all(b"secret" not in data for data in fake.raw)


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_a_tls_handshake_that_never_completes_times_out(tls_cert: TlsCert) -> None:
    clock = LoopClock()
    async with FakeRedis() as fake:
        fake.on_accept = "silent"
        url = _rediss_url(fake, f"ssl_ca_certs={tls_cert.path}")
        connecting = asyncio.ensure_future(RedisBroadcastBackend(url).connect())
        await _wait_for(lambda: fake.sessions)
        assert not connecting.done()
        clock.advance(CONNECT_TIMEOUT)
        with pytest.raises(RedisTimeoutError, match="did not connect"):
            await asyncio.wait_for(connecting, STUCK_AFTER)


@pytest.mark.parametrize(
    ("query", "warned"),
    [
        ("", False),
        ("ssl_check_hostname=false", True),
        ("ssl_cert_reqs=none&ssl_check_hostname=false", True),
        ("ssl_cert_reqs=none", True),
    ],
    ids=["verified", "host-name-off", "certificate-off", "certificate-off-alone"],
)
def test_turning_tls_verification_off_is_a_startup_warning(*, query: str, warned: bool) -> None:
    with capture_logs() as logs:
        check_redis_url(f"rediss://:secret@localhost:6380?{query}")
    warning_lines = [line for line in logs.text if "WARNING" in line]
    assert bool(warning_lines) is warned
    assert all("does not verify" in line for line in warning_lines)
    assert all("secret" not in line for line in warning_lines)


def test_unusable_tls_settings_are_refused_at_startup() -> None:
    with pytest.raises(ValueError, match="No such file"):
        check_redis_url("rediss://localhost:6380?ssl_ca_certs=/no/such/ca.pem")


@pytest.mark.asyncio
async def test_publishes_reuse_one_connection() -> None:
    async with FakeRedis(users={"default": "secret"}) as fake:
        for number in range(10):
            async with EndOnLossBroadcast(fake.url(":secret")) as broadcast:
                await broadcast.publish("EventNotifier", str(number))
    assert len(fake.published) == 10
    assert fake.accepts == 1
    assert fake.count("AUTH") == 1


@pytest.mark.asyncio
async def test_the_reader_and_the_publishes_share_the_pool() -> None:
    async with (
        FakeRedis() as fake,
        EndOnLossBroadcast(fake.url()) as reader,
        reader.subscribe("EventNotifier") as subscriber,
    ):
        for number in range(5):
            async with EndOnLossBroadcast(fake.url()) as writer:
                await writer.publish("EventNotifier", str(number))
            await asyncio.wait_for(subscriber.get(), STUCK_AFTER)
    assert fake.accepts == 2


@pytest.mark.asyncio
async def test_a_publish_after_redis_closed_the_idle_connection_succeeds() -> None:
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(fake.url())
        await broadcaster.__broadcast_notifications__(_local_publish("policy_data"), {"x": 1})
        fake.drop()
        await _wait_for(lambda: not fake.sessions)
        await broadcaster.__broadcast_notifications__(_local_publish("policy_data"), {"x": 2})
        assert list(broadcaster._outbound_buffer) == []
    assert len(fake.published) == 2
    assert fake.accepts == 2


@pytest.mark.asyncio
async def test_each_url_has_its_own_pool() -> None:
    async with FakeRedis(users={"opal": "one", "other": "two"}) as fake:
        for userinfo in ("opal:one", "other:two", "opal:one"):
            async with EndOnLossBroadcast(fake.url(userinfo)) as broadcast:
                await broadcast.publish("EventNotifier", userinfo)
    assert fake.accepts == 2
    assert fake.count("AUTH") == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_a_connection_whose_auth_timed_out_is_not_reused() -> None:
    """A connection whose AUTH timed out is not reused.

    A pooled connection cut off in the middle of AUTH must not go back to
    the pool as if it were authenticated.
    """
    clock = LoopClock()
    async with FakeRedis(users={"default": "secret"}) as fake:
        fake.mute.add("AUTH")
        connecting = asyncio.ensure_future(RedisBroadcastBackend(fake.url(":secret")).connect())
        await _wait_for(lambda: fake.count("AUTH") == 1)
        clock.advance(CONNECT_TIMEOUT)
        with pytest.raises(RedisTimeoutError, match="did not connect"):
            await asyncio.wait_for(connecting, STUCK_AFTER)
        fake.mute.clear()
        async with EndOnLossBroadcast(fake.url(":secret")) as broadcast:
            await broadcast.publish("EventNotifier", "hello")
    assert fake.published == [("EventNotifier", "hello")]
    assert fake.count("PUBLISH") == 1


class _FreezingProxy:
    """A TCP proxy in front of a Redis stand-in.

    ``freeze`` stops forwarding on the connections open at the time, in
    both directions, without closing them: a network path that went silent.
    ``swallowed`` counts the connections that sent something after that.
    """

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.port = 0
        self.swallowed = 0
        self._frozen: list[asyncio.Event] = []
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        server = self._server
        assert server is not None
        server.close()
        await server.wait_closed()

    def freeze(self) -> None:
        for frozen in self._frozen:
            frozen.set()

    async def _handle(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        server_reader, server_writer = await asyncio.open_connection("127.0.0.1", self.target_port)
        self._writers += [client_writer, server_writer]
        frozen = asyncio.Event()
        self._frozen.append(frozen)

        async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with suppress(ConnectionError):
                while data := await reader.read(65536):
                    if frozen.is_set():
                        self.swallowed += 1
                        await asyncio.Future()
                    writer.write(data)
                    await writer.drain()

        with suppress(asyncio.CancelledError):
            await asyncio.gather(
                pipe(client_reader, server_writer), pipe(server_reader, client_writer)
            )


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_rediss_subscribers_lost_to_silence_return_their_connections(
    tls_cert: TlsCert, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rediss subscribers lost to silence give their connections back to the pool.

    Closing a TLS connection to a silent peer would wait for its answer; the
    subscriber's connection must go back to the shared pool anyway, or the pool
    runs dry while Redis is healthy.
    """
    monkeypatch.setattr(broadcast_redis, "POOL_MAX_CONNECTIONS", 2)
    clock = LoopClock()
    async with FakeRedis(tls=tls_cert.context) as fake:
        proxy = _FreezingProxy(fake.port)
        await proxy.start()
        url = f"rediss://127.0.0.1:{proxy.port}?ssl_ca_certs={tls_cert.path}"
        try:
            for lost in (1, 2, 3):
                backend = RedisBroadcastBackend(url)
                await asyncio.wait_for(backend.connect(), STUCK_AFTER)
                await backend.subscribe("EventNotifier")
                proxy.freeze()
                reading = asyncio.ensure_future(backend.next_published())
                await loop_turns()
                clock.advance(PING_INTERVAL)
                await _wait_for(lambda lost=lost: proxy.swallowed == lost)
                await loop_turns()
                clock.advance(PING_TIMEOUT)
                assert await asyncio.wait_for(reading, STUCK_AFTER) is None
                await asyncio.wait_for(backend.disconnect(), STUCK_AFTER)
            async with EndOnLossBroadcast(url) as broadcast:
                await broadcast.publish("EventNotifier", "after")
        finally:
            await broadcast_redis.close_shared_pools()
            await proxy.stop()
    assert fake.published == [("EventNotifier", "after")]


@pytest.mark.asyncio
async def test_cancelled_subscriber_closes_return_their_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(broadcast_redis, "POOL_MAX_CONNECTIONS", 2)
    async with FakeRedis() as fake:
        for _ in range(3):
            backend = RedisBroadcastBackend(fake.url())
            await backend.connect()
            await backend.subscribe("EventNotifier")
            closing = asyncio.ensure_future(backend.disconnect())
            await asyncio.sleep(0)
            closing.cancel()
            with suppress(asyncio.CancelledError):
                await closing
        async with EndOnLossBroadcast(fake.url()) as broadcast:
            await broadcast.publish("EventNotifier", "after")
    assert fake.published == [("EventNotifier", "after")]


def test_a_url_parameter_that_clashes_with_the_pool_is_refused_at_startup() -> None:
    with pytest.raises(ValueError, match="timeout"):
        check_redis_url("redis://localhost:6379?timeout=5")


@pytest.mark.parametrize(
    "url_options", ["", "?max_connections=50"], ids=["default", "max-connections-50"]
)
@pytest.mark.asyncio
async def test_a_max_connections_url_parameter_does_not_change_the_pool(url_options: str) -> None:
    """A max_connections URL parameter does not change the pool.

    Thirty concurrent publishes all arrive and open at most the pool's
    connections, whether or not the URL asks for a larger pool.
    """

    async def publish(number: int) -> None:
        async with EndOnLossBroadcast(fake.url() + url_options) as broadcast:
            await broadcast.publish("EventNotifier", str(number))

    async with FakeRedis() as fake:
        check_redis_url(fake.url() + url_options)
        await asyncio.gather(*(publish(number) for number in range(30)))
    assert sorted(int(message) for _, message in fake.published) == list(range(30))
    assert fake.accepts <= broadcast_redis.POOL_MAX_CONNECTIONS


@pytest.mark.asyncio
async def test_a_pooled_connection_is_replaced_once_it_reaches_its_age() -> None:
    """A pooled connection is replaced once it reaches its age.

    After a failover that leaves old connections open, a pooled connection
    could keep publishing to the demoted node; replacing it by age makes the
    next publish connect (and resolve the host) again.
    """
    clock = LoopClock()
    max_age = broadcast_redis.POOL_CONNECTION_MAX_AGE_SECONDS
    async with FakeRedis() as fake:
        async with EndOnLossBroadcast(fake.url()) as broadcast:
            await broadcast.publish("EventNotifier", "first")
        clock.advance(max_age / 2)
        async with EndOnLossBroadcast(fake.url()) as broadcast:
            await broadcast.publish("EventNotifier", "young")
        assert fake.accepts == 1
        clock.advance(max_age / 2)
        async with EndOnLossBroadcast(fake.url()) as broadcast:
            await broadcast.publish("EventNotifier", "old")
        await _wait_for(lambda: fake.closed_sessions)
    assert [message for _, message in fake.published] == ["first", "young", "old"]
    assert fake.accepts == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("time_limits")
async def test_the_subscriber_connection_is_not_replaced_by_age() -> None:
    """Each round, as long as a pooled connection's age, it sends a PING and stays."""
    clock = LoopClock()
    resyncs = []
    notifier = _Notifier()
    async with FakeRedis() as fake:
        broadcaster = _reconnecting(fake.url(), notifier=notifier)
        broadcaster.set_reconnect_callback(lambda: _record(resyncs))
        async with broadcaster.get_listening_context():
            await _wait_for(lambda: fake.subscribes == 1 and fake.sessions)
            await _hears(fake, notifier, 0)
            for number in (1, 2, 3):
                clock.advance(broadcast_redis.POOL_CONNECTION_MAX_AGE_SECONDS)
                await _wait_for(lambda number=number: fake.count("PING") == number)
                async with EndOnLossBroadcast(fake.url()) as broadcast:
                    await broadcast.publish("EventNotifier", _notification(number))
                await _wait_for(lambda number=number: len(notifier.notified) == number + 1)
                await loop_turns()
    assert fake.subscribes == 1
    assert resyncs == []


@pytest.mark.asyncio
async def test_the_backend_calls_nothing_redis_py_deprecates() -> None:
    """The backend calls nothing redis-py deprecates.

    A deprecated redis-py call is one the next major may remove: connecting,
    subscribing, publishing, reading, losing the connection and closing call
    none.
    """
    async with FakeRedis(users={"default": "secret"}) as fake:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            backend = RedisBroadcastBackend(fake.url(":secret"))
            await backend.connect()
            try:
                await backend.subscribe("EventNotifier")
                await backend.publish("EventNotifier", "hello")
                event = await asyncio.wait_for(backend.next_published(), STUCK_AFTER)
                fake.drop()
                lost = await asyncio.wait_for(backend.next_published(), STUCK_AFTER)
                assert lost is None
            finally:
                await backend.disconnect()
    assert event is not None
    assert event.message == "hello"
    assert [str(warning.message) for warning in caught] == []
