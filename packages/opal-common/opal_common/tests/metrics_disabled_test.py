"""With OPAL_ENABLE_METRICS off, OPAL's metric calls send nothing.

That holds even when a DogStatsD agent listens where datadog's process-wide client
points (on a node with an agent, ``DD_AGENT_HOST``).

A UDP socket on 127.0.0.1 stands in for the agent. The test with metrics
on shows that the socket receives what the client sends.
"""

import socket
from collections.abc import Iterator

import datadog
import pytest
from opal_common.monitoring import metrics


@pytest.fixture
def agent() -> Iterator[socket.socket]:
    """A local UDP socket that datadog's process-wide client sends to.

    The client's destination and namespace are restored afterwards.
    """
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    client = datadog.statsd
    saved = (client.host, client.port, client.namespace)
    client.close_socket()
    client.host, client.port = sink.getsockname()
    yield sink
    # Turned off, metrics leave the client alone: the host and the port are not read.
    metrics.configure_metrics(enable_metrics=False, statsd_host="", statsd_port=0)
    client.close_socket()
    client.host, client.port, client.namespace = saved
    sink.close()


def _emit_one_of_each() -> None:
    metrics.increment("opal_test.increment", tags={"case": "off"})
    metrics.decrement("opal_test.decrement")
    metrics.gauge("opal_test.gauge", 1.0)
    metrics.distribution("opal_test.distribution", 1.0)
    metrics.event("opal_test.event", "message")


def _received(sink: socket.socket) -> list[bytes]:
    """Every datagram that reached the sink.

    The client sends on the calling thread, so a datagram it sent is
    already queued on the local socket.
    """
    sink.settimeout(0.2)
    datagrams: list[bytes] = []
    while True:
        try:
            datagrams.append(sink.recv(65535))
        except TimeoutError:
            return datagrams


def _configure(sink: socket.socket, *, enabled: bool) -> None:
    host, port = sink.getsockname()
    metrics.configure_metrics(
        enable_metrics=enabled, statsd_host=host, statsd_port=port, namespace="opal"
    )


def test_metrics_off_sends_no_datagram(agent: socket.socket) -> None:
    _configure(agent, enabled=False)

    _emit_one_of_each()

    assert _received(agent) == []


def test_metrics_turned_off_after_on_sends_no_datagram(agent: socket.socket) -> None:
    _configure(agent, enabled=True)
    _configure(agent, enabled=False)

    _emit_one_of_each()

    assert _received(agent) == []


def test_metrics_on_sends_each_metric_with_the_namespace(agent: socket.socket) -> None:
    _configure(agent, enabled=True)

    _emit_one_of_each()

    payload = b"\n".join(_received(agent)).decode()
    for name in ("increment", "decrement", "gauge", "distribution"):
        assert f"permit.opal.opal_test.{name}:" in payload, payload
    assert "opal_test.event" in payload, payload


def test_metrics_on_sends_the_value_an_increment_is_given(agent: socket.socket) -> None:
    _configure(agent, enabled=True)

    metrics.increment("opal_test.count", value=3)

    payload = b"\n".join(_received(agent)).decode()
    assert "permit.opal.opal_test.count:3|c" in payload, payload
