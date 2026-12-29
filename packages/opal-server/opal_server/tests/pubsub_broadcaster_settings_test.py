"""The broadcaster that the server builds from ``OPAL_BROADCAST_URI`` and its settings.

It gets the ``OPAL_BROADCAST_*`` reconnect, settle and replay buffer settings. A negative
settle time counts as 0, and ``OPAL_BROADCAST_REPLAY_BUFFER_MAX_BYTES=0`` bounds the buffer
by its size only, where the library's own 0 turns it off (pubsub_resync_test.py shows a
publish held through an outage with it). A URI that the broadcaster refuses stops the server
at start: one ERROR that names ``OPAL_BROADCAST_URI`` and never the password, and exit code
3. With a blank URI there is no broadcaster, as with none.
"""

import sys
from pathlib import Path
from typing import Any

import pytest
from opal_common.config import opal_common_config
from opal_common.http_utils import redact_sensitive_text
from opal_common.tests.keyless_start import error_lines, free_port, keyless_env, run
from opal_common.tests.log_capture import capture_records
from opal_server import pubsub as pubsub_module
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.server import OpalServer
from opal_server.tests.scoped_topic_subscriptions_test import _peer, _publish, _pubsub, _serving
from opal_server.tests.webhook_secret_required_test import key_files

_PASSWORD = "pass-word-41"
_BAD_CERT_REQS = f"rediss://:{_PASSWORD}@localhost:6380/0?ssl_cert_reqs=sometimes"
_SETTINGS = {
    "BROADCAST_CHANNEL_NAME": "opal-test-channel",
    "BROADCAST_RECONNECT_MAX_RETRIES": 7,
    "BROADCAST_RECONNECT_BACKOFF_MIN_SECONDS": 0.25,
    "BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS": 9.0,
    "BROADCAST_RESYNC_SETTLE_SECONDS": 1.5,
    "BROADCAST_REPLAY_BUFFER_SIZE": 123,
    "BROADCAST_REPLAY_BUFFER_MAX_BYTES": 4567,
}


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments of each broadcaster that a ``PubSub`` builds."""
    calls: list[dict[str, Any]] = []
    real = pubsub_module.EventBroadcaster

    def recording(*args: Any, **kwargs: Any) -> object:
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(pubsub_module, "EventBroadcaster", recording)
    for name, value in _SETTINGS.items():
        monkeypatch.setattr(opal_server_config, name, value)
    return calls


def test_the_broadcaster_gets_the_broadcast_settings(built: list[dict[str, Any]]) -> None:
    _pubsub(broadcaster_uri="memory://")

    assert built == [
        {
            "channel": "opal-test-channel",
            "max_retries": 7,
            "backoff_min": 0.25,
            "backoff_max": 9.0,
            "settle_seconds": 1.5,
            "buffer_size": 123,
            "buffer_max_bytes": 4567,
        }
    ]


def test_the_longest_wait_between_reconnect_attempts_is_5_seconds_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPAL_BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS", raising=False)

    assert OpalServerConfig(prefix="OPAL_").BROADCAST_RECONNECT_BACKOFF_MAX_SECONDS == 5.0


@pytest.mark.parametrize(
    ("setting", "value", "argument", "given"),
    [
        ("BROADCAST_RESYNC_SETTLE_SECONDS", -1.0, "settle_seconds", 0.0),
        ("BROADCAST_REPLAY_BUFFER_MAX_BYTES", 0, "buffer_max_bytes", sys.maxsize),
    ],
    ids=["negative settle time", "no byte bound"],
)
def test_a_setting_the_library_reads_otherwise_is_translated(
    built: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    setting: str,
    value: float,
    argument: str,
    given: float,
) -> None:
    monkeypatch.setattr(opal_server_config, setting, value)

    _pubsub(broadcaster_uri="memory://")

    [kwargs] = built
    assert kwargs[argument] == given


def _server(monkeypatch: pytest.MonkeyPatch, uri: str | None) -> OpalServer:
    """A server without authentication whose ``OPAL_BROADCAST_URI`` is ``uri``."""
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(opal_common_config, "AUTH_DISABLED", True)
    monkeypatch.setattr(opal_server_config, "BROADCAST_URI", uri)
    return OpalServer(
        init_policy_watcher=False,
        init_publisher=True,
        enable_jwks_endpoint=False,
        master_token="master",
    )


@pytest.mark.usefixtures("keep_log_sinks")
@pytest.mark.parametrize(
    ("uri", "broadcasts"),
    [(None, False), ("", False), ("  ", False), ("memory://", True)],
    ids=["unset", "empty", "spaces", "set"],
)
def test_a_server_with_a_blank_uri_has_no_broadcaster(
    monkeypatch: pytest.MonkeyPatch, *, uri: str | None, broadcasts: bool
) -> None:
    """Nor a keepalive for one. A compose file's ``${BROADCAST_URI:-}`` leaves it empty."""
    server = _server(monkeypatch, uri)

    assert (server.pubsub.broadcaster is not None) is broadcasts
    assert (server.broadcast_keepalive is not None) is broadcasts


