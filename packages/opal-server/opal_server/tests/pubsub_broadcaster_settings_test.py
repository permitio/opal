"""The broadcaster that the server builds from ``OPAL_BROADCAST_URI`` and its settings.

It gets the ``OPAL_BROADCAST_*`` reconnect, settle and replay buffer settings. A negative
settle time counts as 0, and ``OPAL_BROADCAST_REPLAY_BUFFER_MAX_BYTES=0`` bounds the buffer
by its size only, where the library's own 0 turns it off (pubsub_resync_test.py shows a
publish held through an outage with it). A URI that the broadcaster refuses stops the server
at start, as in 0.10.0: one ERROR that names ``OPAL_BROADCAST_URI`` and never the password,
and exit code 3.
"""

import sys
from pathlib import Path
from typing import Any

import pytest
from opal_common.tests.keyless_start import error_lines, free_port, keyless_env, run
from opal_server import pubsub as pubsub_module
from opal_server.config import opal_server_config
from opal_server.tests.scoped_topic_subscriptions_test import _pubsub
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


@pytest.mark.parametrize(
    ("uri", "refusal"),
    [
        (_BAD_CERT_REQS, "ssl_cert_reqs in the Redis URL is not one of"),
        (
            f"rediss://:{_PASSWORD}@localhost:6380?ssl_check_hostname=maybe",
            "ssl_check_hostname in the Redis URL is neither true nor false",
        ),
        (f"nats://user:{_PASSWORD}@localhost:4222", "Unsupported backend: 'nats'"),
    ],
    ids=["ssl_cert_reqs", "ssl_check_hostname", "scheme"],
)
def test_a_uri_the_broadcaster_refuses_is_named_by_its_setting(uri: str, refusal: str) -> None:
    """Not by "the Redis URL" alone, which is all the broadcaster's message says."""
    with pytest.raises(ValueError, match=r"^OPAL_BROADCAST_URI cannot be used: ") as refused:
        _pubsub(broadcaster_uri=uri)

    assert refusal in str(refused.value)
    assert _PASSWORD not in str(refused.value)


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
