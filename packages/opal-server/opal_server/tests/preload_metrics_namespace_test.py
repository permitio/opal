"""The gunicorn master's metrics during the scope preload carry the ``permit.opal`` namespace.

P1 (PR3 fixes): metrics emitted by the gunicorn MASTER during the pre-fork
scope preload must carry the same ``permit.opal`` namespace as the workers'.

Observed after the 0.9.9-rc.2 staging rollout: ``opal_server.scopes.count`` /
``opal_server.scopes.git_ops_in_flight{pid:<master>}`` next to the workers'
``permit.opal.opal_server.scopes.*`` — the master never configured the
DogStatsD client, so its gauges went out bare and no dashboard/monitor built on
the namespaced names could see the boot phase.

That the preload configures the client before its first sync is checked in
preload_reset_test.py.
"""

from typing import TYPE_CHECKING, Any, cast

import datadog
import pytest
from opal_common.config import opal_common_config
from opal_common.monitoring import metrics
from opal_server import metrics_setup

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def statsd_reset() -> Iterator[None]:
    """Isolate the process-wide DogStatsD client.

    Snapshot namespace, host, port, socket and the aggregation toggle before,
    restore all of them after (configure_metrics re-initialises the global
    client; one test disables aggregation) so no global state leaks into other
    tests.
    """
    client = datadog.statsd
    saved = {
        "namespace": client.namespace,
        "host": client.host,
        "port": client.port,
        "socket": client.socket,
        "aggregation_disabled": getattr(client, "_disable_aggregation", None),
    }
    client.namespace = None
    yield
    # The socket the test's configure_metrics opened is the test's to close.
    if client.socket is not saved["socket"]:
        client.close_socket()
    client.namespace = saved["namespace"]
    client.host = saved["host"]
    client.port = saved["port"]
    # datadog.initialize() closes the previous socket; the setter probes the
    # new one with getsockopt and a closed socket raises EBADF. A closed one
    # is worth nothing to the next test either: leave None and let the client
    # re-create it lazily, exactly as it does on first use.
    sock = saved["socket"]
    client.socket = sock if (sock is not None and sock.fileno() != -1) else None
    if saved["aggregation_disabled"] is False and client._disable_aggregation:
        client.enable_aggregation()
    elif saved["aggregation_disabled"] is True and not client._disable_aggregation:
        client.disable_aggregation()


@pytest.mark.usefixtures("statsd_reset")
def test_configure_server_metrics_sets_the_permit_opal_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_common_config, "ENABLE_METRICS", True)
    metrics_setup.configure_server_metrics()
    assert datadog.statsd.namespace == "permit.opal"


@pytest.mark.usefixtures("statsd_reset")
def test_configure_server_metrics_is_fail_silent_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_common_config, "ENABLE_METRICS", False)
    metrics_setup.configure_server_metrics()
    assert datadog.statsd.namespace is None, "disabled metrics must not touch the client"


@pytest.mark.usefixtures("statsd_reset")
def test_gauge_after_configure_is_namespaced_on_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """The property the dashboards depend on: the serialized packet name."""
    monkeypatch.setattr(opal_common_config, "ENABLE_METRICS", True)
    metrics_setup.configure_server_metrics()
    payloads: list[str] = []
    orig = datadog.statsd._serialize_metric

    def record(*a: Any, **k: Any) -> str:
        p = cast("str", orig(*a, **k))
        payloads.append(p)
        return p

    monkeypatch.setattr(datadog.statsd, "_serialize_metric", record)
    monkeypatch.setattr(datadog.statsd, "_send_to_server", lambda _payload: None)
    monkeypatch.setattr(datadog.statsd, "_send_to_buffer", lambda _payload: None)
    datadog.statsd.disable_aggregation()
    metrics.gauge("opal_server.scopes.count", 593)
    assert payloads
    assert payloads[-1].startswith("permit.opal.opal_server.scopes.count:593|g"), payloads