@pytest.mark.asyncio
@pytest.mark.usefixtures("keep_log_sinks")
async def test_a_server_with_an_empty_uri_delivers_an_update_to_its_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch, "")
    async with (
        _serving(server.app) as host,
        _peer(host, "not-checked", ["policy_data"]) as peer,
    ):
        await _publish(server.pubsub, "policy_data")
        assert await peer.topics_up_to("policy_data") == ["policy_data"]


@pytest.mark.parametrize(
    ("uri", "refusal"),
    [
        (_BAD_CERT_REQS, "ssl_cert_reqs in the Redis URL is not one of"),
        (
            f"rediss://:{_PASSWORD}@localhost:6380?ssl_keyfile=%2Fetc%2Fopal%2Fclient.key",
            "ssl_keyfile in the Redis URL needs ssl_certfile",
        ),
        (f"nats://user:{_PASSWORD}@localhost:4222", "Unsupported backend: 'nats'"),
        (f"redis://:{_PASSWORD}@redis?port=redis", "The port in the Redis URL is not a number"),
        (f"redis://:{_PASSWORD}[@redis:6379", "The broadcast URL is not valid"),
        (f"redis://:{_PASSWORD}\u2100@redis:6379", "The broadcast URL is not valid"),
        (f"postgres://opal:{_PASSWORD}[@db/opal", "The broadcast URL is not valid"),
        ("redis:6379", "the Redis URI has no '//' after its scheme"),
        ("rediss:/redis:6380/0", "the Redis URI has no '//' after its scheme"),
        (f"redis:{_PASSWORD}@redis:6379", "the Redis URI has no '//' after its scheme"),
    ],
    ids=[
        "ssl_cert_reqs",
        "ssl_keyfile",
        "scheme",
        "query port",
        "redis bracket",
        "redis character urlsplit refuses",
        "postgres bracket",
        "redis without slashes",
        "redis with one slash",
        "redis password without slashes",
    ],
)
def test_a_uri_the_broadcaster_refuses_is_named_by_its_setting(uri: str, refusal: str) -> None:
    """Not by "the Redis URL" alone, which is all the broadcaster's message says."""
    with pytest.raises(ValueError, match=r"^OPAL_BROADCAST_URI cannot be used: ") as refused:
        _pubsub(broadcaster_uri=uri)

    assert refusal in str(refused.value)
    assert _PASSWORD not in str(refused.value)


def test_a_uri_whose_driver_is_not_installed_is_named_by_its_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """opal-server does not install the driver of Pulsar, so it can be missing."""
    monkeypatch.setitem(sys.modules, "pulsar", None)
    monkeypatch.delitem(sys.modules, "broadcaster._backends.pulsar", raising=False)
    refusal = r"^OPAL_BROADCAST_URI cannot be used: The driver for pulsar:// URLs is not"

    with pytest.raises(ValueError, match=refusal):
        _pubsub(broadcaster_uri="pulsar://pulsar:6650")


@pytest.mark.parametrize("delimiter", ["/", "?", "#"])
@pytest.mark.parametrize("start", ["first-41", "1234"], ids=["text", "digits"])
def test_a_redis_password_that_ends_the_host_early_is_refused_with_where_to_write_it(
    start: str, delimiter: str
) -> None:
    """Such a character ends the host: digits before it read as the port, on localhost.

    Percent-encoding it before the host does not help, as Redis gets that password as written, so
    the refusal names the query's ``password``. No line shows a part of the password, and the
    log's redaction leaves the refusal whole.
    """
    uri = f"redis://:{start}{delimiter}second-41@redis:6379/0"
    with (
        capture_records() as logs,
        pytest.raises(ValueError, match=r"^OPAL_BROADCAST_URI cannot be used: ") as refused,
    ):
        _pubsub(broadcaster_uri=uri)

    refusal = str(refused.value)
    assert "in the query of the URI instead, as its option 'password', percent-encoded" in refusal
    assert redact_sensitive_text(refusal) == refusal
    said = [refusal, *(record["message"] for record in logs.emitted)]
    assert not [line for line in said if start in line or "second-41" in line]


def test_under_uvicorn_the_refused_uri_is_one_error_line_and_exit_code_3(tmp_path: Path) -> None:
    """As in 0.10.0. The password is in no line, nor is a Traceback."""
    env = keyless_env(**key_files(tmp_path), OPAL_BROADCAST_URI=_BAD_CERT_REQS)
    uvicorn = ["-m", "uvicorn", "opal_server.main:app", "--port", str(free_port())]

    result = run(uvicorn, env, tmp_path)

    assert result.returncode == 3, result.stderr
    refusal = "Cannot start: OPAL_BROADCAST_URI cannot be used: ssl_cert_reqs in the Redis URL"
    refusals = [line for line in error_lines(result.stderr) if refusal in line]
    assert len(refusals) == 1, result.stderr
    assert _PASSWORD not in result.stderr + result.stdout
    assert "Traceback" not in result.stderr
