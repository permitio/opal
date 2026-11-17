import os
from typing import Optional

import datadog
from loguru import logger

# Off until configure_metrics turns it on: datadog's process-wide client sends to
# DD_AGENT_HOST (or localhost) whether or not it was configured.
_enabled = False


def configure_metrics(
    enable_metrics: bool, statsd_host: str, statsd_port: int, namespace: str = ""
):
    """Turn OPAL's metric calls on or off for this process.

    Off, the calls below send nothing and datadog's client is left as it is.
    On, the client sends to ``statsd_host:statsd_port`` with
    ``permit.<namespace>.`` before each name. Safe to call again, e.g. in a
    forked worker.
    """
    global _enabled
    if not enable_metrics:
        _enabled = False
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
    _enabled = True


def _format_tags(tags: Optional[dict[str, str]]) -> Optional[list[str]]:
    if not tags:
        return None

    return [f"{k}:{v}" for k, v in tags.items()]


def increment(metric: str, tags: Optional[dict[str, str]] = None):
    if _enabled:
        datadog.statsd.increment(metric, tags=_format_tags(tags))


def decrement(metric: str, tags: Optional[dict[str, str]] = None):
    if _enabled:
        datadog.statsd.decrement(metric, tags=_format_tags(tags))


def gauge(metric: str, value: float, tags: Optional[dict[str, str]] = None):
    if _enabled:
        datadog.statsd.gauge(metric, value, tags=_format_tags(tags))


def distribution(metric: str, value: float, tags: Optional[dict[str, str]] = None):
    if _enabled:
        datadog.statsd.distribution(metric, value, tags=_format_tags(tags))


def event(title: str, message: str, tags: Optional[dict[str, str]] = None):
    if _enabled:
        datadog.statsd.event(title=title, message=message, tags=_format_tags(tags))
