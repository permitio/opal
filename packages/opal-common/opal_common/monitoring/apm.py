import logging
import os
from typing import override
from urllib.parse import urlparse

from ddtrace import config, patch
from ddtrace.trace import Span, TraceFilter, tracer
from loguru import logger


class DropRootPathTraces(TraceFilter):
    """TraceFilter that drops any trace whose root HTTP route/path is "/".

    Per ddtrace docs:
      - process_trace receives a list of spans (one trace)
      - return None to drop it, or the (optionally modified) list to keep it
    We examine only the root span (parent_id is None).
    """

    @override
    def process_trace(self, trace: list[Span]) -> list[Span] | None:
        """Returns ``trace``, or None to drop it when its root's route or URL path is "/"."""
        # Locate root span
        root = next((s for s in trace if getattr(s, "parent_id", None) is None), None)
        if root is None:
            return trace  # Keep if we can't identify a root

        # Prefer normalized route (framework-provided)
        route = root.get_tag("http.route")
        if route == "/":
            return None

        # Fallback: parse raw URL if present
        url = root.get_tag("http.url")
        if url is not None and url:
            try:
                path = urlparse(url).path
            except ValueError:
                # Fail-open: keep the trace if parsing fails
                return trace
            if path == "/":
                return None

        return trace


WEBSOCKET_MESSAGES_ENV = "DD_TRACE_WEBSOCKET_MESSAGES_ENABLED"
# The pre-4.x name, which ddtrace 4 still honours when the new one is unset.
LEGACY_WEBSOCKET_ENV = "DD_ASGI_TRACE_WEBSOCKET"


def _tracing_turned_off() -> bool:
    """Whether ddtrace's own settings turn tracing off, as DD_TRACE_ENABLED=false does.

    With DD_APM_TRACING_ENABLED=false, a tracer that serves one of ddtrace's
    security products is not "enabled" either, yet it makes the spans that
    product reads: that is not off.
    """
    apm_tracing = os.environ.get("DD_APM_TRACING_ENABLED", "true").lower()
    return not tracer.enabled and apm_tracing in ("1", "true", "yes", "on")


def configure_apm(
    enable_apm: bool,  # noqa: FBT001  # opal-server passes it positionally
    _service_name: str,  # ddtrace reads DD_SERVICE instead
) -> None:
    """Enable Datadog APM and install the DropRootPathTraces filter.

    Does nothing when ddtrace's own settings turn tracing off.
    """
    if not enable_apm:
        logger.info("Datadog APM disabled")
        return
    # tracer.configure, below, turns a tracer on that DD_TRACE_ENABLED=false turned off.
    if _tracing_turned_off():
        logger.info("Datadog APM is off: ddtrace's settings disable it (DD_TRACE_ENABLED=false)")
        return

    logger.info("Enabling Datadog APM")

    # ddtrace 4 traces every websocket message by default (3.x did not). OPAL's pub/sub runs
    # over websockets, so that would turn each published update into spans, and it logs a
    # warning with a traceback whenever a close is sent to a client that already left. Keep the
    # 3.x behaviour unless the operator set either variable. The assignment below covers an
    # integration in either order: one already imported (under ddtrace-run, fastapi's and
    # starlette's configs are read when the app imports fastapi), and one imported later, since
    # getattr creates the config and ddtrace keeps values already set when the integration
    # registers. FastAPI's middleware reads config.fastapi, Starlette's config.starlette, plain
    # ASGI apps config.asgi.
    operator_chose = any(
        os.environ.get(name) is not None for name in (WEBSOCKET_MESSAGES_ENV, LEGACY_WEBSOCKET_ENV)
    )

    patch(
        fastapi=True,
        redis=True,
        asyncpg=True,
        aiohttp=True,
        loguru=True,
    )

    tracer.configure(
        trace_processors=[DropRootPathTraces()],
    )
    if not operator_chose:
        for integration in ("asgi", "starlette", "fastapi"):
            getattr(config, integration).trace_asgi_websocket_messages = False


def fix_ddtrace_logging() -> None:
    """Reduce ddtrace logger verbosity and remove its handlers.

    This way our logging setup controls output.
    """
    logging.getLogger("ddtrace").setLevel(logging.WARNING)
    ddtrace_logger = logging.getLogger("ddtrace")
    for handler in list(ddtrace_logger.handlers):
        ddtrace_logger.removeHandler(handler)
