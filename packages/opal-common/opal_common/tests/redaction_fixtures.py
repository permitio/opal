"""Shared helpers for redaction tests.

The tests assert that sensitive values stay out of logs, wire payloads and error text.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import aiohttp
from loguru import logger
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

if TYPE_CHECKING:
    from collections.abc import Generator

    from loguru import Record

# loguru keeps its global patcher on the logger's core, which its type stubs leave out.
_core = logger._core  # ty: ignore[missing-attribute]  # not in loguru's stubs


@dataclass
class CapturedLogs:
    #: Records rendered with loguru's default format (traceback included).
    text: list[str] = field(default_factory=list)
    #: Records as a ``serialize=True`` sink writes them - ``extra`` included,
    #: so a keyword argument the message does not reference still shows up.
    serialized: list[str] = field(default_factory=list)
    #: The two sinks' loguru handler ids.
    sink_ids: list[int] = field(default_factory=list)

    @property
    def combined(self) -> str:
        return "\n".join(self.text + self.serialized)


def _no_patching(record: Record) -> None:
    pass


@contextmanager
def without_log_patcher() -> Generator[None]:
    """Disables loguru's global patcher, restoring the previous one on exit.

    ``configure_logs`` installs a patcher that masks credentials in every
    record before any sink sees it, and it stays installed for the rest of
    the process: once any test has built an OpalServer or OpalClient, a sink
    added later only ever sees masked records, and a test could pass without
    the call-site fix it is meant to check.
    """
    previous = _core.patcher
    logger.configure(patcher=_no_patching)
    try:
        yield
    finally:
        # configure() ignores patcher=None, so restore the attribute itself
        _core.patcher = previous


@contextmanager
def capture_logs() -> Generator[CapturedLogs]:
    """Captures loguru output in both forms OPAL can write it.

    The global patcher ``configure_logs`` installs is disabled while capturing
    (see ``without_log_patcher``), and neither sink is wrapped in its scrubbing
    stream, so what is captured is what the call site itself emits.
    ``diagnose`` is off, as in OPAL's default config.
    """
    logs = CapturedLogs()
    with without_log_patcher():
        logs.sink_ids = [
            logger.add(logs.text.append, level="DEBUG", colorize=False, diagnose=False),
            logger.add(logs.serialized.append, level="DEBUG", serialize=True),
        ]
        try:
            yield logs
        finally:
            for sink_id in logs.sink_ids:
                logger.remove(sink_id)


def response_error(
    headers: dict[str, str],
    url: str = "http://example.com/v1/data",
    error_type: type[aiohttp.ClientResponseError] = aiohttp.ClientResponseError,
    status: int = 502,
) -> aiohttp.ClientResponseError:
    """An aiohttp response error for a request sent with ``headers``.

    Its ``repr()`` - unlike its ``str()`` - renders those headers.
    """
    request_info = aiohttp.RequestInfo(
        URL(url), "GET", CIMultiDictProxy(CIMultiDict(headers)), URL(url)
    )
    return error_type(request_info, (), status=status, message="Bad Gateway")
