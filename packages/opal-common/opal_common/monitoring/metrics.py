import os

import datadog
from loguru import logger


class _Switch:
    """Whether OPAL's metric calls send anything in this process."""

    # Off until configure_metrics turns it on: datadog's process-wide client sends to
    # DD_AGENT_HOST (or localhost) whether or not it was configured.
    enabled = False


def configure_metrics(
    enable_metrics: bool,  # noqa: FBT001  # callers pass it positionally
    statsd_host: str,
    statsd_port: int,
    namespace: str = "",
) -> None:
    """Turn OPAL's metric calls on or off for this process.

    Off, the calls below send nothing and datadog's client is left as it is.
    On, the client sends to ``statsd_host:statsd_port`` with
    ``permit.<namespace>.`` before each name. Safe to call again, e.g. in a
    forked worker.
    """
    if not enable_metrics:
        _Switch.enabled = False
        logger.info("DogStatsD metrics disabled")
        return

    logger.info(
        "DogStatsD metrics enabled; statsd: {host}:{port}",
        host=statsd_host,
        port=statsd_port,
    )
    if not namespace:
        namespace = os.environ.get("DD_SERVICE", "")

    namespace = namespace.lower().replace("-", "_")
    datadog.initialize(
        statsd_host=statsd_host,
        statsd_port=statsd_port,
        statsd_namespace=f"permit.{namespace}",
    )
    _Switch.enabled = True


def _format_tags(tags: dict[str, str] | None) -> list[str] | None:
    if tags is None or not tags:
        return None

    return [f"{k}:{v}" for k, v in tags.items()]


def increment(metric: str, tags: dict[str, str] | None = None, value: int = 1) -> None:
    """Increments the counter ``metric`` by ``value``, when metrics are on."""
    if _Switch.enabled:
        datadog.statsd.increment(metric, value=value, tags=_format_tags(tags))


def decrement(metric: str, tags: dict[str, str] | None = None) -> None:
    """Decrements the counter ``metric``, when metrics are on."""
    if _Switch.enabled:
        datadog.statsd.decrement(metric, tags=_format_tags(tags))


def gauge(metric: str, value: float, tags: dict[str, str] | None = None) -> None:
    """Sets the gauge ``metric`` to ``value``, when metrics are on."""
    if _Switch.enabled:
        datadog.statsd.gauge(metric, value, tags=_format_tags(tags))


def distribution(metric: str, value: float, tags: dict[str, str] | None = None) -> None:
    """Records ``value`` in the distribution ``metric``, when metrics are on."""
    if _Switch.enabled:
        datadog.statsd.distribution(metric, value, tags=_format_tags(tags))


def event(title: str, message: str, tags: dict[str, str] | None = None) -> None:
    """Sends an event, when metrics are on."""
    if _Switch.enabled:
        datadog.statsd.event(title=title, message=message, tags=_format_tags(tags))
